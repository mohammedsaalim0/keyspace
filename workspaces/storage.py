"""Private file storage (local or S3-compatible) and ZIP archive helpers."""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import BinaryIO

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings

from .models import Folder, StoredBlob, UploadedFile, Workspace


class ZipLimitExceeded(Exception):
    """Raised when an archive download exceeds KEYSPACE_MAX_ZIP_BYTES."""


def _get_s3_client():
    addressing = getattr(settings, "AWS_S3_ADDRESSING_STYLE", "auto") or "auto"
    cfg = Config(
        s3={"addressing_style": addressing},
        retries={"max_attempts": 3, "mode": "standard"},
    )
    kwargs = {
        "aws_access_key_id": settings.AWS_ACCESS_KEY_ID,
        "aws_secret_access_key": settings.AWS_SECRET_ACCESS_KEY,
        "region_name": settings.AWS_S3_REGION_NAME,
        "config": cfg,
    }
    if settings.AWS_S3_ENDPOINT_URL:
        kwargs["endpoint_url"] = settings.AWS_S3_ENDPOINT_URL
    return boto3.client("s3", **kwargs)


def _use_db_storage() -> bool:
    return bool(getattr(settings, "KEYSPACE_USE_DB_STORAGE", False)) and not settings.KEYSPACE_USE_S3


def check_storage_health() -> tuple[bool, str]:
    """Verify configured storage backend (S3/MinIO, database blob store, or writable directory)."""
    if settings.KEYSPACE_USE_S3:
        try:
            client = _get_s3_client()
            client.head_bucket(Bucket=settings.AWS_STORAGE_BUCKET_NAME)
            return True, "s3"
        except (ClientError, BotoCoreError, OSError) as exc:
            return False, f"s3_error: {exc}"
    if _use_db_storage():
        try:
            StoredBlob.objects.values_list("id", flat=True)[:1].exists()
            return True, "database"
        except Exception as exc:
            return False, f"database_storage_error: {exc}"
    try:
        base = Path(settings.PRIVATE_MEDIA_ROOT)
        base.mkdir(parents=True, exist_ok=True)
        return True, "local"
    except OSError as exc:
        return False, f"local_error: {exc}"


def get_presigned_download_url(
    storage_key: str,
    original_name: str,
    content_type: str = "application/octet-stream",
    expires_seconds: int = 300,
) -> str | None:
    """Return a short-lived signed S3/R2/MinIO URL for direct download offloading."""
    if not settings.KEYSPACE_USE_S3 or not storage_key:
        return None
    client = _get_s3_client()
    safe_disposition = f'attachment; filename="{original_name}"'
    return client.generate_presigned_url(
        "get_object",
        Params={
            "Bucket": settings.AWS_STORAGE_BUCKET_NAME,
            "Key": storage_key,
            "ResponseContentDisposition": safe_disposition,
            "ResponseContentType": content_type or "application/octet-stream",
        },
        ExpiresIn=expires_seconds,
    )


def get_presigned_upload_url(
    storage_key: str,
    content_type: str = "application/octet-stream",
    expires_seconds: int = 300,
) -> str | None:
    """Return a short-lived signed S3/R2/MinIO PUT URL for direct browser uploads."""
    if not settings.KEYSPACE_USE_S3 or not storage_key:
        return None
    client = _get_s3_client()
    return client.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": settings.AWS_STORAGE_BUCKET_NAME,
            "Key": storage_key,
            "ContentType": content_type or "application/octet-stream",
        },
        ExpiresIn=expires_seconds,
    )


def head_s3_object(storage_key: str) -> dict | None:
    """Inspect an object in S3/R2/MinIO to verify existence and authoritative byte size."""
    if not settings.KEYSPACE_USE_S3 or not storage_key:
        return None
    client = _get_s3_client()
    try:
        resp = client.head_object(Bucket=settings.AWS_STORAGE_BUCKET_NAME, Key=storage_key)
    except (ClientError, BotoCoreError):
        return None
    return {
        "size_bytes": int(resp.get("ContentLength") or 0),
        "content_type": str(resp.get("ContentType") or "application/octet-stream"),
        "etag": str(resp.get("ETag") or "").strip('"'),
    }


def _local_path_for_key(storage_key: str) -> Path:
    base = Path(settings.PRIVATE_MEDIA_ROOT).resolve()
    target = (base / storage_key).resolve()
    if not str(target).startswith(str(base)):
        raise ValueError("Invalid storage key path")
    return target


def save_private_file(
    workspace: Workspace, file_obj: BinaryIO, original_name: str
) -> tuple[str, int, str]:
    """Persist an uploaded file privately and return (storage_key, size_bytes, sha256)."""
    ext = os.path.splitext(original_name)[1][:20]
    storage_key = f"workspaces/{workspace.id}/{uuid.uuid4()}{ext}"

    hasher = hashlib.sha256()
    total_size = 0

    if settings.KEYSPACE_USE_S3:
        buf = tempfile.SpooledTemporaryFile(max_size=10 * 1024 * 1024)
        for chunk in file_obj.chunks() if hasattr(file_obj, "chunks") else iter(lambda: file_obj.read(65536), b""):
            hasher.update(chunk)
            total_size += len(chunk)
            buf.write(chunk)
        buf.seek(0)
        client = _get_s3_client()
        upload_kwargs = {}
        acl = getattr(settings, "AWS_S3_OBJECT_ACL", "")
        if acl:
            upload_kwargs["ExtraArgs"] = {"ACL": acl}
        client.upload_fileobj(
            buf,
            settings.AWS_STORAGE_BUCKET_NAME,
            storage_key,
            **upload_kwargs,
        )
        buf.close()
    elif _use_db_storage():
        chunks = (
            file_obj.chunks()
            if hasattr(file_obj, "chunks")
            else iter(lambda: file_obj.read(65536), b"")
        )
        raw_buf = io.BytesIO()
        for chunk in chunks:
            hasher.update(chunk)
            total_size += len(chunk)
            raw_buf.write(chunk)
        StoredBlob.objects.update_or_create(
            storage_key=storage_key,
            defaults={
                "workspace": workspace,
                "content": raw_buf.getvalue(),
                "size_bytes": total_size,
            },
        )
    else:
        target = _local_path_for_key(storage_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "wb") as dest:
            chunks = (
                file_obj.chunks()
                if hasattr(file_obj, "chunks")
                else iter(lambda: file_obj.read(65536), b"")
            )
            for chunk in chunks:
                hasher.update(chunk)
                total_size += len(chunk)
                dest.write(chunk)

    return storage_key, total_size, hasher.hexdigest()


def available_storage_keys(storage_keys: list[str]) -> set[str]:
    """Return the subset of storage keys whose stored bytes are currently accessible."""
    keys = [k for k in storage_keys if k]
    if not keys:
        return set()
    if settings.KEYSPACE_USE_S3:
        return set(keys)
    found: set[str] = set()
    if _use_db_storage():
        found.update(
            StoredBlob.objects.filter(storage_key__in=keys).values_list("storage_key", flat=True)
        )
    for k in keys:
        if k in found:
            continue
        try:
            if _local_path_for_key(k).is_file():
                found.add(k)
        except (OSError, ValueError):
            pass
    return found


def open_private_file(storage_key: str) -> BinaryIO:
    """Open a stored private file for authorized streaming."""
    if settings.KEYSPACE_USE_S3:
        client = _get_s3_client()
        try:
            resp = client.get_object(Bucket=settings.AWS_STORAGE_BUCKET_NAME, Key=storage_key)
        except (ClientError, BotoCoreError) as exc:
            raise FileNotFoundError(str(exc)) from exc
        return resp["Body"]
    if _use_db_storage():
        blob = StoredBlob.objects.filter(storage_key=storage_key).only("content").first()
        if blob is not None:
            return io.BytesIO(bytes(blob.content))
    target = _local_path_for_key(storage_key)
    return open(target, "rb")


def delete_private_file(storage_key: str) -> None:
    """Delete a stored private file safely."""
    if not storage_key:
        return
    if settings.KEYSPACE_USE_S3:
        try:
            client = _get_s3_client()
            client.delete_object(Bucket=settings.AWS_STORAGE_BUCKET_NAME, Key=storage_key)
        except ClientError:
            pass
        return
    if _use_db_storage():
        try:
            StoredBlob.objects.filter(storage_key=storage_key).delete()
        except Exception:
            pass
    try:
        target = _local_path_for_key(storage_key)
        if target.exists():
            target.unlink()
    except OSError:
        pass


def delete_workspace_storage(workspace: Workspace) -> None:
    """Clean up all stored files when a workspace is deleted."""
    if settings.KEYSPACE_USE_S3:
        client = _get_s3_client()
        prefix = f"workspaces/{workspace.id}/"
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=settings.AWS_STORAGE_BUCKET_NAME, Prefix=prefix):
            objects = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
            if objects:
                client.delete_objects(
                    Bucket=settings.AWS_STORAGE_BUCKET_NAME, Delete={"Objects": objects}
                )
        return
    if _use_db_storage():
        try:
            StoredBlob.objects.filter(workspace=workspace).delete()
        except Exception:
            pass
    ws_dir = Path(settings.PRIVATE_MEDIA_ROOT).resolve() / "workspaces" / str(workspace.id)
    if ws_dir.exists():
        shutil.rmtree(ws_dir, ignore_errors=True)


def build_folder_zip(workspace: Workspace, folder: Folder | None) -> tempfile.SpooledTemporaryFile:
    """Build a ZIP archive containing a folder (or workspace root) without N+1 queries."""
    folders_by_parent: dict[str | None, list[Folder]] = {}
    for f in Folder.objects.filter(workspace=workspace).order_by("name"):
        pid = str(f.parent_id) if f.parent_id else None
        folders_by_parent.setdefault(pid, []).append(f)

    files_by_folder: dict[str | None, list[UploadedFile]] = {}
    for uf in UploadedFile.objects.filter(workspace=workspace).order_by("-created_at"):
        fid = str(uf.folder_id) if uf.folder_id else None
        files_by_folder.setdefault(fid, []).append(uf)

    max_zip_bytes = int(getattr(settings, "KEYSPACE_MAX_ZIP_BYTES", 250 * 1024 * 1024))

    def subtree_bytes(current_id: str | None) -> int:
        total = sum(uf.size_bytes for uf in files_by_folder.get(current_id, []))
        for sub in folders_by_parent.get(current_id, []):
            total += subtree_bytes(str(sub.id))
        return total

    start_id = str(folder.id) if folder else None
    if subtree_bytes(start_id) > max_zip_bytes:
        raise ZipLimitExceeded("Archive exceeds maximum ZIP download limit.")

    tmp = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024)
    seen_paths: set[str] = set()

    def unique_arcname(candidate: str) -> str:
        if candidate not in seen_paths:
            seen_paths.add(candidate)
            return candidate
        stem, ext = os.path.splitext(candidate)
        idx = 2
        while f"{stem} ({idx}){ext}" in seen_paths:
            idx += 1
        final = f"{stem} ({idx}){ext}"
        seen_paths.add(final)
        return final

    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        def write_folder_tree(current_id: str | None, prefix: str) -> None:
            folder_files = files_by_folder.get(current_id, [])
            subfolders = folders_by_parent.get(current_id, [])

            if prefix and not folder_files and not subfolders:
                zf.writestr(prefix.rstrip("/") + "/", b"")

            for uf in folder_files:
                arcname = unique_arcname(f"{prefix}{uf.original_name}")
                try:
                    stream = open_private_file(uf.storage_key)
                    try:
                        with zf.open(arcname, "w") as zdest:
                            while True:
                                chunk = stream.read(65536)
                                if not chunk:
                                    break
                                zdest.write(chunk)
                    finally:
                        stream.close()
                except (OSError, ClientError, BotoCoreError):
                    continue

            for sub in subfolders:
                write_folder_tree(str(sub.id), f"{prefix}{sub.name}/")

        root_prefix = f"{folder.name}/" if folder else ""
        write_folder_tree(start_id, root_prefix)

    tmp.seek(0)
    return tmp

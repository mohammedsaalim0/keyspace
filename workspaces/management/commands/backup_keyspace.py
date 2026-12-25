"""Management command to back up KeySpace database and private file storage."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings
from django.core.management import BaseCommand, call_command

from workspaces.storage import _get_s3_client


class Command(BaseCommand):
    help = "Create a timestamped backup of the KeySpace database and private stored files."

    def add_arguments(self, parser):
        parser.add_argument(
            "--output-dir",
            default=str(settings.BASE_DIR / "backups"),
            help="Directory where timestamped backup folders are created.",
        )
        parser.add_argument(
            "--keep-last",
            type=int,
            default=7,
            help="Number of recent backup snapshots to retain (0 disables pruning).",
        )

    def handle(self, *args, **options):
        out_root = Path(options["output_dir"]).resolve()
        out_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        snap_dir = out_root / f"keyspace-{stamp}"
        snap_dir.mkdir(parents=True, exist_ok=True)

        db_method = self._backup_database(snap_dir)
        files_count = self._backup_files(snap_dir)

        manifest = {
            "timestamp_utc": stamp,
            "database_method": db_method,
            "storage_backend": "s3" if settings.KEYSPACE_USE_S3 else "local",
            "backed_up_files": files_count,
        }
        (snap_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        keep_last = int(options["keep_last"] or 0)
        if keep_last > 0:
            existing = sorted(
                [p for p in out_root.iterdir() if p.is_dir() and p.name.startswith("keyspace-")],
                key=lambda p: p.name,
                reverse=True,
            )
            for old in existing[keep_last:]:
                shutil.rmtree(old, ignore_errors=True)

        self.stdout.write(
            self.style.SUCCESS(f"Backup created at {snap_dir} ({db_method}, {files_count} files)")
        )

    def _backup_database(self, snap_dir: Path) -> str:
        db_url = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
        pg_dump = shutil.which("pg_dump")
        if db_url and db_url.startswith(("postgres://", "postgresql://")) and pg_dump:
            dump_file = snap_dir / "database.sql"
            subprocess.run(
                [pg_dump, "--no-owner", "--no-acl", "-f", str(dump_file), db_url],
                check=True,
            )
            return "pg_dump"

        fixture_path = snap_dir / "database.json"
        with open(fixture_path, "w", encoding="utf-8") as fh:
            call_command("dumpdata", "workspaces", indent=2, stdout=fh)
        return "django_dumpdata"

    def _backup_files(self, snap_dir: Path) -> int:
        files_dir = snap_dir / "files"
        files_dir.mkdir(parents=True, exist_ok=True)
        count = 0

        if settings.KEYSPACE_USE_S3:
            client = _get_s3_client()
            paginator = client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=settings.AWS_STORAGE_BUCKET_NAME):
                for obj in page.get("Contents", []):
                    key = obj["Key"]
                    dest = (files_dir / key).resolve()
                    if not str(dest).startswith(str(files_dir.resolve())):
                        continue
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    client.download_file(settings.AWS_STORAGE_BUCKET_NAME, key, str(dest))
                    count += 1
            return count

        src_root = Path(settings.PRIVATE_MEDIA_ROOT)
        if not src_root.exists():
            return 0
        for item in src_root.rglob("*"):
            if item.is_file():
                rel = item.relative_to(src_root)
                dest = files_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, dest)
                count += 1
        return count

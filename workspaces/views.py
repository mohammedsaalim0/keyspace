"""HTTP page views and REST APIs for KeySpace."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import mimetypes
import os
import time
import uuid
from urllib.parse import quote

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, connection, models, transaction
from django.db.models import Count, Q
from django.http import FileResponse, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .doc_merge import apply_document_edit
from .models import (
    AccessInvitation,
    ChatChannel,
    ChatMessage,
    DocumentRevision,
    Folder,
    RoomParticipant,
    RoomSignal,
    TextDocument,
    UploadedFile,
    VideoRoom,
    Workspace,
    WorkspaceMember,
    generate_member_token,
)
from .qr import generate_qr_png
from .livekit_service import (
    LiveKitApiError,
    delete_room as livekit_delete_room,
    is_livekit_configured,
    livekit_room_name,
    mute_published_track as livekit_mute_track,
    remove_participant as livekit_remove_participant,
)
from .realtimekit import (
    RealtimeKitError,
    create_realtimekit_participant,
    is_realtimekit_configured,
)
from .security import (
    bind_member_to_session,
    check_rate_limit,
    clear_password_failures,
    generate_livekit_token,
    get_client_ip,
    get_member_for_workspace,
    is_password_locked_out,
    normalize_workspace_key,
    rate_limit,
    record_activity,
    record_password_failure,
    sanitize_filename,
    sanitize_folder_name,
    sanitize_relative_path,
    unbind_workspace_from_session,
    validate_workspace_key,
    verify_workspace_access,
)
from .scanner import (
    MalwareDetectedError,
    ScannerUnavailableError,
    check_clamav_health,
    scan_uploaded_file,
)
from .storage import (
    ZipLimitExceeded,
    available_storage_keys,
    build_folder_zip,
    check_storage_health,
    delete_private_file,
    delete_workspace_storage,
    get_presigned_download_url,
    get_presigned_upload_url,
    head_s3_object,
    open_private_file,
    save_private_file,
)

logger = logging.getLogger("keyspace.views")


def _parse_uuid(raw) -> uuid.UUID | None:
    if not raw:
        return None
    try:
        return uuid.UUID(str(raw).strip())
    except (ValueError, TypeError, AttributeError):
        return None


def _json_body(request) -> dict:
    try:
        if not request.body:
            return {}
        data = json.loads(request.body.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}


def _broadcast_workspace(workspace_id, payload: dict) -> None:
    try:
        channel_layer = get_channel_layer()
        if channel_layer is None:
            return
        async_to_sync(channel_layer.group_send)(
            f"ws_{workspace_id}",
            {"type": "broadcast.event", "payload": payload},
        )
    except Exception as exc:
        logger.warning(
            "ws_broadcast_degraded workspace_id=%s event=%s error=%s",
            workspace_id,
            payload.get("type"),
            exc.__class__.__name__,
        )


def _workspace_share_url(request, workspace: Workspace) -> str:
    base = request.build_absolute_uri(f"/w/{workspace.key}/")
    if workspace.access_mode == Workspace.ACCESS_CONTROLLED:
        return f"{base}?t={workspace.access_token}"
    return base


def _serialize_member(member: WorkspaceMember) -> dict:
    return {
        "id": str(member.id),
        "display_name": member.display_name,
        "role": member.role,
        "status": member.status,
        "is_online": member.is_online,
        "joined_at": member.joined_at.isoformat(),
        "last_seen_at": member.last_seen_at.isoformat(),
    }


def _serialize_document(doc: TextDocument) -> dict:
    content = doc.content or ""
    words = len(content.split()) if content.strip() else 0
    return {
        "id": str(doc.id),
        "title": doc.title,
        "content": content,
        "version": doc.version,
        "word_count": words,
        "char_count": len(content),
        "updated_by": doc.updated_by.display_name if doc.updated_by else None,
        "updated_at": doc.updated_at.isoformat(),
    }


def _active_room_participants(room: VideoRoom):
    cutoff = timezone.now() - timezone.timedelta(seconds=35)
    RoomParticipant.objects.filter(room=room, last_seen_at__lt=cutoff).delete()
    return RoomParticipant.objects.filter(room=room).select_related("member")


def _serialize_participant(rp: RoomParticipant) -> dict:
    return {
        "id": str(rp.member_id),
        "display_name": rp.member.display_name,
        "role": rp.member.role,
        "is_host": bool(rp.member.is_owner or rp.room.host_id == rp.member_id),
        "audio_enabled": rp.audio_enabled,
        "video_enabled": rp.video_enabled,
        "screen_sharing": rp.screen_sharing,
        "hand_raised": rp.hand_raised,
        "mode": rp.mode,
    }


def _serialize_room(
    room: VideoRoom,
    precomputed_count: int | None = None,
    ws_count: int | None = None,
) -> dict:
    if precomputed_count is not None:
        db_count = precomputed_count
    else:
        cutoff = timezone.now() - timezone.timedelta(seconds=75)
        db_count = room.participants.filter(last_seen_at__gte=cutoff).count()
    if ws_count is None:
        try:
            ws_count = len(cache.get(f"room_peers:{room.id}", {}))
        except Exception:
            ws_count = 0
    return {
        "id": str(room.id),
        "room_name": room.room_name,
        "room_code": room.room_code,
        "mode": room.mode,
        "is_active": room.is_active,
        "is_locked": room.is_locked,
        "participant_count": max(db_count, ws_count),
        "host_id": str(room.host_id) if room.host_id else None,
        "created_at": room.created_at.isoformat(),
    }


def _serialized_rooms_for_workspace(workspace: Workspace) -> list[dict]:
    cutoff = timezone.now() - timezone.timedelta(seconds=75)
    rooms = list(
        workspace.rooms.select_related("host").annotate(
            active_count=Count(
                "participants",
                filter=Q(participants__last_seen_at__gte=cutoff),
            )
        )
    )
    if not rooms:
        return []
    cache_keys = [f"room_peers:{r.id}" for r in rooms]
    try:
        peers_map = cache.get_many(cache_keys)
    except Exception:
        peers_map = {}
    return [
        _serialize_room(
            r,
            precomputed_count=r.active_count,
            ws_count=len(peers_map.get(f"room_peers:{r.id}", {}) or {}),
        )
        for r in rooms
    ]


def _serialize_folder(folder: Folder) -> dict:
    return {
        "id": str(folder.id),
        "name": folder.name,
        "parent_id": str(folder.parent_id) if folder.parent_id else None,
        "created_by": folder.created_by.display_name if folder.created_by else None,
        "created_at": folder.created_at.isoformat(),
    }


def _serialize_file(uf: UploadedFile, available: bool = True) -> dict:
    return {
        "id": str(uf.id),
        "name": uf.original_name,
        "folder_id": str(uf.folder_id) if uf.folder_id else None,
        "mime_type": uf.mime_type,
        "size_bytes": uf.size_bytes,
        "available": available,
        "uploaded_by": uf.uploaded_by.display_name if uf.uploaded_by else None,
        "created_at": uf.created_at.isoformat(),
    }


def _collect_descendant_storage_keys(folder: Folder) -> list[str]:
    """Collect descendant file storage keys for a folder without N+1 queries."""
    children_map: dict[str, list[str]] = {}
    for fid, pid in Folder.objects.filter(workspace_id=folder.workspace_id).values_list("id", "parent_id"):
        if pid is not None:
            children_map.setdefault(str(pid), []).append(str(fid))

    subtree_ids: list[str] = []
    queue = [str(folder.id)]
    while queue:
        cur = queue.pop()
        subtree_ids.append(cur)
        queue.extend(children_map.get(cur, []))

    return list(
        UploadedFile.objects.filter(workspace_id=folder.workspace_id, folder_id__in=subtree_ids)
        .values_list("storage_key", flat=True)
    )


# ---------------------------------------------------------------------------
# Page Views
# ---------------------------------------------------------------------------


@ensure_csrf_cookie
@require_GET
def index_view(request):
    return render(request, "index.html")


@ensure_csrf_cookie
@require_GET
def workspace_page_view(request, key: str):
    normalized = normalize_workspace_key(key)
    workspace = Workspace.objects.filter(key=normalized).first()
    if workspace is None:
        return render(
            request,
            "join.html",
            {
                "workspace": None,
                "requested_key": normalized,
                "invite_token": request.GET.get("invite", ""),
                "access_token": request.GET.get("t", ""),
            },
            status=404,
        )

    member = get_member_for_workspace(request, workspace)
    if member and member.is_approved:
        return render(
            request,
            "workspace.html",
            {
                "workspace": workspace,
                "member": member,
                "share_url": _workspace_share_url(request, workspace),
                "initial_tab": request.GET.get("tab", "text"),
                "initial_room": request.GET.get("room", ""),
            },
        )

    qr_token = request.GET.get("qr", "")
    has_valid_qr = bool(qr_token and qr_token == workspace.access_token)

    return render(
        request,
        "join.html",
        {
            "workspace": workspace,
            "requested_key": workspace.key,
            "member": member,
            "invite_token": request.GET.get("invite", ""),
            "access_token": request.GET.get("t", ""),
            "qr_token": qr_token,
            "has_valid_qr": has_valid_qr,
            "initial_tab": request.GET.get("tab", ""),
            "initial_room": request.GET.get("room", ""),
        },
    )


def _run_readiness_checks() -> tuple[bool, dict]:
    checks: dict[str, str] = {}
    all_ok = True

    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        checks["database"] = "ok"
    except Exception as exc:
        checks["database"] = f"error: {exc.__class__.__name__}"
        all_ok = False

    try:
        probe_key = f"health_probe_{uuid.uuid4().hex[:8]}"
        cache.set(probe_key, "1", timeout=5)
        ok_cache = cache.get(probe_key) == "1"
        cache.delete(probe_key)
        checks["cache"] = "ok" if ok_cache else "mismatch"
        if not ok_cache:
            all_ok = False
    except Exception as exc:
        checks["cache"] = f"error: {exc.__class__.__name__}"
        all_ok = False

    storage_ok, storage_detail = check_storage_health()
    checks["storage"] = "ok" if storage_ok else storage_detail
    if not storage_ok:
        all_ok = False

    clam_ok, clam_detail = check_clamav_health()
    checks["clamav"] = clam_detail
    if not clam_ok and getattr(settings, "CLAMAV_FAIL_CLOSED", True):
        all_ok = False

    return all_ok, checks


@require_GET
def health_check_view(request):
    if request.GET.get("deep") == "1":
        ok, checks = _run_readiness_checks()
        return JsonResponse(
            {"status": "ok" if ok else "degraded", "service": "keyspace", "checks": checks},
            status=200 if ok else 503,
        )
    return JsonResponse({"status": "ok", "service": "keyspace"})


@require_GET
def health_ready_view(request):
    ok, checks = _run_readiness_checks()
    return JsonResponse(
        {"status": "ok" if ok else "degraded", "service": "keyspace", "checks": checks},
        status=200 if ok else 503,
    )


@require_GET
def service_worker_view(request):
    sw_path = settings.BASE_DIR / "static" / "sw.js"
    resp = HttpResponse(sw_path.read_text(encoding="utf-8"), content_type="application/javascript; charset=utf-8")
    resp["Service-Worker-Allowed"] = "/"
    resp["Cache-Control"] = "public, max-age=300, s-maxage=3600"
    return resp


@require_GET
def manifest_view(request):
    manifest_path = settings.BASE_DIR / "static" / "manifest.webmanifest"
    resp = HttpResponse(
        manifest_path.read_text(encoding="utf-8"),
        content_type="application/manifest+json; charset=utf-8",
    )
    resp["Cache-Control"] = "public, max-age=3600, s-maxage=86400"
    return resp


@require_GET
def robots_txt_view(request):
    resp = HttpResponse(
        "User-agent: *\nDisallow: /w/\nDisallow: /api/\n",
        content_type="text/plain; charset=utf-8",
    )
    resp["Cache-Control"] = "public, max-age=86400, s-maxage=604800"
    return resp


@require_GET
def favicon_view(request):
    icon_path = settings.BASE_DIR / "static" / "icons" / "icon-192.png"
    if icon_path.exists():
        resp = HttpResponse(icon_path.read_bytes(), content_type="image/png")
    else:
        resp = HttpResponse(status=204)
    resp["Cache-Control"] = "public, max-age=86400, s-maxage=604800"
    return resp


# ---------------------------------------------------------------------------
# Module D — Workspace Management APIs
# ---------------------------------------------------------------------------


@require_GET
@rate_limit("check_key", limit=120, window_seconds=60)
def check_key_view(request):
    key = normalize_workspace_key(request.GET.get("key", ""))
    valid, err = validate_workspace_key(key)
    if not valid:
        return JsonResponse({"valid": False, "available": False, "error": err})
    ws = Workspace.objects.filter(key=key).first()
    if ws is None:
        return JsonResponse({"valid": True, "available": True, "exists": False})
    return JsonResponse(
        {
            "valid": True,
            "available": False,
            "exists": True,
            "access_mode": ws.access_mode,
            "has_password": ws.has_password,
            "title": ws.title or ws.key,
        }
    )


@require_POST
@rate_limit("create_workspace", limit=20, window_seconds=60)
def create_workspace_api(request):
    data = _json_body(request)
    key = normalize_workspace_key(data.get("key", ""))
    valid, err = validate_workspace_key(key)
    if not valid:
        return JsonResponse({"error": err}, status=400)

    if Workspace.objects.filter(key=key).exists():
        return JsonResponse(
            {"error": "A workspace with this key already exists. Try another key or join it."},
            status=409,
        )

    display_name = (data.get("display_name") or "").strip()[:64] or "Owner"
    title = (data.get("title") or "").strip()[:120] or key
    access_mode = data.get("access_mode", Workspace.ACCESS_OPEN)
    if access_mode not in (Workspace.ACCESS_OPEN, Workspace.ACCESS_CONTROLLED):
        return JsonResponse({"error": "Invalid access mode."}, status=400)

    raw_password = (data.get("password") or "").strip()
    quota_mb = data.get("storage_quota_mb")
    quota_bytes = None
    if quota_mb is not None:
        try:
            quota_val = int(quota_mb)
            if 10 <= quota_val <= 10240:
                quota_bytes = quota_val * 1024 * 1024
        except (TypeError, ValueError):
            pass

    with transaction.atomic():
        ws = Workspace(
            key=key,
            title=title,
            access_mode=access_mode,
        )
        if quota_bytes is not None:
            ws.storage_quota_bytes = quota_bytes
        if raw_password:
            ws.set_password(raw_password)
        ws.save()

        owner = WorkspaceMember.objects.create(
            workspace=ws,
            display_name=display_name,
            role=WorkspaceMember.ROLE_OWNER,
            status=WorkspaceMember.STATUS_APPROVED,
            is_online=True,
        )
        doc = TextDocument.objects.create(
            workspace=ws,
            title="Shared Pad",
            content=f"# {ws.title}\n\nWelcome to KeySpace! Start typing to collaborate in real time.\n",
            updated_by=owner,
        )
        DocumentRevision.objects.create(
            document=doc, content=doc.content, version=1, author=owner
        )
        room = VideoRoom.objects.create(
            workspace=ws,
            room_name="Main Room",
            mode=VideoRoom.MODE_VIDEO,
            host=owner,
        )
        ChatChannel.objects.create(workspace=ws, name="General", created_by=owner)
        record_activity(
            ws,
            "workspace.created",
            f"{owner.display_name} created workspace '{ws.key}' ({ws.access_mode} mode).",
            actor=owner,
        )

    bind_member_to_session(request, owner)
    return JsonResponse(
        {
            "workspace": {
                "id": str(ws.id),
                "key": ws.key,
                "title": ws.title,
                "access_mode": ws.access_mode,
                "has_password": ws.has_password,
                "share_url": _workspace_share_url(request, ws),
                "qr_url": request.build_absolute_uri(f"/api/workspaces/{ws.id}/qr/"),
                "redirect_url": f"/w/{ws.key}/",
            },
            "member": _serialize_member(owner),
            "default_room_id": str(room.id),
        },
        status=201,
    )


@require_POST
@rate_limit("join_workspace", limit=25, window_seconds=60)
def join_workspace_api(request):
    data = _json_body(request)
    key = normalize_workspace_key(data.get("key", ""))
    workspace = Workspace.objects.filter(key=key).first()
    if workspace is None:
        return JsonResponse({"error": "Workspace not found."}, status=404)

    display_name = (data.get("display_name") or "").strip()[:64]
    if not display_name:
        return JsonResponse({"error": "Display name is required."}, status=400)

    password = data.get("password") or ""
    invite_token = (data.get("invite_token") or "").strip()
    access_token = (data.get("access_token") or "").strip()
    qr_token = (data.get("qr_token") or "").strip()
    valid_qr = bool(qr_token and qr_token == workspace.access_token)

    existing = get_member_for_workspace(request, workspace)
    if existing and existing.status == WorkspaceMember.STATUS_APPROVED:
        if existing.display_name != display_name:
            existing.display_name = display_name
            existing.save(update_fields=["display_name"])
        return JsonResponse(
            {
                "status": "approved",
                "redirect_url": f"/w/{workspace.key}/",
                "member": _serialize_member(existing),
            }
        )

    invitation = None
    if invite_token:
        invitation = AccessInvitation.objects.filter(
            workspace=workspace, token=invite_token
        ).first()
        if invitation is None or not invitation.is_valid():
            return JsonResponse(
                {"error": "This invitation link is invalid, expired, or revoked."},
                status=403,
            )

    # Verify password if workspace requires one (unless a valid invite or scanned QR token was presented)
    client_ip = get_client_ip(request)
    if workspace.has_password and invitation is None and not valid_qr:
        locked_out, retry_after = is_password_locked_out(str(workspace.id), client_ip)
        if locked_out:
            resp = JsonResponse(
                {
                    "error": "Too many failed password attempts. Please wait before trying again.",
                    "retry_after": retry_after,
                },
                status=429,
            )
            resp["Retry-After"] = str(retry_after)
            return resp
        if not workspace.check_password(password):
            record_password_failure(str(workspace.id), client_ip)
            return JsonResponse({"error": "Incorrect workspace password."}, status=403)
        clear_password_failures(str(workspace.id), client_ip)

    # Determine membership role and approval status
    role = WorkspaceMember.ROLE_MEMBER
    if invitation is not None:
        status_val = WorkspaceMember.STATUS_APPROVED
        role = invitation.role
    elif valid_qr:
        status_val = WorkspaceMember.STATUS_APPROVED
        role = WorkspaceMember.ROLE_MEMBER
    elif workspace.access_mode == Workspace.ACCESS_OPEN:
        status_val = WorkspaceMember.STATUS_APPROVED
        role = WorkspaceMember.ROLE_GUEST
    else:
        # Controlled mode: if the user holds the unpredictable access_token + password OR awaits approval
        if access_token and access_token == workspace.access_token and workspace.has_password:
            status_val = WorkspaceMember.STATUS_APPROVED
        else:
            status_val = WorkspaceMember.STATUS_PENDING

    with transaction.atomic():
        if existing and existing.status in (
            WorkspaceMember.STATUS_PENDING,
            WorkspaceMember.STATUS_REJECTED,
        ):
            existing.display_name = display_name
            existing.status = status_val
            existing.role = role
            existing.save(update_fields=["display_name", "status", "role"])
            member = existing
        else:
            member = WorkspaceMember.objects.create(
                workspace=workspace,
                display_name=display_name,
                role=role,
                status=status_val,
            )

        if invitation is not None:
            invitation.uses_count += 1
            invitation.save(update_fields=["uses_count"])

        action = "member.joined" if status_val == WorkspaceMember.STATUS_APPROVED else "member.requested"
        msg = (
            f"{member.display_name} joined the workspace."
            if status_val == WorkspaceMember.STATUS_APPROVED
            else f"{member.display_name} requested to join the workspace."
        )
        record_activity(workspace, action, msg, actor=member)

    bind_member_to_session(request, member)

    _broadcast_workspace(
        workspace.id,
        {
            "type": "members.changed",
            "member": _serialize_member(member),
        },
    )

    return JsonResponse(
        {
            "status": member.status,
            "redirect_url": f"/w/{workspace.key}/" if member.is_approved else None,
            "member": _serialize_member(member),
        },
        status=200 if member.is_approved else 202,
    )


@require_GET
def workspace_join_status_api(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member = get_member_for_workspace(request, workspace)
    if member is None:
        return JsonResponse({"status": "none"}, status=401)
    return JsonResponse(
        {
            "status": member.status,
            "redirect_url": f"/w/{workspace.key}/" if member.is_approved else None,
            "member": _serialize_member(member),
        }
    )


@require_GET
def workspace_detail_api(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    compact = (request.GET.get("compact") or "").strip() == "1"

    members_qs = workspace.members.exclude(status=WorkspaceMember.STATUS_REMOVED)
    if not member.is_owner:
        members_qs = members_qs.filter(status=WorkspaceMember.STATUS_APPROVED)
    members_list = list(members_qs)

    if compact:
        doc_rows = list(
            workspace.documents.select_related("updated_by").values(
                "id", "title", "version", "updated_at", "updated_by__display_name"
            )
        )
        docs = [
            {
                "id": str(d["id"]),
                "title": d["title"],
                "version": d["version"],
                "updated_by": d["updated_by__display_name"],
                "updated_at": d["updated_at"].isoformat(),
            }
            for d in doc_rows
        ]
    else:
        docs = [_serialize_document(d) for d in workspace.documents.select_related("updated_by").all()]

    rooms = _serialized_rooms_for_workspace(workspace)

    if compact:
        logs = None
        invitations = None
    else:
        logs = [
            {
                "id": str(log.id),
                "action": log.action,
                "summary": log.summary,
                "actor": log.actor.display_name if log.actor else "System",
                "created_at": log.created_at.isoformat(),
            }
            for log in workspace.activity_logs.select_related("actor")[:30]
        ]

        invitations = []
        if member.is_owner:
            invitations = [
                {
                    "id": str(inv.id),
                    "token": inv.token,
                    "label": inv.label,
                    "role": inv.role,
                    "max_uses": inv.max_uses,
                    "uses_count": inv.uses_count,
                    "is_revoked": inv.is_revoked,
                    "is_valid": inv.is_valid(),
                    "invite_url": request.build_absolute_uri(
                        f"/w/{workspace.key}/?invite={inv.token}"
                    ),
                    "created_at": inv.created_at.isoformat(),
                }
                for inv in workspace.invitations.all()[:20]
            ]

    used_bytes = workspace.used_storage_bytes()
    payload = {
        "workspace": {
            "id": str(workspace.id),
            "key": workspace.key,
            "title": workspace.title or workspace.key,
            "access_mode": workspace.access_mode,
            "has_password": workspace.has_password,
            "storage_quota_bytes": workspace.storage_quota_bytes,
            "max_file_size_bytes": workspace.max_file_size_bytes,
            "used_storage_bytes": used_bytes,
            "share_url": _workspace_share_url(request, workspace),
            "qr_url": request.build_absolute_uri(f"/api/workspaces/{workspace.id}/qr/"),
            "room_qr_url": request.build_absolute_uri(
                f"/api/workspaces/{workspace.id}/qr/?target=room"
            ),
            "created_at": workspace.created_at.isoformat(),
        },
        "current_member": _serialize_member(member),
        "members": [_serialize_member(m) for m in members_list],
        "documents": docs,
        "rooms": rooms,
    }
    if invitations is not None:
        payload["invitations"] = invitations
    if logs is not None:
        payload["activity_logs"] = logs

    if compact:
        etag_raw = json.dumps(
            {
                "t": workspace.updated_at.isoformat(),
                "u": used_bytes,
                "m": [(str(m.id), m.role, m.status, m.is_online, m.display_name) for m in members_list],
                "d": [(d["id"], d["version"], d["title"]) for d in docs],
                "r": [(r["id"], r["is_active"], r["is_locked"], r["participant_count"]) for r in rooms],
            },
            sort_keys=True,
        ).encode("utf-8")
        etag = f'W/"{hashlib.sha1(etag_raw).hexdigest()[:20]}"'
        if request.META.get("HTTP_IF_NONE_MATCH") == etag:
            resp304 = HttpResponse(status=304)
            resp304["ETag"] = etag
            resp304["Cache-Control"] = "private, no-cache"
            return resp304
        resp = JsonResponse(payload)
        resp["ETag"] = etag
        resp["Cache-Control"] = "private, no-cache"
        return resp

    return JsonResponse(payload)


@require_http_methods(["PATCH"])
def workspace_settings_api(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace, owner_only=True)
    if err:
        return err

    data = _json_body(request)
    updated_fields = []

    if "title" in data:
        workspace.title = (data.get("title") or "").strip()[:120] or workspace.key
        updated_fields.append("title")

    if "access_mode" in data:
        mode = data.get("access_mode")
        if mode not in (Workspace.ACCESS_OPEN, Workspace.ACCESS_CONTROLLED):
            return JsonResponse({"error": "Invalid access mode."}, status=400)
        workspace.access_mode = mode
        updated_fields.append("access_mode")

    if data.get("remove_password"):
        workspace.set_password(None)
        updated_fields.append("password_hash")
    elif data.get("password"):
        workspace.set_password(str(data["password"]))
        updated_fields.append("password_hash")

    if "storage_quota_mb" in data:
        try:
            quota_mb = int(data["storage_quota_mb"])
            if 10 <= quota_mb <= 10240:
                workspace.storage_quota_bytes = quota_mb * 1024 * 1024
                updated_fields.append("storage_quota_bytes")
        except (TypeError, ValueError):
            return JsonResponse({"error": "Invalid storage quota."}, status=400)

    if updated_fields:
        workspace.save(update_fields=updated_fields + ["updated_at"])
        record_activity(
            workspace,
            "workspace.settings_updated",
            f"{member.display_name} updated workspace settings.",
            actor=member,
        )
        _broadcast_workspace(workspace.id, {"type": "workspace.updated"})

    return JsonResponse(
        {
            "workspace": {
                "id": str(workspace.id),
                "title": workspace.title,
                "access_mode": workspace.access_mode,
                "has_password": workspace.has_password,
                "storage_quota_bytes": workspace.storage_quota_bytes,
                "share_url": _workspace_share_url(request, workspace),
            }
        }
    )


@require_http_methods(["DELETE"])
def workspace_delete_api(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace, owner_only=True)
    if err:
        return err

    ws_id = workspace.id
    _broadcast_workspace(ws_id, {"type": "workspace.deleted"})
    delete_workspace_storage(workspace)
    workspace.delete()
    unbind_workspace_from_session(request, str(ws_id))
    return JsonResponse({"deleted": True})


@require_POST
def workspace_leave_api(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member = get_member_for_workspace(request, workspace)
    if member:
        try:
            cache.delete(f"ws_member_conns:{member.id}")
        except Exception:
            pass
        member.is_online = False
        member.chat_activity = ""
        member.chat_activity_channel = None
        member.save(update_fields=["is_online", "chat_activity", "chat_activity_channel"])

        active_room_ids = list(
            RoomParticipant.objects.filter(room__workspace=workspace, member=member).values_list(
                "room_id", flat=True
            )
        )
        RoomParticipant.objects.filter(room__workspace=workspace, member=member).delete()
        if is_livekit_configured() and active_room_ids:
            for rid in active_room_ids:
                try:
                    livekit_remove_participant(
                        livekit_room_name(workspace.id, rid), str(member.id)
                    )
                except LiveKitApiError:
                    pass

        online_members = [
            {
                "id": str(m.id),
                "display_name": m.display_name,
                "role": m.role,
                "is_online": True,
            }
            for m in WorkspaceMember.objects.filter(
                workspace=workspace,
                status=WorkspaceMember.STATUS_APPROVED,
                is_online=True,
            ).order_by("joined_at")
        ]
        _broadcast_workspace(
            workspace.id,
            {"type": "presence.update", "online_members": online_members},
        )
        _broadcast_workspace(
            workspace.id,
            {"type": "members.changed", "member": _serialize_member(member)},
        )
    unbind_workspace_from_session(request, str(workspace.id))
    return JsonResponse({"left": True})


@require_POST
def member_action_api(request, workspace_id, member_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    owner, err = verify_workspace_access(request, workspace, owner_only=True)
    if err:
        return err

    target = get_object_or_404(WorkspaceMember, id=member_id, workspace=workspace)
    if target.id == owner.id:
        return JsonResponse({"error": "Cannot perform this action on yourself."}, status=400)

    data = _json_body(request)
    action = data.get("action")
    if action == "approve":
        target.status = WorkspaceMember.STATUS_APPROVED
        target.save(update_fields=["status"])
        summary = f"{owner.display_name} approved {target.display_name}."
    elif action == "reject":
        target.status = WorkspaceMember.STATUS_REJECTED
        target.is_online = False
        target.member_token = generate_member_token()
        target.save(update_fields=["status", "is_online", "member_token"])
        RoomParticipant.objects.filter(room__workspace=workspace, member=target).delete()
        summary = f"{owner.display_name} rejected {target.display_name}."
    elif action == "remove":
        target.status = WorkspaceMember.STATUS_REMOVED
        target.is_online = False
        target.member_token = generate_member_token()
        target.save(update_fields=["status", "is_online", "member_token"])
        active_room_ids = list(
            RoomParticipant.objects.filter(room__workspace=workspace, member=target).values_list(
                "room_id", flat=True
            )
        )
        RoomParticipant.objects.filter(room__workspace=workspace, member=target).delete()
        if is_livekit_configured() and active_room_ids:
            for rid in active_room_ids:
                try:
                    livekit_remove_participant(
                        livekit_room_name(workspace.id, rid), str(target.id)
                    )
                except LiveKitApiError:
                    pass
        summary = f"{owner.display_name} removed {target.display_name}."
    elif action == "set_role":
        role = data.get("role")
        if role not in (
            WorkspaceMember.ROLE_OWNER,
            WorkspaceMember.ROLE_MEMBER,
            WorkspaceMember.ROLE_GUEST,
        ):
            return JsonResponse({"error": "Invalid role."}, status=400)
        target.role = role
        target.save(update_fields=["role"])
        summary = f"{owner.display_name} changed {target.display_name}'s role to {role}."
    else:
        return JsonResponse({"error": "Unknown member action."}, status=400)

    record_activity(workspace, f"member.{action}", summary, actor=owner)
    if action in ("reject", "remove"):
        _broadcast_workspace(
            workspace.id,
            {"type": "member.revoked", "member_id": str(target.id), "status": target.status},
        )
    _broadcast_workspace(
        workspace.id,
        {"type": "members.changed", "member": _serialize_member(target)},
    )
    return JsonResponse({"member": _serialize_member(target)})


@require_POST
@rate_limit("create_invitation", limit=30, window_seconds=60)
def create_invitation_api(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    owner, err = verify_workspace_access(request, workspace, owner_only=True)
    if err:
        return err

    data = _json_body(request)
    role = data.get("role", WorkspaceMember.ROLE_MEMBER)
    if role not in (WorkspaceMember.ROLE_MEMBER, WorkspaceMember.ROLE_GUEST):
        return JsonResponse({"error": "Invalid invitation role."}, status=400)

    max_uses = 25
    if "max_uses" in data:
        try:
            max_uses = max(1, min(1000, int(data["max_uses"])))
        except (TypeError, ValueError):
            pass

    expires_at = None
    if data.get("expires_hours"):
        try:
            hours = max(1, min(24 * 90, int(data["expires_hours"])))
            expires_at = timezone.now() + timezone.timedelta(hours=hours)
        except (TypeError, ValueError):
            pass

    inv = AccessInvitation.objects.create(
        workspace=workspace,
        label=(data.get("label") or "").strip()[:100],
        role=role,
        max_uses=max_uses,
        expires_at=expires_at,
        created_by=owner,
    )
    record_activity(
        workspace,
        "invitation.created",
        f"{owner.display_name} created an invite link ({role}).",
        actor=owner,
    )
    return JsonResponse(
        {
            "invitation": {
                "id": str(inv.id),
                "token": inv.token,
                "label": inv.label,
                "role": inv.role,
                "max_uses": inv.max_uses,
                "uses_count": inv.uses_count,
                "is_valid": inv.is_valid(),
                "invite_url": request.build_absolute_uri(
                    f"/w/{workspace.key}/?invite={inv.token}"
                ),
            }
        },
        status=201,
    )


@require_http_methods(["DELETE"])
def revoke_invitation_api(request, workspace_id, invite_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    owner, err = verify_workspace_access(request, workspace, owner_only=True)
    if err:
        return err

    inv = get_object_or_404(AccessInvitation, id=invite_id, workspace=workspace)
    inv.is_revoked = True
    inv.save(update_fields=["is_revoked"])
    record_activity(
        workspace, "invitation.revoked", f"{owner.display_name} revoked an invite link.", actor=owner
    )
    return JsonResponse({"revoked": True})


@require_GET
def workspace_qr_api(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    target = request.GET.get("target", "workspace")
    qr_url = request.build_absolute_uri(f"/w/{workspace.key}/?qr={quote(workspace.access_token)}")
    if target == "room":
        room_id = request.GET.get("room_id", "")
        qr_url = f"{qr_url}&tab=rooms"
        if room_id:
            qr_url = f"{qr_url}&room={quote(room_id)}"

    png_bytes = generate_qr_png(qr_url)
    resp = HttpResponse(png_bytes, content_type="image/png")
    resp["Cache-Control"] = "no-store"
    if request.GET.get("download") == "1":
        resp["Content-Disposition"] = f'attachment; filename="keyspace-{workspace.key}-qr.png"'
    return resp


# ---------------------------------------------------------------------------
# Module A — Text Sharing APIs
# ---------------------------------------------------------------------------


@require_http_methods(["GET", "POST"])
def documents_collection_api(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    if request.method == "GET":
        docs = [_serialize_document(d) for d in workspace.documents.all()]
        return JsonResponse({"documents": docs})

    data = _json_body(request)
    title = (data.get("title") or "").strip()[:120] or f"Note {workspace.documents.count() + 1}"
    doc = TextDocument.objects.create(workspace=workspace, title=title, content="", updated_by=member)
    DocumentRevision.objects.create(document=doc, content="", version=1, author=member)
    record_activity(workspace, "doc.created", f"{member.display_name} created '{title}'.", actor=member)
    _broadcast_workspace(
        workspace.id, {"type": "docs.changed", "document": _serialize_document(doc)}
    )
    return JsonResponse({"document": _serialize_document(doc)}, status=201)


@require_http_methods(["GET", "PUT", "DELETE"])
def document_detail_api(request, workspace_id, doc_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    doc = get_object_or_404(TextDocument, id=doc_id, workspace=workspace)

    if request.method == "GET":
        revisions = [
            {
                "id": str(r.id),
                "version": r.version,
                "author": r.author.display_name if r.author else "Unknown",
                "created_at": r.created_at.isoformat(),
                "length": len(r.content),
            }
            for r in doc.revisions.select_related("author")[:15]
        ]
        return JsonResponse({"document": _serialize_document(doc), "revisions": revisions})

    if request.method == "DELETE":
        if workspace.documents.count() <= 1:
            doc.content = ""
            doc.version += 1
            doc.updated_by = member
            doc.save(update_fields=["content", "version", "updated_by", "updated_at"])
            _broadcast_workspace(
                workspace.id,
                {
                    "type": "doc.update",
                    "doc_id": str(doc.id),
                    "content": "",
                    "version": doc.version,
                    "updated_at": doc.updated_at.isoformat(),
                    "sender_id": str(member.id),
                    "sender_name": member.display_name,
                },
            )
            return JsonResponse({"cleared": True, "document": _serialize_document(doc)})
        title = doc.title
        doc.delete()
        record_activity(
            workspace, "doc.deleted", f"{member.display_name} deleted '{title}'.", actor=member
        )
        _broadcast_workspace(workspace.id, {"type": "docs.changed", "deleted_id": str(doc_id)})
        return JsonResponse({"deleted": True})

    # PUT -> save content atomically with optimistic concurrency + 3-way line merge
    data = _json_body(request)
    new_content = data.get("content")
    new_title = data.get("title")
    base_version = data.get("base_version", data.get("version"))
    if new_content is not None and not isinstance(new_content, str):
        return JsonResponse({"error": "Invalid document content."}, status=400)

    result = apply_document_edit(
        workspace_id=str(workspace.id),
        doc_id=str(doc.id),
        member=member,
        new_content=new_content,
        new_title=new_title if isinstance(new_title, str) else None,
        base_version=base_version,
        force_snapshot=bool(data.get("snapshot")),
    )
    if result is None:
        return JsonResponse({"error": "Document not found."}, status=404)

    updated_doc = result["doc"]
    if result["status"] == "conflict":
        return JsonResponse(
            {
                "error": "Document was updated by another collaborator. Review server changes before saving.",
                "conflict": True,
                "document": _serialize_document(updated_doc),
            },
            status=409,
        )

    if result["changed"]:
        _broadcast_workspace(
            workspace.id,
            {
                "type": "doc.update",
                "doc_id": str(updated_doc.id),
                "title": updated_doc.title,
                "content": updated_doc.content,
                "version": updated_doc.version,
                "updated_at": updated_doc.updated_at.isoformat(),
                "sender_id": str(member.id),
                "sender_name": member.display_name,
                "merged": result.get("merged", False),
            },
        )
    return JsonResponse(
        {
            "document": _serialize_document(updated_doc),
            "merged": result.get("merged", False),
        }
    )


@require_POST
def document_restore_api(request, workspace_id, doc_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    doc = get_object_or_404(TextDocument, id=doc_id, workspace=workspace)
    data = _json_body(request)
    rev_id = str(data.get("revision_id") or "").strip()
    version_num = data.get("version")

    if rev_id:
        rev_uuid = _parse_uuid(rev_id)
        if rev_uuid is None:
            return JsonResponse({"error": "Invalid revision ID."}, status=400)
        rev = get_object_or_404(DocumentRevision, id=rev_uuid, document=doc)
    elif version_num is not None:
        try:
            rev = get_object_or_404(DocumentRevision, version=int(version_num), document=doc)
        except (TypeError, ValueError):
            return JsonResponse({"error": "Invalid revision version."}, status=400)
    else:
        return JsonResponse({"error": "revision_id or version is required."}, status=400)

    result = apply_document_edit(
        workspace_id=str(workspace.id),
        doc_id=str(doc.id),
        member=member,
        new_content=rev.content,
        force_snapshot=True,
    )
    updated_doc = result["doc"]
    record_activity(
        workspace,
        "doc.restored",
        f"{member.display_name} restored '{updated_doc.title}' to v{rev.version}.",
        actor=member,
    )
    _broadcast_workspace(
        workspace.id,
        {
            "type": "doc.update",
            "doc_id": str(updated_doc.id),
            "title": updated_doc.title,
            "content": updated_doc.content,
            "version": updated_doc.version,
            "updated_at": updated_doc.updated_at.isoformat(),
            "sender_id": str(member.id),
            "sender_name": member.display_name,
            "merged": False,
        },
    )
    return JsonResponse({"document": _serialize_document(updated_doc), "restored_from": rev.version})


@require_GET
def document_export_api(request, workspace_id, doc_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    doc = get_object_or_404(TextDocument, id=doc_id, workspace=workspace)
    fmt = (request.GET.get("fmt") or "md").lower()
    safe_base = sanitize_filename(doc.title) or "document"

    if fmt == "txt":
        body = doc.content.encode("utf-8")
        content_type = "text/plain; charset=utf-8"
        filename = f"{safe_base}.txt"
    elif fmt == "html":
        escaped = html.escape(doc.content)
        html_doc = (
            "<!DOCTYPE html><html><head><meta charset='utf-8'>"
            f"<title>{html.escape(doc.title)}</title></head>"
            f"<body><pre style='white-space:pre-wrap;font-family:sans-serif'>{escaped}</pre></body></html>"
        )
        body = html_doc.encode("utf-8")
        content_type = "text/html; charset=utf-8"
        filename = f"{safe_base}.html"
    else:
        body = doc.content.encode("utf-8")
        content_type = "text/markdown; charset=utf-8"
        filename = f"{safe_base}.md"

    resp = HttpResponse(body, content_type=content_type)
    resp["Content-Disposition"] = f'attachment; filename="{filename}"'
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Content-Security-Policy"] = "sandbox; default-src 'none'"
    return resp


# ---------------------------------------------------------------------------
# Module C — File & Folder Sharing APIs
# ---------------------------------------------------------------------------


@require_GET
def files_list_api(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    folder_id = request.GET.get("folder_id") or None
    all_folders = list(
        Folder.objects.filter(workspace=workspace).select_related("created_by").order_by("name")
    )
    folder_by_id = {str(f.id): f for f in all_folders}
    current_folder = None
    breadcrumbs = []

    if folder_id:
        current_folder = folder_by_id.get(str(folder_id))
        if current_folder is None:
            return JsonResponse({"error": "Folder not found."}, status=404)
        cursor = current_folder
        seen_crumbs = set()
        while cursor is not None and str(cursor.id) not in seen_crumbs:
            seen_crumbs.add(str(cursor.id))
            breadcrumbs.append({"id": str(cursor.id), "name": cursor.name})
            cursor = folder_by_id.get(str(cursor.parent_id)) if cursor.parent_id else None
        breadcrumbs.reverse()

    target_parent_id = current_folder.id if current_folder else None
    folders = [_serialize_folder(f) for f in all_folders if f.parent_id == target_parent_id]
    file_objs = list(
        UploadedFile.objects.filter(
            workspace=workspace, folder=current_folder
        ).select_related("uploaded_by")
    )
    avail_keys = available_storage_keys([f.storage_key for f in file_objs])
    files = [_serialize_file(f, available=(f.storage_key in avail_keys)) for f in file_objs]
    used_bytes = workspace.used_storage_bytes()

    return JsonResponse(
        {
            "current_folder": _serialize_folder(current_folder) if current_folder else None,
            "breadcrumbs": breadcrumbs,
            "folders": folders,
            "files": files,
            "quota": {
                "used_bytes": used_bytes,
                "quota_bytes": workspace.storage_quota_bytes,
                "max_file_size_bytes": workspace.max_file_size_bytes,
            },
        }
    )


@require_POST
def folder_create_api(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    data = _json_body(request)
    name = sanitize_folder_name(data.get("name", ""))
    if not name:
        return JsonResponse({"error": "Invalid folder name."}, status=400)

    parent = None
    if data.get("parent_id"):
        parent_uuid = _parse_uuid(data["parent_id"])
        if parent_uuid is None:
            return JsonResponse({"error": "Invalid parent folder ID."}, status=400)
        parent = get_object_or_404(Folder, id=parent_uuid, workspace=workspace)

    try:
        folder = Folder.objects.create(
            workspace=workspace, parent=parent, name=name, created_by=member
        )
    except IntegrityError:
        return JsonResponse(
            {"error": "A folder with that name already exists here."}, status=409
        )

    record_activity(
        workspace, "folder.created", f"{member.display_name} created folder '{name}'.", actor=member
    )
    _broadcast_workspace(workspace.id, {"type": "files.changed"})
    return JsonResponse({"folder": _serialize_folder(folder)}, status=201)


@require_http_methods(["PATCH", "DELETE"])
def folder_detail_api(request, workspace_id, folder_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    folder = get_object_or_404(Folder, id=folder_id, workspace=workspace)

    if request.method == "PATCH":
        data = _json_body(request)
        new_name = sanitize_folder_name(data.get("name", ""))
        if not new_name:
            return JsonResponse({"error": "Invalid folder name."}, status=400)
        old_name = folder.name
        folder.name = new_name
        try:
            folder.save(update_fields=["name", "updated_at"])
        except IntegrityError:
            return JsonResponse(
                {"error": "A folder with that name already exists here."}, status=409
            )
        record_activity(
            workspace,
            "folder.renamed",
            f"{member.display_name} renamed folder '{old_name}' to '{new_name}'.",
            actor=member,
        )
        _broadcast_workspace(workspace.id, {"type": "files.changed"})
        return JsonResponse({"folder": _serialize_folder(folder)})

    # DELETE recursively cleans up private stored files
    storage_keys = _collect_descendant_storage_keys(folder)
    folder_name = folder.name
    folder.delete()
    for sk in storage_keys:
        delete_private_file(sk)

    record_activity(
        workspace,
        "folder.deleted",
        f"{member.display_name} deleted folder '{folder_name}'.",
        actor=member,
    )
    _broadcast_workspace(workspace.id, {"type": "files.changed"})
    return JsonResponse({"deleted": True})


@require_GET
@rate_limit("zip_download", limit=15, window_seconds=60)
def folder_zip_download_api(request, workspace_id, folder_id=None):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    folder = None
    if folder_id is not None:
        folder = get_object_or_404(Folder, id=folder_id, workspace=workspace)

    try:
        archive = build_folder_zip(workspace, folder)
    except ZipLimitExceeded as exc:
        return JsonResponse({"error": str(exc)}, status=413)

    zip_name = sanitize_filename(folder.name) if folder else f"{workspace.key}-files"
    resp = FileResponse(archive, as_attachment=True, filename=f"{zip_name}.zip")
    resp["Content-Type"] = "application/zip"
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Content-Security-Policy"] = "sandbox; default-src 'none'"
    return resp


def _get_or_create_folder_path(
    workspace: Workspace,
    base_folder: Folder | None,
    segments: list[str],
    member: WorkspaceMember,
) -> Folder | None:
    current = base_folder
    for seg in segments:
        existing = Folder.objects.filter(
            workspace=workspace, parent=current, name=seg
        ).first()
        if existing is not None:
            current = existing
        else:
            current = Folder.objects.create(
                workspace=workspace, parent=current, name=seg, created_by=member
            )
    return current


@require_POST
@rate_limit("file_upload", limit=60, window_seconds=60)
def files_upload_api(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    uploaded_list = request.FILES.getlist("files")
    if not uploaded_list:
        return JsonResponse({"error": "No files provided."}, status=400)
    max_files = int(getattr(settings, "KEYSPACE_MAX_UPLOAD_FILES", 50))
    if len(uploaded_list) > max_files:
        return JsonResponse(
            {"error": f"Too many files in one upload (max {max_files})."}, status=400
        )

    rel_paths = request.POST.getlist("relative_paths")
    base_folder = None
    base_folder_id = request.POST.get("folder_id")
    if base_folder_id:
        folder_uuid = _parse_uuid(base_folder_id)
        if folder_uuid is None:
            return JsonResponse({"error": "Invalid target folder ID."}, status=400)
        base_folder = get_object_or_404(Folder, id=folder_uuid, workspace=workspace)

    # Validate individual sizes, storage quota, and malware scan BEFORE persisting
    incoming_total = 0
    for f in uploaded_list:
        if f.size > workspace.max_file_size_bytes:
            max_mb = round(workspace.max_file_size_bytes / (1024 * 1024), 1)
            return JsonResponse(
                {"error": f"'{f.name}' exceeds the max file size limit ({max_mb} MB)."},
                status=413,
            )
        incoming_total += f.size

    used = workspace.used_storage_bytes()
    if used + incoming_total > workspace.storage_quota_bytes:
        return JsonResponse(
            {"error": "Workspace storage quota exceeded. Free up space or raise the quota."},
            status=413,
        )

    for f in uploaded_list:
        safe_scan_name = sanitize_filename(f.name) or "upload"
        try:
            scan_uploaded_file(f, safe_scan_name)
        except MalwareDetectedError as exc:
            record_activity(
                workspace,
                "security.malware_blocked",
                f"Blocked infected upload '{safe_scan_name}' by {member.display_name} ({exc.signature}).",
                actor=member,
            )
            return JsonResponse({"error": str(exc)}, status=422)
        except ScannerUnavailableError as exc:
            return JsonResponse({"error": str(exc)}, status=503)

    created_files = []
    stored_keys: list[str] = []
    try:
        with transaction.atomic():
            locked_ws = Workspace.objects.select_for_update().get(id=workspace.id)
            running_used = locked_ws.used_storage_bytes()

            for idx, file_obj in enumerate(uploaded_list):
                raw_rel = rel_paths[idx] if idx < len(rel_paths) else ""
                if raw_rel:
                    folder_segments, safe_name = sanitize_relative_path(raw_rel)
                else:
                    folder_segments = []
                    safe_name = sanitize_filename(file_obj.name)

                if not safe_name:
                    continue

                target_folder = (
                    _get_or_create_folder_path(locked_ws, base_folder, folder_segments, member)
                    if folder_segments
                    else base_folder
                )

                storage_key, actual_size, sha256 = save_private_file(locked_ws, file_obj, safe_name)
                stored_keys.append(storage_key)
                if actual_size > locked_ws.max_file_size_bytes:
                    raise ValueError("max_size_exceeded")
                if running_used + actual_size > locked_ws.storage_quota_bytes:
                    raise OverflowError("quota_exceeded")
                running_used += actual_size

                guessed_mime, _ = mimetypes.guess_type(safe_name)
                mime_type = (
                    getattr(file_obj, "content_type", None)
                    or guessed_mime
                    or "application/octet-stream"
                )

                uf = UploadedFile.objects.create(
                    workspace=locked_ws,
                    folder=target_folder,
                    original_name=safe_name,
                    storage_key=storage_key,
                    mime_type=mime_type[:128],
                    size_bytes=actual_size,
                    sha256=sha256,
                    uploaded_by=member,
                )
                created_files.append(_serialize_file(uf))
    except OverflowError:
        for sk in stored_keys:
            delete_private_file(sk)
        return JsonResponse(
            {"error": "Workspace storage quota exceeded during upload."},
            status=413,
        )
    except ValueError:
        for sk in stored_keys:
            delete_private_file(sk)
        return JsonResponse(
            {"error": "File exceeds the workspace max file size limit."},
            status=413,
        )
    except Exception:
        for sk in stored_keys:
            delete_private_file(sk)
        raise

    if not created_files:
        return JsonResponse({"error": "No valid files were uploaded."}, status=400)

    record_activity(
        workspace,
        "files.uploaded",
        f"{member.display_name} uploaded {len(created_files)} file(s).",
        actor=member,
    )
    _broadcast_workspace(workspace.id, {"type": "files.changed"})
    return JsonResponse(
        {
            "uploaded": created_files,
            "used_storage_bytes": workspace.used_storage_bytes(),
            "storage_quota_bytes": workspace.storage_quota_bytes,
        },
        status=201,
    )


@require_POST
@rate_limit("file_upload", limit=60, window_seconds=60)
def files_presign_upload_api(request, workspace_id):
    """Issue short-lived signed PUT URLs for direct browser-to-S3/R2 uploads."""
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    if (
        not settings.KEYSPACE_USE_S3
        or not getattr(settings, "KEYSPACE_S3_DIRECT_UPLOADS", False)
        or getattr(settings, "CLAMAV_ENABLED", False)
    ):
        return JsonResponse({"direct_upload": False})

    data = _json_body(request)
    raw_files = data.get("files") or []
    if not isinstance(raw_files, list) or not raw_files:
        return JsonResponse({"error": "No files provided."}, status=400)

    max_files = int(getattr(settings, "KEYSPACE_MAX_UPLOAD_FILES", 50))
    if len(raw_files) > max_files:
        return JsonResponse(
            {"error": f"Too many files in one upload (max {max_files})."}, status=400
        )

    base_folder_id = data.get("folder_id")
    if base_folder_id:
        folder_uuid = _parse_uuid(base_folder_id)
        if folder_uuid is None:
            return JsonResponse({"error": "Invalid target folder ID."}, status=400)
        get_object_or_404(Folder, id=folder_uuid, workspace=workspace)
        base_folder_id = str(folder_uuid)
    else:
        base_folder_id = None

    incoming_total = 0
    prepared = []
    for idx, item in enumerate(raw_files):
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("name") or "")
        raw_rel = str(item.get("relative_path") or "")
        try:
            declared_size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            declared_size = 0
        if declared_size < 0:
            declared_size = 0
        if declared_size > workspace.max_file_size_bytes:
            max_mb = round(workspace.max_file_size_bytes / (1024 * 1024), 1)
            return JsonResponse(
                {"error": f"'{raw_name or 'File'}' exceeds the max file size limit ({max_mb} MB)."},
                status=413,
            )
        if raw_rel:
            folder_segments, safe_name = sanitize_relative_path(raw_rel)
        else:
            folder_segments = []
            safe_name = sanitize_filename(raw_name)
        if not safe_name:
            continue

        incoming_total += declared_size
        guessed_mime, _ = mimetypes.guess_type(safe_name)
        mime_type = str(item.get("content_type") or guessed_mime or "application/octet-stream")[:128]
        ext = os.path.splitext(safe_name)[1][:20]
        storage_key = f"workspaces/{workspace.id}/{uuid.uuid4()}{ext}"
        upload_url = get_presigned_upload_url(storage_key, content_type=mime_type)
        if not upload_url:
            return JsonResponse({"direct_upload": False})
        prepared.append(
            {
                "index": idx,
                "name": safe_name,
                "folder_segments": folder_segments,
                "storage_key": storage_key,
                "content_type": mime_type,
                "upload_url": upload_url,
            }
        )

    if not prepared:
        return JsonResponse({"error": "No valid files were provided."}, status=400)

    if workspace.used_storage_bytes() + incoming_total > workspace.storage_quota_bytes:
        return JsonResponse(
            {"error": "Workspace storage quota exceeded. Free up space or raise the quota."},
            status=413,
        )

    upload_token = uuid.uuid4().hex
    cache.set(
        f"s3_presign:{workspace.id}:{upload_token}",
        {
            "member_id": str(member.id),
            "base_folder_id": base_folder_id,
            "items": [
                {
                    "name": p["name"],
                    "folder_segments": p["folder_segments"],
                    "storage_key": p["storage_key"],
                    "content_type": p["content_type"],
                }
                for p in prepared
            ],
        },
        timeout=600,
    )
    return JsonResponse({"direct_upload": True, "upload_token": upload_token, "items": prepared})


@require_POST
@rate_limit("file_upload", limit=60, window_seconds=60)
def files_confirm_upload_api(request, workspace_id):
    """Verify completed direct S3/R2 uploads via HEAD and commit UploadedFile records."""
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    data = _json_body(request)
    upload_token = str(data.get("upload_token") or "").strip()
    if not upload_token:
        return JsonResponse({"error": "Missing upload confirmation token."}, status=400)

    cache_key = f"s3_presign:{workspace.id}:{upload_token}"
    manifest = cache.get(cache_key)
    if not isinstance(manifest, dict) or manifest.get("member_id") != str(member.id):
        return JsonResponse({"error": "Upload session expired or invalid."}, status=400)
    cache.delete(cache_key)

    items = manifest.get("items") or []
    base_folder = None
    if manifest.get("base_folder_id"):
        base_folder = get_object_or_404(
            Folder, id=manifest["base_folder_id"], workspace=workspace
        )

    verified_items = []
    for item in items:
        sk = str(item.get("storage_key") or "")
        meta = head_s3_object(sk)
        if meta is None:
            for prev in verified_items:
                delete_private_file(prev["storage_key"])
            delete_private_file(sk)
            return JsonResponse({"error": "Uploaded object not found in storage."}, status=400)
        verified_items.append({**item, "actual_size": meta["size_bytes"]})

    created_files = []
    try:
        with transaction.atomic():
            locked_ws = Workspace.objects.select_for_update().get(id=workspace.id)
            running_used = locked_ws.used_storage_bytes()
            for item in verified_items:
                actual_size = int(item["actual_size"])
                if actual_size > locked_ws.max_file_size_bytes:
                    raise ValueError("max_size_exceeded")
                if running_used + actual_size > locked_ws.storage_quota_bytes:
                    raise OverflowError("quota_exceeded")
                running_used += actual_size

                target_folder = (
                    _get_or_create_folder_path(
                        locked_ws, base_folder, item["folder_segments"], member
                    )
                    if item["folder_segments"]
                    else base_folder
                )
                uf = UploadedFile.objects.create(
                    workspace=locked_ws,
                    folder=target_folder,
                    original_name=item["name"],
                    storage_key=item["storage_key"],
                    mime_type=item["content_type"][:128],
                    size_bytes=actual_size,
                    uploaded_by=member,
                )
                created_files.append(_serialize_file(uf))
    except (ValueError, OverflowError) as exc:
        for item in verified_items:
            delete_private_file(item["storage_key"])
        msg = (
            "File exceeds the workspace max file size limit."
            if str(exc) == "max_size_exceeded"
            else "Workspace storage quota exceeded during upload."
        )
        return JsonResponse({"error": msg}, status=413)

    record_activity(
        workspace,
        "files.uploaded",
        f"{member.display_name} uploaded {len(created_files)} file(s).",
        actor=member,
    )
    _broadcast_workspace(workspace.id, {"type": "files.changed"})
    return JsonResponse(
        {
            "uploaded": created_files,
            "used_storage_bytes": workspace.used_storage_bytes(),
            "storage_quota_bytes": workspace.storage_quota_bytes,
        },
        status=201,
    )


@require_http_methods(["GET", "HEAD"])
def file_download_api(request, workspace_id, file_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    uf = get_object_or_404(UploadedFile, id=file_id, workspace=workspace)
    if getattr(settings, "KEYSPACE_S3_PRESIGNED_DOWNLOADS", False) and settings.KEYSPACE_USE_S3:
        if request.method == "HEAD":
            meta = head_s3_object(uf.storage_key)
            if meta is None:
                return JsonResponse({"error": "Stored file could not be found."}, status=404)
            resp = HttpResponse(status=200)
            resp["Content-Type"] = uf.mime_type or "application/octet-stream"
            resp["Content-Disposition"] = f'attachment; filename="{uf.original_name}"'
            resp["Content-Length"] = str(meta["size_bytes"] or uf.size_bytes)
            resp["X-Content-Type-Options"] = "nosniff"
            resp["Content-Security-Policy"] = "sandbox; default-src 'none'"
            return resp
        presigned = get_presigned_download_url(
            uf.storage_key, uf.original_name, uf.mime_type or "application/octet-stream"
        )
        if presigned:
            return HttpResponseRedirect(presigned)

    try:
        stream = open_private_file(uf.storage_key)
    except OSError:
        return JsonResponse({"error": "Stored file could not be found."}, status=404)

    if request.method == "HEAD":
        try:
            stream.close()
        except Exception:
            pass
        resp = HttpResponse(status=200)
        resp["Content-Type"] = uf.mime_type or "application/octet-stream"
        resp["Content-Disposition"] = f'attachment; filename="{uf.original_name}"'
        resp["Content-Length"] = str(uf.size_bytes)
        resp["X-Content-Type-Options"] = "nosniff"
        resp["Content-Security-Policy"] = "sandbox; default-src 'none'"
        return resp

    resp = FileResponse(stream, as_attachment=True, filename=uf.original_name)
    resp["Content-Type"] = uf.mime_type or "application/octet-stream"
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Content-Security-Policy"] = "sandbox; default-src 'none'"
    return resp


@require_http_methods(["PATCH", "DELETE"])
def file_detail_api(request, workspace_id, file_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    uf = get_object_or_404(UploadedFile, id=file_id, workspace=workspace)

    if request.method == "PATCH":
        data = _json_body(request)
        new_name = sanitize_filename(data.get("name", ""))
        if not new_name:
            return JsonResponse({"error": "Invalid file name."}, status=400)
        old_name = uf.original_name
        uf.original_name = new_name
        uf.save(update_fields=["original_name", "updated_at"])
        record_activity(
            workspace,
            "file.renamed",
            f"{member.display_name} renamed '{old_name}' to '{new_name}'.",
            actor=member,
        )
        _broadcast_workspace(workspace.id, {"type": "files.changed"})
        return JsonResponse({"file": _serialize_file(uf)})

    name = uf.original_name
    storage_key = uf.storage_key
    uf.delete()
    delete_private_file(storage_key)
    record_activity(
        workspace, "file.deleted", f"{member.display_name} deleted '{name}'.", actor=member
    )
    _broadcast_workspace(workspace.id, {"type": "files.changed"})
    return JsonResponse({"deleted": True})


# ---------------------------------------------------------------------------
# Module B — Audio & Video Room APIs
# ---------------------------------------------------------------------------


@require_http_methods(["GET", "POST"])
def rooms_collection_api(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    if request.method == "GET":
        return JsonResponse({"rooms": _serialized_rooms_for_workspace(workspace)})

    data = _json_body(request)
    room_name = (data.get("room_name") or "").strip()[:100] or f"Room {workspace.rooms.count() + 1}"
    mode = data.get("mode", VideoRoom.MODE_VIDEO)
    if mode not in (VideoRoom.MODE_VIDEO, VideoRoom.MODE_AUDIO):
        return JsonResponse({"error": "Invalid room mode."}, status=400)

    room = VideoRoom.objects.create(
        workspace=workspace, room_name=room_name, mode=mode, host=member
    )
    record_activity(
        workspace,
        "room.created",
        f"{member.display_name} created {mode} room '{room_name}'.",
        actor=member,
    )
    _broadcast_workspace(workspace.id, {"type": "rooms.changed", "room": _serialize_room(room)})
    return JsonResponse({"room": _serialize_room(room)}, status=201)


def _resolve_room_provider(room: VideoRoom, member: WorkspaceMember, *, is_host: bool):
    """Select the configured media backend (LiveKit Cloud SFU > Cloudflare RealtimeKit > WebRTC mesh)."""
    lk_config = generate_livekit_token(
        room.workspace, str(room.id), member, is_host=is_host
    )
    if lk_config:
        return "livekit", None, lk_config

    if is_realtimekit_configured():
        rtk_config = create_realtimekit_participant(room, member, is_host=is_host)
        return "cloudflare-realtimekit", rtk_config, None

    return "webrtc-mesh", None, None


@require_POST
@rate_limit("room_token", limit=40, window_seconds=60)
def room_token_api(request, workspace_id, room_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    room = get_object_or_404(VideoRoom, id=room_id, workspace=workspace)
    if not room.is_active:
        return JsonResponse({"error": "This room has ended."}, status=410)
    is_host = bool(member.is_owner or room.host_id == member.id)
    if room.is_locked and not is_host:
        return JsonResponse({"error": "This room is currently locked by the host."}, status=403)

    try:
        provider, rtk_config, lk_config = _resolve_room_provider(
            room, member, is_host=is_host
        )
    except RealtimeKitError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status_code)

    return JsonResponse(
        {
            "room": _serialize_room(room),
            "provider": provider,
            "realtimekit": rtk_config,
            "livekit": lk_config,
            "ice_servers": [
                {
                    "urls": [
                        "stun:stun.l.google.com:19302",
                        "stun:stun1.l.google.com:19302",
                        "stun:stun2.l.google.com:19302",
                        "stun:global.stun.twilio.com:3478",
                    ]
                }
            ],
            "is_host": is_host,
            "ws_path": f"/ws/room/{workspace.id}/{room.id}/",
        }
    )


@require_POST
@rate_limit("room_join", limit=30, window_seconds=60)
def room_join_api(request, workspace_id, room_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    room = get_object_or_404(VideoRoom, id=room_id, workspace=workspace)
    if not room.is_active:
        return JsonResponse({"error": "This room has ended."}, status=410)
    is_host = bool(member.is_owner or room.host_id == member.id)
    if room.is_locked and not is_host:
        return JsonResponse({"error": "This room is currently locked by the host."}, status=403)

    data = _json_body(request)
    mode = data.get("mode", room.mode)
    if mode not in (VideoRoom.MODE_VIDEO, VideoRoom.MODE_AUDIO):
        mode = room.mode

    audio_enabled = bool(data.get("audio_enabled", True))
    video_enabled = bool(data.get("video_enabled", mode == VideoRoom.MODE_VIDEO))

    try:
        provider, rtk_config, lk_config = _resolve_room_provider(
            room, member, is_host=is_host
        )
    except RealtimeKitError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status_code)

    existing_peers = []
    last_signal_id = 0

    rp, _ = RoomParticipant.objects.update_or_create(
        room=room,
        member=member,
        defaults={
            "mode": mode,
            "audio_enabled": audio_enabled,
            "video_enabled": video_enabled,
            "screen_sharing": False,
            "last_seen_at": timezone.now(),
        },
    )

    if provider == "webrtc-mesh":
        # Legacy mesh signaling path (kept only when no SFU is configured)
        RoomSignal.objects.filter(
            room=room, created_at__lt=timezone.now() - timezone.timedelta(minutes=5)
        ).delete()
        existing_qs = _active_room_participants(room).exclude(member=member)
        existing_peers = [_serialize_participant(p) for p in existing_qs]
        latest = (
            RoomSignal.objects.filter(room=room)
            .order_by("-id")
            .values_list("id", flat=True)
            .first()
        )
        last_signal_id = int(latest or 0)
        RoomSignal.objects.create(
            room=room,
            sender=member,
            target=None,
            signal_type="room.peer_joined",
            payload={"peer": _serialize_participant(rp)},
        )

    return JsonResponse(
        {
            "room": _serialize_room(room),
            "self_id": str(member.id),
            "is_host": is_host,
            "is_locked": room.is_locked,
            "peers": existing_peers,
            "last_signal_id": last_signal_id,
            "provider": provider,
            "realtimekit": rtk_config,
            "livekit": lk_config,
            "ice_servers": [
                {
                    "urls": [
                        "stun:stun.l.google.com:19302",
                        "stun:stun1.l.google.com:19302",
                        "stun:stun2.l.google.com:19302",
                        "stun:global.stun.twilio.com:3478",
                    ]
                }
            ],
            "ws_path": f"/ws/room/{workspace.id}/{room.id}/",
        }
    )


@require_POST
def room_signal_api(request, workspace_id, room_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    room = get_object_or_404(VideoRoom, id=room_id, workspace=workspace)
    data = _json_body(request)
    sig_type = str(data.get("type") or "")

    # Heartbeat sender's participant record if present
    RoomParticipant.objects.filter(room=room, member=member).update(last_seen_at=timezone.now())

    if sig_type in ("webrtc.offer", "webrtc.answer", "webrtc.ice"):
        target_uuid = _parse_uuid(data.get("target_id"))
        if target_uuid is None:
            return JsonResponse({"error": "Target participant not found."}, status=404)
        target = WorkspaceMember.objects.filter(id=target_uuid, workspace=workspace).first()
        if target is None:
            return JsonResponse({"error": "Target participant not found."}, status=404)
        payload = {"from_id": str(member.id), "from_name": member.display_name}
        if "sdp" in data:
            payload["sdp"] = data["sdp"]
        if "candidate" in data:
            payload["candidate"] = data["candidate"]
        RoomSignal.objects.create(
            room=room, sender=member, target=target, signal_type=sig_type, payload=payload
        )
        return JsonResponse({"ok": True})

    if sig_type == "media.state":
        rp = RoomParticipant.objects.filter(room=room, member=member).first()
        if rp:
            for field in ("audio_enabled", "video_enabled", "screen_sharing", "hand_raised"):
                if field in data:
                    setattr(rp, field, bool(data[field]))
            if data.get("mode") in (VideoRoom.MODE_VIDEO, VideoRoom.MODE_AUDIO):
                rp.mode = data["mode"]
            rp.last_seen_at = timezone.now()
            rp.save()
            RoomSignal.objects.create(
                room=room,
                sender=member,
                target=None,
                signal_type="room.peer_state",
                payload={"peer": _serialize_participant(rp)},
            )
        return JsonResponse({"ok": True})

    if sig_type == "room.reaction":
        emoji = str(data.get("emoji") or "").strip()[:8]
        if not emoji:
            return JsonResponse({"error": "Emoji required."}, status=400)
        RoomSignal.objects.create(
            room=room,
            sender=member,
            target=None,
            signal_type="room.reaction",
            payload={
                "emoji": emoji,
                "sender_id": str(member.id),
                "sender_name": member.display_name,
            },
        )
        return JsonResponse({"ok": True})

    if sig_type == "room.chat":
        text = str(data.get("text") or "").strip()[:1000]
        if not text:
            return JsonResponse({"error": "Message cannot be empty."}, status=400)
        RoomSignal.objects.create(
            room=room,
            sender=member,
            target=None,
            signal_type="room.chat",
            payload={
                "text": text,
                "sender_id": str(member.id),
                "sender_name": member.display_name,
                "created_at": timezone.now().isoformat(),
            },
        )
        return JsonResponse({"ok": True})

    if sig_type == "host.action":
        is_host = bool(member.is_owner or room.host_id == member.id)
        if not is_host:
            return JsonResponse({"error": "Host permissions required."}, status=403)
        action = data.get("action")
        target_uuid = _parse_uuid(data.get("target_id"))
        if action in ("mute_audio", "disable_video", "kick") and target_uuid:
            target = WorkspaceMember.objects.filter(id=target_uuid, workspace=workspace).first()
            if target:
                if action == "kick":
                    RoomParticipant.objects.filter(room=room, member=target).delete()
                RoomSignal.objects.create(
                    room=room,
                    sender=member,
                    target=target,
                    signal_type="host.command",
                    payload={"action": action, "by": member.display_name},
                )
        elif action in ("lock", "unlock"):
            room.is_locked = action == "lock"
            room.save(update_fields=["is_locked", "updated_at"])
            RoomSignal.objects.create(
                room=room,
                sender=member,
                target=None,
                signal_type="room.lock_changed",
                payload={"is_locked": room.is_locked},
            )
        elif action == "end_room":
            room.is_active = False
            room.save(update_fields=["is_active", "updated_at"])
            RoomParticipant.objects.filter(room=room).delete()
            RoomSignal.objects.create(
                room=room,
                sender=member,
                target=None,
                signal_type="room.ended",
                payload={"by": member.display_name},
            )
        return JsonResponse({"ok": True})

    return JsonResponse({"error": "Unsupported signal type."}, status=400)


@require_GET
def room_poll_api(request, workspace_id, room_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    room = get_object_or_404(VideoRoom, id=room_id, workspace=workspace)
    try:
        after_id = int(request.GET.get("after_id", "0"))
    except ValueError:
        after_id = 0

    RoomParticipant.objects.filter(room=room, member=member).update(last_seen_at=timezone.now())

    # Prune timed-out participants and emit peer_left signals
    cutoff = timezone.now() - timezone.timedelta(seconds=35)
    stale = list(RoomParticipant.objects.filter(room=room, last_seen_at__lt=cutoff))
    for st in stale:
        stale_member_id = str(st.member_id)
        st.delete()
        RoomSignal.objects.create(
            room=room,
            sender=member,
            target=None,
            signal_type="room.peer_left",
            payload={"peer_id": stale_member_id},
        )

    signals_qs = (
        RoomSignal.objects.filter(room=room, id__gt=after_id)
        .filter(Q(target=member) | (Q(target__isnull=True) & ~Q(sender=member)))
        .order_by("id")[:100]
    )
    events = []
    max_id = after_id
    for sig in signals_qs:
        max_id = max(max_id, sig.id)
        evt = {"type": sig.signal_type, **sig.payload}
        events.append(evt)

    if after_id == 0 and not events:
        latest = RoomSignal.objects.filter(room=room).order_by("-id").values_list("id", flat=True).first()
        max_id = int(latest or 0)

    peers = [_serialize_participant(rp) for rp in _active_room_participants(room)]
    return JsonResponse(
        {
            "events": events,
            "last_signal_id": max_id,
            "peers": peers,
            "room": _serialize_room(room),
        }
    )


@require_POST
def room_heartbeat_api(request, workspace_id, room_id):
    """Low-frequency presence & room-status sync for RealtimeKit SFU calls."""
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    room = get_object_or_404(VideoRoom, id=room_id, workspace=workspace)
    now = timezone.now()
    updated = RoomParticipant.objects.filter(room=room, member=member).update(last_seen_at=now)
    if not updated and room.is_active:
        data = _json_body(request)
        mode = data.get("mode", room.mode)
        if mode not in (VideoRoom.MODE_VIDEO, VideoRoom.MODE_AUDIO):
            mode = room.mode
        RoomParticipant.objects.update_or_create(
            room=room,
            member=member,
            defaults={
                "mode": mode,
                "audio_enabled": bool(data.get("audio_enabled", True)),
                "video_enabled": bool(data.get("video_enabled", mode == VideoRoom.MODE_VIDEO)),
                "screen_sharing": bool(data.get("screen_sharing", False)),
                "hand_raised": bool(data.get("hand_raised", False)),
                "last_seen_at": now,
            },
        )
    cutoff = now - timezone.timedelta(seconds=75)
    try:
        should_prune = bool(cache.add(f"room_prune:{room.id}", 1, timeout=30))
    except Exception:
        should_prune = True
    if should_prune:
        RoomParticipant.objects.filter(room=room, last_seen_at__lt=cutoff).delete()
    return JsonResponse(
        {
            "ok": True,
            "room": _serialize_room(room),
            "is_active": room.is_active,
            "is_locked": room.is_locked,
        }
    )


@require_POST
def room_leave_api(request, workspace_id, room_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    room = get_object_or_404(VideoRoom, id=room_id, workspace=workspace)
    deleted, _ = RoomParticipant.objects.filter(room=room, member=member).delete()
    if is_livekit_configured():
        try:
            livekit_remove_participant(
                livekit_room_name(workspace.id, room.id), str(member.id)
            )
        except LiveKitApiError:
            pass
    if deleted and not is_livekit_configured() and not is_realtimekit_configured():
        RoomSignal.objects.create(
            room=room,
            sender=member,
            target=None,
            signal_type="room.peer_left",
            payload={"peer_id": str(member.id)},
        )
    _broadcast_workspace(
        workspace.id,
        {"type": "rooms.changed", "room": _serialize_room(room)},
    )
    return JsonResponse({"left": True})


@require_POST
@rate_limit("room_moderate", limit=60, window_seconds=60)
def room_moderate_api(request, workspace_id, room_id):
    """Server-side LiveKit host moderation (mute, camera off, kick, end meeting)."""
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    room = get_object_or_404(VideoRoom, id=room_id, workspace=workspace)
    if not (member.is_owner or room.host_id == member.id):
        return JsonResponse({"error": "Host permissions required."}, status=403)

    data = _json_body(request)
    action = str(data.get("action") or "").strip()
    target_id = str(data.get("target_id") or "").strip()
    track_sid = str(data.get("track_sid") or "").strip()
    lk_room = livekit_room_name(workspace.id, room.id)

    try:
        if action == "kick" and target_id:
            target_uuid = _parse_uuid(target_id)
            if target_uuid is None:
                return JsonResponse({"error": "Target participant not found in workspace."}, status=404)
            if str(target_uuid) == str(member.id):
                return JsonResponse({"error": "Cannot kick yourself."}, status=400)
            target_member = WorkspaceMember.objects.filter(
                id=target_uuid, workspace=workspace, status=WorkspaceMember.STATUS_APPROVED
            ).first()
            if target_member is None:
                return JsonResponse({"error": "Target participant not found in workspace."}, status=404)
            if target_member.is_owner and not member.is_owner:
                return JsonResponse({"error": "Cannot kick a workspace owner."}, status=403)
            if is_livekit_configured():
                livekit_remove_participant(lk_room, str(target_member.id))
            RoomParticipant.objects.filter(room=room, member=target_member).delete()
            return JsonResponse({"ok": True})

        if action in ("mute_audio", "disable_video") and target_id:
            target_uuid = _parse_uuid(target_id)
            if target_uuid is None:
                return JsonResponse({"error": "Target participant not found in workspace."}, status=404)
            target_member = WorkspaceMember.objects.filter(
                id=target_uuid, workspace=workspace, status=WorkspaceMember.STATUS_APPROVED
            ).first()
            if target_member is None:
                return JsonResponse({"error": "Target participant not found in workspace."}, status=404)
            if is_livekit_configured() and track_sid:
                livekit_mute_track(lk_room, str(target_member.id), track_sid, True)
            return JsonResponse({"ok": True})

        if action == "end_room":
            room.is_active = False
            room.save(update_fields=["is_active", "updated_at"])
            RoomParticipant.objects.filter(room=room).delete()
            if is_livekit_configured():
                try:
                    livekit_delete_room(lk_room)
                except LiveKitApiError:
                    pass
            _broadcast_workspace(
                workspace.id, {"type": "rooms.changed", "room": _serialize_room(room)}
            )
            return JsonResponse({"ok": True})
    except LiveKitApiError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status_code)

    return JsonResponse({"error": "Unsupported moderation action."}, status=400)


@require_http_methods(["PATCH"])
def room_detail_api(request, workspace_id, room_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    room = get_object_or_404(VideoRoom, id=room_id, workspace=workspace)
    if not (member.is_owner or room.host_id == member.id):
        return JsonResponse({"error": "Only the host or workspace owner can modify this room."}, status=403)

    data = _json_body(request)
    updated = []
    if "is_locked" in data:
        room.is_locked = bool(data["is_locked"])
        updated.append("is_locked")
    if "is_active" in data:
        room.is_active = bool(data["is_active"])
        updated.append("is_active")
    if data.get("mode") in (VideoRoom.MODE_VIDEO, VideoRoom.MODE_AUDIO):
        room.mode = data["mode"]
        updated.append("mode")
    if updated:
        room.save(update_fields=updated + ["updated_at"])
        if "is_active" in updated and not room.is_active:
            RoomParticipant.objects.filter(room=room).delete()
            if is_livekit_configured():
                try:
                    livekit_delete_room(livekit_room_name(workspace.id, room.id))
                except LiveKitApiError:
                    pass
        _broadcast_workspace(workspace.id, {"type": "rooms.changed", "room": _serialize_room(room)})
    return JsonResponse({"room": _serialize_room(room)})


# ---------------------------------------------------------------------------
# Module E — Key Chat (Multi-Channel Text + Voice Note Audio Chat)
# ---------------------------------------------------------------------------


def _ensure_default_channel(workspace: Workspace) -> ChatChannel:
    channel = workspace.chat_channels.first()
    if channel is None:
        channel, created = ChatChannel.objects.get_or_create(
            workspace=workspace, name="General"
        )
        if created:
            # Backfill legacy messages once when the initial General channel is created
            workspace.chat_messages.filter(channel__isnull=True).update(channel=channel)
    return channel


def _serialize_chat_channel(ch: ChatChannel) -> dict:
    return {
        "id": str(ch.id),
        "name": ch.name,
        "created_by": ch.created_by.display_name if ch.created_by else None,
        "created_at": ch.created_at.isoformat(),
    }


def _serialize_chat_message(msg: ChatMessage) -> dict:
    reply_preview = None
    if msg.reply_to_id and msg.reply_to:
        reply_preview = {
            "id": str(msg.reply_to.id),
            "sender_name": msg.reply_to.sender_name,
            "msg_type": msg.reply_to.msg_type,
            "preview": (
                "Voice message"
                if msg.reply_to.msg_type == ChatMessage.TYPE_AUDIO
                else (msg.reply_to.text[:90])
            ),
        }
    return {
        "id": str(msg.id),
        "channel_id": str(msg.channel_id) if msg.channel_id else None,
        "sender_id": str(msg.sender_id) if msg.sender_id else None,
        "sender_name": msg.sender_name,
        "msg_type": msg.msg_type,
        "text": msg.text,
        "audio_url": (
            f"/api/workspaces/{msg.workspace_id}/chat/{msg.id}/audio/"
            if msg.msg_type == ChatMessage.TYPE_AUDIO
            else None
        ),
        "audio_mime": msg.audio_mime,
        "audio_duration_ms": msg.audio_duration_ms,
        "reply_to": reply_preview,
        "reactions": msg.reactions or {},
        "created_at": msg.created_at.isoformat(),
        "updated_at": (msg.updated_at or msg.created_at).isoformat(),
    }


def _chat_activity_cache_key(workspace_id) -> str:
    return f"chat_act:{workspace_id}"


def _set_cached_chat_activity(
    workspace: Workspace,
    member: WorkspaceMember,
    state: str,
    channel_id: str | None,
) -> list[dict]:
    now_ts = time.time()
    key = _chat_activity_cache_key(workspace.id)
    try:
        bucket = dict(cache.get(key) or {})
    except Exception:
        bucket = {}
    cleaned = {
        mid: item
        for mid, item in bucket.items()
        if isinstance(item, dict) and float(item.get("expires_at", 0)) > now_ts
    }
    mid_str = str(member.id)
    if state in ("typing", "recording"):
        cleaned[mid_str] = {
            "member_id": mid_str,
            "display_name": member.display_name,
            "state": state,
            "channel_id": channel_id,
            "expires_at": now_ts + 7.5,
        }
    else:
        cleaned.pop(mid_str, None)
    try:
        cache.set(key, cleaned, timeout=12)
    except Exception:
        pass
    return [
        {
            "member_id": item["member_id"],
            "display_name": item["display_name"],
            "state": item["state"],
            "channel_id": item.get("channel_id"),
        }
        for mid, item in cleaned.items()
        if mid != mid_str
    ]


def _active_chat_states(workspace: Workspace, exclude_member: WorkspaceMember) -> list[dict]:
    now_ts = time.time()
    key = _chat_activity_cache_key(workspace.id)
    try:
        bucket = dict(cache.get(key) or {})
    except Exception:
        bucket = {}
    excl_id = str(exclude_member.id)
    return [
        {
            "member_id": item["member_id"],
            "display_name": item["display_name"],
            "state": item["state"],
            "channel_id": item.get("channel_id"),
        }
        for mid, item in bucket.items()
        if mid != excl_id
        and isinstance(item, dict)
        and item.get("state") in ("typing", "recording")
        and float(item.get("expires_at", 0)) > now_ts
    ]


@require_http_methods(["GET", "POST"])
def chat_channels_api(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    _ensure_default_channel(workspace)

    if request.method == "GET":
        channels = [
            _serialize_chat_channel(c)
            for c in workspace.chat_channels.select_related("created_by").all()
        ]
        return JsonResponse({"channels": channels})

    data = _json_body(request)
    name = (data.get("name") or "").strip()[:64]
    if not name:
        return JsonResponse({"error": "Chat section name is required."}, status=400)

    try:
        ch = ChatChannel.objects.create(workspace=workspace, name=name, created_by=member)
    except IntegrityError:
        return JsonResponse({"error": "A chat section with that name already exists."}, status=409)

    serialized = _serialize_chat_channel(ch)
    _broadcast_workspace(workspace.id, {"type": "chat.channels_changed", "channel": serialized})
    return JsonResponse({"channel": serialized}, status=201)


@require_http_methods(["DELETE"])
def chat_channel_delete_api(request, workspace_id, channel_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    ch = get_object_or_404(ChatChannel, id=channel_id, workspace=workspace)
    if workspace.chat_channels.count() <= 1:
        return JsonResponse({"error": "Cannot delete the last chat section."}, status=400)

    audio_keys = list(
        ch.messages.exclude(audio_storage_key="").values_list("audio_storage_key", flat=True)
    )
    ch.delete()
    for sk in audio_keys:
        delete_private_file(sk)

    _broadcast_workspace(workspace.id, {"type": "chat.channels_changed", "deleted_id": str(channel_id)})
    return JsonResponse({"deleted": True})


@require_http_methods(["GET", "POST"])
def chat_messages_api(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    if request.method == "GET":
        channel_id = _parse_uuid(request.GET.get("channel_id"))
        channel = (
            workspace.chat_channels.filter(id=channel_id).first()
            if channel_id
            else None
        )
        if channel is None:
            channel = _ensure_default_channel(workspace)

        after_raw = (request.GET.get("after") or "").strip()
        reactions_since_raw = (request.GET.get("reactions_since") or "").strip()
        include_channels = (request.GET.get("include_channels") or "").strip() == "1" or not after_raw

        activities = _active_chat_states(workspace, member)
        channels = (
            [
                _serialize_chat_channel(c)
                for c in workspace.chat_channels.select_related("created_by").all()
            ]
            if include_channels
            else None
        )

        qs = workspace.chat_messages.filter(channel=channel).select_related("reply_to").order_by(
            "created_at"
        )
        if after_raw:
            parsed = parse_datetime(after_raw)
            if parsed is not None:
                new_msgs = list(qs.filter(created_at__gt=parsed)[:100])
                parsed_react = (
                    parse_datetime(reactions_since_raw) if reactions_since_raw else parsed
                )
                updated_reactions = []
                if parsed_react is not None:
                    react_rows = (
                        workspace.chat_messages.filter(
                            channel=channel,
                            created_at__lte=parsed,
                            updated_at__gt=parsed_react,
                        )
                        .only("id", "reactions", "updated_at")
                        .order_by("updated_at")[:100]
                    )
                    updated_reactions = [
                        {
                            "id": str(r.id),
                            "reactions": r.reactions or {},
                            "updated_at": r.updated_at.isoformat(),
                        }
                        for r in react_rows
                    ]
                payload = {
                    "active_channel_id": str(channel.id),
                    "messages": [_serialize_chat_message(m) for m in new_msgs],
                    "updated_reactions": updated_reactions,
                    "activities": activities,
                }
                if channels is not None:
                    payload["channels"] = channels
                return JsonResponse(payload)

        total = qs.count()
        start = max(0, total - 120)
        msgs = list(qs[start:])
        payload = {
            "active_channel_id": str(channel.id),
            "messages": [_serialize_chat_message(m) for m in msgs],
            "updated_reactions": [],
            "activities": activities,
        }
        if channels is not None:
            payload["channels"] = channels
        return JsonResponse(payload)

    allowed, retry_after = check_rate_limit(request, "chat_post", 60, 60)
    if not allowed:
        resp = JsonResponse(
            {"error": "Sending messages too quickly. Please wait a moment.", "retry_after": retry_after},
            status=429,
        )
        resp["Retry-After"] = str(retry_after)
        return resp

    default_channel = _ensure_default_channel(workspace)

    # POST: text message or voice note audio upload
    audio_file = request.FILES.get("audio")
    if audio_file is not None:
        channel_id = _parse_uuid(request.POST.get("channel_id"))
        channel = (
            workspace.chat_channels.filter(id=channel_id).first() if channel_id else default_channel
        ) or default_channel

        max_voice_bytes = min(workspace.max_file_size_bytes, 15 * 1024 * 1024)
        if audio_file.size > max_voice_bytes:
            return JsonResponse({"error": "Voice message is too large."}, status=413)

        raw_mime = (getattr(audio_file, "content_type", "") or "audio/webm").split(";")[0].strip().lower()
        if not (raw_mime.startswith("audio/") or raw_mime == "video/webm"):
            return JsonResponse({"error": "Invalid audio format."}, status=400)
        if raw_mime == "video/webm":
            raw_mime = "audio/webm"

        ext_map = {
            "audio/webm": ".webm",
            "audio/ogg": ".ogg",
            "audio/mp4": ".m4a",
            "audio/mpeg": ".mp3",
            "audio/wav": ".wav",
        }
        safe_name = f"voice{ext_map.get(raw_mime, '.webm')}"
        try:
            scan_uploaded_file(audio_file, safe_name)
        except MalwareDetectedError as exc:
            record_activity(
                workspace,
                "security.malware_blocked",
                f"Blocked infected voice note by {member.display_name} ({exc.signature}).",
                actor=member,
            )
            return JsonResponse({"error": str(exc)}, status=422)
        except ScannerUnavailableError as exc:
            return JsonResponse({"error": str(exc)}, status=503)

        storage_key = ""
        try:
            with transaction.atomic():
                locked_ws = Workspace.objects.select_for_update().get(id=workspace.id)
                used = locked_ws.used_storage_bytes()
                if used + audio_file.size > locked_ws.storage_quota_bytes:
                    return JsonResponse({"error": "Workspace storage quota exceeded."}, status=413)
                storage_key, _, _ = save_private_file(locked_ws, audio_file, safe_name)

                try:
                    duration_ms = max(0, min(60 * 60 * 1000, int(request.POST.get("duration_ms") or 0)))
                except (TypeError, ValueError):
                    duration_ms = 0

                reply_to = None
                reply_to_uuid = _parse_uuid(request.POST.get("reply_to_id"))
                if reply_to_uuid:
                    reply_to = ChatMessage.objects.filter(id=reply_to_uuid, workspace=locked_ws).first()

                msg = ChatMessage.objects.create(
                    workspace=locked_ws,
                    channel=channel,
                    sender=member,
                    sender_name=member.display_name,
                    msg_type=ChatMessage.TYPE_AUDIO,
                    audio_storage_key=storage_key,
                    audio_mime=raw_mime,
                    audio_duration_ms=duration_ms,
                    reply_to=reply_to,
                )
        except Exception:
            if storage_key:
                delete_private_file(storage_key)
            raise
    else:
        data = _json_body(request)
        channel_id = _parse_uuid(data.get("channel_id"))
        channel = (
            workspace.chat_channels.filter(id=channel_id).first() if channel_id else default_channel
        ) or default_channel

        text = (data.get("text") or "").strip()
        if not text:
            return JsonResponse({"error": "Message text cannot be empty."}, status=400)
        if len(text) > 5000:
            text = text[:5000]

        reply_to = None
        reply_to_uuid = _parse_uuid(data.get("reply_to_id"))
        if reply_to_uuid:
            reply_to = ChatMessage.objects.filter(id=reply_to_uuid, workspace=workspace).first()

        msg = ChatMessage.objects.create(
            workspace=workspace,
            channel=channel,
            sender=member,
            sender_name=member.display_name,
            msg_type=ChatMessage.TYPE_TEXT,
            text=text,
            reply_to=reply_to,
        )

    # Clear sender's typing/recording state once message is sent (cache-backed, zero DB write)
    _set_cached_chat_activity(workspace, member, "", None)

    serialized = _serialize_chat_message(msg)
    _broadcast_workspace(workspace.id, {"type": "chat.message", "message": serialized})
    return JsonResponse({"message": serialized}, status=201)


@require_POST
@rate_limit("chat_activity", limit=120, window_seconds=60)
def chat_activity_api(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    data = _json_body(request)
    state = str(data.get("state") or "").strip().lower()
    if state not in ("typing", "recording", "idle", ""):
        return JsonResponse({"error": "Invalid activity state."}, status=400)
    if state == "idle":
        state = ""

    channel_uuid = _parse_uuid(data.get("channel_id"))
    if channel_uuid and not workspace.chat_channels.filter(id=channel_uuid).exists():
        channel_uuid = None
    channel_id = str(channel_uuid) if channel_uuid else None

    activities = _set_cached_chat_activity(workspace, member, state, channel_id)

    _broadcast_workspace(
        workspace.id,
        {
            "type": "chat.activity",
            "member_id": str(member.id),
            "display_name": member.display_name,
            "state": state,
            "channel_id": channel_id,
        },
    )
    return JsonResponse({"ok": True, "activities": activities})


@require_GET
def chat_audio_stream_api(request, workspace_id, msg_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    msg = get_object_or_404(
        ChatMessage, id=msg_id, workspace=workspace, msg_type=ChatMessage.TYPE_AUDIO
    )
    try:
        stream = open_private_file(msg.audio_storage_key)
    except OSError:
        return JsonResponse({"error": "Voice message not found."}, status=404)

    resp = FileResponse(stream, content_type=msg.audio_mime or "audio/webm")
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Content-Security-Policy"] = "sandbox; default-src 'none'"
    resp["Cache-Control"] = "private, max-age=86400"
    return resp


@require_http_methods(["DELETE"])
def chat_message_delete_api(request, workspace_id, msg_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    msg = get_object_or_404(ChatMessage, id=msg_id, workspace=workspace)
    if msg.sender_id != member.id and not member.is_owner:
        return JsonResponse({"error": "You can only delete your own messages."}, status=403)

    if msg.audio_storage_key:
        delete_private_file(msg.audio_storage_key)
    deleted_id = str(msg.id)
    msg.delete()
    _broadcast_workspace(workspace.id, {"type": "chat.deleted", "message_id": deleted_id})
    return JsonResponse({"deleted": True})


@require_POST
@rate_limit("chat_react", limit=90, window_seconds=60)
def chat_message_react_api(request, workspace_id, msg_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    member, err = verify_workspace_access(request, workspace)
    if err:
        return err

    data = _json_body(request)
    emoji = str(data.get("emoji") or "").strip()
    if not emoji or len(emoji) > 12:
        return JsonResponse({"error": "Invalid emoji reaction."}, status=400)

    member_id_str = str(member.id)
    with transaction.atomic():
        msg = get_object_or_404(
            ChatMessage.objects.select_for_update(),
            id=msg_id,
            workspace=workspace,
        )
        reactions = dict(msg.reactions or {})
        users = [str(u) for u in (reactions.get(emoji) or []) if u]
        if member_id_str in users:
            users = [u for u in users if u != member_id_str]
        else:
            users.append(member_id_str)
        if users:
            reactions[emoji] = users
        else:
            reactions.pop(emoji, None)
        msg.reactions = reactions
        msg.save(update_fields=["reactions", "updated_at"])

    _broadcast_workspace(
        workspace.id,
        {
            "type": "chat.reaction",
            "message_id": str(msg.id),
            "channel_id": str(msg.channel_id) if msg.channel_id else None,
            "reactions": msg.reactions or {},
            "updated_at": msg.updated_at.isoformat(),
        },
    )
    return JsonResponse({"message": _serialize_chat_message(msg)})

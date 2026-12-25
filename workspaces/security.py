"""Security, authorization, rate limiting, validation, and LiveKit token helpers."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import unicodedata
import uuid
from functools import wraps
from typing import Callable

import jwt
from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse

from .models import ActivityLog, Workspace, WorkspaceMember

logger = logging.getLogger("keyspace.security")
_LOCAL_PW_LOCK = threading.Lock()
_LOCAL_PW_FAILS: dict[str, tuple[int, float]] = {}

WORKSPACE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}[a-z0-9]$")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def normalize_workspace_key(raw_key: str) -> str:
    return (raw_key or "").strip().lower()


def validate_workspace_key(key: str) -> tuple[bool, str]:
    if not key or len(key) < 3 or len(key) > 64:
        return False, "Workspace key must be between 3 and 64 characters."
    if not WORKSPACE_KEY_RE.match(key):
        return (
            False,
            "Workspace key may only contain lowercase letters, numbers, hyphens, and underscores, and cannot start or end with punctuation.",
        )
    reserved = {"api", "admin", "static", "ws", "join", "health", "login", "logout"}
    if key in reserved:
        return False, "This workspace key is reserved."
    return True, ""


def get_client_ip(request) -> str:
    """Resolve client IP safely without trusting spoofable leftmost X-Forwarded-For values."""
    vercel_ip = (request.META.get("HTTP_X_VERCEL_FORWARDED_FOR") or "").strip()
    if vercel_ip:
        return vercel_ip.split(",")[-1].strip()

    remote_addr = (request.META.get("REMOTE_ADDR") or "unknown").strip()
    trusted_proxies = getattr(settings, "KEYSPACE_TRUSTED_PROXY_COUNT", 0)
    if trusted_proxies > 0:
        xff = (request.META.get("HTTP_X_FORWARDED_FOR") or "").strip()
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if parts:
                idx = max(0, len(parts) - trusted_proxies)
                return parts[idx]
        real_ip = (request.META.get("HTTP_X_REAL_IP") or "").strip()
        if real_ip:
            return real_ip
    return remote_addr


def check_rate_limit(
    request,
    scope: str,
    limit: int,
    window_seconds: int,
    *,
    subject: str | None = None,
) -> tuple[bool, int]:
    """Fixed-bucket atomic rate limiter backed by Django cache (degrades safely if Redis drops)."""
    ident = subject or get_client_ip(request)
    now = int(time.time())
    bucket = now // max(1, window_seconds)
    cache_key = f"rl:{scope}:{ident}:{bucket}"
    try:
        added = cache.add(cache_key, 1, timeout=window_seconds + 5)
        if added:
            return True, 0
        try:
            count = cache.incr(cache_key)
        except ValueError:
            cache.set(cache_key, 1, timeout=window_seconds + 5)
            return True, 0
    except Exception as exc:
        logger.warning("rate_limit_cache_degraded scope=%s error=%s", scope, exc.__class__.__name__)
        return True, 0

    if count > limit:
        retry_after = max(1, (bucket + 1) * window_seconds - now)
        return False, retry_after
    return True, 0


def is_password_locked_out(workspace_id: str, ip: str) -> tuple[bool, int]:
    """Check whether failed password attempts have temporarily locked out joins."""
    lock_key = f"pwlock:ws:{workspace_id}"
    ip_lock_key = f"pwlock:ws:{workspace_id}:ip:{ip}"
    now = time.time()
    try:
        until_ws = cache.get(lock_key) or 0
        until_ip = cache.get(ip_lock_key) or 0
        until = max(until_ws, until_ip)
        if until > now:
            return True, max(1, int(until - now) + 1)
        return False, 0
    except Exception as exc:
        logger.warning("pwlock_cache_degraded error=%s", exc.__class__.__name__)

    with _LOCAL_PW_LOCK:
        _, local_until = _LOCAL_PW_FAILS.get(f"{workspace_id}:{ip}", (0, 0.0))
        if local_until > now:
            return True, max(1, int(local_until - now) + 1)
    return False, 0


def record_password_failure(workspace_id: str, ip: str) -> int:
    """Record a failed workspace password attempt with Redis + local emergency fallback."""
    ip_key = f"pwfail:ws:{workspace_id}:ip:{ip}"
    ws_key = f"pwfail:ws:{workspace_id}"
    now = time.time()
    local_key = f"{workspace_id}:{ip}"
    with _LOCAL_PW_LOCK:
        prev_count, prev_until = _LOCAL_PW_FAILS.get(local_key, (0, 0.0))
        if prev_until and prev_until < now:
            prev_count = 0
        new_count = prev_count + 1
        lock_until = now + 300 if new_count >= 8 else prev_until
        _LOCAL_PW_FAILS[local_key] = (new_count, lock_until)

    try:
        if cache.add(ip_key, 1, timeout=300):
            ip_fails = 1
        else:
            try:
                ip_fails = cache.incr(ip_key)
            except ValueError:
                ip_fails = 1
                cache.set(ip_key, 1, timeout=300)

        if cache.add(ws_key, 1, timeout=300):
            ws_fails = 1
        else:
            try:
                ws_fails = cache.incr(ws_key)
            except ValueError:
                ws_fails = 1
                cache.set(ws_key, 1, timeout=300)

        if ip_fails >= 8:
            cache.set(f"pwlock:ws:{workspace_id}:ip:{ip}", now + 300, timeout=305)
        if ws_fails >= 20:
            cache.set(f"pwlock:ws:{workspace_id}", now + 180, timeout=185)
        return max(ip_fails, ws_fails, new_count)
    except Exception as exc:
        logger.warning("pwfail_cache_degraded error=%s", exc.__class__.__name__)
        return new_count


def clear_password_failures(workspace_id: str, ip: str) -> None:
    with _LOCAL_PW_LOCK:
        _LOCAL_PW_FAILS.pop(f"{workspace_id}:{ip}", None)
    try:
        cache.delete(f"pwfail:ws:{workspace_id}:ip:{ip}")
        cache.delete(f"pwlock:ws:{workspace_id}:ip:{ip}")
    except Exception:
        pass


def rate_limit(scope: str, limit: int = 30, window_seconds: int = 60) -> Callable:
    def decorator(view_func: Callable) -> Callable:
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            allowed, retry_after = check_rate_limit(request, scope, limit, window_seconds)
            if not allowed:
                resp = JsonResponse(
                    {
                        "error": "Too many requests. Please wait a moment and try again.",
                        "retry_after": retry_after,
                    },
                    status=429,
                )
                resp["Retry-After"] = str(retry_after)
                return resp
            return view_func(request, *args, **kwargs)

        return wrapper

    return decorator


def get_session_memberships(request) -> dict[str, str]:
    memberships = request.session.get("keyspace_memberships")
    if not isinstance(memberships, dict):
        memberships = {}
    return memberships


def bind_member_to_session(request, member: WorkspaceMember) -> None:
    memberships = dict(get_session_memberships(request))
    memberships[str(member.workspace_id)] = member.member_token
    request.session["keyspace_memberships"] = memberships
    request.session.modified = True


def unbind_workspace_from_session(request, workspace_id: str) -> None:
    memberships = dict(get_session_memberships(request))
    if str(workspace_id) in memberships:
        del memberships[str(workspace_id)]
        request.session["keyspace_memberships"] = memberships
        request.session.modified = True


def get_member_for_workspace(request, workspace: Workspace) -> WorkspaceMember | None:
    """Resolve the current session's WorkspaceMember for the given workspace."""
    token = request.headers.get("X-KeySpace-Member-Token") or get_session_memberships(request).get(
        str(workspace.id)
    )
    if not token:
        return None
    return (
        WorkspaceMember.objects.filter(workspace=workspace, member_token=token)
        .select_related("workspace")
        .first()
    )


def verify_workspace_access(
    request, workspace: Workspace, *, owner_only: bool = False
) -> tuple[WorkspaceMember | None, JsonResponse | None]:
    """Enforce strict workspace authorization on every protected operation."""
    member = get_member_for_workspace(request, workspace)
    if member is None:
        return None, JsonResponse(
            {"error": "Authentication required for this workspace."}, status=401
        )
    if member.status == WorkspaceMember.STATUS_PENDING:
        return None, JsonResponse(
            {"error": "Your join request is awaiting owner approval.", "status": "pending"},
            status=403,
        )
    if member.status != WorkspaceMember.STATUS_APPROVED:
        return None, JsonResponse(
            {"error": "You do not have access to this workspace.", "status": member.status},
            status=403,
        )
    if owner_only and not member.is_owner:
        return None, JsonResponse(
            {"error": "Only the workspace owner can perform this action."}, status=403
        )
    return member, None


def sanitize_filename(raw_name: str) -> str:
    """Sanitize a filename against path traversal, null bytes, and invalid names."""
    name = unicodedata.normalize("NFKC", raw_name or "")
    name = name.replace("\\", "/").split("/")[-1]
    name = CONTROL_CHARS_RE.sub("", name).strip()
    name = name.lstrip(".") if name in (".", "..") else name
    if not name or name in (".", ".."):
        return ""
    stem, ext = os.path.splitext(name)
    if stem.upper() in WINDOWS_RESERVED_NAMES:
        name = f"file_{name}"
    if len(name) > 255:
        keep = 255 - len(ext)
        name = f"{stem[:max(1, keep)]}{ext}"
    return name


def sanitize_folder_name(raw_name: str) -> str:
    name = sanitize_filename(raw_name)
    name = name.replace("/", "_").replace("\\", "_").strip()
    if name in ("", ".", ".."):
        return ""
    return name[:255]


def sanitize_relative_path(raw_path: str) -> tuple[list[str], str]:
    """Parse a relative folder upload path safely into (folder_parts, filename)."""
    cleaned = (raw_path or "").replace("\\", "/").strip("/")
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if not parts:
        return [], ""
    if any(p == ".." or ":" in p for p in parts):
        return [], ""
    filename = sanitize_filename(parts[-1])
    if not filename:
        return [], ""
    folders: list[str] = []
    for segment in parts[:-1]:
        safe_seg = sanitize_folder_name(segment)
        if not safe_seg:
            return [], ""
        folders.append(safe_seg)
    return folders, filename


def record_activity(
    workspace: Workspace,
    action: str,
    summary: str,
    actor: WorkspaceMember | None = None,
    metadata: dict | None = None,
) -> ActivityLog:
    return ActivityLog.objects.create(
        workspace=workspace,
        actor=actor,
        action=action,
        summary=summary[:255],
        metadata=metadata or {},
    )


def generate_livekit_token(
    workspace: Workspace,
    room_name: str,
    member: WorkspaceMember,
    *,
    is_host: bool | None = None,
) -> dict | None:
    """Generate a short-lived LiveKit JWT access token when LiveKit is configured."""
    if not (settings.LIVEKIT_URL and settings.LIVEKIT_API_KEY and settings.LIVEKIT_API_SECRET):
        return None

    now = int(time.time())
    ttl = int(getattr(settings, "LIVEKIT_TOKEN_TTL_SECONDS", 1800))
    lk_room = f"keyspace-{workspace.id}-{room_name}"
    admin_flag = member.is_owner if is_host is None else bool(is_host)
    payload = {
        "iss": settings.LIVEKIT_API_KEY,
        "sub": str(member.id),
        "jti": str(uuid.uuid4()),
        "name": member.display_name,
        "iat": now,
        "nbf": now - 10,
        "exp": now + ttl,
        "video": {
            "roomJoin": True,
            "room": lk_room,
            "canPublish": True,
            "canSubscribe": True,
            "canPublishData": True,
            "canUpdateOwnMetadata": True,
            "roomAdmin": admin_flag,
        },
        "metadata": json.dumps({"role": member.role, "is_host": admin_flag}),
    }
    token = jwt.encode(payload, settings.LIVEKIT_API_SECRET, algorithm="HS256")
    return {
        "url": settings.LIVEKIT_URL,
        "room": lk_room,
        "token": token,
        "expires_at": now + ttl,
    }

"""Server-side Cloudflare RealtimeKit client for secure meeting and token provisioning."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from django.conf import settings
from django.db import transaction

from .models import VideoRoom, WorkspaceMember


class RealtimeKitError(Exception):
    """Raised when the Cloudflare RealtimeKit REST API fails or returns invalid data."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


def is_realtimekit_configured() -> bool:
    """Return True when all required Cloudflare RealtimeKit credentials are set."""
    return bool(
        getattr(settings, "CLOUDFLARE_ACCOUNT_ID", "")
        and getattr(settings, "CLOUDFLARE_API_TOKEN", "")
        and getattr(settings, "CLOUDFLARE_REALTIMEKIT_APP_ID", "")
    )


def _extract_payload(envelope: dict) -> dict:
    """Extract the inner object from Cloudflare's `{result | data}` API wrapper."""
    inner = envelope.get("result")
    if inner is None:
        inner = envelope.get("data")
    if isinstance(inner, dict):
        return inner
    return {}


def _extract_auth_token(payload: dict) -> str:
    """Extract the participant JWT token across Cloudflare RealtimeKit response shapes."""
    tok = payload.get("token")
    if isinstance(tok, str) and tok:
        return tok
    if isinstance(tok, dict):
        nested = tok.get("auth_token") or tok.get("authToken") or tok.get("token")
        if isinstance(nested, str) and nested:
            return nested
    for key in ("auth_token", "authToken"):
        val = payload.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _cf_request(method: str, path: str, body: dict | None = None) -> dict:
    """Execute an authenticated request against the Cloudflare RealtimeKit REST API."""
    base = settings.CLOUDFLARE_REALTIMEKIT_API_BASE
    account_id = settings.CLOUDFLARE_ACCOUNT_ID
    app_id = settings.CLOUDFLARE_REALTIMEKIT_APP_ID
    api_token = settings.CLOUDFLARE_API_TOKEN

    url = f"{base}/accounts/{account_id}/realtime/kit/{app_id}{path}"
    raw_body = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=raw_body,
        method=method.upper(),
        headers={
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "KeySpace-RealtimeKit/1.0",
        },
    )
    timeout = float(getattr(settings, "CLOUDFLARE_REALTIMEKIT_TIMEOUT_SECONDS", 10.0))

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            envelope = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            err_json = json.loads(exc.read().decode("utf-8"))
            errors = err_json.get("errors") or []
            if errors and isinstance(errors[0], dict):
                detail = errors[0].get("message") or ""
            elif err_json.get("error"):
                detail = str(err_json.get("error"))
        except Exception:
            detail = ""
        msg = f"Cloudflare RealtimeKit API error ({exc.code})" + (f": {detail}" if detail else ".")
        raise RealtimeKitError(msg, status_code=exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise RealtimeKitError(
            "Could not reach Cloudflare RealtimeKit service. Please retry shortly.",
            status_code=502,
        ) from exc

    if envelope.get("success") is False:
        errors = envelope.get("errors") or []
        detail = errors[0].get("message", "") if errors and isinstance(errors[0], dict) else ""
        raise RealtimeKitError(
            f"Cloudflare RealtimeKit rejected request" + (f": {detail}" if detail else "."),
            status_code=502,
        )
    return _extract_payload(envelope)


def ensure_realtimekit_meeting(room: VideoRoom) -> str:
    """Create (once) or return the persisted Cloudflare RealtimeKit meeting ID for `room`."""
    if room.cloudflare_meeting_id:
        return room.cloudflare_meeting_id

    with transaction.atomic():
        locked_room = VideoRoom.objects.select_for_update().get(id=room.id)
        if locked_room.cloudflare_meeting_id:
            room.cloudflare_meeting_id = locked_room.cloudflare_meeting_id
            return locked_room.cloudflare_meeting_id

        title = f"{locked_room.workspace.key}: {locked_room.room_name}"[:100]
        payload = _cf_request("POST", "/meetings", {"title": title})
        meeting_id = str(payload.get("id") or payload.get("meeting_id") or "").strip()
        if not meeting_id:
            raise RealtimeKitError("Cloudflare RealtimeKit did not return a meeting ID.")

        locked_room.cloudflare_meeting_id = meeting_id
        locked_room.save(update_fields=["cloudflare_meeting_id", "updated_at"])
        room.cloudflare_meeting_id = meeting_id
        return meeting_id


def create_realtimekit_participant(
    room: VideoRoom, member: WorkspaceMember, *, is_host: bool
) -> dict:
    """Provision a participant in Cloudflare RealtimeKit and return their short-lived auth token."""
    preset_name = (
        settings.CLOUDFLARE_REALTIMEKIT_HOST_PRESET
        if is_host
        else settings.CLOUDFLARE_REALTIMEKIT_PARTICIPANT_PRESET
    )
    body = {
        "name": member.display_name[:64],
        "custom_participant_id": str(member.id),
        "preset_name": preset_name,
    }

    meeting_id = ensure_realtimekit_meeting(room)
    try:
        payload = _cf_request("POST", f"/meetings/{meeting_id}/participants", body)
    except RealtimeKitError as exc:
        if exc.status_code == 404:
            # Saved meeting was deleted/expired remotely: recreate and retry once
            VideoRoom.objects.filter(id=room.id).update(cloudflare_meeting_id="")
            room.cloudflare_meeting_id = ""
            meeting_id = ensure_realtimekit_meeting(room)
            payload = _cf_request("POST", f"/meetings/{meeting_id}/participants", body)
        else:
            raise

    auth_token = _extract_auth_token(payload)
    if not auth_token:
        raise RealtimeKitError("Cloudflare RealtimeKit did not return a participant token.")

    return {
        "meeting_id": meeting_id,
        "participant_id": str(payload.get("id") or payload.get("participant_id") or ""),
        "preset_name": str(payload.get("preset_name") or preset_name),
        "auth_token": auth_token,
    }

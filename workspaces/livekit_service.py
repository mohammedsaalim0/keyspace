"""Server-side LiveKit RoomService (Twirp HTTP/JSON) helpers for host moderation."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

import jwt
from django.conf import settings


class LiveKitApiError(Exception):
    """Raised when LiveKit RoomService RPC fails."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


def is_livekit_configured() -> bool:
    return bool(
        getattr(settings, "LIVEKIT_URL", "")
        and getattr(settings, "LIVEKIT_API_KEY", "")
        and getattr(settings, "LIVEKIT_API_SECRET", "")
    )


def livekit_http_base_url() -> str:
    url = str(getattr(settings, "LIVEKIT_URL", "") or "").strip().rstrip("/")
    if url.startswith("wss://"):
        return "https://" + url[6:]
    if url.startswith("ws://"):
        return "http://" + url[5:]
    return url


def livekit_room_name(workspace_id, room_id) -> str:
    return f"keyspace-{workspace_id}-{room_id}"


def _admin_jwt(room_name: str) -> str:
    now = int(time.time())
    payload = {
        "iss": settings.LIVEKIT_API_KEY,
        "nbf": now - 5,
        "exp": now + 120,
        "video": {
            "room": room_name,
            "roomAdmin": True,
        },
    }
    return jwt.encode(payload, settings.LIVEKIT_API_SECRET, algorithm="HS256")


def _twirp_call(method: str, room_name: str, body: dict) -> dict:
    if not is_livekit_configured():
        raise LiveKitApiError("LiveKit is not configured.", status_code=400)

    base = livekit_http_base_url()
    url = f"{base}/twirp/livekit.RoomService/{method}"
    token = _admin_jwt(room_name)
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "KeySpace-LiveKit/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            err_json = json.loads(exc.read().decode("utf-8"))
            detail = err_json.get("msg") or err_json.get("message") or ""
        except Exception:
            detail = ""
        raise LiveKitApiError(
            f"LiveKit RoomService error ({exc.code})" + (f": {detail}" if detail else "."),
            status_code=exc.code,
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise LiveKitApiError("Could not reach LiveKit server.", status_code=502) from exc


def remove_participant(room_name: str, identity: str) -> dict:
    return _twirp_call("RemoveParticipant", room_name, {"room": room_name, "identity": identity})


def mute_published_track(room_name: str, identity: str, track_sid: str, muted: bool = True) -> dict:
    return _twirp_call(
        "MutePublishedTrack",
        room_name,
        {"room": room_name, "identity": identity, "track_sid": track_sid, "muted": muted},
    )


def delete_room(room_name: str) -> dict:
    return _twirp_call("DeleteRoom", room_name, {"room": room_name})

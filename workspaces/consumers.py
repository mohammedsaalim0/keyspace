"""Django Channels WebSocket consumers for real-time collaboration and WebRTC signaling."""

from __future__ import annotations

import asyncio
import json
import time
from urllib.parse import parse_qs

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from .doc_merge import apply_document_edit
from .models import VideoRoom, WorkspaceMember


def _extract_member_token(scope) -> str:
    session = scope.get("session")
    workspace_id = str(scope["url_route"]["kwargs"]["workspace_id"])
    if session:
        memberships = session.get("keyspace_memberships") or {}
        token = memberships.get(workspace_id)
        if token:
            return token
    query_string = scope.get("query_string", b"").decode("utf-8", errors="ignore")
    params = parse_qs(query_string)
    tokens = params.get("member_token")
    return tokens[0] if tokens else ""


@database_sync_to_async
def _authenticate_member(workspace_id: str, token: str) -> WorkspaceMember | None:
    if not token:
        return None
    return (
        WorkspaceMember.objects.select_related("workspace")
        .filter(
            workspace_id=workspace_id,
            member_token=token,
            status=WorkspaceMember.STATUS_APPROVED,
        )
        .first()
    )


@database_sync_to_async
def _is_member_still_approved(workspace_id: str, member_id: str) -> WorkspaceMember | None:
    return (
        WorkspaceMember.objects.filter(
            id=member_id,
            workspace_id=workspace_id,
            status=WorkspaceMember.STATUS_APPROVED,
        )
        .first()
    )


@database_sync_to_async
def _set_member_online(member_id: str, is_online: bool) -> list[dict]:
    now = timezone.now()
    member = WorkspaceMember.objects.filter(id=member_id).first()
    if member is None:
        return []
    if member.is_online != is_online:
        member.is_online = is_online
    member.last_seen_at = now
    member.save(update_fields=["is_online", "last_seen_at"])
    online = WorkspaceMember.objects.filter(
        workspace_id=member.workspace_id,
        status=WorkspaceMember.STATUS_APPROVED,
        is_online=True,
    ).order_by("joined_at")
    return [
        {
            "id": str(m.id),
            "display_name": m.display_name,
            "role": m.role,
            "is_online": m.is_online,
        }
        for m in online
    ]


@database_sync_to_async
def _save_document_content(
    workspace_id: str, doc_id: str, member_id: str, content: str, client_version: int | None
) -> dict | None:
    member = WorkspaceMember.objects.filter(
        id=member_id,
        workspace_id=workspace_id,
        status=WorkspaceMember.STATUS_APPROVED,
    ).first()
    if member is None:
        return {"status": "unauthorized"}

    res = apply_document_edit(
        workspace_id=workspace_id,
        doc_id=doc_id,
        member=member,
        new_content=content,
        base_version=client_version,
    )
    if res is None:
        return None

    doc = res["doc"]
    return {
        "status": res["status"],
        "doc_id": str(doc.id),
        "title": doc.title,
        "content": doc.content,
        "version": doc.version,
        "updated_at": doc.updated_at.isoformat(),
        "changed": res["changed"],
        "merged": res["merged"],
        "conflict": res["conflict"],
    }


@database_sync_to_async
def _get_room_for_workspace(workspace_id: str, room_id: str) -> VideoRoom | None:
    return VideoRoom.objects.filter(id=room_id, workspace_id=workspace_id).first()


@database_sync_to_async
def _update_room_lock_or_status(
    room_id: str, *, is_locked: bool | None = None, is_active: bool | None = None
) -> None:
    room = VideoRoom.objects.filter(id=room_id).first()
    if not room:
        return
    fields = []
    if is_locked is not None:
        room.is_locked = is_locked
        fields.append("is_locked")
    if is_active is not None:
        room.is_active = is_active
        fields.append("is_active")
    if fields:
        room.save(update_fields=fields + ["updated_at"])


class WorkspaceConsumer(AsyncWebsocketConsumer):
    """Real-time text collaboration, presence, and workspace event stream."""

    def _conn_key(self) -> str:
        return f"ws_member_conns:{self.member.id}"

    async def connect(self):
        self.workspace_id = str(self.scope["url_route"]["kwargs"]["workspace_id"])
        token = _extract_member_token(self.scope)
        self.member = await _authenticate_member(self.workspace_id, token)
        if self.member is None:
            await self.close(code=4403)
            return

        self.group_name = f"ws_{self.workspace_id}"
        self._last_auth_check = time.monotonic()
        self._last_activity = time.monotonic()
        self._idle_task = None
        await self.channel_layer.group_add(self.group_name, self.channel_name)

        conn_key = self._conn_key()
        try:
            added = await cache.aadd(conn_key, 1, timeout=60 * 60 * 6)
            if not added:
                try:
                    await cache.aincr(conn_key)
                    await cache.atouch(conn_key, timeout=60 * 60 * 6)
                except ValueError:
                    await cache.aset(conn_key, 1, timeout=60 * 60 * 6)
        except Exception:
            pass

        online_members = await _set_member_online(str(self.member.id), True)
        await self.accept()

        idle_timeout = int(getattr(settings, "KEYSPACE_WS_IDLE_TIMEOUT_SECONDS", 0) or 0)
        if idle_timeout > 0:
            self._idle_task = asyncio.create_task(self._watch_idle(idle_timeout))

        try:
            await self.channel_layer.group_send(
                self.group_name,
                {
                    "type": "broadcast.event",
                    "payload": {
                        "type": "presence.update",
                        "online_members": online_members,
                    },
                },
            )
        except Exception:
            pass

    async def _watch_idle(self, idle_timeout: int):
        """Close orphaned/idle WebSockets on serverless containers to avoid pinning 2 GB memory."""
        check_interval = min(60, max(15, idle_timeout // 4))
        try:
            while True:
                await asyncio.sleep(check_interval)
                if time.monotonic() - getattr(self, "_last_activity", 0) >= idle_timeout:
                    await self.close(code=1000)
                    return
        except asyncio.CancelledError:
            return

    async def disconnect(self, close_code):
        idle_task = getattr(self, "_idle_task", None)
        if idle_task is not None:
            idle_task.cancel()
            self._idle_task = None
        if hasattr(self, "member") and self.member is not None:
            conn_key = self._conn_key()
            remaining = 0
            try:
                remaining = await cache.adecr(conn_key)
            except Exception:
                remaining = 0
            if remaining <= 0:
                try:
                    await cache.adelete(conn_key)
                except Exception:
                    pass
                online_members = await _set_member_online(str(self.member.id), False)
                try:
                    await self.channel_layer.group_send(
                        self.group_name,
                        {
                            "type": "broadcast.event",
                            "payload": {
                                "type": "presence.update",
                                "online_members": online_members,
                            },
                        },
                    )
                except Exception:
                    pass
        if hasattr(self, "group_name"):
            try:
                await self.channel_layer.group_discard(self.group_name, self.channel_name)
            except Exception:
                pass

    async def receive(self, text_data=None, bytes_data=None):
        if not text_data or len(text_data) > 512_000:
            return
        self._last_activity = time.monotonic()
        try:
            data = json.loads(text_data)
        except json.JSONDecodeError:
            return
        if not isinstance(data, dict):
            return

        msg_type = data.get("type")
        if msg_type == "ping":
            await self.send(text_data=json.dumps({"type": "pong"}))
            return

        if msg_type == "doc.sync":
            doc_id = str(data.get("doc_id") or "")
            content = data.get("content")
            if not doc_id or not isinstance(content, str):
                return
            base_version = data.get("base_version", data.get("version"))
            result = await _save_document_content(
                self.workspace_id,
                doc_id,
                str(self.member.id),
                content,
                base_version,
            )
            if result is None:
                return
            if result.get("status") == "unauthorized":
                await self.close(code=4403)
                return
            if result.get("status") == "conflict":
                await self.send(
                    text_data=json.dumps(
                        {
                            "type": "doc.conflict",
                            "doc_id": result["doc_id"],
                            "server_version": result["version"],
                            "server_content": result["content"],
                            "updated_at": result["updated_at"],
                        }
                    )
                )
                return
            if not result.get("changed"):
                await self.send(
                    text_data=json.dumps(
                        {
                            "type": "doc.update",
                            "doc_id": result["doc_id"],
                            "title": result["title"],
                            "content": result["content"],
                            "version": result["version"],
                            "updated_at": result["updated_at"],
                            "sender_id": str(self.member.id),
                            "sender_name": self.member.display_name,
                            "merged": False,
                        }
                    )
                )
                return
            await self.channel_layer.group_send(
                self.group_name,
                {
                    "type": "broadcast.event",
                    "payload": {
                        "type": "doc.update",
                        "doc_id": result["doc_id"],
                        "title": result["title"],
                        "content": result["content"],
                        "version": result["version"],
                        "updated_at": result["updated_at"],
                        "sender_id": str(self.member.id),
                        "sender_name": self.member.display_name,
                        "merged": result.get("merged", False),
                    },
                },
            )
        elif msg_type == "doc.cursor":
            now_mono = time.monotonic()
            if now_mono - getattr(self, "_last_auth_check", 0) > 15.0:
                live_member = await _is_member_still_approved(self.workspace_id, str(self.member.id))
                if live_member is None:
                    await self.close(code=4403)
                    return
                self.member = live_member
                self._last_auth_check = now_mono
            try:
                pos = int(data.get("position") or 0)
            except (TypeError, ValueError):
                pos = 0
            await self.channel_layer.group_send(
                self.group_name,
                {
                    "type": "broadcast.event",
                    "payload": {
                        "type": "doc.cursor",
                        "doc_id": str(data.get("doc_id") or ""),
                        "sender_id": str(self.member.id),
                        "sender_name": self.member.display_name,
                        "position": pos,
                    },
                },
            )
        elif msg_type == "chat.activity":
            now_mono = time.monotonic()
            if now_mono - getattr(self, "_last_auth_check", 0) > 15.0:
                live_member = await _is_member_still_approved(self.workspace_id, str(self.member.id))
                if live_member is None:
                    await self.close(code=4403)
                    return
                self.member = live_member
                self._last_auth_check = now_mono
            state = str(data.get("state") or "")
            channel_id = str(data.get("channel_id") or "") or None
            if state in ("typing", "recording", ""):
                await self.channel_layer.group_send(
                    self.group_name,
                    {
                        "type": "broadcast.event",
                        "payload": {
                            "type": "chat.activity",
                            "member_id": str(self.member.id),
                            "display_name": self.member.display_name,
                            "state": state,
                            "channel_id": channel_id,
                        },
                    },
                )

    async def broadcast_event(self, event):
        payload = event["payload"]
        if (
            payload.get("type") == "member.revoked"
            and hasattr(self, "member")
            and self.member is not None
            and payload.get("member_id") == str(self.member.id)
        ):
            await self.send(text_data=json.dumps(payload))
            await self.close(code=4403)
            return
        await self.send(text_data=json.dumps(payload))


class RoomConsumer(AsyncWebsocketConsumer):
    """WebRTC multi-peer signaling and host control consumer for audio/video rooms."""

    def _cache_key(self) -> str:
        return f"room_peers:{self.room_id}"

    async def _get_peers(self) -> dict:
        try:
            return dict(await cache.aget(self._cache_key(), {}))
        except Exception:
            return {}

    async def _save_peers(self, peers: dict) -> None:
        try:
            await cache.aset(self._cache_key(), peers, timeout=60 * 60 * 6)
        except Exception:
            pass

    async def connect(self):
        self.workspace_id = str(self.scope["url_route"]["kwargs"]["workspace_id"])
        self.room_id = str(self.scope["url_route"]["kwargs"]["room_id"])
        token = _extract_member_token(self.scope)
        self.member = await _authenticate_member(self.workspace_id, token)
        if self.member is None:
            await self.close(code=4403)
            return

        room = await _get_room_for_workspace(self.workspace_id, self.room_id)
        if room is None or not room.is_active:
            await self.close(code=4404)
            return
        if room.is_locked and not (self.member.is_owner or room.host_id == self.member.id):
            await self.close(code=4423)
            return

        self.room = room
        self.group_name = f"room_{self.room_id}"
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

        peers = await self._get_peers()
        existing_peers = [
            {k: v for k, v in p.items() if k != "channel_name"}
            for p in peers.values()
            if p["id"] != str(self.member.id)
        ]

        query_string = self.scope.get("query_string", b"").decode("utf-8", errors="ignore")
        params = parse_qs(query_string)
        mode = params.get("mode", [room.mode])[0]
        if mode not in (VideoRoom.MODE_VIDEO, VideoRoom.MODE_AUDIO):
            mode = room.mode

        peer_info = {
            "id": str(self.member.id),
            "display_name": self.member.display_name,
            "role": self.member.role,
            "is_host": bool(self.member.is_owner or room.host_id == self.member.id),
            "audio_enabled": True,
            "video_enabled": mode == VideoRoom.MODE_VIDEO,
            "screen_sharing": False,
            "hand_raised": False,
            "mode": mode,
            "channel_name": self.channel_name,
        }
        peers[str(self.member.id)] = peer_info
        await self._save_peers(peers)

        await self.send(
            text_data=json.dumps(
                {
                    "type": "room.joined",
                    "self_id": str(self.member.id),
                    "is_host": peer_info["is_host"],
                    "is_locked": room.is_locked,
                    "peers": existing_peers,
                }
            )
        )

        public_peer = {k: v for k, v in peer_info.items() if k != "channel_name"}
        await self.channel_layer.group_send(
            self.group_name,
            {
                "type": "room.broadcast",
                "sender_channel": self.channel_name,
                "payload": {
                    "type": "room.peer_joined",
                    "peer": public_peer,
                },
            },
        )

    async def disconnect(self, close_code):
        if hasattr(self, "member") and self.member is not None and hasattr(self, "room_id"):
            peers = await self._get_peers()
            removed = peers.pop(str(self.member.id), None)
            if removed is not None:
                await self._save_peers(peers)
                await self.channel_layer.group_send(
                    self.group_name,
                    {
                        "type": "room.broadcast",
                        "sender_channel": self.channel_name,
                        "payload": {
                            "type": "room.peer_left",
                            "peer_id": str(self.member.id),
                        },
                    },
                )
        if hasattr(self, "group_name"):
            await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def receive(self, text_data=None, bytes_data=None):
        if not text_data or len(text_data) > 256_000:
            return
        try:
            data = json.loads(text_data)
        except json.JSONDecodeError:
            return
        if not isinstance(data, dict):
            return

        msg_type = data.get("type")
        peers = await self._get_peers()

        if msg_type in ("webrtc.offer", "webrtc.answer", "webrtc.ice"):
            target_id = str(data.get("target_id") or "")
            target = peers.get(target_id)
            if not target or "channel_name" not in target:
                return
            forward = {
                "type": msg_type,
                "from_id": str(self.member.id),
                "from_name": self.member.display_name,
            }
            if "sdp" in data:
                forward["sdp"] = data["sdp"]
            if "candidate" in data:
                forward["candidate"] = data["candidate"]
            await self.channel_layer.send(
                target["channel_name"],
                {"type": "room.direct", "payload": forward},
            )

        elif msg_type == "media.state":
            me = peers.get(str(self.member.id))
            if not me:
                return
            for field in ("audio_enabled", "video_enabled", "screen_sharing", "hand_raised"):
                if field in data:
                    me[field] = bool(data[field])
            if data.get("mode") in (VideoRoom.MODE_VIDEO, VideoRoom.MODE_AUDIO):
                me["mode"] = data["mode"]
            peers[str(self.member.id)] = me
            await self._save_peers(peers)
            public_peer = {k: v for k, v in me.items() if k != "channel_name"}
            await self.channel_layer.group_send(
                self.group_name,
                {
                    "type": "room.broadcast",
                    "sender_channel": None,
                    "payload": {"type": "room.peer_state", "peer": public_peer},
                },
            )

        elif msg_type == "room.reaction":
            emoji = str(data.get("emoji") or "").strip()[:8]
            if emoji:
                await self.channel_layer.group_send(
                    self.group_name,
                    {
                        "type": "room.broadcast",
                        "sender_channel": self.channel_name,
                        "payload": {
                            "type": "room.reaction",
                            "emoji": emoji,
                            "sender_id": str(self.member.id),
                            "sender_name": self.member.display_name,
                        },
                    },
                )

        elif msg_type == "room.chat":
            text = str(data.get("text") or "").strip()[:1000]
            if text:
                await self.channel_layer.group_send(
                    self.group_name,
                    {
                        "type": "room.broadcast",
                        "sender_channel": self.channel_name,
                        "payload": {
                            "type": "room.chat",
                            "text": text,
                            "sender_id": str(self.member.id),
                            "sender_name": self.member.display_name,
                            "created_at": timezone.now().isoformat(),
                        },
                    },
                )

        elif msg_type == "host.action":
            is_host = bool(self.member.is_owner or self.room.host_id == self.member.id)
            if not is_host:
                await self.send(
                    text_data=json.dumps(
                        {"type": "room.error", "error": "Host permissions required."}
                    )
                )
                return

            action = data.get("action")
            target_id = str(data.get("target_id") or "")
            if action in ("mute_audio", "disable_video", "kick") and target_id in peers:
                target = peers[target_id]
                await self.channel_layer.send(
                    target["channel_name"],
                    {
                        "type": "room.direct",
                        "payload": {
                            "type": "host.command",
                            "action": action,
                            "by": self.member.display_name,
                        },
                    },
                )
            elif action in ("lock", "unlock"):
                locked = action == "lock"
                await _update_room_lock_or_status(self.room_id, is_locked=locked)
                await self.channel_layer.group_send(
                    self.group_name,
                    {
                        "type": "room.broadcast",
                        "sender_channel": None,
                        "payload": {"type": "room.lock_changed", "is_locked": locked},
                    },
                )
            elif action == "end_room":
                await _update_room_lock_or_status(self.room_id, is_active=False)
                await self.channel_layer.group_send(
                    self.group_name,
                    {
                        "type": "room.broadcast",
                        "sender_channel": None,
                        "payload": {"type": "room.ended", "by": self.member.display_name},
                    },
                )

    async def room_direct(self, event):
        await self.send(text_data=json.dumps(event["payload"]))

    async def room_broadcast(self, event):
        if event.get("sender_channel") == self.channel_name:
            return
        await self.send(text_data=json.dumps(event["payload"]))

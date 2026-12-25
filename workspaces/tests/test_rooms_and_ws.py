import json
import jwt
import pytest
from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.test import Client

from keyspace_project.asgi import application
from workspaces.models import TextDocument, Workspace, WorkspaceMember


@pytest.mark.django_db
def test_room_creation_and_livekit_token(settings):
    settings.LIVEKIT_URL = "wss://livekit.example.com"
    settings.LIVEKIT_API_KEY = "devkey"
    settings.LIVEKIT_API_SECRET = "super-secret-livekit-signing-key-32bytes"

    client = Client()
    ws_id = client.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "av-room", "display_name": "Host"}),
        content_type="application/json",
    ).json()["workspace"]["id"]

    room_resp = client.post(
        f"/api/workspaces/{ws_id}/rooms/",
        data=json.dumps({"room_name": "Standup", "mode": "audio"}),
        content_type="application/json",
    )
    assert room_resp.status_code == 201
    room_id = room_resp.json()["room"]["id"]

    token_resp = client.post(f"/api/workspaces/{ws_id}/rooms/{room_id}/token/")
    assert token_resp.status_code == 200
    data = token_resp.json()
    assert data["provider"] == "livekit"
    assert data["is_host"] is True
    decoded = jwt.decode(
        data["livekit"]["token"],
        settings.LIVEKIT_API_SECRET,
        algorithms=["HS256"],
    )
    assert decoded["video"]["roomJoin"] is True
    assert decoded["video"]["roomAdmin"] is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_websocket_text_sync_and_room_signaling():
    def setup_ws():
        ws = Workspace.objects.create(key="ws-live", title="WS Live")
        owner = WorkspaceMember.objects.create(
            workspace=ws,
            display_name="Owner",
            role=WorkspaceMember.ROLE_OWNER,
            status=WorkspaceMember.STATUS_APPROVED,
        )
        guest = WorkspaceMember.objects.create(
            workspace=ws,
            display_name="Guest",
            role=WorkspaceMember.ROLE_GUEST,
            status=WorkspaceMember.STATUS_APPROVED,
        )
        doc = TextDocument.objects.create(workspace=ws, title="Pad", content="Init")
        room = ws.rooms.create(room_name="Call", host=owner)
        return ws, owner, guest, doc, room

    ws, owner, guest, doc, room = await sync_to_async(setup_ws)()

    origin_headers = [(b"origin", b"http://localhost:8000")]

    # Unauthorized WS connection rejected
    bad_comm = WebsocketCommunicator(
        application, f"/ws/workspace/{ws.id}/", headers=origin_headers
    )
    connected, _ = await bad_comm.connect()
    assert connected is False

    # Owner & Guest connect to WorkspaceConsumer
    c1 = WebsocketCommunicator(
        application,
        f"/ws/workspace/{ws.id}/?member_token={owner.member_token}",
        headers=origin_headers,
    )
    c2 = WebsocketCommunicator(
        application,
        f"/ws/workspace/{ws.id}/?member_token={guest.member_token}",
        headers=origin_headers,
    )
    assert (await c1.connect())[0] is True
    assert (await c2.connect())[0] is True

    # Drain initial presence messages
    msg1 = await c1.receive_json_from()
    assert msg1["type"] == "presence.update"

    # Owner sends doc.sync -> persisted in DB & broadcast to Guest
    await c1.send_json_to(
        {"type": "doc.sync", "doc_id": str(doc.id), "content": "Real-time edit!", "version": 1}
    )

    received_update = False
    for _ in range(5):
        evt = await c2.receive_json_from()
        if evt["type"] == "doc.update":
            assert evt["content"] == "Real-time edit!"
            assert evt["sender_name"] == "Owner"
            received_update = True
            break
    assert received_update is True

    updated_doc = await sync_to_async(TextDocument.objects.get)(id=doc.id)
    assert updated_doc.content == "Real-time edit!"

    await c1.disconnect()
    await c2.disconnect()

    # RoomConsumer signaling & host control
    r1 = WebsocketCommunicator(
        application,
        f"/ws/room/{ws.id}/{room.id}/?member_token={owner.member_token}",
        headers=origin_headers,
    )
    r2 = WebsocketCommunicator(
        application,
        f"/ws/room/{ws.id}/{room.id}/?member_token={guest.member_token}",
        headers=origin_headers,
    )
    assert (await r1.connect())[0] is True
    joined_owner = await r1.receive_json_from()
    assert joined_owner["type"] == "room.joined"
    assert joined_owner["is_host"] is True

    assert (await r2.connect())[0] is True
    joined_guest = await r2.receive_json_from()
    assert joined_guest["type"] == "room.joined"
    assert len(joined_guest["peers"]) == 1

    # WebRTC offer forwarded directly from Guest to Owner
    await r2.send_json_to(
        {"type": "webrtc.offer", "target_id": str(owner.id), "sdp": {"type": "offer", "sdp": "v=0"}}
    )
    got_offer = False
    for _ in range(4):
        ev = await r1.receive_json_from()
        if ev["type"] == "webrtc.offer":
            assert ev["from_id"] == str(guest.id)
            got_offer = True
            break
    assert got_offer is True

    # Host mutes Guest
    await r1.send_json_to(
        {"type": "host.action", "action": "mute_audio", "target_id": str(guest.id)}
    )
    cmd = await r2.receive_json_from()
    assert cmd["type"] == "host.command"
    assert cmd["action"] == "mute_audio"

    await r1.disconnect()
    await r2.disconnect()


@pytest.mark.django_db
def test_multi_room_creation_and_two_person_http_signaling():
    owner = Client()
    ws_id = owner.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "multi-room-test", "display_name": "Alice"}),
        content_type="application/json",
    ).json()["workspace"]["id"]

    # Create multiple rooms
    r_a = owner.post(
        f"/api/workspaces/{ws_id}/rooms/",
        data=json.dumps({"room_name": "Design Sync", "mode": "video"}),
        content_type="application/json",
    )
    r_b = owner.post(
        f"/api/workspaces/{ws_id}/rooms/",
        data=json.dumps({"room_name": "Audio Lounge", "mode": "audio"}),
        content_type="application/json",
    )
    assert r_a.status_code == 201
    assert r_b.status_code == 201
    rooms_list = owner.get(f"/api/workspaces/{ws_id}/rooms/").json()["rooms"]
    assert len(rooms_list) == 3  # Main Room + 2 created rooms
    room_id = r_a.json()["room"]["id"]

    # Second person joins same workspace using the workspace key
    guest = Client()
    join_ws = guest.post(
        "/api/workspaces/join/",
        data=json.dumps({"key": "multi-room-test", "display_name": "Bob"}),
        content_type="application/json",
    )
    assert join_ws.status_code == 200
    bob_id = join_ws.json()["member"]["id"]

    # Alice joins room
    j1 = owner.post(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/join/",
        data=json.dumps({"mode": "video", "audio_enabled": True, "video_enabled": True}),
        content_type="application/json",
    )
    assert j1.status_code == 200
    alice_id = j1.json()["self_id"]
    alice_cursor = j1.json()["last_signal_id"]

    # Bob joins same room and immediately sees Alice in peers
    j2 = guest.post(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/join/",
        data=json.dumps({"mode": "video", "audio_enabled": True, "video_enabled": True}),
        content_type="application/json",
    )
    assert j2.status_code == 200
    assert len(j2.json()["peers"]) == 1
    assert j2.json()["peers"][0]["id"] == alice_id
    bob_cursor = j2.json()["last_signal_id"]

    # Alice polls and gets room.peer_joined for Bob
    p1 = owner.get(f"/api/workspaces/{ws_id}/rooms/{room_id}/poll/?after_id={alice_cursor}").json()
    assert any(e["type"] == "room.peer_joined" and e["peer"]["id"] == bob_id for e in p1["events"])
    alice_cursor = p1["last_signal_id"]

    # Alice sends WebRTC offer to Bob -> Bob receives via poll
    sig = owner.post(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/signal/",
        data=json.dumps(
            {"type": "webrtc.offer", "target_id": bob_id, "sdp": {"type": "offer", "sdp": "v=0"}}
        ),
        content_type="application/json",
    )
    assert sig.status_code == 200

    p2 = guest.get(f"/api/workspaces/{ws_id}/rooms/{room_id}/poll/?after_id={bob_cursor}").json()
    assert any(e["type"] == "webrtc.offer" and e["from_id"] == alice_id for e in p2["events"])
    bob_cursor = p2["last_signal_id"]

    # Alice raises hand and sends an emoji reaction -> Bob receives both
    assert (
        owner.post(
            f"/api/workspaces/{ws_id}/rooms/{room_id}/signal/",
            data=json.dumps({"type": "media.state", "hand_raised": True}),
            content_type="application/json",
        ).status_code
        == 200
    )
    assert (
        owner.post(
            f"/api/workspaces/{ws_id}/rooms/{room_id}/signal/",
            data=json.dumps({"type": "room.reaction", "emoji": "🔥"}),
            content_type="application/json",
        ).status_code
        == 200
    )
    p2_extra = guest.get(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/poll/?after_id={bob_cursor}"
    ).json()
    assert any(
        e["type"] == "room.peer_state" and e["peer"]["hand_raised"] is True
        for e in p2_extra["events"]
    )
    assert any(
        e["type"] == "room.reaction" and e["emoji"] == "🔥" for e in p2_extra["events"]
    )

    # Room-only chat stays separate from Key Chat
    assert (
        owner.post(
            f"/api/workspaces/{ws_id}/rooms/{room_id}/signal/",
            data=json.dumps({"type": "room.chat", "text": "Can you hear me?"}),
            content_type="application/json",
        ).status_code
        == 200
    )
    p2_chat = guest.get(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/poll/?after_id={p2_extra['last_signal_id']}"
    ).json()
    assert any(
        e["type"] == "room.chat" and e["text"] == "Can you hear me?" for e in p2_chat["events"]
    )
    assert len(owner.get(f"/api/workspaces/{ws_id}/chat/").json()["messages"]) == 0

    # Bob leaves room -> Alice sees peer_left
    assert guest.post(f"/api/workspaces/{ws_id}/rooms/{room_id}/leave/").status_code == 200
    p1_after = owner.get(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/poll/?after_id={alice_cursor}"
    ).json()
    assert any(e["type"] == "room.peer_left" and e["peer_id"] == bob_id for e in p1_after["events"])


@pytest.mark.django_db
def test_cloudflare_realtimekit_meeting_tokens_heartbeat_and_permissions(settings, monkeypatch):
    import io
    import urllib.request
    from workspaces.models import RoomSignal, VideoRoom

    settings.CLOUDFLARE_ACCOUNT_ID = "cf-acct-123"
    settings.CLOUDFLARE_API_TOKEN = "cf-super-secret-token"
    settings.CLOUDFLARE_REALTIMEKIT_APP_ID = "cf-app-456"
    settings.CLOUDFLARE_REALTIMEKIT_HOST_PRESET = "group_call_host"
    settings.CLOUDFLARE_REALTIMEKIT_PARTICIPANT_PRESET = "group_call_participant"

    calls = []

    class FakeResp:
        def __init__(self, body_dict):
            self._raw = json.dumps(body_dict).encode("utf-8")

        def read(self):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=10.0):
        assert req.get_header("Authorization") == "Bearer cf-super-secret-token"
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        calls.append((req.full_url, body))
        if req.full_url.endswith("/meetings"):
            return FakeResp({"success": True, "result": {"id": "cf-meet-999", "title": body["title"]}})
        if req.full_url.endswith("/participants"):
            preset = body["preset_name"]
            return FakeResp(
                {
                    "success": True,
                    "data": {
                        "id": f"part-{body['custom_participant_id']}",
                        "preset_name": preset,
                        "token": f"jwt-for-{preset}-{body['custom_participant_id']}",
                    },
                }
            )
        raise AssertionError(f"Unexpected Cloudflare URL: {req.full_url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    owner = Client()
    ws_id = owner.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "cf-rtk-room", "display_name": "HostAlice"}),
        content_type="application/json",
    ).json()["workspace"]["id"]
    room_id = owner.get(f"/api/workspaces/{ws_id}/rooms/").json()["rooms"][0]["id"]

    guest = Client()
    guest.post(
        "/api/workspaces/join/",
        data=json.dumps({"key": "cf-rtk-room", "display_name": "GuestBob"}),
        content_type="application/json",
    )

    # Host joins -> creates CF meeting once, mints host preset token, skips legacy RoomSignal rows
    j_host = owner.post(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/join/",
        data=json.dumps({"mode": "video"}),
        content_type="application/json",
    )
    assert j_host.status_code == 200
    host_data = j_host.json()
    assert host_data["provider"] == "cloudflare-realtimekit"
    assert host_data["is_host"] is True
    assert host_data["realtimekit"]["meeting_id"] == "cf-meet-999"
    assert host_data["realtimekit"]["preset_name"] == "group_call_host"
    assert host_data["realtimekit"]["auth_token"].startswith("jwt-for-group_call_host-")
    assert "cf-super-secret-token" not in j_host.content.decode("utf-8")
    assert RoomSignal.objects.filter(room_id=room_id).count() == 0

    room_obj = VideoRoom.objects.get(id=room_id)
    assert room_obj.cloudflare_meeting_id == "cf-meet-999"

    # Guest joins -> reuses persisted cf-meet-999 (does NOT call /meetings again), mints participant preset
    j_guest = guest.post(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/join/",
        data=json.dumps({"mode": "audio"}),
        content_type="application/json",
    )
    assert j_guest.status_code == 200
    guest_data = j_guest.json()
    assert guest_data["provider"] == "cloudflare-realtimekit"
    assert guest_data["is_host"] is False
    assert guest_data["realtimekit"]["meeting_id"] == "cf-meet-999"
    assert guest_data["realtimekit"]["preset_name"] == "group_call_participant"
    assert sum(1 for url, _ in calls if url.endswith("/meetings")) == 1
    assert sum(1 for url, _ in calls if url.endswith("/participants")) == 2

    # Heartbeat reports 2 active participants and room lock updates
    hb = guest.post(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/heartbeat/",
        data=json.dumps({"mode": "audio"}),
        content_type="application/json",
    )
    assert hb.status_code == 200
    assert hb.json()["room"]["participant_count"] == 2

    # Lock room -> unjoined user blocked (403); unauthenticated user blocked (401)
    assert owner.patch(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/",
        data=json.dumps({"is_locked": True}),
        content_type="application/json",
    ).status_code == 200
    assert guest.post(f"/api/workspaces/{ws_id}/rooms/{room_id}/heartbeat/").json()["is_locked"] is True
    assert guest.post(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/join/",
        data=json.dumps({"mode": "video"}),
        content_type="application/json",
    ).status_code == 403
    assert Client().post(f"/api/workspaces/{ws_id}/rooms/{room_id}/token/").status_code == 401


@pytest.mark.django_db
def test_cloudflare_realtimekit_recreates_expired_meeting_on_404(settings, monkeypatch):
    import io
    import urllib.error
    import urllib.request
    from workspaces.models import VideoRoom

    settings.CLOUDFLARE_ACCOUNT_ID = "cf-acct-123"
    settings.CLOUDFLARE_API_TOKEN = "cf-secret-xyz"
    settings.CLOUDFLARE_REALTIMEKIT_APP_ID = "cf-app-456"

    seen_meetings = []

    class FakeResp:
        def __init__(self, payload):
            self._raw = json.dumps(payload).encode("utf-8")

        def read(self):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=10.0):
        if "/meetings/stale-meeting-id/participants" in req.full_url:
            raise urllib.error.HTTPError(
                req.full_url,
                404,
                "Not Found",
                {},
                io.BytesIO(b'{"success": false, "errors": [{"message": "Meeting not found"}]}'),
            )
        if req.full_url.endswith("/meetings"):
            seen_meetings.append("cf-fresh-meeting-1")
            return FakeResp({"success": True, "result": {"id": "cf-fresh-meeting-1"}})
        if "/meetings/cf-fresh-meeting-1/participants" in req.full_url:
            return FakeResp({"success": True, "result": {"id": "p-new", "token": "fresh-jwt-token"}})
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    owner = Client()
    ws_id = owner.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "cf-heal-room", "display_name": "Alice"}),
        content_type="application/json",
    ).json()["workspace"]["id"]
    room_id = owner.get(f"/api/workspaces/{ws_id}/rooms/").json()["rooms"][0]["id"]
    VideoRoom.objects.filter(id=room_id).update(cloudflare_meeting_id="stale-meeting-id")

    resp = owner.post(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/join/",
        data=json.dumps({"mode": "video"}),
        content_type="application/json",
    )
    assert resp.status_code == 200
    assert resp.json()["realtimekit"]["meeting_id"] == "cf-fresh-meeting-1"
    assert resp.json()["realtimekit"]["auth_token"] == "fresh-jwt-token"
    assert VideoRoom.objects.get(id=room_id).cloudflare_meeting_id == "cf-fresh-meeting-1"
    assert seen_meetings == ["cf-fresh-meeting-1"]


@pytest.mark.django_db
def test_livekit_join_token_priority_and_host_moderation(settings, monkeypatch):
    import urllib.request
    from workspaces.models import RoomParticipant, RoomSignal, VideoRoom

    settings.LIVEKIT_URL = "wss://keyspace-test.livekit.cloud"
    settings.LIVEKIT_API_KEY = "lk-test-key"
    settings.LIVEKIT_API_SECRET = "lk-test-secret-key-minimum-32-bytes-123"
    # Even if CF creds are also set, LiveKit Cloud takes priority cleanly
    settings.CLOUDFLARE_ACCOUNT_ID = "cf-acct"
    settings.CLOUDFLARE_API_TOKEN = "cf-tok"
    settings.CLOUDFLARE_REALTIMEKIT_APP_ID = "cf-app"

    twirp_calls = []

    class FakeResp:
        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=8.0):
        auth = req.get_header("Authorization") or ""
        assert auth.startswith("Bearer ")
        admin_jwt = auth.split(" ", 1)[1]
        decoded = jwt.decode(admin_jwt, settings.LIVEKIT_API_SECRET, algorithms=["HS256"])
        assert decoded["video"]["roomAdmin"] is True
        body = json.loads(req.data.decode("utf-8"))
        twirp_calls.append((req.full_url, body))
        return FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    owner = Client()
    ws_id = owner.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "lk-room-space", "display_name": "HostAlice"}),
        content_type="application/json",
    ).json()["workspace"]["id"]
    room_id = owner.get(f"/api/workspaces/{ws_id}/rooms/").json()["rooms"][0]["id"]

    guest = Client()
    guest_join = guest.post(
        "/api/workspaces/join/",
        data=json.dumps({"key": "lk-room-space", "display_name": "GuestBob"}),
        content_type="application/json",
    ).json()
    guest_id = guest_join["member"]["id"]

    # Host joins -> provider=livekit, roomAdmin=True, no legacy RoomSignal pollution
    j1 = owner.post(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/join/",
        data=json.dumps({"mode": "video"}),
        content_type="application/json",
    )
    assert j1.status_code == 200
    d1 = j1.json()
    assert d1["provider"] == "livekit"
    assert d1["livekit"]["url"] == "wss://keyspace-test.livekit.cloud"
    assert "lk-test-secret" not in j1.content.decode("utf-8")
    host_claims = jwt.decode(d1["livekit"]["token"], settings.LIVEKIT_API_SECRET, algorithms=["HS256"])
    assert host_claims["video"]["roomAdmin"] is True
    assert host_claims["video"]["roomJoin"] is True
    assert RoomSignal.objects.filter(room_id=room_id).count() == 0

    # Guest joins audio-only -> roomAdmin=False
    j2 = guest.post(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/join/",
        data=json.dumps({"mode": "audio"}),
        content_type="application/json",
    )
    assert j2.status_code == 200
    d2 = j2.json()
    assert d2["provider"] == "livekit"
    guest_claims = jwt.decode(d2["livekit"]["token"], settings.LIVEKIT_API_SECRET, algorithms=["HS256"])
    assert guest_claims["video"]["roomAdmin"] is False
    assert guest_claims["sub"] == guest_id

    # Guest cannot invoke /moderate/ (403)
    assert (
        guest.post(
            f"/api/workspaces/{ws_id}/rooms/{room_id}/moderate/",
            data=json.dumps({"action": "kick", "target_id": d1["self_id"]}),
            content_type="application/json",
        ).status_code
        == 403
    )

    # Host mutes guest's audio track and kicks guest via LiveKit RoomService Twirp
    m_mute = owner.post(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/moderate/",
        data=json.dumps({"action": "mute_audio", "target_id": guest_id, "track_sid": "TR_AU_1"}),
        content_type="application/json",
    )
    assert m_mute.status_code == 200

    m_kick = owner.post(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/moderate/",
        data=json.dumps({"action": "kick", "target_id": guest_id}),
        content_type="application/json",
    )
    assert m_kick.status_code == 200
    assert not RoomParticipant.objects.filter(room_id=room_id, member_id=guest_id).exists()

    # Host ends meeting -> DeleteRoom called & room deactivated
    m_end = owner.post(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/moderate/",
        data=json.dumps({"action": "end_room"}),
        content_type="application/json",
    )
    assert m_end.status_code == 200
    assert VideoRoom.objects.get(id=room_id).is_active is False
    assert twirp_calls[0][0] == "https://keyspace-test.livekit.cloud/twirp/livekit.RoomService/MutePublishedTrack"
    assert twirp_calls[0][1]["track_sid"] == "TR_AU_1"
    assert twirp_calls[1][0] == "https://keyspace-test.livekit.cloud/twirp/livekit.RoomService/RemoveParticipant"
    assert twirp_calls[1][1]["identity"] == guest_id
    assert twirp_calls[2][0] == "https://keyspace-test.livekit.cloud/twirp/livekit.RoomService/DeleteRoom"

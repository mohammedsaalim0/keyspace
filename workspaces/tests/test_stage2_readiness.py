import asyncio
import hashlib
import json
import shutil
import socket
import struct
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import OperationalError
from django.test import Client

from keyspace_project.asgi import application
from workspaces.models import (
    AccessInvitation,
    ChatChannel,
    ChatMessage,
    DocumentRevision,
    Folder,
    TextDocument,
    UploadedFile,
    VideoRoom,
    Workspace,
    WorkspaceMember,
)
from workspaces.views import _broadcast_workspace


def _start_mock_clamd(eicar_bytes: bytes):
    """Spin up a minimal in-process clamd TCP INSTREAM/PING server on an ephemeral port."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    srv.settimeout(0.2)
    stop_evt = threading.Event()
    port = srv.getsockname()[1]

    def handle_conn(conn: socket.socket):
        try:
            conn.settimeout(2.0)
            buf = b""
            # Read command prefix up to null/newline
            while b"\x00" not in buf and b"\n" not in buf:
                chunk = conn.recv(1024)
                if not chunk:
                    return
                buf += chunk

            sep = b"\x00" if b"\x00" in buf else b"\n"
            cmd, rest = buf.split(sep, 1)
            cmd_str = cmd.decode("ascii", errors="ignore").strip()
            if cmd_str == "zPING":
                conn.sendall(b"PONG\x00")
                return
            if cmd_str == "zINSTREAM":
                data = bytearray()
                stream_buf = bytearray(rest)
                while True:
                    while len(stream_buf) < 4:
                        more = conn.recv(4096)
                        if not more:
                            break
                        stream_buf.extend(more)
                    if len(stream_buf) < 4:
                        break
                    (chunk_len,) = struct.unpack("!I", stream_buf[:4])
                    del stream_buf[:4]
                    if chunk_len == 0:
                        break
                    while len(stream_buf) < chunk_len:
                        more = conn.recv(4096)
                        if not more:
                            break
                        stream_buf.extend(more)
                    data.extend(stream_buf[:chunk_len])
                    del stream_buf[:chunk_len]

                if eicar_bytes in bytes(data):
                    conn.sendall(b"stream: Win.Test.EICAR_HDB-1 FOUND\x00")
                else:
                    conn.sendall(b"stream: OK\x00")
        finally:
            conn.close()

    def serve():
        while not stop_evt.is_set():
            try:
                conn, _ = srv.accept()
                threading.Thread(target=handle_conn, args=(conn,), daemon=True).start()
            except socket.timeout:
                continue
            except OSError:
                break

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return port, stop_evt, srv


@pytest.mark.django_db
def test_clamav_scanning_blocks_eicar_allows_clean_and_handles_outage(settings):
    # Standard EICAR test signature split so static AV doesn't flag source repo
    eicar = (
        b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$"
        b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
    )
    port, stop_evt, srv = _start_mock_clamd(eicar)
    settings.CLAMAV_ENABLED = True
    settings.CLAMAV_HOST = "127.0.0.1"
    settings.CLAMAV_PORT = port
    settings.CLAMAV_FAIL_CLOSED = True

    try:
        client = Client()
        ws_id = client.post(
            "/api/workspaces/create/",
            data=json.dumps({"key": "clam-box", "display_name": "Owner"}),
            content_type="application/json",
        ).json()["workspace"]["id"]

        # Readiness reports clamd ok
        ready = client.get("/health/ready/")
        assert ready.status_code == 200
        assert ready.json()["checks"]["clamav"] == "ok"

        # Clean upload passes
        ok_resp = client.post(
            f"/api/workspaces/{ws_id}/files/upload/",
            data={"files": [SimpleUploadedFile("clean.txt", b"safe content", content_type="text/plain")]},
        )
        assert ok_resp.status_code == 201
        assert UploadedFile.objects.filter(workspace_id=ws_id).count() == 1

        # Infected file upload rejected with 422 and never stored
        bad_resp = client.post(
            f"/api/workspaces/{ws_id}/files/upload/",
            data={"files": [SimpleUploadedFile("eicar.txt", eicar, content_type="text/plain")]},
        )
        assert bad_resp.status_code == 422
        assert UploadedFile.objects.filter(workspace_id=ws_id).count() == 1

        # Infected voice-note rejected before DB record creation
        bad_voice = client.post(
            f"/api/workspaces/{ws_id}/chat/",
            data={"audio": SimpleUploadedFile("bad.webm", eicar, content_type="audio/webm"), "duration_ms": "1200"},
        )
        assert bad_voice.status_code == 422
        assert ChatMessage.objects.filter(workspace_id=ws_id, msg_type=ChatMessage.TYPE_AUDIO).count() == 0
    finally:
        stop_evt.set()
        srv.close()

    # Scanner offline + fail-closed -> 503 block & degraded readiness
    offline_resp = client.post(
        f"/api/workspaces/{ws_id}/files/upload/",
        data={"files": [SimpleUploadedFile("pending.txt", b"data", content_type="text/plain")]},
    )
    assert offline_resp.status_code == 503
    ready_down = client.get("/health/ready/")
    assert ready_down.status_code == 503
    assert "clamd_error" in ready_down.json()["checks"]["clamav"]

    # Fail-open mode degrades safely when configured
    settings.CLAMAV_FAIL_CLOSED = False
    fail_open_resp = client.post(
        f"/api/workspaces/{ws_id}/files/upload/",
        data={"files": [SimpleUploadedFile("fallback.txt", b"data", content_type="text/plain")]},
    )
    assert fail_open_resp.status_code == 201


@pytest.mark.django_db
def test_comprehensive_workspace_isolation_and_idor():
    owner_a = Client()
    res_a = owner_a.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "tenant-alpha", "display_name": "Alice"}),
        content_type="application/json",
    ).json()
    ws_a = res_a["workspace"]["id"]
    room_a = res_a["default_room_id"]
    doc_a = owner_a.get(f"/api/workspaces/{ws_a}/documents/").json()["documents"][0]["id"]
    rev_a = str(DocumentRevision.objects.filter(document_id=doc_a).first().id)
    folder_a = owner_a.post(
        f"/api/workspaces/{ws_a}/folders/",
        data=json.dumps({"name": "PrivateA"}),
        content_type="application/json",
    ).json()["folder"]["id"]
    file_a = owner_a.post(
        f"/api/workspaces/{ws_a}/files/upload/",
        data={"files": [SimpleUploadedFile("secretA.txt", b"alpha-only", content_type="text/plain")]},
    ).json()["uploaded"][0]["id"]
    ch_a = owner_a.post(
        f"/api/workspaces/{ws_a}/chat/channels/",
        data=json.dumps({"name": "AlphaChan"}),
        content_type="application/json",
    ).json()["channel"]["id"]
    msg_a = owner_a.post(
        f"/api/workspaces/{ws_a}/chat/",
        data=json.dumps({"channel_id": ch_a, "text": "Alpha secret"}),
        content_type="application/json",
    ).json()["message"]["id"]
    inv_a = owner_a.post(
        f"/api/workspaces/{ws_a}/invitations/",
        data=json.dumps({"label": "InvA"}),
        content_type="application/json",
    ).json()["invitation"]["id"]
    member_a = res_a["member"]["id"]

    # Tenant B (authenticated owner of Workspace B) tries to reach Tenant A resources
    owner_b = Client()
    res_b = owner_b.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "tenant-bravo", "display_name": "Bob"}),
        content_type="application/json",
    ).json()
    ws_b = res_b["workspace"]["id"]
    room_b = res_b["default_room_id"]

    # 1. Direct URL cross-workspace requests -> all 401
    for path in (
        f"/api/workspaces/{ws_a}/",
        f"/api/workspaces/{ws_a}/documents/",
        f"/api/workspaces/{ws_a}/documents/{doc_a}/",
        f"/api/workspaces/{ws_a}/files/",
        f"/api/workspaces/{ws_a}/files/{file_a}/download/",
        f"/api/workspaces/{ws_a}/folders/{folder_a}/zip/",
        f"/api/workspaces/{ws_a}/chat/",
        f"/api/workspaces/{ws_a}/rooms/",
        f"/api/workspaces/{ws_a}/qr/",
    ):
        assert owner_b.get(path).status_code == 401

    # 2. Cross-tenant IDOR parameter injection under ws_b URLs -> never touch ws_a objects
    assert owner_b.get(f"/api/workspaces/{ws_b}/documents/{doc_a}/").status_code == 404
    assert owner_b.put(
        f"/api/workspaces/{ws_b}/documents/{doc_a}/",
        data=json.dumps({"content": "pwned"}),
        content_type="application/json",
    ).status_code == 404
    assert owner_b.post(
        f"/api/workspaces/{ws_b}/documents/{doc_a}/restore/",
        data=json.dumps({"revision_id": rev_a}),
        content_type="application/json",
    ).status_code == 404
    assert owner_b.get(f"/api/workspaces/{ws_b}/files/{file_a}/download/").status_code == 404
    assert owner_b.get(f"/api/workspaces/{ws_b}/files/?folder_id={folder_a}").status_code == 404
    assert owner_b.post(
        f"/api/workspaces/{ws_b}/files/upload/",
        data={"folder_id": folder_a, "files": [SimpleUploadedFile("x.txt", b"x")]},
    ).status_code == 404
    assert owner_b.post(
        f"/api/workspaces/{ws_b}/folders/",
        data=json.dumps({"name": "Sub", "parent_id": folder_a}),
        content_type="application/json",
    ).status_code == 404
    assert owner_b.delete(f"/api/workspaces/{ws_b}/chat/{msg_a}/").status_code == 404
    assert owner_b.delete(f"/api/workspaces/{ws_b}/chat/channels/{ch_a}/").status_code == 404
    assert owner_b.delete(f"/api/workspaces/{ws_b}/invitations/{inv_a}/").status_code == 404
    assert owner_b.post(
        f"/api/workspaces/{ws_b}/rooms/{room_a}/token/",
    ).status_code == 404
    assert owner_b.post(
        f"/api/workspaces/{ws_b}/rooms/{room_b}/moderate/",
        data=json.dumps({"action": "kick", "target_id": member_a}),
        content_type="application/json",
    ).status_code == 404

    # Posting under ws_b with ws_a channel_id/reply_to_id must ignore foreign IDs (zero cross-link)
    cross_chat = owner_b.post(
        f"/api/workspaces/{ws_b}/chat/",
        data=json.dumps({"channel_id": ch_a, "reply_to_id": msg_a, "text": "Isolated"}),
        content_type="application/json",
    )
    assert cross_chat.status_code == 201
    assert cross_chat.json()["message"]["reply_to"] is None
    assert cross_chat.json()["message"]["channel_id"] != ch_a

    # 3. Malformed UUID fuzzing must return 400/404, NEVER 500
    assert owner_b.get(f"/api/workspaces/{ws_b}/files/?folder_id=not-a-uuid").status_code == 404
    assert owner_b.post(
        f"/api/workspaces/{ws_b}/folders/",
        data=json.dumps({"name": "F", "parent_id": "not-a-uuid"}),
        content_type="application/json",
    ).status_code == 400
    assert owner_b.post(
        f"/api/workspaces/{ws_b}/rooms/{room_b}/moderate/",
        data=json.dumps({"action": "kick", "target_id": "bad-uuid"}),
        content_type="application/json",
    ).status_code == 404
    assert owner_b.post(
        f"/api/workspaces/{ws_b}/chat/",
        data=json.dumps({"channel_id": "bad-uuid", "reply_to_id": "bad-uuid", "text": "Safe"}),
        content_type="application/json",
    ).status_code == 201


@pytest.mark.django_db
def test_redis_and_postgres_failure_recovery():
    owner = Client()
    ws_id = owner.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "resilient-ws", "display_name": "Owner", "password": "pw"}),
        content_type="application/json",
    ).json()["workspace"]["id"]

    # Simulate total Redis cache & channel-layer failure during live traffic
    with (
        patch("django.core.cache.backends.locmem.LocMemCache.add", side_effect=ConnectionError("redis down")),
        patch("django.core.cache.backends.locmem.LocMemCache.get", side_effect=ConnectionError("redis down")),
        patch("django.core.cache.backends.locmem.LocMemCache.set", side_effect=ConnectionError("redis down")),
        patch("workspaces.views.get_channel_layer", side_effect=RuntimeError("channel down")),
    ):
        # Chat, doc edits, and workspace listing continue working (degrading to HTTP sync)
        chat_res = owner.post(
            f"/api/workspaces/{ws_id}/chat/",
            data=json.dumps({"text": "Message during Redis blip"}),
            content_type="application/json",
        )
        assert chat_res.status_code == 201
        assert owner.get(f"/api/workspaces/{ws_id}/").status_code == 200

        # Brute-force protection STILL locks out using emergency process-local fallback
        anon = Client()
        statuses = [
            anon.post(
                "/api/workspaces/join/",
                data=json.dumps({"key": "resilient-ws", "display_name": "Atk", "password": "bad"}),
                content_type="application/json",
            ).status_code
            for _ in range(9)
        ]
        assert 429 in statuses

        # Readiness endpoint accurately flags cache unhealthy (503) while /health/ stays 200
        assert owner.get("/health/").status_code == 200
        ready_bad = owner.get("/health/ready/")
        assert ready_bad.status_code == 503

    # Clear local emergency lockout state after simulated test
    from workspaces.security import clear_password_failures

    clear_password_failures(ws_id, "127.0.0.1")

    # Simulate temporary DB connection outage on /health/ready/ -> 503 -> automatic recovery
    with patch("workspaces.views.connection.cursor", side_effect=OperationalError("pg restarting")):
        db_bad = owner.get("/health/ready/")
        assert db_bad.status_code == 503
        assert "OperationalError" in db_bad.json()["checks"]["database"]

    assert owner.get("/health/ready/").status_code == 200


@pytest.mark.django_db
def test_backup_and_restore_end_to_end(settings, tmp_path):
    client = Client()
    ws_id = client.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "restore-ws", "display_name": "Owner"}),
        content_type="application/json",
    ).json()["workspace"]["id"]
    doc_id = client.get(f"/api/workspaces/{ws_id}/documents/").json()["documents"][0]["id"]
    client.put(
        f"/api/workspaces/{ws_id}/documents/{doc_id}/",
        data=json.dumps({"content": "Important backed-up content"}),
        content_type="application/json",
    )
    payload_bytes = b"binary-restore-payload-123456"
    expected_sha = hashlib.sha256(payload_bytes).hexdigest()
    up = client.post(
        f"/api/workspaces/{ws_id}/files/upload/",
        data={"files": [SimpleUploadedFile("report.bin", payload_bytes)]},
    )
    assert up.status_code == 201
    file_id = up.json()["uploaded"][0]["id"]

    backup_root = tmp_path / "backups"
    call_command("backup_keyspace", output_dir=str(backup_root), keep_last=2)
    snap_dir = next(backup_root.glob("keyspace-*"))

    # Wipe DB rows & private media completely
    Workspace.objects.all().delete()
    shutil.rmtree(settings.PRIVATE_MEDIA_ROOT, ignore_errors=True)
    assert Workspace.objects.count() == 0
    assert UploadedFile.objects.count() == 0

    # Restore from snapshot & verify DB + file SHA-256 + HTTP download integrity
    call_command("restore_keyspace", str(snap_dir))
    assert Workspace.objects.filter(id=ws_id).exists()
    assert TextDocument.objects.get(id=doc_id).content == "Important backed-up content"
    restored_uf = UploadedFile.objects.get(id=file_id)
    assert restored_uf.sha256 == expected_sha

    dl = client.get(f"/api/workspaces/{ws_id}/files/{file_id}/download/")
    assert dl.status_code == 200
    assert b"".join(dl.streaming_content) == payload_bytes


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_websocket_multi_workspace_isolation_reconnection_and_burst_delivery():
    def setup():
        workspaces = []
        for idx in range(4):
            ws = Workspace.objects.create(key=f"ws-burst-{idx}", title=f"Burst {idx}")
            doc = TextDocument.objects.create(workspace=ws, title="Pad", content=f"Init {idx}")
            members = [
                WorkspaceMember.objects.create(
                    workspace=ws,
                    display_name=f"M{idx}-{m}",
                    role=WorkspaceMember.ROLE_OWNER if m == 0 else WorkspaceMember.ROLE_MEMBER,
                    status=WorkspaceMember.STATUS_APPROVED,
                )
                for m in range(4)
            ]
            workspaces.append((ws, doc, members))
        return workspaces

    workspaces = await sync_to_async(setup)()
    headers = [(b"origin", b"http://localhost:8000")]
    comms = []  # (ws_idx, member, doc, comm)

    try:
        for ws_idx, (ws, doc, members) in enumerate(workspaces):
            for member in members:
                c = WebsocketCommunicator(
                    application,
                    f"/ws/workspace/{ws.id}/?member_token={member.member_token}",
                    headers=headers,
                )
                ok, _ = await c.connect()
                assert ok is True
                comms.append((ws_idx, member, doc, c))

        # Verify each workspace receives its own doc.sync without cross-workspace leakage
        for ws_idx, (ws, doc, members) in enumerate(workspaces):
            sender_comm = next(c for wi, _, _, c in comms if wi == ws_idx)
            secret_marker = f"ONLY_FOR_WS_{ws_idx}"
            await sender_comm.send_json_to(
                {"type": "doc.sync", "doc_id": str(doc.id), "content": secret_marker, "version": 1}
            )

        for ws_idx, _, _, comm in comms:
            seen_own = False
            for _ in range(12):
                try:
                    evt = await comm.receive_json_from(timeout=1.5)
                except asyncio.TimeoutError:
                    break
                if evt.get("type") == "doc.update":
                    assert evt["content"] == f"ONLY_FOR_WS_{ws_idx}"
                    seen_own = True
                    break
            assert seen_own is True

        # Multi-tab resilience: second tab connects for ws_0 member_0, first tab closes -> still online!
        ws0, _, members0 = workspaces[0]
        owner0 = members0[0]
        tab2 = WebsocketCommunicator(
            application,
            f"/ws/workspace/{ws0.id}/?member_token={owner0.member_token}",
            headers=headers,
        )
        assert (await tab2.connect())[0] is True
        await tab2.receive_json_from(timeout=1.5)
        first_owner_comm = comms[0][3]
        await first_owner_comm.disconnect()
        owner_db = await sync_to_async(WorkspaceMember.objects.get)(id=owner0.id)
        assert owner_db.is_online is True

        await tab2.disconnect()
        owner_db_after = await sync_to_async(WorkspaceMember.objects.get)(id=owner0.id)
        assert owner_db_after.is_online is False
    finally:
        for _, _, _, c in comms:
            try:
                await c.disconnect()
            except Exception:
                pass


@pytest.mark.django_db
def test_livekit_token_minting_latency_benchmark(settings):
    settings.LIVEKIT_URL = "wss://livekit.example.com"
    settings.LIVEKIT_API_KEY = "lk-bench-key"
    settings.LIVEKIT_API_SECRET = "benchmark-secret-32bytes-long-ok"
    settings.LIVEKIT_TOKEN_TTL_SECONDS = 1800

    client = Client()
    created = client.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "lk-bench", "display_name": "Host"}),
        content_type="application/json",
    ).json()
    ws_id = created["workspace"]["id"]
    room_id = created["default_room_id"]

    latencies_ms = []
    # Measure 30 sequential /token/ calls (within rate_limit=40/min window)
    for _ in range(30):
        t0 = time.perf_counter()
        resp = client.post(f"/api/workspaces/{ws_id}/rooms/{room_id}/token/")
        latencies_ms.append((time.perf_counter() - t0) * 1000)
        assert resp.status_code == 200
        assert resp.json()["provider"] == "livekit"

    latencies_ms.sort()
    p50 = latencies_ms[len(latencies_ms) // 2]
    p95 = latencies_ms[int(len(latencies_ms) * 0.95)]
    assert p95 < 250.0, f"Unexpectedly slow local /token/ p95={p95:.2f}ms (p50={p50:.2f}ms)"

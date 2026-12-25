import json
from unittest.mock import MagicMock, patch

import jwt
import pytest
from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client

from keyspace_project.asgi import application
from workspaces.models import DocumentRevision, TextDocument, Workspace, WorkspaceMember


@pytest.mark.django_db
def test_security_headers_and_download_sandbox_csp():
    client = Client()
    home = client.get("/")
    assert home.status_code == 200
    assert "default-src 'self'" in home["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in home["Content-Security-Policy"]
    assert home["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert "camera=(self)" in home["Permissions-Policy"]
    assert home["Cross-Origin-Opener-Policy"] == "same-origin"
    assert home["X-Request-ID"]

    ws_id = client.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "csp-box", "display_name": "Owner"}),
        content_type="application/json",
    ).json()["workspace"]["id"]

    svg_file = SimpleUploadedFile("xss.svg", b"<svg><script>alert(1)</script></svg>", content_type="image/svg+xml")
    up = client.post(f"/api/workspaces/{ws_id}/files/upload/", data={"files": [svg_file]})
    assert up.status_code == 201
    file_id = up.json()["uploaded"][0]["id"]

    dl = client.get(f"/api/workspaces/{ws_id}/files/{file_id}/download/")
    assert dl.status_code == 200
    assert "sandbox" in dl["Content-Security-Policy"]
    assert "attachment;" in dl["Content-Disposition"]
    assert dl["X-Content-Type-Options"] == "nosniff"


@pytest.mark.django_db
def test_ip_spoofing_resistance_and_password_brute_force_lockout(settings):
    settings.KEYSPACE_TRUSTED_PROXY_COUNT = 1

    owner = Client()
    owner.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "lockout-ws", "display_name": "Owner", "password": "right-password"}),
        content_type="application/json",
    )

    attacker = Client()
    # Rotating spoofed leftmost X-Forwarded-For while real right-most proxy client stays constant
    statuses = []
    for i in range(10):
        resp = attacker.post(
            "/api/workspaces/join/",
            data=json.dumps({"key": "lockout-ws", "display_name": "Bot", "password": "wrong"}),
            content_type="application/json",
            HTTP_X_FORWARDED_FOR=f"10.0.0.{i + 1}, 198.51.100.77",
        )
        statuses.append(resp.status_code)
    assert 429 in statuses


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_member_removal_rotates_token_and_disconnects_websocket():
    def setup_ws():
        ws = Workspace.objects.create(key="revoke-ws", title="Revoke Test")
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
        doc = TextDocument.objects.create(workspace=ws, title="Pad", content="Base")
        return ws, owner, guest, doc

    ws, owner, guest, doc = await sync_to_async(setup_ws)()
    old_token = guest.member_token
    headers = [(b"origin", b"http://localhost:8000")]

    guest_ws = WebsocketCommunicator(
        application, f"/ws/workspace/{ws.id}/?member_token={old_token}", headers=headers
    )
    assert (await guest_ws.connect())[0] is True
    first_evt = await guest_ws.receive_json_from()
    assert first_evt["type"] == "presence.update"

    def remove_guest():
        c = Client()
        s = c.session
        s["keyspace_memberships"] = {str(ws.id): owner.member_token}
        s.save()
        return c.post(
            f"/api/workspaces/{ws.id}/members/{guest.id}/action/",
            data=json.dumps({"action": "remove"}),
            content_type="application/json",
        )

    resp = await sync_to_async(remove_guest)()
    assert resp.status_code == 200

    # Active WebSocket receives revocation and closes cleanly
    revoked_seen = False
    for _ in range(3):
        pkt = await guest_ws.receive_output(timeout=2)
        if pkt["type"] == "websocket.close":
            assert pkt.get("code") == 4403
            revoked_seen = True
            break
        if pkt["type"] == "websocket.send":
            payload = json.loads(pkt["text"])
            if payload.get("type") == "member.revoked":
                revoked_seen = True
                close_pkt = await guest_ws.receive_output(timeout=2)
                assert close_pkt["type"] == "websocket.close"
                assert close_pkt.get("code") == 4403
                break
    assert revoked_seen is True

    # Old token rotated & rejected on reconnect
    refreshed_guest = await sync_to_async(WorkspaceMember.objects.get)(id=guest.id)
    assert refreshed_guest.member_token != old_token

    retry_ws = WebsocketCommunicator(
        application, f"/ws/workspace/{ws.id}/?member_token={old_token}", headers=headers
    )
    connected, _ = await retry_ws.connect()
    assert connected is False


@pytest.mark.django_db
def test_collaborative_document_merge_conflict_and_restore():
    alice = Client()
    ws_id = alice.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "merge-pad", "display_name": "Alice"}),
        content_type="application/json",
    ).json()["workspace"]["id"]

    bob = Client()
    bob.post(
        "/api/workspaces/join/",
        data=json.dumps({"key": "merge-pad", "display_name": "Bob"}),
        content_type="application/json",
    )

    doc_id = alice.get(f"/api/workspaces/{ws_id}/documents/").json()["documents"][0]["id"]

    # Establish clean base v2 with distinct lines
    base_res = alice.put(
        f"/api/workspaces/{ws_id}/documents/{doc_id}/",
        data=json.dumps({"content": "Line 1\nLine 2\nLine 3\nLine 4\n"}),
        content_type="application/json",
    )
    assert base_res.status_code == 200
    base_v = base_res.json()["document"]["version"]

    # Alice edits Line 1 based on base_v -> v3
    alice_res = alice.put(
        f"/api/workspaces/{ws_id}/documents/{doc_id}/",
        data=json.dumps({"content": "Line 1 (Alice)\nLine 2\nLine 3\nLine 4\n", "base_version": base_v}),
        content_type="application/json",
    )
    assert alice_res.status_code == 200
    assert alice_res.json()["merged"] is False

    # Bob edits disjoint Line 4 still claiming stale base_v -> cleanly auto-merged!
    bob_res = bob.put(
        f"/api/workspaces/{ws_id}/documents/{doc_id}/",
        data=json.dumps({"content": "Line 1\nLine 2\nLine 3\nLine 4 (Bob)\n", "base_version": base_v}),
        content_type="application/json",
    )
    assert bob_res.status_code == 200
    assert bob_res.json()["merged"] is True
    merged_doc = bob_res.json()["document"]
    assert "Line 1 (Alice)" in merged_doc["content"]
    assert "Line 4 (Bob)" in merged_doc["content"]

    # Overlapping edit at same base_v returns 409 Conflict instead of overwriting
    conflict_res = bob.put(
        f"/api/workspaces/{ws_id}/documents/{doc_id}/",
        data=json.dumps({"content": "Line 1 (Overwrite attempt)\nLine 2\nLine 3\nLine 4\n", "base_version": base_v}),
        content_type="application/json",
    )
    assert conflict_res.status_code == 409
    assert conflict_res.json()["conflict"] is True
    assert "Line 1 (Alice)" in conflict_res.json()["document"]["content"]

    # Restore back to base_v creates a new version with base content
    restore_res = alice.post(
        f"/api/workspaces/{ws_id}/documents/{doc_id}/restore/",
        data=json.dumps({"version": base_v}),
        content_type="application/json",
    )
    assert restore_res.status_code == 200
    assert restore_res.json()["document"]["content"] == "Line 1\nLine 2\nLine 3\nLine 4\n"
    assert restore_res.json()["document"]["version"] > merged_doc["version"]


@pytest.mark.django_db
def test_livekit_short_ttl_and_host_moderation_boundaries(settings):
    settings.LIVEKIT_URL = "wss://livekit.example.com"
    settings.LIVEKIT_API_KEY = "devkey"
    settings.LIVEKIT_API_SECRET = "super-secret-livekit-signing-key-32bytes"
    settings.LIVEKIT_TOKEN_TTL_SECONDS = 900

    owner = Client()
    ws_id = owner.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "mod-room", "display_name": "Owner"}),
        content_type="application/json",
    ).json()["workspace"]["id"]

    guest = Client()
    guest_join = guest.post(
        "/api/workspaces/join/",
        data=json.dumps({"key": "mod-room", "display_name": "TempHost"}),
        content_type="application/json",
    ).json()

    # Guest creates a sub-room (so Guest is room.host while Owner remains workspace owner)
    room_id = guest.post(
        f"/api/workspaces/{ws_id}/rooms/",
        data=json.dumps({"room_name": "Guest Host Room", "mode": "video"}),
        content_type="application/json",
    ).json()["room"]["id"]

    tok = guest.post(f"/api/workspaces/{ws_id}/rooms/{room_id}/token/").json()["livekit"]
    decoded = jwt.decode(tok["token"], settings.LIVEKIT_API_SECRET, algorithms=["HS256"])
    assert decoded["exp"] - decoded["iat"] == 900

    owner_member = WorkspaceMember.objects.get(workspace_id=ws_id, role=WorkspaceMember.ROLE_OWNER)
    # Temporary host cannot kick workspace owner
    kick_owner = guest.post(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/moderate/",
        data=json.dumps({"action": "kick", "target_id": str(owner_member.id)}),
        content_type="application/json",
    )
    assert kick_owner.status_code == 403

    # Host cannot target non-existent or external member
    kick_bad = guest.post(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/moderate/",
        data=json.dumps({"action": "kick", "target_id": "00000000-0000-0000-0000-000000000099"}),
        content_type="application/json",
    )
    assert kick_bad.status_code == 404

    # Host cannot kick self
    kick_self = guest.post(
        f"/api/workspaces/{ws_id}/rooms/{room_id}/moderate/",
        data=json.dumps({"action": "kick", "target_id": guest_join["member"]["id"]}),
        content_type="application/json",
    )
    assert kick_self.status_code == 400


@pytest.mark.django_db
def test_s3_upload_without_acl_presigned_url_and_zip_limit(settings):
    settings.KEYSPACE_USE_S3 = True
    settings.AWS_STORAGE_BUCKET_NAME = "keyspace-test-bucket"
    settings.AWS_ACCESS_KEY_ID = "minio"
    settings.AWS_SECRET_ACCESS_KEY = "minio-secret"
    settings.AWS_S3_OBJECT_ACL = ""
    settings.KEYSPACE_S3_PRESIGNED_DOWNLOADS = True

    fake_s3 = MagicMock()
    fake_s3.generate_presigned_url.return_value = "https://minio.local/presigned/test.txt"

    client = Client()
    ws_id = client.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "s3-box", "display_name": "Owner"}),
        content_type="application/json",
    ).json()["workspace"]["id"]

    with patch("workspaces.storage._get_s3_client", return_value=fake_s3):
        up = client.post(
            f"/api/workspaces/{ws_id}/files/upload/",
            data={"files": [SimpleUploadedFile("hello.txt", b"s3-content", content_type="text/plain")]},
        )
        assert up.status_code == 201
        # Ensures ExtraArgs ACL isn't passed (MinIO / BucketOwnerEnforced safe)
        assert "ExtraArgs" not in fake_s3.upload_fileobj.call_args.kwargs

        file_id = up.json()["uploaded"][0]["id"]
        dl = client.get(f"/api/workspaces/{ws_id}/files/{file_id}/download/")
        assert dl.status_code == 302
        assert dl["Location"] == "https://minio.local/presigned/test.txt"

    # ZIP size guard rejects oversized archive cleanly with 413
    settings.KEYSPACE_USE_S3 = False
    settings.KEYSPACE_MAX_ZIP_BYTES = 5
    zip_resp = client.get(f"/api/workspaces/{ws_id}/files/zip/")
    assert zip_resp.status_code == 413


@pytest.mark.django_db
def test_health_readiness_and_backup_command(settings, tmp_path):
    client = Client()
    ws_id = client.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "backup-ws", "display_name": "Owner"}),
        content_type="application/json",
    ).json()["workspace"]["id"]
    client.post(
        f"/api/workspaces/{ws_id}/files/upload/",
        data={"files": [SimpleUploadedFile("spec.txt", b"backup-me", content_type="text/plain")]},
    )

    ready = client.get("/health/ready/")
    assert ready.status_code == 200
    body = ready.json()
    assert body["status"] == "ok"
    assert body["checks"]["database"] == "ok"
    assert body["checks"]["cache"] == "ok"
    assert body["checks"]["storage"] == "ok"

    # Docker internal HTTP healthchecks must never 301-redirect even when SSL redirect is on
    from django.http import HttpResponse
    from django.middleware.security import SecurityMiddleware
    from django.test import RequestFactory

    settings.SECURE_SSL_REDIRECT = True
    sec_mw = SecurityMiddleware(lambda req: HttpResponse("ok"))
    rf = RequestFactory()
    assert sec_mw(rf.get("/health/ready/")).status_code == 200
    assert sec_mw(rf.get("/")).status_code == 301

    backup_out = tmp_path / "backups"
    call_command("backup_keyspace", output_dir=str(backup_out), keep_last=2)
    snapshots = list(backup_out.glob("keyspace-*"))
    assert len(snapshots) == 1
    snap = snapshots[0]
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["backed_up_files"] == 1
    assert (snap / "database.json").exists()

import json
import pytest
from django.test import Client

from workspaces.models import Workspace, WorkspaceMember


@pytest.mark.django_db
def test_create_workspace_and_qr_generation():
    client = Client()
    check = client.get("/api/workspaces/check-key/?key=alpha-team")
    assert check.status_code == 200
    assert check.json()["available"] is True

    resp = client.post(
        "/api/workspaces/create/",
        data=json.dumps(
            {
                "key": "alpha-team",
                "title": "Alpha Team",
                "display_name": "Alice",
                "access_mode": "open",
                "password": "secret-pass",
            }
        ),
        content_type="application/json",
    )
    assert resp.status_code == 201
    payload = resp.json()
    ws_id = payload["workspace"]["id"]
    assert payload["workspace"]["key"] == "alpha-team"
    assert payload["workspace"]["has_password"] is True
    assert payload["member"]["role"] == "owner"

    ws = Workspace.objects.get(id=ws_id)
    assert ws.password_hash != "secret-pass"
    assert ws.check_password("secret-pass") is True
    assert ws.check_password("wrong") is False

    # QR code endpoint returns valid PNG bytes
    qr_resp = client.get(f"/api/workspaces/{ws_id}/qr/")
    assert qr_resp.status_code == 200
    assert qr_resp["Content-Type"] == "image/png"
    assert qr_resp.content[:8] == b"\x89PNG\r\n\x1a\n"

    # Room QR target works too
    room_qr = client.get(f"/api/workspaces/{ws_id}/qr/?target=room")
    assert room_qr.status_code == 200
    assert room_qr.content[:8] == b"\x89PNG\r\n\x1a\n"


@pytest.mark.django_db
def test_controlled_mode_approval_and_invitations():
    owner_client = Client()
    create_resp = owner_client.post(
        "/api/workspaces/create/",
        data=json.dumps(
            {
                "key": "vault-room",
                "display_name": "Owner",
                "access_mode": "controlled",
            }
        ),
        content_type="application/json",
    )
    assert create_resp.status_code == 201
    ws_id = create_resp.json()["workspace"]["id"]

    # Guest tries to join controlled workspace -> pending approval
    guest_client = Client()
    join_resp = guest_client.post(
        "/api/workspaces/join/",
        data=json.dumps({"key": "vault-room", "display_name": "Bob"}),
        content_type="application/json",
    )
    assert join_resp.status_code == 202
    assert join_resp.json()["status"] == "pending"
    bob_id = join_resp.json()["member"]["id"]

    # Pending user cannot read workspace details
    assert guest_client.get(f"/api/workspaces/{ws_id}/").status_code == 403

    # Owner approves Bob
    approve_resp = owner_client.post(
        f"/api/workspaces/{ws_id}/members/{bob_id}/action/",
        data=json.dumps({"action": "approve"}),
        content_type="application/json",
    )
    assert approve_resp.status_code == 200
    assert approve_resp.json()["member"]["status"] == "approved"

    # Now Bob can access workspace and status endpoint confirms approved
    assert guest_client.get(f"/api/workspaces/{ws_id}/status/").json()["status"] == "approved"
    assert guest_client.get(f"/api/workspaces/{ws_id}/").status_code == 200

    # Owner creates an invite link for Carol (instant approval)
    inv_resp = owner_client.post(
        f"/api/workspaces/{ws_id}/invitations/",
        data=json.dumps({"label": "Carol Invite", "role": "member", "max_uses": 1}),
        content_type="application/json",
    )
    assert inv_resp.status_code == 201
    invite_token = inv_resp.json()["invitation"]["token"]

    carol_client = Client()
    carol_join = carol_client.post(
        "/api/workspaces/join/",
        data=json.dumps(
            {"key": "vault-room", "display_name": "Carol", "invite_token": invite_token}
        ),
        content_type="application/json",
    )
    assert carol_join.status_code == 200
    assert carol_join.json()["status"] == "approved"

    # Max uses exhausted -> second use fails
    dave_client = Client()
    dave_join = dave_client.post(
        "/api/workspaces/join/",
        data=json.dumps(
            {"key": "vault-room", "display_name": "Dave", "invite_token": invite_token}
        ),
        content_type="application/json",
    )
    assert dave_join.status_code == 403


@pytest.mark.django_db
def test_workspace_settings_and_deletion():
    client = Client()
    res = client.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "temp-space", "display_name": "Host"}),
        content_type="application/json",
    ).json()
    ws_id = res["workspace"]["id"]

    patch = client.patch(
        f"/api/workspaces/{ws_id}/settings/",
        data=json.dumps(
            {
                "title": "Updated Space",
                "access_mode": "controlled",
                "password": "newpassword",
                "storage_quota_mb": 500,
            }
        ),
        content_type="application/json",
    )
    assert patch.status_code == 200
    assert patch.json()["workspace"]["title"] == "Updated Space"
    assert patch.json()["workspace"]["has_password"] is True

    delete_resp = client.delete(f"/api/workspaces/{ws_id}/delete/")
    assert delete_resp.status_code == 200
    assert Workspace.objects.filter(id=ws_id).count() == 0
    assert WorkspaceMember.objects.filter(workspace_id=ws_id).count() == 0


@pytest.mark.django_db
def test_pwa_manifest_and_service_worker():
    client = Client()
    manifest_resp = client.get("/manifest.webmanifest")
    assert manifest_resp.status_code == 200
    manifest = json.loads(manifest_resp.content.decode("utf-8"))
    assert manifest["name"].startswith("KeySpace")
    assert manifest["display"] == "standalone"

    sw_resp = client.get("/sw.js")
    assert sw_resp.status_code == 200
    assert sw_resp["Service-Worker-Allowed"] == "/"
    assert "CACHE_NAME" in sw_resp.content.decode("utf-8")


@pytest.mark.django_db
def test_qr_token_bypasses_key_and_password_while_key_only_requires_password():
    owner = Client()
    created = owner.post(
        "/api/workspaces/create/",
        data=json.dumps(
            {
                "key": "qr-pass-room",
                "display_name": "Host",
                "access_mode": "controlled",
                "password": "my-secret-password",
            }
        ),
        content_type="application/json",
    ).json()
    ws = Workspace.objects.get(id=created["workspace"]["id"])

    # Manual key-only join without password is rejected
    manual_client = Client()
    r_bad = manual_client.post(
        "/api/workspaces/join/",
        data=json.dumps({"key": "qr-pass-room", "display_name": "Manual"}),
        content_type="application/json",
    )
    assert r_bad.status_code == 403

    # QR join page hides password input when valid ?qr=<access_token> is present
    qr_page = Client().get(f"/w/qr-pass-room/?qr={ws.access_token}")
    assert qr_page.status_code == 200
    html = qr_page.content.decode("utf-8")
    assert "QR Pass Verified" in html
    assert 'id="direct-password"' not in html

    # QR token join enters directly without password or pending queue
    qr_client = Client()
    r_qr = qr_client.post(
        "/api/workspaces/join/",
        data=json.dumps(
            {
                "key": "qr-pass-room",
                "display_name": "QR Scanner",
                "qr_token": ws.access_token,
            }
        ),
        content_type="application/json",
    )
    assert r_qr.status_code == 200
    assert r_qr.json()["status"] == "approved"


@pytest.mark.django_db
def test_edge_cache_headers_and_bot_probe_shortcircuit():
    client = Client()
    for path in ("/sw.js", "/manifest.webmanifest", "/robots.txt", "/favicon.ico"):
        resp = client.get(path)
        assert resp.status_code in (200, 204)
        assert "public" in resp["Cache-Control"]
        assert "s-maxage=" in resp["Cache-Control"]

    for probe in ("/wp-admin/install.php?step=1", "/products.json", "/meta.json", "/.env"):
        resp = client.get(probe)
        assert resp.status_code == 404
        assert "public" in resp["Cache-Control"]
        assert "s-maxage=" in resp["Cache-Control"]


@pytest.mark.django_db
def test_workspace_detail_compact_and_etag_304():
    client = Client()
    ws_id = client.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "etag-ws", "display_name": "Owner"}),
        content_type="application/json",
    ).json()["workspace"]["id"]

    full_resp = client.get(f"/api/workspaces/{ws_id}/")
    assert full_resp.status_code == 200
    assert "content" in full_resp.json()["documents"][0]

    compact_resp = client.get(f"/api/workspaces/{ws_id}/?compact=1")
    assert compact_resp.status_code == 200
    assert "ETag" in compact_resp
    assert "content" not in compact_resp.json()["documents"][0]

    not_mod = client.get(
        f"/api/workspaces/{ws_id}/?compact=1",
        HTTP_IF_NONE_MATCH=compact_resp["ETag"],
    )
    assert not_mod.status_code == 304

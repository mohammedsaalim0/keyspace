import json
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client

from workspaces.models import Workspace
from workspaces.security import sanitize_filename, sanitize_relative_path


@pytest.mark.django_db
def test_authorization_and_password_boundaries():
    owner = Client()
    res = owner.post(
        "/api/workspaces/create/",
        data=json.dumps(
            {
                "key": "secure-box",
                "display_name": "Owner",
                "access_mode": "open",
                "password": "correct-horse-battery",
            }
        ),
        content_type="application/json",
    ).json()
    ws_id = res["workspace"]["id"]
    doc_id = owner.get(f"/api/workspaces/{ws_id}/documents/").json()["documents"][0]["id"]

    # Unauthenticated client cannot access workspace, docs, files, rooms, or QR
    anon = Client()
    assert anon.get(f"/api/workspaces/{ws_id}/").status_code == 401
    assert anon.get(f"/api/workspaces/{ws_id}/documents/{doc_id}/").status_code == 401
    assert anon.get(f"/api/workspaces/{ws_id}/files/").status_code == 401
    assert anon.get(f"/api/workspaces/{ws_id}/qr/").status_code == 401

    # Wrong password rejected
    bad_join = anon.post(
        "/api/workspaces/join/",
        data=json.dumps(
            {"key": "secure-box", "display_name": "Mallory", "password": "wrong"}
        ),
        content_type="application/json",
    )
    assert bad_join.status_code == 403

    # Correct password succeeds as guest
    good_join = anon.post(
        "/api/workspaces/join/",
        data=json.dumps(
            {
                "key": "secure-box",
                "display_name": "Guest",
                "password": "correct-horse-battery",
            }
        ),
        content_type="application/json",
    )
    assert good_join.status_code == 200

    # Guest cannot modify owner settings or delete workspace
    assert (
        anon.patch(
            f"/api/workspaces/{ws_id}/settings/",
            data=json.dumps({"title": "Hacked"}),
            content_type="application/json",
        ).status_code
        == 403
    )
    assert anon.delete(f"/api/workspaces/{ws_id}/delete/").status_code == 403


@pytest.mark.django_db
def test_path_traversal_and_quota_enforcement(settings):
    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename("CON") == "file_CON"
    assert sanitize_relative_path("../secret/file.txt") == ([], "")
    assert sanitize_relative_path("dir/sub/report.pdf") == (["dir", "sub"], "report.pdf")

    client = Client()
    ws_id = client.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "quota-test", "display_name": "Owner"}),
        content_type="application/json",
    ).json()["workspace"]["id"]

    ws = Workspace.objects.get(id=ws_id)
    ws.max_file_size_bytes = 100
    ws.storage_quota_bytes = 150
    ws.save()

    too_big = SimpleUploadedFile("big.bin", b"x" * 101)
    r1 = client.post(f"/api/workspaces/{ws_id}/files/upload/", data={"files": [too_big]})
    assert r1.status_code == 413

    ok_file = SimpleUploadedFile("ok.bin", b"x" * 90)
    r2 = client.post(f"/api/workspaces/{ws_id}/files/upload/", data={"files": [ok_file]})
    assert r2.status_code == 201

    over_quota = SimpleUploadedFile("ok2.bin", b"x" * 70)
    r3 = client.post(f"/api/workspaces/{ws_id}/files/upload/", data={"files": [over_quota]})
    assert r3.status_code == 413


@pytest.mark.django_db
def test_rate_limiting_on_join():
    owner = Client()
    owner.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "rate-box", "display_name": "Owner", "password": "pw"}),
        content_type="application/json",
    )
    attacker = Client()
    statuses = []
    for _ in range(27):
        r = attacker.post(
            "/api/workspaces/join/",
            data=json.dumps({"key": "rate-box", "display_name": "Bot", "password": "bad"}),
            content_type="application/json",
        )
        statuses.append(r.status_code)
    assert 429 in statuses


@pytest.mark.django_db
def test_allowed_hosts_and_csrf_trusted_origins(settings):
    for required_host in (
        "keyspace.sbs",
        "www.keyspace.sbs",
        "keyspace-beta.vercel.app",
        "localhost",
        "127.0.0.1",
    ):
        assert required_host in settings.ALLOWED_HOSTS

    for required_origin in (
        "https://keyspace.sbs",
        "https://www.keyspace.sbs",
        "https://*.vercel.app",
    ):
        assert required_origin in settings.CSRF_TRUSTED_ORIGINS

    # Valid custom and Vercel hosts succeed
    for host in ("keyspace.sbs", "www.keyspace.sbs", "keyspace-beta.vercel.app", "localhost", "127.0.0.1"):
        resp = Client().get("/health/", HTTP_HOST=host)
        assert resp.status_code == 200

    # Untrusted host header still fails with 400 DisallowedHost
    bad_resp = Client().get("/health/", HTTP_HOST="evil.example.com")
    assert bad_resp.status_code == 400

    # CSRF check accepts trusted HTTPS custom-domain origins and rejects untrusted origins
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.get("/", HTTP_HOST="keyspace.sbs", secure=True)
    csrf_token = csrf_client.cookies["csrftoken"].value

    ok_post = csrf_client.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "domain-csrf-ok", "display_name": "Owner"}),
        content_type="application/json",
        HTTP_HOST="keyspace.sbs",
        HTTP_ORIGIN="https://keyspace.sbs",
        HTTP_X_CSRFTOKEN=csrf_token,
        secure=True,
    )
    assert ok_post.status_code == 201

    bad_post = csrf_client.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "domain-csrf-bad", "display_name": "Owner"}),
        content_type="application/json",
        HTTP_HOST="keyspace.sbs",
        HTTP_ORIGIN="https://evil.example.com",
        HTTP_X_CSRFTOKEN=csrf_token,
        secure=True,
    )
    assert bad_post.status_code == 403

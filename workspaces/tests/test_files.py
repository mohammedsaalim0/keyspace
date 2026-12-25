import io
import json
import zipfile
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client

from workspaces.models import Folder, UploadedFile


@pytest.mark.django_db
def test_file_and_nested_folder_upload_zip_and_quota():
    client = Client()
    ws_id = client.post(
        "/api/workspaces/create/",
        data=json.dumps(
            {"key": "drive-space", "display_name": "Uploader", "storage_quota_mb": 10}
        ),
        content_type="application/json",
    ).json()["workspace"]["id"]

    # Create nested folder manually
    f1 = client.post(
        f"/api/workspaces/{ws_id}/folders/",
        data=json.dumps({"name": "Designs"}),
        content_type="application/json",
    ).json()["folder"]

    # Upload multiple files + folder upload with relative_paths
    file_a = SimpleUploadedFile("readme.txt", b"Hello KeySpace file!", content_type="text/plain")
    file_b = SimpleUploadedFile(
        "logo.svg", b"<svg><script>alert(1)</script></svg>", content_type="image/svg+xml"
    )
    upload_resp = client.post(
        f"/api/workspaces/{ws_id}/files/upload/",
        data={
            "folder_id": f1["id"],
            "files": [file_a, file_b],
            "relative_paths": ["Assets/Docs/readme.txt", "Assets/logo.svg"],
        },
    )
    assert upload_resp.status_code == 201
    uploaded = upload_resp.json()["uploaded"]
    assert len(uploaded) == 2

    # Verify nested folders were created under Designs -> Assets -> Docs
    assets = Folder.objects.get(workspace_id=ws_id, parent_id=f1["id"], name="Assets")
    docs = Folder.objects.get(workspace_id=ws_id, parent_id=assets.id, name="Docs")
    readme = UploadedFile.objects.get(workspace_id=ws_id, folder=docs, original_name="readme.txt")

    # Individual download enforces attachment + nosniff
    dl = client.get(f"/api/workspaces/{ws_id}/files/{readme.id}/download/")
    assert dl.status_code == 200
    assert "attachment;" in dl["Content-Disposition"]
    assert dl["X-Content-Type-Options"] == "nosniff"
    assert b"".join(dl.streaming_content) == b"Hello KeySpace file!"

    # Folder ZIP download preserves nested structure
    zip_resp = client.get(f"/api/workspaces/{ws_id}/folders/{f1['id']}/zip/")
    assert zip_resp.status_code == 200
    assert zip_resp["Content-Type"] == "application/zip"
    zip_bytes = b"".join(zip_resp.streaming_content)
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        names = set(zf.namelist())
        assert "Designs/Assets/Docs/readme.txt" in names
        assert "Designs/Assets/logo.svg" in names
        assert zf.read("Designs/Assets/Docs/readme.txt") == b"Hello KeySpace file!"

    # Rename file and folder
    ren_file = client.patch(
        f"/api/workspaces/{ws_id}/files/{readme.id}/",
        data=json.dumps({"name": "notes.txt"}),
        content_type="application/json",
    )
    assert ren_file.status_code == 200
    assert ren_file.json()["file"]["name"] == "notes.txt"

    ren_folder = client.patch(
        f"/api/workspaces/{ws_id}/folders/{f1['id']}/",
        data=json.dumps({"name": "BrandDesigns"}),
        content_type="application/json",
    )
    assert ren_folder.status_code == 200
    assert ren_folder.json()["folder"]["name"] == "BrandDesigns"

    # Delete folder removes nested DB rows & resets used storage to 0
    del_folder = client.delete(f"/api/workspaces/{ws_id}/folders/{f1['id']}/")
    assert del_folder.status_code == 200
    assert UploadedFile.objects.filter(workspace_id=ws_id).count() == 0

    listing = client.get(f"/api/workspaces/{ws_id}/files/").json()
    assert listing["quota"]["used_bytes"] == 0


@pytest.mark.django_db
def test_db_blob_storage_persists_pdf_across_ephemeral_disk_wipe(settings, tmp_path):
    import shutil
    from workspaces.models import StoredBlob

    settings.KEYSPACE_USE_DB_STORAGE = True
    settings.PRIVATE_MEDIA_ROOT = tmp_path / "ephemeral_tmp"

    client = Client()
    ws_id = client.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "pdf-persist", "display_name": "Owner"}),
        content_type="application/json",
    ).json()["workspace"]["id"]

    pdf_bytes = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n%%EOF\n"
    pdf_file = SimpleUploadedFile("contract.pdf", pdf_bytes, content_type="application/pdf")
    up = client.post(f"/api/workspaces/{ws_id}/files/upload/", data={"files": [pdf_file]})
    assert up.status_code == 201
    file_info = up.json()["uploaded"][0]
    file_id = file_info["id"]
    assert file_info["available"] is True
    assert StoredBlob.objects.filter(workspace_id=ws_id).count() == 1

    # Simulate Vercel container scale-to-zero / redeploy wiping /tmp completely
    shutil.rmtree(settings.PRIVATE_MEDIA_ROOT, ignore_errors=True)

    listing = client.get(f"/api/workspaces/{ws_id}/files/").json()
    assert listing["files"][0]["available"] is True

    head_resp = client.head(f"/api/workspaces/{ws_id}/files/{file_id}/download/")
    assert head_resp.status_code == 200
    assert head_resp["Content-Type"] == "application/pdf"

    dl_resp = client.get(f"/api/workspaces/{ws_id}/files/{file_id}/download/")
    assert dl_resp.status_code == 200
    assert b"".join(dl_resp.streaming_content) == pdf_bytes

    zip_resp = client.get(f"/api/workspaces/{ws_id}/files/zip/")
    assert zip_resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(b"".join(zip_resp.streaming_content)), "r") as zf:
        assert zf.read("contract.pdf") == pdf_bytes

    # Deleting the file cleans up the stored database blob as well
    assert client.delete(f"/api/workspaces/{ws_id}/files/{file_id}/").status_code == 200
    assert StoredBlob.objects.filter(workspace_id=ws_id).count() == 0

    # Legacy record missing stored bytes reports available=False cleanly
    missing = UploadedFile.objects.create(
        workspace_id=ws_id,
        original_name="old-lost.pdf",
        storage_key=f"workspaces/{ws_id}/missing.pdf",
        mime_type="application/pdf",
        size_bytes=123,
    )
    listing_missing = client.get(f"/api/workspaces/{ws_id}/files/").json()
    assert listing_missing["files"][0]["available"] is False
    assert client.head(f"/api/workspaces/{ws_id}/files/{missing.id}/download/").status_code == 404


@pytest.mark.django_db
def test_s3_direct_presigned_upload_confirm_and_head(settings):
    from unittest.mock import MagicMock, patch

    settings.KEYSPACE_USE_S3 = True
    settings.KEYSPACE_S3_DIRECT_UPLOADS = True
    settings.KEYSPACE_S3_PRESIGNED_DOWNLOADS = True
    settings.CLAMAV_ENABLED = False
    settings.AWS_STORAGE_BUCKET_NAME = "keyspace-r2"
    settings.AWS_ACCESS_KEY_ID = "r2-key"
    settings.AWS_SECRET_ACCESS_KEY = "r2-secret"

    client = Client()
    ws_id = client.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "r2-direct", "display_name": "Owner"}),
        content_type="application/json",
    ).json()["workspace"]["id"]

    fake_s3 = MagicMock()
    fake_s3.generate_presigned_url.side_effect = (
        lambda op, Params, ExpiresIn: f"https://r2.example.com/{op}/{Params['Key']}"
    )
    fake_s3.head_object.return_value = {
        "ContentLength": 2048,
        "ContentType": "application/pdf",
        "ETag": '"abc123"',
    }

    with patch("workspaces.storage._get_s3_client", return_value=fake_s3):
        pre = client.post(
            f"/api/workspaces/{ws_id}/files/presign/",
            data=json.dumps(
                {
                    "files": [
                        {
                            "name": "report.pdf",
                            "relative_path": "Docs/report.pdf",
                            "size": 2048,
                            "content_type": "application/pdf",
                        }
                    ]
                }
            ),
            content_type="application/json",
        )
        assert pre.status_code == 200
        pre_json = pre.json()
        assert pre_json["direct_upload"] is True
        assert "put_object" in pre_json["items"][0]["upload_url"]

        conf = client.post(
            f"/api/workspaces/{ws_id}/files/confirm/",
            data=json.dumps({"upload_token": pre_json["upload_token"]}),
            content_type="application/json",
        )
        assert conf.status_code == 201
        uploaded = conf.json()["uploaded"][0]
        assert uploaded["name"] == "report.pdf"
        assert uploaded["size_bytes"] == 2048

        # Replay of same upload token must be rejected
        replay = client.post(
            f"/api/workspaces/{ws_id}/files/confirm/",
            data=json.dumps({"upload_token": pre_json["upload_token"]}),
            content_type="application/json",
        )
        assert replay.status_code == 400

        # HEAD returns 200 directly without cross-origin redirect; GET redirects to presigned URL
        h = client.head(f"/api/workspaces/{ws_id}/files/{uploaded['id']}/download/")
        assert h.status_code == 200
        assert h["Content-Length"] == "2048"

        dl = client.get(f"/api/workspaces/{ws_id}/files/{uploaded['id']}/download/")
        assert dl.status_code == 302
        assert "get_object" in dl["Location"]

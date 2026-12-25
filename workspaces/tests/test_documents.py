import json
import pytest
from django.test import Client

from workspaces.models import DocumentRevision, TextDocument


@pytest.mark.django_db
def test_document_lifecycle_persistence_and_export():
    client = Client()
    ws_id = client.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "notes-hub", "display_name": "Writer"}),
        content_type="application/json",
    ).json()["workspace"]["id"]

    docs_resp = client.get(f"/api/workspaces/{ws_id}/documents/")
    assert docs_resp.status_code == 200
    docs = docs_resp.json()["documents"]
    assert len(docs) == 1
    doc_id = docs[0]["id"]

    # Update document content & snapshot revision
    save_resp = client.put(
        f"/api/workspaces/{ws_id}/documents/{doc_id}/",
        data=json.dumps(
            {
                "title": "Architecture Notes",
                "content": "# KeySpace\n\nHello world from collaborative pad.",
                "snapshot": True,
            }
        ),
        content_type="application/json",
    )
    assert save_resp.status_code == 200
    doc_data = save_resp.json()["document"]
    assert doc_data["title"] == "Architecture Notes"
    assert doc_data["word_count"] == 7
    assert doc_data["version"] == 2
    assert DocumentRevision.objects.filter(document_id=doc_id).count() >= 2

    # Content persists across a separate client session rejoining
    client2 = Client()
    client2.post(
        "/api/workspaces/join/",
        data=json.dumps({"key": "notes-hub", "display_name": "Reader"}),
        content_type="application/json",
    )
    fetched = client2.get(f"/api/workspaces/{ws_id}/documents/{doc_id}/")
    assert fetched.status_code == 200
    assert "Hello world from collaborative pad." in fetched.json()["document"]["content"]

    # Export in md, txt, html
    for fmt, expected_ct in [
        ("md", "text/markdown"),
        ("txt", "text/plain"),
        ("html", "text/html"),
    ]:
        exp = client2.get(f"/api/workspaces/{ws_id}/documents/{doc_id}/export/?fmt={fmt}")
        assert exp.status_code == 200
        assert expected_ct in exp["Content-Type"]
        assert "attachment;" in exp["Content-Disposition"]

    # Create a second document and delete it
    new_doc = client.post(
        f"/api/workspaces/{ws_id}/documents/",
        data=json.dumps({"title": "Scratchpad"}),
        content_type="application/json",
    )
    assert new_doc.status_code == 201
    second_id = new_doc.json()["document"]["id"]
    assert TextDocument.objects.filter(workspace_id=ws_id).count() == 2

    del_resp = client.delete(f"/api/workspaces/{ws_id}/documents/{second_id}/")
    assert del_resp.status_code == 200
    assert TextDocument.objects.filter(workspace_id=ws_id).count() == 1

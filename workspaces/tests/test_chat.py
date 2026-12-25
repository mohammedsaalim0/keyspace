import json
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client


@pytest.mark.django_db
def test_key_chat_text_reply_voice_and_permissions():
    alice = Client()
    ws_id = alice.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "chat-space", "display_name": "Alice"}),
        content_type="application/json",
    ).json()["workspace"]["id"]

    bob = Client()
    bob.post(
        "/api/workspaces/join/",
        data=json.dumps({"key": "chat-space", "display_name": "Bob"}),
        content_type="application/json",
    )

    # Alice sends a text message
    r1 = alice.post(
        f"/api/workspaces/{ws_id}/chat/",
        data=json.dumps({"text": "Hey Bob, welcome to Key Chat!"}),
        content_type="application/json",
    )
    assert r1.status_code == 201
    msg1 = r1.json()["message"]
    assert msg1["msg_type"] == "text"

    # Bob replies to Alice's message
    r2 = bob.post(
        f"/api/workspaces/{ws_id}/chat/",
        data=json.dumps({"text": "Thanks Alice!", "reply_to_id": msg1["id"]}),
        content_type="application/json",
    )
    assert r2.status_code == 201
    msg2 = r2.json()["message"]
    assert msg2["reply_to"]["id"] == msg1["id"]
    assert msg2["reply_to"]["sender_name"] == "Alice"

    # Bob uploads a voice note
    voice_file = SimpleUploadedFile("voice.webm", b"WEBM-AUDIO-DATA", content_type="audio/webm")
    r3 = bob.post(
        f"/api/workspaces/{ws_id}/chat/",
        data={"audio": voice_file, "duration_ms": "4200", "reply_to_id": msg1["id"]},
    )
    assert r3.status_code == 201
    voice_msg = r3.json()["message"]
    assert voice_msg["msg_type"] == "audio"
    assert voice_msg["audio_duration_ms"] == 4200

    # Alice can stream Bob's voice note; unauthenticated user cannot
    stream_ok = alice.get(voice_msg["audio_url"])
    assert stream_ok.status_code == 200
    assert stream_ok["X-Content-Type-Options"] == "nosniff"
    assert b"".join(stream_ok.streaming_content) == b"WEBM-AUDIO-DATA"

    anon = Client()
    assert anon.get(voice_msg["audio_url"]).status_code == 401
    assert anon.get(f"/api/workspaces/{ws_id}/chat/").status_code == 401

    # Bob cannot delete Alice's message, but Bob can delete his own
    assert bob.delete(f"/api/workspaces/{ws_id}/chat/{msg1['id']}/").status_code == 403
    assert bob.delete(f"/api/workspaces/{ws_id}/chat/{voice_msg['id']}/").status_code == 200

    # List remaining messages
    listed = alice.get(f"/api/workspaces/{ws_id}/chat/").json()["messages"]
    assert len(listed) == 2

    # Bob starts typing -> Alice sees Bob typing
    assert (
        bob.post(
            f"/api/workspaces/{ws_id}/chat/activity/",
            data=json.dumps({"state": "typing"}),
            content_type="application/json",
        ).status_code
        == 200
    )
    alice_poll = alice.get(f"/api/workspaces/{ws_id}/chat/").json()
    assert any(a["display_name"] == "Bob" and a["state"] == "typing" for a in alice_poll["activities"])

    # Bob starts recording audio -> Alice sees Bob recording
    bob.post(
        f"/api/workspaces/{ws_id}/chat/activity/",
        data=json.dumps({"state": "recording"}),
        content_type="application/json",
    )
    alice_poll2 = alice.get(f"/api/workspaces/{ws_id}/chat/").json()
    assert any(
        a["display_name"] == "Bob" and a["state"] == "recording" for a in alice_poll2["activities"]
    )

    # Create a second chat section and verify isolation between sections
    ch_resp = alice.post(
        f"/api/workspaces/{ws_id}/chat/channels/",
        data=json.dumps({"name": "Design"}),
        content_type="application/json",
    )
    assert ch_resp.status_code == 201
    design_id = ch_resp.json()["channel"]["id"]

    alice.post(
        f"/api/workspaces/{ws_id}/chat/",
        data=json.dumps({"channel_id": design_id, "text": "Design mockups ready!"}),
        content_type="application/json",
    )
    design_msgs = alice.get(f"/api/workspaces/{ws_id}/chat/?channel_id={design_id}").json()[
        "messages"
    ]
    assert len(design_msgs) == 1
    assert design_msgs[0]["text"] == "Design mockups ready!"

    general_msgs = alice.get(f"/api/workspaces/{ws_id}/chat/").json()["messages"]
    assert len(general_msgs) == 2

    # Delete the Design chat section
    assert alice.delete(f"/api/workspaces/{ws_id}/chat/channels/{design_id}/").status_code == 200


@pytest.mark.django_db
def test_key_chat_emoji_reactions_and_incremental_sync():
    alice = Client()
    create_res = alice.post(
        "/api/workspaces/create/",
        data=json.dumps({"key": "react-space", "display_name": "Alice"}),
        content_type="application/json",
    ).json()
    ws_id = create_res["workspace"]["id"]
    alice_id = create_res["member"]["id"]

    bob = Client()
    join_res = bob.post(
        "/api/workspaces/join/",
        data=json.dumps({"key": "react-space", "display_name": "Bob"}),
        content_type="application/json",
    ).json()
    bob_id = join_res["member"]["id"]

    msg = alice.post(
        f"/api/workspaces/{ws_id}/chat/",
        data=json.dumps({"text": "React to this message!"}),
        content_type="application/json",
    ).json()["message"]
    msg_id = msg["id"]
    before_cursor = msg["updated_at"]

    # Unauthenticated client cannot react
    anon = Client()
    assert (
        anon.post(
            f"/api/workspaces/{ws_id}/chat/{msg_id}/react/",
            data=json.dumps({"emoji": "👍"}),
            content_type="application/json",
        ).status_code
        == 401
    )

    # Bob reacts with 👍 and ❤️
    r_bob = bob.post(
        f"/api/workspaces/{ws_id}/chat/{msg_id}/react/",
        data=json.dumps({"emoji": "👍"}),
        content_type="application/json",
    )
    assert r_bob.status_code == 200
    assert r_bob.json()["message"]["reactions"] == {"👍": [bob_id]}

    # Alice also reacts with 👍
    r_alice = alice.post(
        f"/api/workspaces/{ws_id}/chat/{msg_id}/react/",
        data=json.dumps({"emoji": "👍"}),
        content_type="application/json",
    )
    assert r_alice.status_code == 200
    assert set(r_alice.json()["message"]["reactions"]["👍"]) == {bob_id, alice_id}

    # Incremental poll returns updated_reactions for already-loaded messages
    poll = bob.get(
        f"/api/workspaces/{ws_id}/chat/",
        {"after": msg["created_at"], "reactions_since": before_cursor},
    )
    assert poll.status_code == 200
    poll_data = poll.json()
    assert poll_data["messages"] == []
    assert len(poll_data["updated_reactions"]) == 1
    assert poll_data["updated_reactions"][0]["id"] == msg_id
    assert set(poll_data["updated_reactions"][0]["reactions"]["👍"]) == {bob_id, alice_id}

    # Bob toggles 👍 off; Alice's 👍 remains; Alice toggles 👍 off -> empty dict
    bob.post(
        f"/api/workspaces/{ws_id}/chat/{msg_id}/react/",
        data=json.dumps({"emoji": "👍"}),
        content_type="application/json",
    )
    r_final = alice.post(
        f"/api/workspaces/{ws_id}/chat/{msg_id}/react/",
        data=json.dumps({"emoji": "👍"}),
        content_type="application/json",
    )
    assert r_final.status_code == 200
    assert r_final.json()["message"]["reactions"] == {}

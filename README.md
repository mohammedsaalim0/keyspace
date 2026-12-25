# KeySpace

Unified collaborative workspace application combining a real-time **Text Pad**, **Audio & Video Rooms**, and **Drag-and-Drop Persistent File Storage** under a single shareable key or QR code.

## Features

- **Workspace Management (Module D):** Custom workspace keys, shareable URLs & Python-generated PNG QR codes, Open vs. Owner-Controlled access modes, optional PBKDF2-hashed passwords, invite links, member approval/roles, activity logs, and workspace deletion.
- **Text Collaboration (Module A):** Multi-document collaborative pad, real-time WebSocket sync via Django Channels, auto-save + revision history, word/character counter, Markdown formatting toolbar & live preview, active participant presence, and `.md`/`.txt`/`.html` export.
- **Audio & Video Rooms (Module B):** Video conferencing and audio-only modes, camera/mic controls, screen sharing, live participant list, host controls (mute, camera off, kick, lock/unlock, end meeting), QR-based room access, built-in WebRTC mesh signaling, and optional LiveKit SFU JWT token support.
- **Persistent File Storage (Module C):** Drag-and-drop multi-file and nested folder uploads, nested folder management, rename/delete, individual file downloads, recursive folder ZIP downloads, configurable storage quotas, and private local or S3-compatible object storage.

## Local Development

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
daphne -b 127.0.0.1 -p 8000 keyspace_project.asgi:application
```

Open `http://127.0.0.1:8000/`.

## Production Environment Variables

See `.env.example` for PostgreSQL (`DATABASE_URL`), Redis (`REDIS_URL`), S3-compatible storage (`AWS_STORAGE_BUCKET_NAME`, `AWS_S3_ENDPOINT_URL`, etc.), and LiveKit (`LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`).

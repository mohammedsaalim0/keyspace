"""Core database entities for KeySpace."""

import secrets
import uuid

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db import models
from django.db.models import Sum
from django.utils import timezone


def generate_access_token() -> str:
    return secrets.token_urlsafe(24)


def generate_member_token() -> str:
    return secrets.token_urlsafe(32)


def generate_invite_token() -> str:
    return secrets.token_urlsafe(24)


def generate_room_code() -> str:
    return secrets.token_urlsafe(12)


def default_quota_bytes() -> int:
    return getattr(settings, "KEYSPACE_DEFAULT_QUOTA_BYTES", 250 * 1024 * 1024)


def default_max_file_bytes() -> int:
    return getattr(settings, "KEYSPACE_MAX_FILE_SIZE_BYTES", 50 * 1024 * 1024)


class Workspace(models.Model):
    ACCESS_OPEN = "open"
    ACCESS_CONTROLLED = "controlled"
    ACCESS_MODE_CHOICES = [
        (ACCESS_OPEN, "Open Mode"),
        (ACCESS_CONTROLLED, "Controlled Mode"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    key = models.SlugField(max_length=64, unique=True, db_index=True)
    access_token = models.CharField(
        max_length=64, unique=True, default=generate_access_token, db_index=True
    )
    title = models.CharField(max_length=120, blank=True)
    access_mode = models.CharField(
        max_length=20, choices=ACCESS_MODE_CHOICES, default=ACCESS_OPEN
    )
    password_hash = models.CharField(max_length=256, blank=True)
    storage_quota_bytes = models.BigIntegerField(default=default_quota_bytes)
    max_file_size_bytes = models.BigIntegerField(default=default_max_file_bytes)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Workspace({self.key})"

    @property
    def has_password(self) -> bool:
        return bool(self.password_hash)

    def set_password(self, raw_password: str | None) -> None:
        if raw_password:
            self.password_hash = make_password(raw_password)
        else:
            self.password_hash = ""

    def check_password(self, raw_password: str) -> bool:
        if not self.password_hash:
            return True
        return check_password(raw_password or "", self.password_hash)

    def used_storage_bytes(self) -> int:
        agg = self.files.aggregate(total=Sum("size_bytes"))
        return int(agg["total"] or 0)


class WorkspaceMember(models.Model):
    ROLE_OWNER = "owner"
    ROLE_MEMBER = "member"
    ROLE_GUEST = "guest"
    ROLE_CHOICES = [
        (ROLE_OWNER, "Owner"),
        (ROLE_MEMBER, "Member"),
        (ROLE_GUEST, "Guest"),
    ]

    STATUS_APPROVED = "approved"
    STATUS_PENDING = "pending"
    STATUS_REJECTED = "rejected"
    STATUS_REMOVED = "removed"
    STATUS_CHOICES = [
        (STATUS_APPROVED, "Approved"),
        (STATUS_PENDING, "Pending Approval"),
        (STATUS_REJECTED, "Rejected"),
        (STATUS_REMOVED, "Removed"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="members"
    )
    member_token = models.CharField(
        max_length=128, unique=True, default=generate_member_token, db_index=True
    )
    display_name = models.CharField(max_length=64)
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default=ROLE_MEMBER)
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_APPROVED
    )
    is_online = models.BooleanField(default=False)
    chat_activity = models.CharField(max_length=16, blank=True, default="")
    chat_activity_channel = models.UUIDField(null=True, blank=True)
    chat_activity_at = models.DateTimeField(null=True, blank=True)
    joined_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["joined_at"]
        indexes = [
            models.Index(fields=["workspace", "status"]),
            models.Index(fields=["workspace", "status", "is_online"]),
        ]

    def __str__(self) -> str:
        return f"{self.display_name} ({self.role} @ {self.workspace.key})"

    @property
    def is_owner(self) -> bool:
        return self.role == self.ROLE_OWNER and self.status == self.STATUS_APPROVED

    @property
    def is_approved(self) -> bool:
        return self.status == self.STATUS_APPROVED


class TextDocument(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="documents"
    )
    title = models.CharField(max_length=120, default="Shared Pad")
    content = models.TextField(blank=True, default="")
    version = models.PositiveIntegerField(default=1)
    updated_by = models.ForeignKey(
        WorkspaceMember,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_documents",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["workspace", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.title} ({self.workspace.key} v{self.version})"


class DocumentRevision(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(
        TextDocument, on_delete=models.CASCADE, related_name="revisions"
    )
    content = models.TextField(blank=True, default="")
    version = models.PositiveIntegerField()
    author = models.ForeignKey(
        WorkspaceMember,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="document_revisions",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-version", "-created_at"]
        indexes = [
            models.Index(fields=["document", "version"]),
        ]


class VideoRoom(models.Model):
    MODE_VIDEO = "video"
    MODE_AUDIO = "audio"
    MODE_CHOICES = [
        (MODE_VIDEO, "Video Conferencing"),
        (MODE_AUDIO, "Audio Only"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="rooms"
    )
    room_name = models.CharField(max_length=100, default="Main Room")
    room_code = models.CharField(max_length=64, default=generate_room_code)
    cloudflare_meeting_id = models.CharField(max_length=128, blank=True, default="")
    mode = models.CharField(max_length=16, choices=MODE_CHOICES, default=MODE_VIDEO)
    is_active = models.BooleanField(default=True)
    is_locked = models.BooleanField(default=False)
    host = models.ForeignKey(
        WorkspaceMember,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="hosted_rooms",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["workspace", "is_active"]),
        ]

    def __str__(self) -> str:
        return f"{self.room_name} ({self.workspace.key})"


class RoomParticipant(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    room = models.ForeignKey(
        VideoRoom, on_delete=models.CASCADE, related_name="participants"
    )
    member = models.ForeignKey(
        WorkspaceMember, on_delete=models.CASCADE, related_name="room_sessions"
    )
    mode = models.CharField(
        max_length=16, choices=VideoRoom.MODE_CHOICES, default=VideoRoom.MODE_VIDEO
    )
    audio_enabled = models.BooleanField(default=True)
    video_enabled = models.BooleanField(default=True)
    screen_sharing = models.BooleanField(default=False)
    hand_raised = models.BooleanField(default=False)
    joined_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["room", "member"],
                name="unique_member_per_video_room",
            ),
        ]
        indexes = [
            models.Index(fields=["room", "last_seen_at"]),
        ]


class RoomSignal(models.Model):
    room = models.ForeignKey(
        VideoRoom, on_delete=models.CASCADE, related_name="signals"
    )
    sender = models.ForeignKey(
        WorkspaceMember, on_delete=models.CASCADE, related_name="sent_signals"
    )
    target = models.ForeignKey(
        WorkspaceMember,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="received_signals",
    )
    signal_type = models.CharField(max_length=32)
    payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        indexes = [
            models.Index(fields=["room", "id"]),
            models.Index(fields=["room", "target", "id"]),
        ]


class Folder(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="folders"
    )
    parent = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="subfolders",
    )
    name = models.CharField(max_length=255)
    created_by = models.ForeignKey(
        WorkspaceMember,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_folders",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "parent", "name"],
                name="unique_folder_name_per_parent",
            ),
        ]

    def __str__(self) -> str:
        return f"Folder({self.name} @ {self.workspace.key})"


class UploadedFile(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="files"
    )
    folder = models.ForeignKey(
        Folder,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="files",
    )
    original_name = models.CharField(max_length=255)
    storage_key = models.CharField(max_length=512)
    mime_type = models.CharField(max_length=128, default="application/octet-stream")
    size_bytes = models.BigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True)
    uploaded_by = models.ForeignKey(
        WorkspaceMember,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="uploaded_files",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["workspace", "folder"]),
            models.Index(fields=["workspace", "created_at"]),
            models.Index(fields=["workspace", "size_bytes"]),
        ]

    def __str__(self) -> str:
        return f"File({self.original_name} @ {self.workspace.key})"


class AccessInvitation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="invitations"
    )
    token = models.CharField(
        max_length=64, unique=True, default=generate_invite_token, db_index=True
    )
    label = models.CharField(max_length=100, blank=True)
    role = models.CharField(
        max_length=20,
        choices=[
            (WorkspaceMember.ROLE_MEMBER, "Member"),
            (WorkspaceMember.ROLE_GUEST, "Guest"),
        ],
        default=WorkspaceMember.ROLE_MEMBER,
    )
    max_uses = models.PositiveIntegerField(default=25)
    uses_count = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField(null=True, blank=True)
    is_revoked = models.BooleanField(default=False)
    created_by = models.ForeignKey(
        WorkspaceMember,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_invitations",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def is_valid(self) -> bool:
        if self.is_revoked:
            return False
        if self.max_uses and self.uses_count >= self.max_uses:
            return False
        if self.expires_at and timezone.now() > self.expires_at:
            return False
        return True


class ActivityLog(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="activity_logs"
    )
    actor = models.ForeignKey(
        WorkspaceMember,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="activities",
    )
    action = models.CharField(max_length=64)
    summary = models.CharField(max_length=255)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["workspace", "-created_at"]),
        ]


class ChatChannel(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="chat_channels"
    )
    name = models.CharField(max_length=64, default="General")
    created_by = models.ForeignKey(
        WorkspaceMember,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_chat_channels",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "name"],
                name="unique_chat_channel_name_per_workspace",
            ),
        ]

    def __str__(self) -> str:
        return f"ChatChannel({self.name} @ {self.workspace.key})"


class ChatMessage(models.Model):
    TYPE_TEXT = "text"
    TYPE_AUDIO = "audio"
    TYPE_CHOICES = [
        (TYPE_TEXT, "Text"),
        (TYPE_AUDIO, "Voice Note"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="chat_messages"
    )
    channel = models.ForeignKey(
        ChatChannel,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="messages",
    )
    sender = models.ForeignKey(
        WorkspaceMember,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="chat_messages",
    )
    sender_name = models.CharField(max_length=64)
    msg_type = models.CharField(
        max_length=16, choices=TYPE_CHOICES, default=TYPE_TEXT
    )
    text = models.TextField(blank=True, default="")
    audio_storage_key = models.CharField(max_length=512, blank=True, default="")
    audio_mime = models.CharField(max_length=64, blank=True, default="")
    audio_duration_ms = models.PositiveIntegerField(default=0)
    reply_to = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="replies",
    )
    reactions = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["workspace", "is_active"]),
        ]
        indexes = [
            models.Index(fields=["workspace", "created_at"]),
        ]
        indexes = [
            models.Index(fields=["workspace", "created_at"]),
            models.Index(fields=["workspace", "channel", "updated_at"]),
        ]


class StoredBlob(models.Model):
    """Persistent database-backed binary blob store for ephemeral/serverless deployments without S3."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        Workspace,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="stored_blobs",
    )
    storage_key = models.CharField(max_length=512, unique=True, db_index=True)
    content = models.BinaryField()
    size_bytes = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["workspace", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"StoredBlob({self.storage_key}, {self.size_bytes}B)"

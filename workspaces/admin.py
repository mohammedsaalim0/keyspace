from django.contrib import admin

from .models import (
    AccessInvitation,
    ActivityLog,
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

admin.site.register(Workspace)
admin.site.register(WorkspaceMember)
admin.site.register(TextDocument)
admin.site.register(DocumentRevision)
admin.site.register(VideoRoom)
admin.site.register(Folder)
admin.site.register(UploadedFile)
admin.site.register(AccessInvitation)
admin.site.register(ActivityLog)
admin.site.register(ChatChannel)
admin.site.register(ChatMessage)

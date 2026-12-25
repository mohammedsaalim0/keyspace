"""URL routes for KeySpace pages and REST APIs."""

from django.urls import path

from . import views

urlpatterns = [
    # Pages & PWA
    path("", views.index_view, name="index"),
    path("w/<slug:key>/", views.workspace_page_view, name="workspace_page"),
    path("health/", views.health_check_view, name="health_check"),
    path("health/ready/", views.health_ready_view, name="health_ready"),
    path("sw.js", views.service_worker_view, name="service_worker"),
    path("manifest.webmanifest", views.manifest_view, name="manifest"),
    path("robots.txt", views.robots_txt_view, name="robots_txt"),
    path("favicon.ico", views.favicon_view, name="favicon"),
    # Module D: Workspace Management
    path("api/workspaces/check-key/", views.check_key_view, name="api_check_key"),
    path("api/workspaces/create/", views.create_workspace_api, name="api_create_workspace"),
    path("api/workspaces/join/", views.join_workspace_api, name="api_join_workspace"),
    path(
        "api/workspaces/<uuid:workspace_id>/status/",
        views.workspace_join_status_api,
        name="api_workspace_join_status",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/",
        views.workspace_detail_api,
        name="api_workspace_detail",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/settings/",
        views.workspace_settings_api,
        name="api_workspace_settings",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/delete/",
        views.workspace_delete_api,
        name="api_workspace_delete",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/leave/",
        views.workspace_leave_api,
        name="api_workspace_leave",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/members/<uuid:member_id>/action/",
        views.member_action_api,
        name="api_member_action",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/invitations/",
        views.create_invitation_api,
        name="api_create_invitation",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/invitations/<uuid:invite_id>/",
        views.revoke_invitation_api,
        name="api_revoke_invitation",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/qr/",
        views.workspace_qr_api,
        name="api_workspace_qr",
    ),
    # Module A: Text Sharing
    path(
        "api/workspaces/<uuid:workspace_id>/documents/",
        views.documents_collection_api,
        name="api_documents_collection",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/documents/<uuid:doc_id>/",
        views.document_detail_api,
        name="api_document_detail",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/documents/<uuid:doc_id>/export/",
        views.document_export_api,
        name="api_document_export",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/documents/<uuid:doc_id>/restore/",
        views.document_restore_api,
        name="api_document_restore",
    ),
    # Module C: File & Folder Sharing
    path(
        "api/workspaces/<uuid:workspace_id>/files/",
        views.files_list_api,
        name="api_files_list",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/files/upload/",
        views.files_upload_api,
        name="api_files_upload",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/files/presign/",
        views.files_presign_upload_api,
        name="api_files_presign",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/files/confirm/",
        views.files_confirm_upload_api,
        name="api_files_confirm",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/files/zip/",
        views.folder_zip_download_api,
        name="api_root_zip_download",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/files/<uuid:file_id>/",
        views.file_detail_api,
        name="api_file_detail",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/files/<uuid:file_id>/download/",
        views.file_download_api,
        name="api_file_download",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/folders/",
        views.folder_create_api,
        name="api_folder_create",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/folders/<uuid:folder_id>/",
        views.folder_detail_api,
        name="api_folder_detail",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/folders/<uuid:folder_id>/zip/",
        views.folder_zip_download_api,
        name="api_folder_zip_download",
    ),
    # Module B: Room Sharing
    path(
        "api/workspaces/<uuid:workspace_id>/rooms/",
        views.rooms_collection_api,
        name="api_rooms_collection",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/rooms/<uuid:room_id>/",
        views.room_detail_api,
        name="api_room_detail",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/rooms/<uuid:room_id>/token/",
        views.room_token_api,
        name="api_room_token",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/rooms/<uuid:room_id>/join/",
        views.room_join_api,
        name="api_room_join",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/rooms/<uuid:room_id>/signal/",
        views.room_signal_api,
        name="api_room_signal",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/rooms/<uuid:room_id>/poll/",
        views.room_poll_api,
        name="api_room_poll",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/rooms/<uuid:room_id>/heartbeat/",
        views.room_heartbeat_api,
        name="api_room_heartbeat",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/rooms/<uuid:room_id>/moderate/",
        views.room_moderate_api,
        name="api_room_moderate",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/rooms/<uuid:room_id>/leave/",
        views.room_leave_api,
        name="api_room_leave",
    ),
    # Module E: Key Chat
    path(
        "api/workspaces/<uuid:workspace_id>/chat/",
        views.chat_messages_api,
        name="api_chat_messages",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/chat/channels/",
        views.chat_channels_api,
        name="api_chat_channels",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/chat/channels/<uuid:channel_id>/",
        views.chat_channel_delete_api,
        name="api_chat_channel_delete",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/chat/activity/",
        views.chat_activity_api,
        name="api_chat_activity",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/chat/<uuid:msg_id>/audio/",
        views.chat_audio_stream_api,
        name="api_chat_audio",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/chat/<uuid:msg_id>/react/",
        views.chat_message_react_api,
        name="api_chat_react",
    ),
    path(
        "api/workspaces/<uuid:workspace_id>/chat/<uuid:msg_id>/",
        views.chat_message_delete_api,
        name="api_chat_message_delete",
    ),
]

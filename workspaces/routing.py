"""WebSocket URL routing for KeySpace."""

from django.urls import path

from . import consumers

websocket_urlpatterns = [
    path("ws/workspace/<uuid:workspace_id>/", consumers.WorkspaceConsumer.as_asgi()),
    path(
        "ws/room/<uuid:workspace_id>/<uuid:room_id>/",
        consumers.RoomConsumer.as_asgi(),
    ),
]

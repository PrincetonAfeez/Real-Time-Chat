from django.urls import path

from realtime.consumers import RoomConsumer

websocket_urlpatterns = [
    path("ws/workspaces/<int:workspace_id>/rooms/<int:room_id>/", RoomConsumer.as_asgi()),
]

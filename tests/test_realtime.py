import json
import threading
import time
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import app as application

PASSWORD = "correct-horse-battery-1"


def _access_token(client: TestClient) -> str:
    header = client.headers["Authorization"]
    return header.removeprefix("Bearer ")


def _create_room(client: TestClient, name: str = "general") -> str:
    response = client.post("/api/v1/chat/rooms", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _register_member(client: TestClient, email: str = "alice@example.com") -> str:
    response = client.post(
        "/api/v1/users",
        json={
            "email": email,
            "display_name": "Alice",
            "full_name": "Alice Johnson",
            "password": PASSWORD,
        },
    )
    assert response.status_code == 201, response.text
    login = client.post(
        "/api/v1/auth/login", json={"email": email, "password": PASSWORD}
    )
    assert login.status_code == 200, login.text
    return login.json()["access_token"]


def _use_token(client: TestClient, token: str) -> None:
    client.headers["Authorization"] = f"Bearer {token}"


def _receive_type(websocket, expected: str) -> dict:
    for _ in range(10):
        event = websocket.receive_json()
        if event["type"] == expected:
            return event
    raise AssertionError(f"did not receive event type {expected!r}")


def _join(client: TestClient, room_id: str) -> None:
    response = client.post(f"/api/v1/chat/rooms/{room_id}/join")
    assert response.status_code == 200, response.text


def test_room_membership_history_and_duplicate_message(client: TestClient) -> None:
    room_id = _create_room(client)

    created = client.post(
        f"/api/v1/chat/rooms/{room_id}/messages",
        json={"client_message_id": "m-1", "content": "hello room"},
    )
    assert created.status_code == 201, created.text
    message = created.json()
    assert message["seq"] == 1
    assert message["content"] == "hello room"

    duplicate = client.post(
        f"/api/v1/chat/rooms/{room_id}/messages",
        json={"client_message_id": "m-1", "content": "hello room"},
    )
    assert duplicate.status_code == 200
    assert duplicate.json()["id"] == message["id"]

    history = client.get(f"/api/v1/chat/rooms/{room_id}/messages")
    assert history.status_code == 200
    body = history.json()
    assert len(body["items"]) == 1
    assert body["next_after_seq"] == 1

    after = client.get(f"/api/v1/chat/rooms/{room_id}/messages?after_seq=1")
    assert after.json()["items"] == []

    alice_token = _register_member(client)
    _use_token(client, alice_token)
    denied = client.get(f"/api/v1/chat/rooms/{room_id}/messages")
    assert denied.status_code == 403
    assert denied.headers["content-type"].startswith("application/problem+json")

    joined = client.post(f"/api/v1/chat/rooms/{room_id}/join")
    assert joined.status_code == 200
    assert joined.json()["joined"] is True
    assert client.get(f"/api/v1/chat/rooms/{room_id}/messages").status_code == 200

    joined_again = client.post(f"/api/v1/chat/rooms/{room_id}/join")
    assert joined_again.status_code == 200
    assert joined_again.json()["joined"] is False

    left = client.post(f"/api/v1/chat/rooms/{room_id}/leave")
    assert left.status_code == 204
    assert client.get(f"/api/v1/chat/rooms/{room_id}/messages").status_code == 403


def test_websocket_presence_and_message(client: TestClient) -> None:
    room_id = _create_room(client)
    token = _access_token(client)
    url = f"/api/v1/chat/rooms/{room_id}/ws?token={token}"

    with client.websocket_connect(url) as websocket:
        ready = _receive_type(websocket, "ready")
        assert ready["connection_id"]
        presence = _receive_type(websocket, "presence")
        me = client.get("/api/v1/auth/me")
        assert me.status_code == 200
        assert str(me.json()["id"]) in presence["users"]

        live_presence = client.get(f"/api/v1/chat/rooms/{room_id}/presence")
        assert live_presence.status_code == 200
        assert str(me.json()["id"]) in [
            user["id"] for user in live_presence.json()["users"]
        ]

        websocket.send_json({"type": "ping"})
        assert _receive_type(websocket, "pong") == {"type": "pong"}

        websocket.send_json(
            {"type": "message", "client_message_id": "ws-1", "content": "live hello"}
        )
        event = _receive_type(websocket, "message")
        assert event["message"]["content"] == "live hello"
        assert event["message"]["seq"] == 1

    history = client.get(f"/api/v1/chat/rooms/{room_id}/messages")
    assert [item["client_message_id"] for item in history.json()["items"]] == ["ws-1"]

    for _ in range(100):
        after_close = client.get(f"/api/v1/chat/rooms/{room_id}/presence")
        assert after_close.status_code == 200
        if after_close.json()["users"] == []:
            break
        time.sleep(0.05)
    else:
        raise AssertionError("presence was not cleared after the WebSocket closed")


def test_websocket_fans_out_to_two_members(client: TestClient) -> None:
    room_id = _create_room(client)
    admin_token = _access_token(client)
    alice_token = _register_member(client)
    _use_token(client, alice_token)
    _join(client, room_id)

    with (
        client.websocket_connect(
            f"/api/v1/chat/rooms/{room_id}/ws?token={admin_token}"
        ) as admin_ws,
        client.websocket_connect(
            f"/api/v1/chat/rooms/{room_id}/ws?token={alice_token}"
        ) as alice_ws,
    ):
        _receive_type(admin_ws, "presence")
        _receive_type(alice_ws, "presence")
        admin_ws.send_json(
            {
                "type": "message",
                "client_message_id": "fanout-1",
                "content": "to everyone",
            }
        )
        for websocket in (admin_ws, alice_ws):
            event = _receive_type(websocket, "message")
            assert event["message"]["content"] == "to everyone"


def test_websocket_rechecks_membership_before_post(client: TestClient) -> None:
    room_id = _create_room(client)
    token = _access_token(client)
    url = f"/api/v1/chat/rooms/{room_id}/ws?token={token}"

    with client.websocket_connect(url) as websocket:
        _receive_type(websocket, "ready")
        _receive_type(websocket, "presence")
        left = client.post(f"/api/v1/chat/rooms/{room_id}/leave")
        assert left.status_code == 204

        websocket.send_json(
            {"type": "message", "client_message_id": "left-1", "content": "still here?"}
        )
        error = _receive_type(websocket, "error")
        assert error["code"] == "forbidden"
        with pytest.raises(WebSocketDisconnect) as exc_info:
            websocket.receive_json()

    assert exc_info.value.code == 4403


def test_sse_replays_history_and_requires_token(client: TestClient) -> None:
    room_id = _create_room(client)
    token = _access_token(client)
    created = client.post(
        f"/api/v1/chat/rooms/{room_id}/messages",
        json={"client_message_id": "sse-1", "content": "replay me"},
    )
    assert created.status_code == 201

    missing = client.get(f"/api/v1/chat/rooms/{room_id}/events")
    assert missing.status_code == 401

    with client.stream(
        "GET",
        f"/api/v1/chat/rooms/{room_id}/events?token={token}",
        headers={"Last-Event-ID": "0"},
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        lines: list[str] = []
        for line in response.iter_lines():
            lines.append(line)
            if line.startswith("data: "):
                break

    assert "event: message" in lines
    assert "id: 1" in lines
    data_line = next(line for line in lines if line.startswith("data: "))
    assert "replay me" in data_line


def test_sse_receives_live_message(client: TestClient) -> None:
    room_id = _create_room(client)
    token = _access_token(client)
    url = f"/api/v1/chat/rooms/{room_id}/events?token={token}"
    received: dict[str, object] = {}

    def read_stream() -> None:
        with client.stream("GET", url) as response:
            assert response.status_code == 200
            for line in response.iter_lines():
                if not line.startswith("data: "):
                    continue
                event = json.loads(line.removeprefix("data: "))
                if event.get("type") == "message":
                    received["event"] = event
                    break

    thread = threading.Thread(target=read_stream)
    thread.start()
    try:
        for _ in range(100):
            presence = client.get(f"/api/v1/chat/rooms/{room_id}/presence")
            if presence.json()["users"]:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("SSE stream did not register presence")

        created = client.post(
            f"/api/v1/chat/rooms/{room_id}/messages",
            json={"client_message_id": "live-sse", "content": "live sse"},
        )
        assert created.status_code == 201
    finally:
        thread.join(timeout=10)

    assert not thread.is_alive()
    event = received.get("event")
    assert isinstance(event, dict)
    assert event["message"]["content"] == "live sse"


def test_sse_replay_loops_past_batch_limit(client: TestClient) -> None:
    room_id = _create_room(client)
    token = _access_token(client)
    for index in range(3):
        created = client.post(
            f"/api/v1/chat/rooms/{room_id}/messages",
            json={"client_message_id": f"batch-{index}", "content": f"message {index}"},
        )
        assert created.status_code == 201

    settings = application.state.settings
    original_limit = settings.chat_replay_limit
    settings.chat_replay_limit = 1
    try:
        with client.stream(
            "GET",
            f"/api/v1/chat/rooms/{room_id}/events?token={token}",
        ) as response:
            assert response.status_code == 200
            seqs: list[int] = []
            for line in response.iter_lines():
                if line.startswith("data: "):
                    event = json.loads(line.removeprefix("data: "))
                    seqs.append(event["message"]["seq"])
                    if len(seqs) == 3:
                        break
    finally:
        settings.chat_replay_limit = original_limit

    assert seqs == [1, 2, 3]


def test_websocket_rejects_non_member(client: TestClient) -> None:
    room_id = _create_room(client)
    alice_token = _register_member(client)

    with (
        client.websocket_connect(
            f"/api/v1/chat/rooms/{room_id}/ws?token={alice_token}"
        ) as websocket,
        pytest.raises(WebSocketDisconnect) as exc_info,
    ):
        websocket.receive_json()

    assert exc_info.value.code == 4403


def test_websocket_rejects_invalid_token(client: TestClient) -> None:
    room_id = _create_room(client)

    with (
        client.websocket_connect(
            f"/api/v1/chat/rooms/{room_id}/ws?token=not-a-token"
        ) as websocket,
        pytest.raises(WebSocketDisconnect) as exc_info,
    ):
        websocket.receive_json()

    assert exc_info.value.code == 4401


def test_message_sequence_is_monotonic(client: TestClient) -> None:
    room_id = _create_room(client)
    for index in range(3):
        response = client.post(
            f"/api/v1/chat/rooms/{room_id}/messages",
            json={"client_message_id": f"seq-{index}", "content": f"message {index}"},
        )
        assert response.status_code == 201
        assert response.json()["seq"] == index + 1

    history = client.get(f"/api/v1/chat/rooms/{room_id}/messages?limit=2")
    body = history.json()
    assert [item["seq"] for item in body["items"]] == [1, 2]
    assert body["next_after_seq"] == 2

    rest = client.get(f"/api/v1/chat/rooms/{room_id}/messages?after_seq=2")
    assert [item["seq"] for item in rest.json()["items"]] == [3]


def test_presence_ignores_other_rooms(client: TestClient) -> None:
    room_id = _create_room(client)
    other_room_id = _create_room(client, name="other")
    token = _access_token(client)

    with client.websocket_connect(
        f"/api/v1/chat/rooms/{room_id}/ws?token={token}"
    ) as websocket:
        _receive_type(websocket, "presence")
        presence = client.get(f"/api/v1/chat/rooms/{other_room_id}/presence")
        assert presence.status_code == 200
        assert presence.json()["users"] == []


def test_room_ids_are_uuids(client: TestClient) -> None:
    room_id = _create_room(client)
    UUID(room_id)

import json
import os
import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from rc_dashboard.app import create_app
from rc_dashboard.config import Actions, Settings, load_settings
from rc_dashboard.operations import Operations

ORIGIN = "https://laptop.test.ts.net"
PASSWORD = "test dashboard passphrase"
SHELL_URL = "wss://laptop.test.ts.net/ws/shell"


class FakeOperations(Operations):
    def start(self):
        pass

    async def poweroff(self):
        self.shutdown_accepted = True
        return True, "", 200


@pytest.fixture
def dashboard(tmp_path):
    actions = Actions(commands={"uptime": {"label": "Uptime", "argv": ["/usr/bin/uptime"], "cwd": "/"}})
    settings = Settings(ORIGIN, PasswordHasher(time_cost=1, memory_cost=1024).hash(PASSWORD), actions, Path(tmp_path))
    operations = FakeOperations(actions)
    with TestClient(create_app(settings, operations), base_url=ORIGIN) as client:
        yield client, operations


def sign_in(client):
    response = client.post("/api/login", headers={"Origin": ORIGIN}, json={"passphrase": PASSWORD})
    assert response.status_code == 200
    assert "Secure" in response.headers["set-cookie"]
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "SameSite=strict" in response.headers["set-cookie"]
    return {"Origin": ORIGIN, "X-CSRF-Token": response.json()["csrf"]}


def test_origin_session_and_command_allowlist(dashboard):
    client, _ = dashboard
    assert client.get("/api/state").status_code == 401
    assert client.post("/api/login", json={"passphrase": PASSWORD}).status_code == 403
    headers = sign_in(client)
    assert client.get("/api/state").json()["catalog"]["commands"] == [{"id": "uptime", "label": "Uptime"}]
    assert client.post("/api/commands/uptime/run", headers={"Origin": ORIGIN}).status_code == 403
    assert client.post("/api/commands/unknown/run", headers=headers).status_code == 404
    assert client.post("/api/commands/uptime/run", headers=headers, json={"argv": ["sh"]}).status_code == 400
    assert client.post("/api/commands/uptime/run", headers=headers).status_code == 202
    assert client.post("/api/logout", headers=headers).status_code == 200
    assert client.get("/api/state").status_code == 401


def test_websocket_requires_own_origin_and_session(dashboard):
    client, _ = dashboard
    url = "wss://laptop.test.ts.net/ws"
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(url, headers={"Origin": ORIGIN}):
        pytest.fail("WebSocket opened without a session")
    sign_in(client)
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(url, headers={"Origin": "https://example.com"}):
        pytest.fail("WebSocket opened from the wrong origin")
    with client.websocket_connect(url, headers={"Origin": ORIGIN}) as socket:
        assert socket.receive_json()["state"]["runs"] == []
        socket.send_text("poweroff")
        assert socket.receive()["code"] == 1008


def test_authenticated_state_contains_telemetry_and_streams_changes(dashboard):
    client, operations = dashboard
    operations.battery = {"percent": 82.5, "plugged_in": False}
    row = {"pid": 123, "name": "worker", "cpu_percent": 134.0, "ram_bytes": 32768}
    operations.processes = {"by_cpu": [row], "by_ram": [row]}

    sign_in(client)
    snapshot = client.get("/api/state").json()
    assert snapshot["battery"] == operations.battery
    assert snapshot["processes"] == operations.processes

    with client.websocket_connect("wss://laptop.test.ts.net/ws", headers={"Origin": ORIGIN}) as socket:
        assert socket.receive_json()["state"]["processes"] == snapshot["processes"]
        operations.battery = {"percent": 82.0, "plugged_in": True}
        operations.processes = {"by_cpu": [], "by_ram": []}
        updated = socket.receive_json()["state"]
        assert updated["battery"] == operations.battery
        assert updated["processes"] == operations.processes


def test_poweroff_requires_passphrase_again(dashboard):
    client, operations = dashboard
    headers = sign_in(client)
    assert client.post("/api/poweroff", headers=headers, json={"passphrase": "incorrect"}).status_code == 401
    assert not operations.shutdown_accepted
    assert client.post("/api/poweroff", headers=headers, json={"passphrase": PASSWORD}).status_code == 200
    assert operations.shutdown_accepted


def test_passphrase_input_is_bounded_and_not_echoed(dashboard):
    client, _ = dashboard
    invalid = "sensitive" * 50
    response = client.post("/api/login", headers={"Origin": ORIGIN}, json={"passphrase": invalid})
    assert response.status_code == 422
    assert invalid not in response.text
    response = client.post("/api/login", headers={"Origin": ORIGIN}, json={"passphrase": invalid * 20})
    assert response.status_code == 413


def test_legacy_server_config_is_ignored(tmp_path):
    (tmp_path / "origin").write_text(ORIGIN)
    (tmp_path / "password.hash").write_text(PasswordHasher(time_cost=1, memory_cost=1024).hash(PASSWORD))
    (tmp_path / "index.html").touch()
    action_text = """
[commands.uptime]
label = "Uptime"
argv = ["/usr/bin/uptime"]
cwd = "/"

[servers.demo]
unit = "rc-demo.service"
label = "Demo"
"""
    actions_file = tmp_path / "actions.toml"
    actions_file.write_text(action_text)
    settings = load_settings(tmp_path, tmp_path)
    assert list(settings.actions.commands) == ["uptime"]
    assert actions_file.read_text() == action_text


def test_removed_server_api_and_shell_authorization(dashboard):
    client, _ = dashboard
    payload = {"passphrase": PASSWORD}
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(SHELL_URL, headers={"Origin": ORIGIN}):
        pytest.fail("Shell WebSocket opened without a session")
    assert client.post("/api/shell/ticket", headers={"Origin": ORIGIN}, json=payload).status_code == 401
    headers = sign_in(client)
    assert client.post("/api/servers/demo/start", headers=headers).status_code == 404
    state = client.get("/api/state").json()
    assert "servers" not in state and "servers" not in state["catalog"]
    assert client.post("/api/shell/ticket", headers={"Origin": ORIGIN}, json=payload).status_code == 403
    assert client.post("/api/shell/ticket", headers={**headers, "Origin": "https://example.com"},
                       json=payload).status_code == 403
    assert client.post("/api/shell/ticket", headers=headers, json={"passphrase": "wrong"}).status_code == 401
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(SHELL_URL, headers={"Origin": "https://example.com"}):
        pytest.fail("Shell WebSocket opened from a different origin")


def shell_ticket(client, headers):
    response = client.post("/api/shell/ticket", headers=headers, json={"passphrase": PASSWORD})
    assert response.status_code == 200
    return response.json()["ticket"]


def handshake(socket, ticket):
    socket.send_json({"ticket": ticket, "cols": 80, "rows": 24})


def test_shell_ticket_expires_and_is_bound_to_session(dashboard, monkeypatch):
    from rc_dashboard import app

    client, _ = dashboard
    now = 100
    monkeypatch.setattr(app, "time", SimpleNamespace(monotonic=lambda: now))
    headers = sign_in(client)
    # A second client with its own authenticated cookie cannot redeem this ticket.
    ticket = shell_ticket(client, headers)
    client.cookies.clear()
    other = sign_in(client)
    with client.websocket_connect(SHELL_URL, headers={"Origin": ORIGIN}) as socket:
        handshake(socket, ticket)
        assert socket.receive()["code"] == 1008
    expiring = shell_ticket(client, other)
    now += app.SHELL_TICKET_SECONDS
    with client.websocket_connect(SHELL_URL, headers={"Origin": ORIGIN}) as socket:
        handshake(socket, expiring)
        assert socket.receive()["code"] == 1008


def terminal_output(socket, pattern):
    output = bytearray()
    while True:
        message = socket.receive()
        assert message["type"] == "websocket.send", message
        output.extend(message["bytes"])
        socket.send_text("ack")
        match = re.search(pattern, output)
        if match:
            return match


@pytest.mark.skipif(os.geteuid() == 0, reason="dashboard shells require an unprivileged account")
@pytest.mark.parametrize("end", ["exit", "disconnect", "logout"])
def test_shell_pty_and_cleanup(dashboard, tmp_path, monkeypatch, end):
    from rc_dashboard import shell

    client, _ = dashboard
    (tmp_path / ".bashrc").write_text("PS1='PTY_TEST> '\n")
    monkeypatch.setattr(shell, "pwd", SimpleNamespace(getpwuid=lambda _: SimpleNamespace(
        pw_shell="/bin/bash", pw_dir=str(tmp_path), pw_name="tester",
    )))
    headers = sign_in(client)
    ticket = shell_ticket(client, headers)
    with client.websocket_connect(SHELL_URL, headers={"Origin": ORIGIN}) as socket:
        handshake(socket, ticket)
        assert socket.receive_json() == {"type": "ready"}
        assert client.post("/api/shell/ticket", headers=headers,
                           json={"passphrase": PASSWORD}).status_code == 409
        socket.send_json({"type": "resize", "rows": 32, "cols": 70})
        socket.send_bytes(b'printf "\\nPID_%s\\n" "$$"; stty size\r')
        pid = int(terminal_output(socket, rb"PID_(\d+)\r\n32 70\r\n").group(1))
        if end == "exit":
            socket.send_bytes(b"""python3 -c 'import time; print("WAIT_"+"FOR_INT", flush=True); time.sleep(30)'\r""")
            terminal_output(socket, rb"WAIT_FOR_INT\r\n")
            socket.send_bytes(b'\x03')
            terminal_output(socket, rb"PTY_TEST> ")
            socket.send_bytes(b'printf "\\nINT_%s\\n" "$?"; exit 7\r')
            terminal_output(socket, rb"\r\nINT_130\r\n")
            while True:
                message = socket.receive()
                if "text" in message:
                    assert json.loads(message["text"]) == {"type": "exit", "code": 7}
                    break
                assert "bytes" in message
                socket.send_text("ack")
            assert socket.receive()["code"] == 1000
        if end == "logout":
            assert client.post("/api/logout", headers=headers).status_code == 200
            message = socket.receive()
            if "bytes" in message:
                # The browser may already have a terminal frame queued.
                message = socket.receive()
            assert message["code"] == 1008
    deadline = time.monotonic() + 2
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        assert time.monotonic() < deadline, f"Shell process {pid} survived {end}"
        time.sleep(0.01)
    if end != "logout":
        with client.websocket_connect(SHELL_URL, headers={"Origin": ORIGIN}) as socket:
            handshake(socket, ticket)
            assert socket.receive()["code"] == 1008

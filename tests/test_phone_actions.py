import errno
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

from rc_dashboard.app import create_app
from rc_dashboard.config import Actions, Settings
from rc_dashboard.operations import Operations
from rc_dashboard.transfers import TransferStore, UPLOAD_LIMIT

ORIGIN = "https://laptop.test.ts.net"
PASSWORD = "test dashboard passphrase"
WINDOW_ID = "f8dd32ee-708a-415b-89dd-79f73813e097"
WINDOW_CLOSE = f"/api/windows/{WINDOW_ID}/close"
WINDOW_FOCUS = f"/api/windows/{WINDOW_ID}/focus"
WINDOW_CALL = ["/usr/bin/busctl", "--user", "--json=short", "--auto-start=no", "call",
               "org.rcdashboard.Windows", "/org/rcdashboard/Windows", "org.rcdashboard.Windows"]
PHONE_MESSAGES = "/api/messages/phone"


class IdleOperations(Operations):
    def start(self):
        pass


class PhoneActionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.transfers = self.root / "Dashboard Transfers"
        actions = Actions()
        password_hash = PasswordHasher(time_cost=1, memory_cost=1024).hash(PASSWORD)
        settings = Settings(ORIGIN, password_hash, actions, self.root, transfer_dir=self.transfers)
        self.operations = IdleOperations(actions)
        self.client = self.enterContext(TestClient(create_app(settings, self.operations), base_url=ORIGIN))

    def sign_in(self):
        result = self.client.post("/api/login", headers={"Origin": ORIGIN}, json={"passphrase": PASSWORD})
        self.assertEqual(result.status_code, 200)
        return {"Origin": ORIGIN, "X-CSRF-Token": result.json()["csrf"]}

    def test_previous_lock_url_still_works(self):
        headers = self.sign_in()
        with patch.object(self.operations, "lock_screen", new=AsyncMock(return_value=(True, ""))) as lock:
            response = self.client.post("/api/lock", headers=headers)
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json(), {"ok": True})
            lock.assert_awaited_once_with()

    def test_windows_are_in_authenticated_state_and_live_updates(self):
        self.assertEqual(self.client.get("/api/state").status_code, 401)
        headers = self.sign_in()
        reply = {"type": "a(sssb)", "data": [[[WINDOW_ID, "Editor", "Notes 🍵", True]]]}
        with patch("rc_dashboard.operations.execute", new=AsyncMock(return_value=(0, json.dumps(reply)))) as execute:
            self.operations.windows = self.client.portal.call(self.operations.list_windows)
            execute.assert_awaited_once_with([*WINDOW_CALL, "ListWindows"], timeout=3, output_limit=512 * 1024)
        self.assertIsNone(self.client.get("/api/state").json()["windows"])
        self.operations.desktop_available = True
        expected = [{"id": WINDOW_ID, "app": "Editor", "title": "Notes 🍵", "can_close": True}]
        self.assertEqual(self.client.get("/api/state", headers=headers).json()["windows"], expected)
        with self.client.websocket_connect("wss://laptop.test.ts.net/ws", headers={"Origin": ORIGIN}) as socket:
            self.assertEqual(socket.receive_json()["state"]["windows"], expected)
            self.operations.windows = []
            self.assertEqual(socket.receive_json()["state"]["windows"], [])

    def test_close_window_requires_authorization_and_sends_a_single_window_id(self):
        self.assertEqual(self.client.post(WINDOW_CLOSE).status_code, 401)
        headers = self.sign_in()
        reply = {"type": "s", "data": ["requested"]}
        with patch.object(self.operations, "check_desktop", new=AsyncMock(return_value=True)), \
                patch("rc_dashboard.operations.execute", new=AsyncMock(return_value=(0, json.dumps(reply)))) as execute:
            wrong_origin = {**headers, "Origin": "https://other.example"}
            self.assertEqual(self.client.post(WINDOW_CLOSE, headers=wrong_origin).status_code, 403)
            self.assertEqual(self.client.post(WINDOW_CLOSE, headers={"Origin": ORIGIN}).status_code, 403)
            self.assertEqual(self.client.post(WINDOW_CLOSE, headers=headers, json={}).status_code, 400)
            self.assertEqual(self.client.post("/api/windows/-1/close", headers=headers).status_code, 422)
            execute.assert_not_awaited()

            self.assertEqual(self.client.post(WINDOW_CLOSE, headers=headers).status_code, 202)
            execute.assert_awaited_once_with([*WINDOW_CALL, "CloseWindow", "s", WINDOW_ID],
                                            timeout=3, output_limit=512 * 1024)

    def test_close_window_reports_session_and_window_availability(self):
        headers = self.sign_in()
        with patch.object(self.operations, "check_desktop", new=AsyncMock(return_value=False)), \
                patch("rc_dashboard.operations.execute", new=AsyncMock()) as execute:
            self.assertEqual(self.client.post(WINDOW_CLOSE, headers=headers).status_code, 409)
            execute.assert_not_awaited()
        with patch.object(self.operations, "check_desktop", new=AsyncMock(return_value=True)), \
                patch("rc_dashboard.operations.execute", new=AsyncMock()) as execute:
            for result, status in (("missing", 404), ("blocked", 409)):
                execute.return_value = 0, json.dumps({"type": "s", "data": [result]})
                self.assertEqual(self.client.post(WINDOW_CLOSE, headers=headers).status_code, status)
            execute.side_effect = TimeoutError
            self.assertEqual(self.client.post(WINDOW_CLOSE, headers=headers).status_code, 503)

    def test_focus_window_requires_authorization_and_uses_the_selected_id(self):
        self.assertEqual(self.client.post(WINDOW_FOCUS).status_code, 401)
        headers = self.sign_in()
        reply = {"type": "s", "data": ["requested"]}
        with patch.object(self.operations, "check_desktop", new=AsyncMock(return_value=True)), \
                patch("rc_dashboard.operations.execute", new=AsyncMock(return_value=(0, json.dumps(reply)))) as execute:
            wrong_origin = {**headers, "Origin": "https://other.example"}
            self.assertEqual(self.client.post(WINDOW_FOCUS, headers=wrong_origin).status_code, 403)
            self.assertEqual(self.client.post(WINDOW_FOCUS, headers={"Origin": ORIGIN}).status_code, 403)
            self.assertEqual(self.client.post(WINDOW_FOCUS, headers=headers, json={}).status_code, 400)
            self.assertEqual(self.client.post("/api/windows/-1/focus", headers=headers).status_code, 422)
            execute.assert_not_awaited()

            response = self.client.post(WINDOW_FOCUS, headers=headers)
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json(), {"ok": True})
            execute.assert_awaited_once_with([*WINDOW_CALL, "FocusWindow", "s", WINDOW_ID],
                                            timeout=3, output_limit=512 * 1024)

    def test_focus_window_reports_signed_out_locked_missing_and_unavailable(self):
        headers = self.sign_in()
        with patch.object(self.operations, "check_desktop", new=AsyncMock(return_value=False)), \
                patch("rc_dashboard.operations.execute", new=AsyncMock()) as execute:
            response = self.client.post(WINDOW_FOCUS, headers=headers)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["detail"], "Sign in to GNOME on the laptop first.")
            execute.assert_not_awaited()

        with patch.object(self.operations, "check_desktop", new=AsyncMock(return_value=True)), \
                patch("rc_dashboard.operations.execute", new=AsyncMock()) as execute:
            for result, status, detail in (
                ("locked", 409, "Unlock GNOME on the laptop to focus a window."),
                ("missing", 404, "This window is no longer open."),
            ):
                execute.return_value = 0, json.dumps({"type": "s", "data": [result]})
                response = self.client.post(WINDOW_FOCUS, headers=headers)
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.json()["detail"], detail)
            execute.return_value = 1, "Unknown method FocusWindow"
            response = self.client.post(WINDOW_FOCUS, headers=headers)
            self.assertEqual(response.status_code, 503)
            self.assertIn("sign out of GNOME and back in", response.json()["detail"])

    def test_files_and_links_require_authorization(self):
        payload = {"url": "https://example.com"}
        self.assertEqual(self.client.get("/api/files").status_code, 401)
        self.assertEqual(self.client.get("/api/files/download?name=test.txt").status_code, 401)
        self.assertEqual(self.client.post("/api/files?name=test.txt", content=b"test").status_code, 401)
        self.assertEqual(self.client.post("/api/links/open", json=payload).status_code, 401)
        headers = self.sign_in()
        wrong_origin = {**headers, "Origin": "https://other.example"}
        self.assertEqual(self.client.post("/api/files?name=test.txt", content=b"test", headers=wrong_origin).status_code, 403)
        self.assertEqual(self.client.post("/api/links/open", headers={"Origin": ORIGIN}, json=payload).status_code, 403)

    def test_upload_download_and_keep_both_names(self):
        headers = self.sign_in()
        original_name = "café #1.txt"
        payloads = [b"\x00\x01first\xff", b"second"]
        saved_names = []
        for payload in payloads:
            response = self.client.post("/api/files", params={"name": original_name}, headers=headers, content=payload)
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json()["size"], len(payload))
            saved_names.append(response.json()["name"])
        self.assertEqual(saved_names, [original_name, "café #1 (2).txt"])
        (self.transfers / "from laptop.txt").write_bytes(b"local")
        state = self.client.get("/api/files").json()
        self.assertEqual(state["limit_bytes"], UPLOAD_LIMIT)
        self.assertCountEqual([file["name"] for file in state["files"]], [*saved_names, "from laptop.txt"])
        for name, payload in zip(saved_names, payloads):
            response = self.client.get("/api/files/download", params={"name": name})
            self.assertEqual(response.content, payload)
            self.assertEqual(response.headers["content-type"], "application/octet-stream")
            self.assertTrue(response.headers["content-disposition"].startswith("attachment; filename*=UTF-8''"))

    def test_files_are_confined_to_transfer_folder(self):
        headers = self.sign_in()
        secret = self.root / "outside.txt"
        secret.write_text("outside")
        self.transfers.mkdir()
        (self.transfers / "link.txt").symlink_to(secret)
        (self.transfers / "subfolder").mkdir()
        self.assertEqual(self.client.get("/api/files").json()["files"], [])
        for name in ("../outside.txt", "/outside.txt", "folder\\outside.txt", ".rc-upload-private"):
            with self.subTest(name=name):
                self.assertEqual(self.client.get("/api/files/download", params={"name": name}).status_code, 400)
                self.assertEqual(self.client.post("/api/files", params={"name": name}, headers=headers, content=b"x").status_code, 400)
        self.assertEqual(self.client.get("/api/files/download?name=link.txt").status_code, 404)
        self.assertEqual(self.client.get("/api/files/download?name=subfolder").status_code, 404)
        self.assertEqual(secret.read_text(), "outside")

    def test_upload_limit_and_disk_error(self):
        headers = self.sign_in()
        response = self.client.post("/api/files?name=large.bin", content=b"",
                                    headers={**headers, "Content-Length": str(UPLOAD_LIMIT + 1)})
        self.assertEqual(response.status_code, 413)
        with patch("rc_dashboard.transfers.UPLOAD_LIMIT", 4):
            response = self.client.post("/api/files?name=large.bin", content=iter([b"123", b"45"]), headers=headers)
        self.assertEqual(response.status_code, 413)
        self.assertEqual(list(self.transfers.iterdir()), [])
        with patch.object(TransferStore, "upload", side_effect=OSError(errno.ENOSPC, "disk full")):
            response = self.client.post("/api/files?name=full.bin", content=b"test", headers=headers)
        self.assertEqual(response.status_code, 507)

    def test_links_validate_scheme_and_use_one_argument(self):
        headers = self.sign_in()
        url = "https://example.com/a%20b?q=one&next=two#section"
        with patch.object(self.operations, "check_desktop", new=AsyncMock(return_value=True)), \
                patch("rc_dashboard.operations.execute", new=AsyncMock(return_value=(0, ""))) as execute:
            for invalid in ("file:///etc/passwd", "javascript:alert(1)", "custom.scheme://example.com", "http://",
                            "htpps:", "htpps:///example.com", "htpps://user:secret@example.com",
                            "hello", "https://user:secret@example.com", "user@example.com", "https://example.com\n",
                            "https://example.com:bad", "example.com:0"):
                response = self.client.post("/api/links/open", headers=headers, json={"url": invalid})
                self.assertEqual(response.status_code, 422, invalid)
            execute.assert_not_called()
            response = self.client.post("/api/links/open", headers=headers, json={"url": url})
            self.assertEqual(response.status_code, 202)
        args = execute.await_args.args[0]
        self.assertEqual(args[-3:], ["/usr/bin/firefox-esr", "--new-tab", url])
        with patch.object(self.operations, "check_desktop", new=AsyncMock(return_value=False)), \
                patch("rc_dashboard.operations.execute", new=AsyncMock()) as execute:
            response = self.client.post("/api/links/open", headers=headers, json={"url": url})
            self.assertEqual(response.status_code, 409)
            execute.assert_not_called()

    def test_links_normalize_web_addresses(self):
        headers = self.sign_in()
        with patch.object(self.operations, "check_desktop", new=AsyncMock(return_value=True)), \
                patch("rc_dashboard.operations.execute", new=AsyncMock(return_value=(0, ""))) as execute:
            for address, expected in (
                ("google.com", "https://google.com"),
                ("//example.com/page", "https://example.com/page"),
                ("example.com:8443/a?q=https://other.example#section", "https://example.com:8443/a?q=https://other.example#section"),
                ("localhost:8000", "https://localhost:8000"),
                ("http://localhost:8000", "http://localhost:8000"),
                ("http:localhost:8000", "http://localhost:8000"),
                ("https:/example.com/page", "https://example.com/page"),
                ("htpps:example.com/page", "https://example.com/page"),
                ("HTPPS://example.com/a%20b?q=one&next=two#section", "https://example.com/a%20b?q=one&next=two#section"),
            ):
                with self.subTest(address=address):
                    response = self.client.post("/api/links/open", headers=headers, json={"url": address})
                    self.assertEqual(response.status_code, 202)
                    self.assertEqual(execute.await_args.args[0][-3:], ["/usr/bin/firefox-esr", "--new-tab", expected])

    def test_message_requires_authorization_and_valid_text(self):
        payload = {"text": "hello"}
        self.assertEqual(self.client.post("/api/messages", json=payload).status_code, 401)
        headers = self.sign_in()
        self.assertEqual(self.client.post("/api/messages", headers={"Origin": ORIGIN}, json=payload).status_code, 403)
        wrong_origin = {**headers, "Origin": "https://other.example"}
        self.assertEqual(self.client.post("/api/messages", headers=wrong_origin, json=payload).status_code, 403)
        with patch.object(self.operations, "show_message", new=AsyncMock()) as show:
            for invalid in ("", " \n", "hi\x00", "a" * 4097):
                self.assertEqual(self.client.post("/api/messages", headers=headers, json={"text": invalid}).status_code, 422)
            self.assertEqual(self.client.post("/api/messages", headers=headers, content=b"x" * 65537).status_code, 413)
            show.assert_not_called()

    def test_phone_message_requires_authorization_and_valid_text(self):
        payload = {"text": "hello"}
        self.assertEqual(self.client.post(PHONE_MESSAGES, json=payload).status_code, 401)
        self.assertEqual(self.client.get("/api/state").status_code, 401)
        headers = self.sign_in()
        self.assertEqual(self.client.post(PHONE_MESSAGES, headers={"Origin": ORIGIN}, json=payload).status_code, 403)
        wrong_origin = {**headers, "Origin": "https://other.example"}
        self.assertEqual(self.client.post(PHONE_MESSAGES, headers=wrong_origin, json=payload).status_code, 403)
        self.assertEqual(self.client.post(PHONE_MESSAGES, headers=headers, json={"text": " \n"}).status_code, 422)
        self.assertEqual(self.client.post(PHONE_MESSAGES, headers=headers, content=b"x" * 65537).status_code, 413)
        self.assertNotIn("phone_messages", self.client.get("/api/state").json())

    def test_phone_message_reaches_the_phone_socket_and_is_not_replayed(self):
        self.sign_in()
        text = "  café 🍵\r\n<plain text>\n"
        phone_url = "wss://laptop.test.ts.net/ws?device=phone"
        with self.client.websocket_connect(phone_url, headers={"Origin": ORIGIN}) as phone:
            self.assertNotIn("phone_messages", phone.receive_json())

            # A second sign-in simulates the laptop while the phone session stays open.
            self.client.cookies.clear()
            headers = self.sign_in()
            with self.client.websocket_connect("wss://laptop.test.ts.net/ws", headers={"Origin": ORIGIN}) as laptop:
                self.assertNotIn("phone_messages", laptop.receive_json())
                response = self.client.post(PHONE_MESSAGES, headers=headers, json={"text": text})
                self.assertEqual(response.status_code, 201)
                self.assertEqual(phone.receive_json()["phone_messages"], [{"id": response.json()["id"], "text": text}])
                self.operations.metrics.append({"at": 1, "cpu": 12.0})
                self.assertNotIn("phone_messages", laptop.receive_json())

        self.assertNotIn("phone_messages", self.client.get("/api/state").json())
        self.assertEqual(self.client.post(PHONE_MESSAGES, headers=headers, json={"text": text}).status_code, 409)
        with self.client.websocket_connect(phone_url, headers={"Origin": ORIGIN}) as reconnected:
            self.assertNotIn("phone_messages", reconnected.receive_json())

    def test_phone_message_requires_a_connected_phone(self):
        headers = self.sign_in()
        response = self.client.post(PHONE_MESSAGES, headers=headers, json={"text": "hello"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"], "Open the dashboard on your phone to receive the message.")

    def test_message_preserves_text_and_cleans_up_launch_input(self):
        headers = self.sign_in()
        text = "  café 🍵\r\n<plain text>\n"
        input_paths = []

        async def launch(argv, *, timeout):
            option = next(arg for arg in argv if arg.startswith("--property=StandardInput=file:"))
            path = Path(option.removeprefix("--property=StandardInput=file:"))
            self.assertEqual(path.read_bytes(), text.encode("utf-8"))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(argv[-2], "/usr/bin/python3")
            self.assertEqual(Path(argv[-1]).name, "message_popup.py")
            self.assertNotIn(text, argv)
            input_paths.append(path)
            return (0 if len(input_paths) == 1 else 1), ""

        with patch.object(self.operations, "check_desktop", new=AsyncMock(return_value=True)), \
                patch("rc_dashboard.operations.execute", new=AsyncMock(side_effect=launch)):
            for expected in (202, 409):
                response = self.client.post("/api/messages", headers=headers, json={"text": text})
                self.assertEqual(response.status_code, expected)
                self.assertFalse(input_paths[-1].exists())

    def test_screen_lock_requires_authorization_and_empty_body(self):
        url = "/api/screen/lock"
        self.assertEqual(self.client.post(url).status_code, 401)
        headers = self.sign_in()
        with patch.object(self.operations, "lock_screen", new=AsyncMock()) as lock:
            self.assertEqual(self.client.post(url, headers={"Origin": ORIGIN}).status_code, 403)
            self.assertEqual(self.client.post(url, headers={**headers, "Origin": "https://other.example"}).status_code, 403)
            self.assertEqual(self.client.post(url, headers=headers, json={"action": "suspend"}).status_code, 400)
            lock.assert_not_called()

    def test_screen_lock_calls_gnome_and_preserves_live_dashboard_session(self):
        headers = self.sign_in()
        self.operations.desktop_available = True
        self.operations.metrics.append({"at": 1, "cpu": 12.0})
        with self.client.websocket_connect("wss://laptop.test.ts.net/ws", headers={"Origin": ORIGIN}) as socket:
            self.assertEqual(socket.receive_json()["sample"]["at"], 1)
            with patch.object(self.operations, "check_desktop", new=AsyncMock(return_value=True)), \
                    patch("rc_dashboard.operations.execute", new=AsyncMock(return_value=(0, ""))) as execute:
                response = self.client.post("/api/screen/lock", headers=headers)
                self.assertEqual(response.status_code, 202)
                execute.assert_awaited_once_with(
                    ["/usr/bin/gdbus", "call", "--session", "--dest", "org.gnome.ScreenSaver",
                     "--object-path", "/org/gnome/ScreenSaver", "--method", "org.gnome.ScreenSaver.Lock"],
                    timeout=5,
                )
            self.operations.metrics.append({"at": 2, "cpu": 18.0})
            self.assertEqual(socket.receive_json()["sample"]["at"], 2)
            self.assertEqual(self.client.get("/api/session").status_code, 200)

    def test_screen_lock_reports_desktop_unavailable_and_lock_failure(self):
        headers = self.sign_in()
        with patch.object(self.operations, "check_desktop", new=AsyncMock(return_value=False)), \
                patch("rc_dashboard.operations.execute", new=AsyncMock()) as execute:
            response = self.client.post("/api/screen/lock", headers=headers)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["detail"], "Sign in to GNOME on the laptop first.")
            execute.assert_not_called()
        with patch.object(self.operations, "check_desktop", new=AsyncMock(return_value=True)), \
                patch("rc_dashboard.operations.execute", new=AsyncMock(side_effect=TimeoutError)):
            response = self.client.post("/api/screen/lock", headers=headers)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["detail"], "GNOME could not lock the screen.")


class TransferCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_interrupted_upload_removes_partial_file(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = TransferStore(root)

        async def disconnected():
            yield b"some bytes"
            raise ClientDisconnect

        with self.assertRaises(ClientDisconnect):
            await store.upload("interrupted.txt", disconnected())
        self.assertEqual(list(root.iterdir()), [])

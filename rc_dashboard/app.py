import asyncio
import errno
import logging
import secrets
import time
from collections import deque
from contextlib import asynccontextmanager
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.requests import ClientDisconnect

from .config import Settings
from .operations import Operations
from .shell import ShellClose, ShellHandshake, run_shell
from .transfers import IncompleteUpload, TransferStore, UPLOAD_LIMIT, UploadTooLarge, valid_filename

LOG = logging.getLogger("rc_dashboard")
SESSION_SECONDS = 8 * 60 * 60
SHELL_TICKET_SECONDS = 30
PHONE_MESSAGE_QUEUE_LIMIT = 20


class Passphrase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    passphrase: str = Field(min_length=1, max_length=256)


class OpenLink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=1, max_length=4096)

    @field_validator("url")
    @classmethod
    def web_url(cls, url):
        if "\\" in url or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
            raise ValueError("Invalid URL")

        scheme, separator, address = url.partition(":")
        if scheme.lower() == "htpps":
            scheme = "https"
        implicit_https = not separator or scheme.lower() not in {"http", "https"}
        if implicit_https:
            url = f"https://{url.removeprefix('//')}"
        else:
            if not address.startswith("//"):
                address = f"//{address.removeprefix('/')}"
            url = f"{scheme}:{address}"

        try:
            parsed = urlsplit(url)
            hostname = parsed.hostname or ""
            valid = bool(hostname) and parsed.username is None and parsed.port != 0
            if implicit_https:
                # Distinguish a host and optional port from schemes like javascript: or file:.
                valid = (valid and not parsed.netloc.endswith(":")
                         and (hostname == "localhost" or "." in hostname.strip(".") or ":" in hostname))
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("Invalid URL")
        return url


class MessageText(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=4096)

    @field_validator("text")
    @classmethod
    def displayable_text(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("Expected a nonempty text message without null bytes.")
        return value


class Auth:
    def __init__(self, settings):
        self.hash = settings.password_hash
        self.sessions: dict[str, tuple[str, float]] = {}
        self.shell_tickets: dict[str, tuple[str, float]] = {}
        self.attempts: deque[float] = deque()
        self.cookie = "__Host-rc-session" if settings.secure_cookie else "rc-test-session"
        self.secure = settings.secure_cookie
        self.verifier = PasswordHasher()

    async def verify(self, password):
        now = time.monotonic()
        while self.attempts and self.attempts[0] <= now - 60:
            self.attempts.popleft()
        if len(self.attempts) >= 5:
            raise HTTPException(429, "Too many passphrase attempts. Try again in a minute.")
        self.attempts.append(now)
        try:
            await asyncio.to_thread(self.verifier.verify, self.hash, password)
        except VerificationError:
            LOG.info("passphrase rejected")
            raise HTTPException(401, "Incorrect passphrase.") from None

    def session(self, token):
        session = self.sessions.get(token)
        if session and session[1] > time.monotonic():
            return session[0]
        self.revoke(token)
        return None

    def revoke(self, token):
        self.sessions.pop(token, None)
        self.shell_tickets.pop(token, None)

    def issue(self, response, previous_token):
        self.revoke(previous_token)
        now = time.monotonic()
        for key, (_, expires) in list(self.sessions.items()):
            if expires <= now:
                self.revoke(key)
        if len(self.sessions) >= 16:
            self.revoke(next(iter(self.sessions)))
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.sessions[token] = (csrf, now + SESSION_SECONDS)
        response.set_cookie(self.cookie, token, max_age=SESSION_SECONDS, path="/",
                            secure=self.secure, httponly=True, samesite="strict")
        return csrf

    def issue_shell_ticket(self, token):
        ticket = secrets.token_urlsafe(32)
        self.shell_tickets[token] = (ticket, time.monotonic() + SHELL_TICKET_SECONDS)
        return ticket

    def consume_shell_ticket(self, token, ticket):
        if self.session(token) is None:
            return False
        grant = self.shell_tickets.get(token)
        if grant is None:
            return False
        expected, expires = grant
        if time.monotonic() >= expires or not secrets.compare_digest(expected, ticket):
            return False
        del self.shell_tickets[token]
        return True


def create_app(settings: Settings, operations: Operations | None = None):
    host = operations or Operations(settings.actions)
    auth = Auth(settings)
    transfers = TransferStore(settings.transfer_dir)
    phone_receivers: dict[WebSocket, deque[dict[str, str]]] = {}
    active_shell: tuple[str, asyncio.Event] | None = None

    @asynccontextmanager
    async def lifespan(_app):
        host.start()
        try:
            yield
        finally:
            if active_shell is not None:
                active_shell[1].set()
            await host.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def browser_headers(request, call_next):
        response = await call_next(request)
        # xterm.js generates renderer styles in the dashboard document.
        terminal_styles = "style-src-elem 'self' 'unsafe-inline'; " if request.url.path == "/" else ""
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
            f"{terminal_styles}"
            f"connect-src 'self' {settings.origin.replace('https://', 'wss://').replace('http://', 'ws://')}; "
            "object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    def same_origin(request: Request):
        if request.headers.get("origin") != settings.origin:
            raise HTTPException(403, "Unexpected request origin.")

    def signed_in(request: Request):
        csrf = auth.session(request.cookies.get(auth.cookie))
        if csrf is None:
            raise HTTPException(401, "Sign in first.")
        return csrf

    def mutation(request: Request, csrf: str = Depends(signed_in), _origin=Depends(same_origin)):
        supplied = request.headers.get("x-csrf-token", "")
        if not secrets.compare_digest(csrf.encode(), supplied.encode()):
            raise HTTPException(403, "Invalid session token.")

    async def empty_body(request: Request):
        async for chunk in request.stream():
            if chunk:
                raise HTTPException(400, "This action takes no request body.")

    async def parse_payload(request: Request, model, limit, too_large, invalid):
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > limit:
                raise HTTPException(413, too_large)
            body.extend(chunk)
        try:
            return model.model_validate_json(body)
        except ValidationError:
            raise HTTPException(422, invalid) from None

    async def parse_passphrase(request: Request):
        return await parse_payload(request, Passphrase, 4096, "Passphrase request is too large.",
                                   "Provide a valid dashboard passphrase.")

    async def parse_link(request: Request):
        return await parse_payload(request, OpenLink, 32_768, "Link request is too large.",
                                   "Enter an HTTP or HTTPS address without credentials, such as example.com.")

    async def parse_message(request: Request):
        return await parse_payload(request, MessageText, 65_536, "Message request is too large.",
                                   "Enter a text message of up to 4,096 characters.")

    def checked_filename(name: str):
        if not valid_filename(name):
            raise HTTPException(400, "Provide a valid file name without a directory.")
        return name

    @app.post("/api/login", dependencies=[Depends(same_origin)])
    async def login(request: Request, response: Response, body: Passphrase = Depends(parse_passphrase)):
        await auth.verify(body.passphrase)
        csrf = auth.issue(response, request.cookies.get(auth.cookie))
        LOG.info("dashboard login accepted")
        return {"csrf": csrf}

    @app.get("/api/session")
    async def session(csrf: str = Depends(signed_in)):
        return {"csrf": csrf}

    @app.post("/api/logout", dependencies=[Depends(mutation), Depends(empty_body)])
    async def logout(request: Request, response: Response):
        token = request.cookies.get(auth.cookie)
        auth.revoke(token)
        if active_shell is not None and active_shell[0] == token:
            active_shell[1].set()
        response.delete_cookie(auth.cookie, path="/", secure=auth.secure, httponly=True, samesite="strict")
        return {"ok": True}

    @app.get("/api/state", dependencies=[Depends(signed_in)])
    async def state():
        catalog = {group: [{"id": key, "label": value.label} for key, value in entries.items()]
                   for group, entries in (("commands", settings.actions.commands),
                                          ("apps", settings.actions.apps))}
        return {"catalog": catalog, "metrics": list(host.metrics),
                "uptime_seconds": host.uptime_seconds, **host.live_state()}

    @app.post("/api/commands/{key}/run", status_code=202, dependencies=[Depends(mutation), Depends(empty_body)])
    async def run(key: str):
        if key not in settings.actions.commands:
            raise HTTPException(404, "Unknown command.")
        run_id = host.run_command(key)
        if run_id is None:
            raise HTTPException(409, "Three commands are already running.")
        LOG.info("command requested action=%s run=%s", key, run_id)
        return {"id": run_id}

    @app.post("/api/apps/{key}/launch", status_code=202, dependencies=[Depends(mutation), Depends(empty_body)])
    async def launch(key: str):
        if key not in settings.actions.apps:
            raise HTTPException(404, "Unknown app.")
        LOG.info("app launch requested action=%s", key)
        ok, message = await host.launch(key)
        LOG.info("app launch result action=%s accepted=%s", key, ok)
        if not ok:
            raise HTTPException(409, message)
        return {"ok": True}

    @app.post("/api/lock", status_code=202, dependencies=[Depends(mutation), Depends(empty_body)])
    @app.post("/api/screen/lock", status_code=202, dependencies=[Depends(mutation), Depends(empty_body)])
    async def lock_screen():
        ok, message = await host.lock_screen()
        LOG.info("screen lock result accepted=%s", ok)
        if not ok:
            raise HTTPException(409, message)
        return {"ok": True}

    @app.post("/api/links/open", status_code=202, dependencies=[Depends(mutation)])
    async def open_link(body: OpenLink = Depends(parse_link)):
        ok, message = await host.open_link(body.url)
        LOG.info("browser launch result accepted=%s", ok)
        if not ok:
            raise HTTPException(409, message)
        return {"ok": True}

    @app.post("/api/messages", status_code=202, dependencies=[Depends(mutation)])
    async def show_message(body: MessageText = Depends(parse_message)):
        ok, message = await host.show_message(body.text)
        LOG.info("desktop message launch result accepted=%s", ok)
        if not ok:
            raise HTTPException(409, message)
        return {"ok": True}

    @app.post("/api/messages/phone", status_code=201, dependencies=[Depends(mutation)])
    async def send_phone_message(body: MessageText = Depends(parse_message)):
        receivers = [queue for socket, queue in phone_receivers.items()
                     if auth.session(socket.cookies.get(auth.cookie)) is not None]
        if not receivers:
            raise HTTPException(409, "Open the dashboard on your phone to receive the message.")
        available = [queue for queue in receivers if len(queue) < PHONE_MESSAGE_QUEUE_LIMIT]
        if not available:
            raise HTTPException(503, "The phone is catching up. Try sending again in a moment.")
        message = {"id": uuid4().hex, "text": body.text}
        for queue in available:
            queue.append(message)
        return {"id": message["id"]}

    @app.post("/api/windows/{window_id}/close", status_code=202, dependencies=[Depends(mutation), Depends(empty_body)])
    async def close_window(window_id: UUID):
        status, message = await host.close_window(str(window_id))
        LOG.info("window close result status=%s", status)
        if status != 202:
            raise HTTPException(status, message)
        return {"ok": True}

    @app.post("/api/windows/{window_id}/focus", status_code=202, dependencies=[Depends(mutation), Depends(empty_body)])
    async def focus_window(window_id: UUID):
        status, message = await host.focus_window(str(window_id))
        LOG.info("window focus result status=%s", status)
        if status != 202:
            raise HTTPException(status, message)
        return {"ok": True}

    @app.get("/api/files", dependencies=[Depends(signed_in)])
    def list_files():
        try:
            files = transfers.list_files()
        except OSError:
            raise HTTPException(503, "The transfer folder is unavailable.") from None
        return {"files": files, "limit_bytes": UPLOAD_LIMIT}

    @app.post("/api/files", status_code=201, dependencies=[Depends(mutation)])
    async def upload_file(request: Request, name: str = Depends(checked_filename)):
        length = request.headers.get("content-length")
        try:
            expected_bytes = int(length) if length is not None else None
        except ValueError:
            raise HTTPException(400, "Invalid upload size.") from None
        if expected_bytes is not None:
            if expected_bytes < 0:
                raise HTTPException(400, "Invalid upload size.")
            if expected_bytes > UPLOAD_LIMIT:
                raise HTTPException(413, "Files can be up to 100 MB.")
        try:
            return await transfers.upload(name, request.stream(), expected_bytes)
        except UploadTooLarge:
            raise HTTPException(413, "Files can be up to 100 MB.") from None
        except (IncompleteUpload, ClientDisconnect):
            raise HTTPException(400, "Upload interrupted. Try again.") from None
        except OSError as exc:
            if exc.errno in {errno.ENOSPC, errno.EDQUOT}:
                raise HTTPException(507, "The laptop has insufficient storage for this file.") from None
            raise HTTPException(503, "The transfer folder is unavailable.") from None

    @app.get("/api/files/download", dependencies=[Depends(signed_in)])
    async def download_file(name: str = Depends(checked_filename)):
        try:
            stream = await asyncio.to_thread(transfers.open_file, name)
        except FileNotFoundError:
            raise HTTPException(404, "File not found.") from None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise HTTPException(404, "File not found.") from None
            raise HTTPException(503, "The file is unavailable.") from None

        def chunks():
            with stream:
                while chunk := stream.read(64 * 1024):
                    yield chunk

        return StreamingResponse(chunks(), media_type="application/octet-stream",
                                 headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}"})

    @app.post("/api/shell/ticket", dependencies=[Depends(mutation)])
    async def shell_ticket(request: Request, body: Passphrase = Depends(parse_passphrase)):
        token = request.cookies.get(auth.cookie)
        if active_shell is not None:
            raise HTTPException(409, "A shell is already open.")
        await auth.verify(body.passphrase)
        if auth.session(token) is None:
            raise HTTPException(401, "Sign in first.")
        return {"ticket": auth.issue_shell_ticket(token)}

    @app.websocket("/ws/shell")
    async def shell_socket(socket: WebSocket):
        nonlocal active_shell
        token = socket.cookies.get(auth.cookie)
        if socket.headers.get("origin") != settings.origin or auth.session(token) is None:
            await socket.close(code=1008)
            return
        await socket.accept()
        reserved = False
        try:
            message = await asyncio.wait_for(socket.receive(), 5)
            if message["type"] == "websocket.disconnect":
                return
            handshake = ShellHandshake.model_validate_json(message.get("text", ""))
            if not auth.consume_shell_ticket(token, handshake.ticket):
                raise ShellClose(1008, "Open a new shell with your passphrase.")
            if active_shell is not None:
                raise ShellClose(1013, "A shell is already open.")
            revoked = asyncio.Event()
            active_shell = (token, revoked)
            reserved = True
            LOG.info("shell connection opened")
            await run_shell(socket, handshake, lambda: auth.session(token) is not None, revoked)
        except ShellClose as error:
            await socket.close(code=error.code, reason=error.reason)
        except ValidationError:
            await socket.close(code=1008, reason="Invalid shell handshake.")
        except TimeoutError:
            await socket.close(code=1008, reason="Shell connection timed out.")
        except WebSocketDisconnect:
            return
        except (OSError, KeyError):
            LOG.warning("shell connection failed")
            await socket.close(code=1011, reason="The laptop could not connect the shell.")
        finally:
            if reserved:
                active_shell = None
                LOG.info("shell connection closed")

    @app.post("/api/poweroff", dependencies=[Depends(mutation)])
    async def poweroff(body: Passphrase = Depends(parse_passphrase)):
        await auth.verify(body.passphrase)
        LOG.info("confirmed power-off requested")
        ok, message, status = await host.poweroff()
        LOG.info("power-off result accepted=%s", ok)
        if not ok:
            raise HTTPException(status, message)
        return {"ok": True}

    @app.websocket("/ws")
    async def live(socket: WebSocket):
        token = socket.cookies.get(auth.cookie)
        if socket.headers.get("origin") != settings.origin or auth.session(token) is None:
            await socket.close(code=1008)
            return
        await socket.accept()
        sent_state = None
        sent_sample = None
        pending_messages = None
        if socket.query_params.get("device") == "phone":
            pending_messages = phone_receivers[socket] = deque()
        try:
            while auth.session(token) is not None:
                state = host.live_state()
                sample = host.metrics[-1] if host.metrics else None
                event = {}
                if sent_state != state:
                    event["state"] = sent_state = state
                if sample is not None and sample != sent_sample:
                    event["sample"] = sent_sample = sample
                    event["uptime_seconds"] = host.uptime_seconds
                if pending_messages:
                    event["phone_messages"] = list(pending_messages)
                    pending_messages.clear()
                if event:
                    await asyncio.wait_for(socket.send_json(event), timeout=3)
                try:
                    message = await asyncio.wait_for(socket.receive(), timeout=0.5)
                except TimeoutError:
                    continue
                if message["type"] != "websocket.disconnect":
                    await socket.close(code=1008)
                return
            await socket.close(code=1008)
        except (WebSocketDisconnect, OSError, TimeoutError):
            return
        finally:
            phone_receivers.pop(socket, None)

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(settings.static_dir / "index.html")

    app.mount("/assets", StaticFiles(directory=settings.static_dir / "assets", check_dir=False), name="assets")
    return app

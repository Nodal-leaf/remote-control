from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING
from uuid import uuid4

import psutil

if TYPE_CHECKING:
    from .config import Actions, Command

LOG = logging.getLogger("rc_dashboard")
OUTPUT_LIMIT = 32 * 1024
SYSTEMCTL = "/usr/bin/systemctl"
WINDOW_SERVICE = "org.rcdashboard.Windows"
WINDOW_CALL = ("/usr/bin/busctl", "--user", "--json=short", "--auto-start=no", "call",
               WINDOW_SERVICE, "/org/rcdashboard/Windows", WINDOW_SERVICE)
TELEMETRY_INTERVAL = 5
PROCESS_LIMIT = 10


def read_battery():
    try:
        battery = psutil.sensors_battery()
    except (psutil.Error, OSError):
        return None
    if battery is None:
        return None
    return {"percent": battery.percent, "plugged_in": battery.power_plugged}


def read_processes(previous):
    try:
        pids = psutil.pids()
    except (psutil.Error, OSError):
        return None, {}

    sampled_at = time.monotonic()
    current = {}
    rows = []
    for pid in pids:
        try:
            process = psutil.Process(pid)
            with process.oneshot():
                identity = (pid, process.create_time())
                times = process.cpu_times()
                # Linux process names can contain non-UTF-8 bytes.
                name = process.name()[:128].encode("utf-8", "replace").decode("utf-8")
                ram_bytes = process.memory_info().rss
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue

        cpu_time = times.user + times.system
        current[identity] = (sampled_at, cpu_time)
        cpu_percent = None
        if identity in previous:
            last_at, last_cpu = previous[identity]
            if sampled_at > last_at and cpu_time >= last_cpu:
                cpu_percent = round(100 * (cpu_time - last_cpu) / (sampled_at - last_at), 1)
        rows.append({"pid": pid, "name": name, "cpu_percent": cpu_percent, "ram_bytes": ram_bytes})

    by_cpu = sorted(
        (row for row in rows if row["cpu_percent"] is not None),
        key=lambda row: (-row["cpu_percent"], row["pid"]),
    )[:PROCESS_LIMIT]
    by_ram = sorted(rows, key=lambda row: (-row["ram_bytes"], row["pid"]))[:PROCESS_LIMIT]
    return {"by_cpu": by_cpu, "by_ram": by_ram}, current


async def execute(argv, *, timeout=10, cwd=None, output=None, output_limit=None):
    """Drain merged output while retaining only a bounded tail."""
    if output_limit is None:
        output_limit = OUTPUT_LIMIT
    process = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    tail = bytearray()
    truncated = False

    async def collect():
        nonlocal truncated
        while chunk := await process.stdout.read(4096):
            tail.extend(chunk)
            if len(tail) > output_limit:
                del tail[:-output_limit]
                truncated = True
            if output is not None:
                output(tail.decode(errors="replace"), truncated)
        return await process.wait()

    try:
        code = await asyncio.wait_for(collect(), timeout)
    except (TimeoutError, asyncio.CancelledError):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.communicate(), 2)
        except TimeoutError:
            # A descendant outside the process group may still hold the pipe.
            transport = process.stdout._transport
            transport.close()
            await process.wait()
        raise
    return code, tail.decode(errors="replace").strip()


@dataclass
class Run:
    id: str
    action_id: str
    label: str
    status: str = "running"
    output: str = ""
    truncated: bool = False
    exit_code: int | None = None
    started_at: int = field(default_factory=lambda: int(time.time() * 1000))


class Operations:
    def __init__(self, actions: Actions):
        self.actions = actions
        self.metrics = deque(maxlen=300)
        self.battery = None
        self.processes = None
        self.runs: dict[str, Run] = {}
        self.tasks: set[asyncio.Task] = set()
        self.desktop_available = False
        self.windows = None
        self.desktop_launch = asyncio.Lock()
        self.shutdown_lock = asyncio.Lock()
        self.shutdown_accepted = False

    def start(self):
        self._task(self.sample_metrics())
        self._task(self.sample_telemetry())
        self._task(self.poll_host())

    def _task(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def close(self):
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    @property
    def uptime_seconds(self):
        return int(time.clock_gettime(time.CLOCK_BOOTTIME))

    async def sample_metrics(self):
        psutil.cpu_percent()
        while True:
            await asyncio.sleep(1)
            ram = psutil.virtual_memory()
            self.metrics.append({"at": int(time.time() * 1000), "cpu": psutil.cpu_percent(),
                                 "ram": ram.percent, "ram_used": ram.total - ram.available,
                                 "ram_total": ram.total})

    async def sample_telemetry(self):
        previous = {}
        while True:
            self.battery = await asyncio.to_thread(read_battery)
            self.processes, previous = await asyncio.to_thread(read_processes, previous)
            await asyncio.sleep(TELEMETRY_INTERVAL)

    async def poll_host(self):
        while True:
            self.windows = await self.list_windows() if await self.check_desktop() else None
            await asyncio.sleep(2)

    async def check_desktop(self):
        try:
            code, _ = await execute([SYSTEMCTL, "--user", "is-active", "--quiet", "graphical-session.target"], timeout=3)
            self.desktop_available = code == 0
        except (OSError, TimeoutError):
            self.desktop_available = False
        return self.desktop_available

    async def _call_window_service(self, signature, *args):
        try:
            code, output = await execute([*WINDOW_CALL, *args], timeout=3, output_limit=512 * 1024)
            if code == 0:
                reply = json.loads(output)
                if reply["type"] == signature:
                    result, = reply["data"]
                    return result
        except (OSError, TimeoutError, ValueError, KeyError, TypeError):
            return None

    async def list_windows(self):
        rows = await self._call_window_service("a(sssb)", "ListWindows")
        if rows is None:
            return None
        windows = [{"id": key, "app": app, "title": title, "can_close": can_close}
                   for key, app, title, can_close in rows]
        return sorted(windows, key=lambda window: (window["app"].casefold(), window["title"].casefold(), window["id"]))

    async def close_window(self, window_id):
        return await self._window_action("CloseWindow", window_id)

    async def focus_window(self, window_id):
        return await self._window_action("FocusWindow", window_id)

    async def _window_action(self, method, window_id):
        if not await self.check_desktop():
            return 409, "Sign in to GNOME on the laptop first."
        result = await self._call_window_service("s", method, "s", window_id)
        if result == "requested":
            return 202, ""
        if result == "missing":
            return 404, "This window is no longer open."
        if result == "blocked":
            return 409, "GNOME cannot close this window right now."
        if result == "locked":
            return 409, "Unlock GNOME on the laptop to focus a window."
        if method == "FocusWindow":
            return 503, "Window focus is unavailable. If the extension was just updated, sign out of GNOME and back in."
        return 503, "The GNOME window extension is unavailable."

    async def launch(self, key):
        desktop_id = self.actions.apps[key].desktop_id
        return await self._launch_desktop(["/usr/bin/gtk-launch", desktop_id])

    async def open_link(self, url):
        return await self._launch_desktop(["/usr/bin/firefox-esr", "--new-tab", url])

    async def lock_screen(self):
        if not await self.check_desktop():
            return False, "Sign in to GNOME on the laptop first."
        try:
            code, _ = await execute(
                ["/usr/bin/gdbus", "call", "--session", "--dest", "org.gnome.ScreenSaver",
                 "--object-path", "/org/gnome/ScreenSaver", "--method", "org.gnome.ScreenSaver.Lock"],
                timeout=5,
            )
        except (OSError, TimeoutError):
            code = 1
        return (True, "") if code == 0 else (False, "GNOME could not lock the screen.")

    async def show_message(self, text):
        popup = Path(__file__).with_name("message_popup.py").resolve()
        try:
            with NamedTemporaryFile(prefix="rc-message-") as message:
                message.write(text.encode("utf-8"))
                message.flush()
                return await self._launch_desktop(["/usr/bin/python3", str(popup)], input_file=message.name)
        except OSError:
            return False, "The laptop could not prepare the message."

    async def _launch_desktop(self, argv, *, input_file=None):
        if self.desktop_launch.locked():
            return False, "A desktop launch is already in progress."
        async with self.desktop_launch:
            if not await self.check_desktop():
                return False, "Sign in to GNOME on the laptop first."
            options = ["--property=PartOf=graphical-session.target",
                       "--property=ExitType=cgroup", "--property=Type=exec"]
            if input_file is not None:
                options.append(f"--property=StandardInput=file:{input_file}")
            try:
                code, _ = await execute(["/usr/bin/systemd-run", "--user", "--collect", "--quiet",
                                         *options, "--", *argv], timeout=10)
            except (OSError, TimeoutError):
                code = 1
            return (True, "") if code == 0 else (False, "GNOME could not start the requested app.")

    def run_command(self, key):
        if sum(run.status == "running" for run in self.runs.values()) >= 3:
            return None
        if len(self.runs) >= 12:
            oldest = next(key for key, run in self.runs.items() if run.status != "running")
            del self.runs[oldest]
        command = self.actions.commands[key]
        run = Run(uuid4().hex, key, command.label)
        self.runs[run.id] = run
        self._task(self._execute_command(run, command))
        return run.id

    async def _execute_command(self, run: Run, command: Command):
        def update(text, truncated):
            run.output = text
            run.truncated = truncated

        try:
            run.exit_code, _ = await execute(command.argv, cwd=command.cwd, timeout=30, output=update)
            run.status = "succeeded" if run.exit_code == 0 else "failed"
        except TimeoutError:
            run.status = "timed_out"
        except OSError as exc:
            run.status = "failed"
            run.output = f"Could not start command: {exc.strerror or exc}"
        LOG.info("command completed action=%s run=%s status=%s exit=%s",
                 run.action_id, run.id, run.status, run.exit_code)

    def live_state(self):
        return {"desktop_available": self.desktop_available,
                "windows": self.windows if self.desktop_available else None,
                "battery": self.battery,
                "processes": self.processes,
                "runs": [asdict(run) for run in reversed(self.runs.values())]}

    async def poweroff(self):
        if self.shutdown_lock.locked() or self.shutdown_accepted:
            return False, "A power-off request is already in progress.", 409
        async with self.shutdown_lock:
            try:
                code, _ = await execute(["/usr/bin/sudo", "-n", SYSTEMCTL, "--no-block", "poweroff"], timeout=8)
            except (OSError, TimeoutError):
                code = 1
            self.shutdown_accepted = code == 0
            if self.shutdown_accepted:
                return True, "", 200
            return False, "Debian did not accept the power-off request. Check the shutdown rule.", 503

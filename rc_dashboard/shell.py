import asyncio
import errno
import fcntl
import os
import pwd
import struct
import sys
import termios
from typing import Literal

from anyio import CancelScope
from fastapi import WebSocket
from pydantic import BaseModel, ConfigDict, Field, ValidationError

FRAME_LIMIT = 4096
OUTPUT_CHUNK = 16 * 1024
IO_TIMEOUT = 10

# Run in the new process so acquiring a controlling tty never requires preexec_fn.
ATTACH_TTY = """
import fcntl, os, sys, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
shell = sys.argv[1]
os.execv(shell, [os.path.basename(shell), "-i"])
"""


class TerminalSize(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    cols: int = Field(ge=2, le=500)
    rows: int = Field(ge=1, le=200)


class ShellHandshake(TerminalSize):
    ticket: str = Field(min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]+$")


class Resize(TerminalSize):
    type: Literal["resize"]


class ShellClose(Exception):
    def __init__(self, code, reason=""):
        self.code = code
        self.reason = reason


def resize_terminal(fd, size):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", size.rows, size.cols, 0, 0))


async def wait_for_fd(fd, *, writing=False):
    loop = asyncio.get_running_loop()
    ready = loop.create_future()

    def wake():
        if not ready.done():
            ready.set_result(None)

    add = loop.add_writer if writing else loop.add_reader
    remove = loop.remove_writer if writing else loop.remove_reader
    add(fd, wake)
    try:
        await ready
    finally:
        remove(fd)


async def read_terminal(fd):
    while True:
        try:
            return os.read(fd, OUTPUT_CHUNK)
        except BlockingIOError:
            await wait_for_fd(fd)
        except OSError as error:
            if error.errno != errno.EIO:
                raise
            return b""  # Linux reports EIO when the slave closes.


async def write_terminal(fd, data):
    pending = memoryview(data)
    while pending:
        try:
            pending = pending[os.write(fd, pending):]
        except BlockingIOError:
            await wait_for_fd(fd, writing=True)


async def run_shell(socket: WebSocket, size: TerminalSize, signed_in, revoked: asyncio.Event):
    if os.geteuid() == 0:
        raise ShellClose(1011, "The dashboard must run as your Debian user.")
    account = pwd.getpwuid(os.geteuid())
    login_shell = account.pw_shell or "/bin/sh"
    environment = {**os.environ, "TERM": "xterm-256color", "HOME": account.pw_dir,
                   "SHELL": login_shell, "USER": account.pw_name, "LOGNAME": account.pw_name}
    environment.setdefault("LANG", "C.UTF-8")
    master, slave = os.openpty()
    process = None
    tasks = []
    try:
        try:
            os.set_blocking(master, False)
            resize_terminal(slave, size)
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-c", ATTACH_TTY, login_shell,
                cwd=account.pw_dir, env=environment, start_new_session=True,
                stdin=slave, stdout=slave, stderr=slave,
            )
        finally:
            os.close(slave)

        def check_session():
            if revoked.is_set() or not signed_in():
                raise ShellClose(1008, "Dashboard session ended.")

        output_drained = asyncio.Event()
        output_drained.set()

        async def forward_input():
            while True:
                message = await socket.receive()
                if message["type"] == "websocket.disconnect":
                    return
                check_session()
                data = message.get("bytes")
                if data is not None:
                    if len(data) > FRAME_LIMIT:
                        raise ShellClose(1009, "Terminal input frame is too large.")
                    await asyncio.wait_for(write_terminal(master, data), IO_TIMEOUT)
                    continue
                command = message.get("text", "")
                if command == "ack" and not output_drained.is_set():
                    output_drained.set()
                    continue
                try:
                    dimensions = Resize.model_validate_json(command)
                except ValidationError:
                    raise ShellClose(1008, "Invalid terminal message.") from None
                resize_terminal(master, dimensions)

        async def forward_output():
            while chunk := await read_terminal(master):
                check_session()
                output_drained.clear()
                await asyncio.wait_for(socket.send_bytes(chunk), IO_TIMEOUT)
                await asyncio.wait_for(output_drained.wait(), IO_TIMEOUT)

        async def watch_session():
            while True:
                check_session()
                try:
                    await asyncio.wait_for(revoked.wait(), 0.25)
                except TimeoutError:
                    continue

        async def report_exit():
            code = await process.wait()
            # Deliver the last output even when the shell exits immediately. A
            # background job can keep the slave open after the shell is gone.
            await asyncio.wait({output}, timeout=2)
            check_session()
            await asyncio.wait_for(socket.send_json({"type": "exit", "code": code}), IO_TIMEOUT)
            raise ShellClose(1000, "Shell exited.")

        check_session()
        await asyncio.wait_for(socket.send_json({"type": "ready"}), IO_TIMEOUT)
        output = asyncio.create_task(forward_output())
        exit_report = asyncio.create_task(report_exit())
        tasks = [exit_report, asyncio.create_task(forward_input()),
                 asyncio.create_task(watch_session()), output]
        pending = set(tasks)
        while True:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in tasks:
                if task in done:
                    task.result()
                    if task is not output:
                        return
    finally:
        for task in tasks:
            task.cancel()
        with CancelScope(shield=True):
            await asyncio.gather(*tasks, return_exceptions=True)
            os.close(master)  # Hang up the controlling tty and its foreground job.
            if process is not None:
                if process.returncode is None:
                    try:
                        process.terminate()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(process.wait(), 1)
                    except TimeoutError:
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                await process.wait()

import os
import stat
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import anyio

UPLOAD_LIMIT = 100_000_000
TEMP_PREFIX = ".rc-upload-"


class UploadTooLarge(ValueError):
    pass


class IncompleteUpload(ValueError):
    pass


def valid_filename(name: str) -> bool:
    try:
        length = len(name.encode("utf-8"))
    except UnicodeEncodeError:
        return False
    return (0 < length <= 255 and name not in {".", ".."}
            and not name.startswith(TEMP_PREFIX)
            and not any(char in "/\\" or ord(char) < 32 or ord(char) == 127 for char in name))


def file_info(name: str, info: os.stat_result) -> dict:
    return {"name": name, "size": info.st_size, "modified_at": info.st_mtime_ns // 1_000_000}


def publish(directory: int, temporary: str, original: str) -> str:
    name = original
    suffix = Path(original).suffix
    stem = original.removesuffix(suffix) if suffix else original
    number = 2
    while True:
        try:
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            return name
        except FileExistsError:
            label = f" ({number})"
            if len((label + suffix).encode("utf-8")) >= 255:
                stem, suffix = original, ""
            limit = 255 - len((label + suffix).encode("utf-8"))
            name = stem.encode("utf-8")[:limit].decode("utf-8", errors="ignore") + label + suffix
            number += 1


class TransferStore:
    def __init__(self, root: Path):
        self.root = root

    @contextmanager
    def directory(self, *, create=False):
        if create:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            yield directory
        finally:
            os.close(directory)

    def list_files(self):
        files = []
        try:
            with self.directory() as directory, os.scandir(directory) as entries:
                for entry in entries:
                    if not valid_filename(entry.name):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISREG(info.st_mode):
                        files.append(file_info(entry.name, info))
        except FileNotFoundError:
            return []
        return sorted(files, key=lambda item: (-item["modified_at"], item["name"]))

    async def upload(self, name, chunks, expected_bytes=None):
        temporary = TEMP_PREFIX + uuid4().hex
        size = 0
        with self.directory(create=True) as directory:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                         dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    async for chunk in chunks:
                        size += len(chunk)
                        if size > UPLOAD_LIMIT:
                            raise UploadTooLarge
                        if chunk:
                            await anyio.to_thread.run_sync(stream.write, chunk)
                    if expected_bytes is not None and size != expected_bytes:
                        raise IncompleteUpload
                    await anyio.to_thread.run_sync(stream.flush)
                    info = os.fstat(stream.fileno())
                name = publish(directory, temporary, name)
                return file_info(name, info)
            finally:
                os.unlink(temporary, dir_fd=directory)

    def open_file(self, name):
        with self.directory() as directory:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise FileNotFoundError(name)
            return os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise

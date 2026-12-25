import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from argon2 import Type, extract_parameters
from pydantic import BaseModel, ConfigDict, Field, field_validator

ID = re.compile(r"[a-z][a-z0-9_-]{0,39}")


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    label: str = Field(min_length=1, max_length=80)


class Command(Entry):
    argv: list[str] = Field(min_length=1)
    cwd: str

    @field_validator("argv")
    @classmethod
    def executable_is_absolute(cls, argv):
        if not Path(argv[0]).is_absolute() or any("\0" in arg for arg in argv):
            raise ValueError("provide an absolute executable path and valid arguments")
        return argv

    @field_validator("cwd")
    @classmethod
    def directory_is_absolute(cls, cwd):
        if not Path(cwd).is_absolute() or "\0" in cwd:
            raise ValueError("provide an absolute working directory")
        return cwd


class DesktopApp(Entry):
    desktop_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*\.desktop$")


class Actions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    commands: dict[str, Command] = Field(default_factory=dict, max_length=30)
    apps: dict[str, DesktopApp] = Field(default_factory=dict, max_length=30)

    @field_validator("commands", "apps")
    @classmethod
    def validate_keys(cls, entries):
        if any(not ID.fullmatch(key) for key in entries):
            raise ValueError("action IDs must start with a lowercase letter and use a-z, 0-9, _ or -")
        return entries


@dataclass(frozen=True)
class Settings:
    origin: str
    password_hash: str
    actions: Actions
    static_dir: Path
    secure_cookie: bool = True
    transfer_dir: Path = field(default_factory=lambda: Path.home() / "Downloads" / "Dashboard Transfers")


def transfer_directory() -> Path:
    home = Path.home()
    try:
        result = subprocess.run(["/usr/bin/xdg-user-dir", "DOWNLOAD"], check=True,
                                capture_output=True, text=True, timeout=2)
        downloads = Path(result.stdout.strip())
        if downloads.is_absolute() and downloads != home:
            return downloads / "Dashboard Transfers"
    except (OSError, subprocess.SubprocessError):
        pass
    return home / "Downloads" / "Dashboard Transfers"


def load_settings(config_dir: Path, static_dir: Path) -> Settings:
    origin = (config_dir / "origin").read_text().strip()
    url = urlsplit(origin)
    if (
        url.scheme != "https" or not url.hostname or not url.hostname.endswith(".ts.net")
        or url.netloc != url.hostname or origin != f"https://{url.hostname}"
    ):
        raise ValueError("origin must be the exact Tailscale HTTPS URL without a trailing slash")
    password_hash = (config_dir / "password.hash").read_text().strip()
    if extract_parameters(password_hash).type != Type.ID:
        raise ValueError("password.hash must contain an Argon2id hash")
    with (config_dir / "actions.toml").open("rb") as file:
        config = tomllib.load(file)
    config.pop("servers", None)  # Allow action files from before server controls were removed.
    actions = Actions.model_validate(config)
    if not (static_dir / "index.html").is_file():
        raise ValueError("React build is missing. Run npm run build in frontend.")
    return Settings(origin, password_hash, actions, static_dir, transfer_dir=transfer_directory())

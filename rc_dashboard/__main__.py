import argparse
import getpass
import logging
import os
import tempfile
from pathlib import Path

import uvicorn
from argon2 import PasswordHasher

from .app import create_app
from .config import load_settings

ROOT = Path(__file__).resolve().parent.parent
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "rc-dashboard"


def main():
    parser = argparse.ArgumentParser(description="Debian laptop dashboard")
    parser.add_argument("mode", choices=("serve", "set-password", "check-config"))
    parser.add_argument("--config", type=Path, default=CONFIG)
    args = parser.parse_args()
    if args.mode == "set-password":
        password = getpass.getpass("Dashboard passphrase: ")
        if not 14 <= len(password) <= 256:
            parser.error("Use a passphrase between 14 and 256 characters.")
        if password != getpass.getpass("Confirm passphrase: "):
            parser.error("Passphrases did not match.")
        args.config.mkdir(mode=0o700, parents=True, exist_ok=True)
        password_hash = PasswordHasher().hash(password)
        with tempfile.NamedTemporaryFile(mode="w", dir=args.config, delete=False) as file:
            temporary_path = Path(file.name)
            try:
                file.write(password_hash + "\n")
                file.close()
                temporary_path.replace(args.config / "password.hash")
            finally:
                temporary_path.unlink(missing_ok=True)
        print("Passphrase saved. Restart the service if it is already running.")
        return
    settings = load_settings(args.config, ROOT / "frontend" / "dist")
    if args.mode == "check-config":
        print("Dashboard configuration is valid.")
        return
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    uvicorn.run(create_app(settings), host="127.0.0.1", port=8765,
                proxy_headers=False, access_log=False, ws_max_size=4096, ws_max_queue=4)


if __name__ == "__main__":
    main()

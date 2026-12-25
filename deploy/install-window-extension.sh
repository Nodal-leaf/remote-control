#!/usr/bin/env bash
set -euo pipefail

if ! command -v gnome-shell >/dev/null; then
    exit 0
fi

uuid=rc-dashboard-windows@rcdashboard.local
deploy_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
extension_dir="${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/$uuid"
install -d -m 0755 "$extension_dir"
install -m 0644 "$deploy_dir/gnome-shell/$uuid/metadata.json" "$deploy_dir/gnome-shell/$uuid/extension.js" "$extension_dir/"

/usr/bin/python3 - "$uuid" <<'PY'
import sys

from gi.repository import Gio

uuid = sys.argv[1]
settings = Gio.Settings.new("org.gnome.shell")
enabled = settings.get_strv("enabled-extensions")
disabled = settings.get_strv("disabled-extensions")
if uuid in disabled:
    settings.set_strv("disabled-extensions", [entry for entry in disabled if entry != uuid])
if uuid not in enabled:
    settings.set_strv("enabled-extensions", [*enabled, uuid])
Gio.Settings.sync()
PY

#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

repo_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
app_dir="$HOME/.local/share/rc-dashboard"
config_base=${XDG_CONFIG_HOME:-"$HOME/.config"}
config_dir="$config_base/rc-dashboard"
unit_dir="$config_base/systemd/user"
backend=http://127.0.0.1:8765
policy=/etc/sudoers.d/rc-dashboard

usage() {
    cat <<'USAGE'
Usage: ./setup.sh [install|check|reload|reset-password|dev-check]

  install         Install or update the dashboard on Debian 13 (default).
  check           Check service status, localhost, Tailscale HTTPS, and journal access.
  reload          Apply locally edited actions and systemd user units.
  reset-password  Prompt for a new dashboard passphrase and restart the dashboard.
  dev-check       Install development dependencies, run tests, and build React.

Run as the Debian user who will use the dashboard. Install prompts for sudo,
Tailscale sign-in if needed, and a passphrase on first setup.
USAGE
}

fail() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

require_user_manager() {
    systemctl --user show-environment >/dev/null ||
        fail 'Open a terminal in a logged-in Debian user session with access to systemd.'
}

build_frontend() (
    cd "$repo_dir/frontend"
    command -v npm >/dev/null || fail 'Install Node.js and npm first.'
    node -e '
        const [major, minor] = process.versions.node.split(".").map(Number);
        if (!((major === 20 && minor >= 19) || (major === 22 && minor >= 12) || major > 22)) {
            console.error("Use Node.js 20.19+ or 22.12+.");
            process.exit(1);
        }
    '
    if [[ -f package-lock.json ]]; then
        npm ci
    else
        npm install
    fi
    npm run build
)

app_command() (
    cd "$app_dir" || fail 'Run ./setup.sh install first.'
    [[ -x .venv/bin/python ]] || fail 'Run ./setup.sh install first.'
    .venv/bin/python -m rc_dashboard "$1" --config "$config_dir"
)

install_packages() {
    local release_dir=https://pkgs.tailscale.com/stable/debian
    sudo apt-get update
    sudo apt-get install -y ca-certificates curl python3-venv nodejs npm libglib2.0-bin libgtk-3-bin python3-gi gir1.2-gtk-4.0 firefox-esr nautilus
    if ! command -v tailscale >/dev/null; then
        curl --fail --silent --show-error --location "$release_dir/trixie.noarmor.gpg" \
            --output "$scratch/tailscale.gpg"
        curl --fail --silent --show-error --location "$release_dir/trixie.tailscale-keyring.list" \
            --output "$scratch/tailscale.list"
        sudo install -d -m 0755 /usr/share/keyrings
        sudo install -m 0644 "$scratch/tailscale.gpg" /usr/share/keyrings/tailscale-archive-keyring.gpg
        sudo install -m 0644 "$scratch/tailscale.list" /etc/apt/sources.list.d/tailscale.list
        sudo apt-get update
        sudo apt-get install -y tailscale
    fi
}

tailscale_hostname() {
    tailscale status --json | python3 -c '
import json, re, sys
status = json.load(sys.stdin)
host = ((status.get("Self") or {}).get("DNSName") or "").rstrip(".").lower()
if status.get("BackendState") != "Running" or not re.fullmatch(r"[a-z0-9.-]+\.ts\.net", host):
    sys.exit(1)
print(host)
'
}

serve_state() {
    # Refuse to replace an existing service or publish to an active Funnel port.
    sudo tailscale serve status --json | python3 -c '
import json, sys
host, expected = sys.argv[1:]
config = json.load(sys.stdin) or {}
key = f"{host}:443"

def entries_on_port(mapping):
    return {name: value for name, value in (mapping or {}).items() if name.endswith(":443")}

def uses_https_port(config):
    return ("443" in (config.get("TCP") or {}) or entries_on_port(config.get("Web"))
            or any(entries_on_port(config.get("AllowFunnel")).values()))

if any(uses_https_port(item) for item in (config.get("Foreground") or {}).values()):
    sys.exit("Port 443 is in use by a foreground Tailscale listener.")
if any(entries_on_port(config.get("AllowFunnel")).values()):
    sys.exit("Port 443 has public Tailscale Funnel access. Choose a laptop with a private port 443.")
if not uses_https_port(config):
    print("available")
    sys.exit(0)
web = entries_on_port(config.get("Web"))
handler = (web.get(key) or {}).get("Handlers", {}).get("/", {})
tcp = (config.get("TCP") or {}).get("443", {})
if set(web) == {key} and set(web[key]["Handlers"]) == {"/"} and tcp.get("HTTPS") and handler.get("Proxy") == expected:
    print("configured")
else:
    sys.exit("Port 443 already has another Tailscale Serve configuration.")
' "$1" "$backend"
}

install_poweroff_rule() {
    local account=$1
    [[ "$account" =~ ^[A-Za-z_][A-Za-z0-9_.-]*$ ]] || fail 'This account name needs a manually escaped sudoers entry.'
    printf '%s ALL=(root) NOPASSWD: /usr/bin/systemctl --no-block poweroff\n' "$account" > "$scratch/sudoers"
    chmod 0440 "$scratch/sudoers"
    sudo visudo -cf "$scratch/sudoers"
    if sudo test -e "$policy"; then
        sudo cmp -s "$scratch/sudoers" "$policy" || fail "Review the existing sudoers file at $policy before retrying."
    else
        sudo install -m 0440 -o root -g root "$scratch/sudoers" "$policy"
    fi
    sudo visudo -c >/dev/null
    sudo -n -l /usr/bin/systemctl --no-block poweroff >/dev/null
}

wait_for_http() {
    local url=$1 expected=$2 attempt status
    for ((attempt = 0; attempt < 10; attempt++)); do
        if status=$(curl --silent --noproxy '*' --connect-timeout 2 --max-time 5 \
                        --output /dev/null --write-out '%{http_code}' "$url") && [[ "$status" == "$expected" ]]; then
            return 0
        fi
        sleep 1
    done
    printf 'Expected HTTP %s from %s, received %s.\n' "$expected" "$url" "${status:-no response}" >&2
    return 1
}

check_deployment() {
    require_user_manager
    app_command check-config
    systemctl --user is-enabled rc-dashboard.service
    systemctl --user is-active rc-dashboard.service
    wait_for_http "$backend/api/session" 401
    local origin answer host
    origin=$(<"$config_dir/origin")
    host=${origin#https://}
    answer=$(serve_state "$host")
    [[ "$answer" == configured ]] || fail 'The private Tailscale HTTPS proxy is not configured.'
    wait_for_http "$origin/api/session" 401
    printf '\nDashboard: %s\n' "$origin"
    if systemctl --user is-active --quiet graphical-session.target; then
        printf 'GNOME graphical session is active.\n'
    else
        printf 'Desktop app launches will be available after you sign in to GNOME.\n'
    fi
    if ! journalctl --user -b -u rc-dashboard.service -n 5 --no-pager; then
        printf '\nUser journal is unavailable. See the persistent journal setup in README.md.\n' >&2
    fi
    printf '\nOpen the dashboard on your phone while it is connected to Tailscale.\n'
}

install_dashboard() {
    local account host origin state confirmation manager_config
    # shellcheck source=/dev/null
    . /etc/os-release
    [[ "$ID" == debian && "$VERSION_ID" == 13 ]] || fail 'This installer targets Debian 13.'
    require_user_manager
    manager_config=$(systemctl --user show-environment | sed -n 's/^XDG_CONFIG_HOME=//p')
    [[ "${manager_config:-"$HOME/.config"}" == "$config_base" ]] ||
        fail 'This shell and the systemd user manager must use the same XDG_CONFIG_HOME.'

    scratch=$(mktemp -d)
    trap 'rm -rf -- "$scratch"' EXIT
    sudo -v
    install_packages
    sudo systemctl enable --now tailscaled.service
    if ! host=$(tailscale_hostname); then
        sudo tailscale up
        host=$(tailscale_hostname) || fail 'Connect this laptop to your Tailscale network and rerun the installer.'
    fi
    origin="https://$host"
    state=$(serve_state "$host")
    if [[ "$state" == available || ! -f "$config_dir/password.hash" ]]; then
        printf '\nIn your Tailscale admin console, enable HTTPS and restrict %s:443 to your account.\n' "$host"
        printf 'Connect the phone to the same tailnet. Type yes when the access rule is in place: '
        read -r confirmation
        [[ "$confirmation" == yes ]] || fail 'Tailscale access setup is incomplete.'
    fi

    build_frontend
    install -d -m 0700 "$app_dir" "$config_dir"
    install -d "$app_dir/rc_dashboard" "$app_dir/frontend/dist" "$unit_dir"
    install -m 0644 "$repo_dir"/rc_dashboard/*.py "$app_dir/rc_dashboard/"
    cp -R -- "$repo_dir/frontend/dist/." "$app_dir/frontend/dist/"
    bash "$repo_dir/deploy/install-window-extension.sh"
    python3 -m venv "$app_dir/.venv"
    "$app_dir/.venv/bin/python" -m pip install -r "$repo_dir/requirements.txt"
    if [[ ! -e "$config_dir/actions.toml" ]]; then
        install -m 0600 "$repo_dir/deploy/actions.toml" "$config_dir/actions.toml"
    fi
    printf '%s\n' "$origin" > "$config_dir/origin"
    if [[ ! -f "$config_dir/password.hash" ]]; then
        app_command set-password
    fi
    app_command check-config

    account=$(id -un)
    install_poweroff_rule "$account"
    install -m 0644 "$repo_dir/deploy/rc-dashboard.service" "$unit_dir/"
    sudo loginctl enable-linger "$account"
    systemctl --user daemon-reload
    systemctl --user enable rc-dashboard.service
    systemctl --user restart rc-dashboard.service
    wait_for_http "$backend/api/session" 401
    if [[ "$state" == available ]]; then
        # Check again before making changes in case another listener appeared during the build.
        state=$(serve_state "$host")
        if [[ "$state" == available ]]; then
            sudo tailscale serve --bg --https=443 "$backend"
        fi
    fi
    check_deployment
}

check_development() (
    cd "$repo_dir"
    python3 -m venv .venv
    .venv/bin/python -m pip install -r requirements-dev.txt
    .venv/bin/python -m pytest
    build_frontend
)

[[ $# -le 1 ]] || { usage >&2; exit 2; }
mode=${1:-install}
case "$mode" in
    -h|--help|help) usage; exit 0 ;;
    install|check|reload|reset-password|dev-check) ;;
    *) usage >&2; exit 2 ;;
esac
(( EUID != 0 )) || fail 'Run ./setup.sh as your regular Debian user. It calls sudo when needed.'

case "$mode" in
    install) install_dashboard ;;
    check) check_deployment ;;
    reload)
        require_user_manager
        app_command check-config
        systemctl --user daemon-reload
        systemctl --user restart rc-dashboard.service
        ;;
    reset-password)
        require_user_manager
        app_command set-password
        systemctl --user restart rc-dashboard.service
        ;;
    dev-check) check_development ;;
esac

# Debian laptop dashboard

Control a Debian laptop from your phone using a private Tailscale HTTPS address. The dashboard shows live CPU and RAM usage, opens an interactive shell, runs predefined commands, launches GNOME apps, locks the screen, and requests power-off.

Tap **Lock screen** at the top of the dashboard while you're signed into GNOME. The laptop shows the usual GNOME lock screen, and you can unlock it locally as usual.

Under **Open apps**, tap **Focus** to bring a window to the front while GNOME is unlocked. GNOME restores minimized windows and switches to the window's workspace. Tap **Close** to request the same action as the window's close button. If the app asks you to save changes, respond on the laptop. After installing or updating the GNOME window extension, sign out of GNOME and back in once to load it.

The battery card shows the current percentage and whether the laptop is plugged in. Open **Processes** and choose **CPU** or **RAM** to see the top 10 processes by usage. These readings update about every five seconds.

Tap **Open shell** and re-enter your dashboard passphrase. The terminal starts in your home directory with the permissions of your Debian account. Tap **Keyboard** to bring up your phone keyboard or use the terminal's touch keys. Tap **Ctrl**, then press a key to send a control shortcut. **Ctrl** clears after the shortcut, or you can tap it again to cancel. The laptop supports one shell at a time. **Close shell**, signing out, or losing the connection ends the session.

**File transfers** lets you upload up to 100 MB per file. Tap **Show shared files** to see and download files in the `Dashboard Transfers` folder inside your laptop's Downloads folder. If you copy a file into that folder with the list already open, tap **Refresh** to see it. Uploading a file with the same name keeps both copies.

Under **Desktop apps**, enter an address such as `google.com` in **Open a link in Firefox**, then tap **Open on laptop**. An address without a scheme opens over HTTPS. Firefox ESR opens the link on the laptop while you're signed into GNOME.

Under **Messages**, enter text and tap **Send message**. From the phone, the message opens in a GNOME popup on the laptop. From the laptop, it opens in a popup in the phone's dashboard while the page is connected. Both popups let you copy the full message or dismiss it.

## Install on Debian 13

Run these steps on the laptop as the Debian user whose desktop and shell you want to access. Use a local terminal for initial setup. The laptop must be awake and connected to the network for remote access.

### Scripted setup

```sh
./setup.sh
```

The installer configures the laptop, prompts for the dashboard passphrase, and prints the private HTTPS URL. Complete Tailscale sign-in and the access-policy step in your browser when prompted. Run `./setup.sh` again to update the app while keeping your actions and passphrase.

Use `./setup.sh check` to verify the service and HTTPS endpoint, `./setup.sh reload` after editing actions or user units, `./setup.sh reset-password` to change the passphrase, or `./setup.sh dev-check` to run the tests and build React. Test access from your phone and verify real power-off separately when you have saved your work.

### Manual setup

1. Install Python with venv support, Node.js **20.19+** or **22.12+**, npm, `gtk-launch`, and the GTK 4 bindings for message popups. Debian 13 provides these via `sudo apt install python3-venv nodejs npm libgtk-3-bin python3-gi gir1.2-gtk-4.0`. Install Firefox ESR and GNOME Files if you want to use the default app buttons. For dashboard logs, check that `journalctl --user -b -n 5` can read your user journal. If the laptop uses a volatile journal, follow Debian's `journald.conf(5)` instructions for enabling persistent journal storage with per-user journals.
2. [Install Tailscale on the laptop](https://tailscale.com/docs/install/linux) and phone and connect them to the same tailnet. Enable HTTPS certificates for the tailnet and restrict access to this laptop on TCP port 443 to your account. If the tailnet already has a broad allow rule, narrow it so it also respects this restriction. [Tailscale grants](https://tailscale.com/docs/features/access-control/grants)
3. From this repository, build and install:

   ```sh
   (cd frontend && npm install && npm run build)
   app="$HOME/.local/share/rc-dashboard"
   config="${XDG_CONFIG_HOME:-$HOME/.config}/rc-dashboard"
   units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
   install -d -m 0700 "$app" "$config"
   install -d "$app/frontend" "$units"
   cp -R rc_dashboard "$app/"
   cp -R frontend/dist "$app/frontend/"
   bash deploy/install-window-extension.sh
   python3 -m venv "$app/.venv"
   "$app/.venv/bin/pip" install -r requirements.txt
   test -e "$config/actions.toml" || install -m 0600 deploy/actions.toml "$config/actions.toml"
   install -m 0644 deploy/rc-dashboard.service "$units/"
   ```

4. Configure HTTPS and the dashboard passphrase. Use the exact `https://…ts.net` address printed by Serve, without a trailing slash.

   ```sh
   sudo tailscale serve --bg --https=443 http://127.0.0.1:8765
   printf '%s\n' 'https://YOUR-LAPTOP.YOUR-TAILNET.ts.net' > "$config/origin"
   cd "$app"
   .venv/bin/python -m rc_dashboard set-password
   .venv/bin/python -m rc_dashboard check-config
   ```

5. To enable the power-off button, create `/etc/sudoers.d/rc-dashboard` using `sudo visudo -f /etc/sudoers.d/rc-dashboard`. Replace `YOUR_DEBIAN_USER` with your actual Debian username. This authorizes that user to invoke the single power-off command without an interactive sudo prompt. Verify the configuration with `sudo visudo -c` and inspect the user's permissions with `sudo -l`. The same fixed command is used by the dashboard.

   ```sudoers
   YOUR_DEBIAN_USER ALL=(root) NOPASSWD: /usr/bin/systemctl --no-block poweroff
   ```

6. Start the dashboard and enable it before sign-in.

   ```sh
   sudo loginctl enable-linger "$(id -un)"
   systemctl --user daemon-reload
   systemctl --user enable --now rc-dashboard.service
   systemctl --user status rc-dashboard.service
   ```

7. Open the Serve HTTPS URL on the phone and sign in. Try it over Wi-Fi and over cellular with Tailscale connected. Open the shell, run `pwd`, and try the keyboard, paste, rotation, and a full-screen program such as `top`. Tap **Ctrl**, then press **C** to interrupt the program. Run `exit` to end the shell.

## Configure actions and troubleshoot

Edit `actions.toml` in the dashboard config directory on the laptop, then run `systemctl --user restart rc-dashboard.service` to load changes. Command definitions take an absolute executable path, a fixed argument list, and an absolute working directory. Desktop entries refer to installed desktop IDs. Upgrades ignore legacy `[servers]` entries. Manage any previously installed units through `systemctl --user`.

- Dashboard events and errors: `journalctl --user -u rc-dashboard.service -b`
- GNOME availability: `systemctl --user is-active graphical-session.target`
- Tailscale endpoint: `tailscale serve status`
- Reset the dashboard passphrase by rerunning `set-password` and restarting the dashboard service. A restart closes the shell and clears active dashboard sessions, recent command output, and the five-minute metrics chart.

To verify boot behavior, reboot the laptop and connect from the phone while the laptop is still at the sign-in screen. Check metrics, command output, and shell access. Confirm apps become available after signing in to GNOME. Save open work before testing power-off from the phone.

## Development checks

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
(cd frontend && npm install && npm run build)
```

The automated tests exercise request authorization, WebSocket origin checks, shell tickets and PTY cleanup, bounded command output, and the power-off confirmation path with a fake power handler.

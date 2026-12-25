"""Show a dashboard message inside the laptop's graphical session."""

import sys

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, Gtk


def main():
    message = sys.stdin.buffer.read().decode("utf-8")
    app = Gtk.Application(application_id="io.github.rc_dashboard.Message", flags=Gio.ApplicationFlags.NON_UNIQUE)

    def activate(app):
        window = Gtk.ApplicationWindow(application=app, title="Message from your dashboard")
        window.set_default_size(480, 300)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for edge in ("top", "bottom", "start", "end"):
            getattr(content, f"set_margin_{edge}")(12)
        window.set_child(content)

        text = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                            top_margin=8, bottom_margin=8, left_margin=8, right_margin=8)
        text.get_buffer().set_text(message)
        scroll = Gtk.ScrolledWindow(vexpand=True, has_frame=True)
        scroll.set_child(text)
        content.append(scroll)

        buttons = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        close = Gtk.Button(label="Close")
        close.connect("clicked", lambda _button: window.close())
        copy = Gtk.Button(label="Copy to clipboard")
        copy.add_css_class("suggested-action")
        buttons.append(close)
        buttons.append(copy)
        content.append(buttons)

        clipboard = window.get_clipboard()
        holding_clipboard = False

        def copy_message(button):
            nonlocal holding_clipboard
            clipboard.set(message)
            if clipboard.is_local():
                if not holding_clipboard:
                    # Keep serving the clipboard after the window closes.
                    app.hold()
                    holding_clipboard = True
                button.set_label("Copied")

        def clipboard_changed(clipboard):
            nonlocal holding_clipboard
            if holding_clipboard and not clipboard.is_local():
                holding_clipboard = False
                app.release()

        clipboard.connect("changed", clipboard_changed)
        copy.connect("clicked", copy_message)
        window.present()

    app.connect("activate", activate)
    return app.run([sys.argv[0]])


if __name__ == "__main__":
    raise SystemExit(main())

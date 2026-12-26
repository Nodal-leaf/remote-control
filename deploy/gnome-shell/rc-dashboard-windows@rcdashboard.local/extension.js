import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const BUS_NAME = 'org.rcdashboard.Windows';
const OBJECT_PATH = '/org/rcdashboard/Windows';
const INTERFACE = `
<node>
  <interface name="${BUS_NAME}">
    <method name="ListWindows">
      <arg type="a(sssb)" name="windows" direction="out"/>
    </method>
    <method name="CloseWindow">
      <arg type="s" name="id" direction="in"/>
      <arg type="s" name="result" direction="out"/>
    </method>
    <method name="FocusWindow">
      <arg type="s" name="id" direction="in"/>
      <arg type="s" name="result" direction="out"/>
    </method>
  </interface>
</node>`;

function applicationWindows() {
    return global.get_window_actors()
        .map(actor => actor.meta_window)
        .filter(window => window && !window.is_skip_taskbar() && !window.is_override_redirect() &&
            window.get_window_type() !== Meta.WindowType.DESKTOP &&
            window.get_window_type() !== Meta.WindowType.DOCK);
}

export default class DashboardWindows extends Extension {
    enable() {
        this.windowIds = new WeakMap();
        this.dbus = Gio.DBusExportedObject.wrapJSObject(INTERFACE, this);
        this.dbus.export(Gio.DBus.session, OBJECT_PATH);
        this.ownerId = Gio.bus_own_name_on_connection(
            Gio.DBus.session, BUS_NAME, Gio.BusNameOwnerFlags.NONE, null, null);
    }

    disable() {
        Gio.bus_unown_name(this.ownerId);
        this.dbus.unexport();
        this.dbus = null;
        this.windowIds = null;
    }

    ListWindows() {
        const tracker = Shell.WindowTracker.get_default();
        return applicationWindows().map(window => {
            let id = this.windowIds.get(window);
            if (!id) {
                id = GLib.uuid_string_random();
                this.windowIds.set(window, id);
            }
            const app = tracker.get_window_app(window)?.get_name() || window.get_wm_class() || 'Application';
            const title = window.get_title() || '';
            return [id, app.slice(0, 128).toWellFormed(), title.slice(0, 256).toWellFormed(), window.can_close()];
        });
    }

    _findWindow(id) {
        return applicationWindows().find(candidate => this.windowIds.get(candidate) === id);
    }

    FocusWindow(id) {
        if (Main.sessionMode.isLocked)
            return 'locked';
        const window = this._findWindow(id);
        if (!window)
            return 'missing';
        // A D-Bus request arrives outside GNOME's input event handling.
        Main.activateWindow(window, global.display.get_current_time_roundtrip());
        return 'requested';
    }

    CloseWindow(id) {
        const window = this._findWindow(id);
        if (!window)
            return 'missing';
        if (!window.can_close())
            return 'blocked';
        window.delete(global.get_current_time());
        return 'requested';
    }
}

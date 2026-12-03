"""Compare KWin window activations with AT-SPI focus in a Plasma 6 session.

Run with /usr/bin/python3 tools/focus_audit.py and switch between windows.
Reports contain timing, PIDs, session-local field numbers and status only.
No input is captured.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from queue import Empty, SimpleQueue

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wayswitch import a11y  # noqa: E402

KWIN = "org.kde.KWin"
SCRIPTING = "org.kde.kwin.Scripting"
PATH = "/org/wayswitch/FocusAudit"
INTERFACE = "org.wayswitch.FocusAudit"
XML = f"""<node><interface name="{INTERFACE}">
<method name="Activated">
  <arg type="s" direction="in"/><arg type="s" direction="in"/>
</method>
</interface></node>"""


def classify_focus(before, after, has_field, pid_matches):
    if before != after:
        return "window-changed"
    if not has_field:
        return "no-field"
    return "matching-pid" if pid_matches else "different-pid"


def sample(results, pid):
    try:
        tree = a11y._DbusTree(a11y._a11y_connection())
        snapshot = a11y.find_focus(tree, a11y.ROOT)
        field = snapshot.field
        atspi_pid = tree.pid(field) if field else None
        results.put((atspi_pid, field, a11y._same_application(atspi_pid, pid), None))
    except Exception as error:
        results.put((None, False, False, type(error).__name__))


def audit(seconds):
    from gi.repository import Gio, GLib

    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    loop = GLib.MainLoop()
    label = f"wayswitch-focus-audit-{uuid.uuid4().hex}"
    results = SimpleQueue()
    fields = {}
    active = None
    in_flight = None
    owner_lost = False
    saw_activation = False
    loaded = False
    timers = []

    def call(destination, path, interface, method, signature, values):
        return bus.call_sync(destination, path, interface, method, GLib.Variant(signature, values),
                             None, Gio.DBusCallFlags.NONE, 1500, None).unpack()

    owner, = call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                  "GetNameOwner", "(s)", (KWIN,))

    def activated(_bus, sender, _path, _interface, _method, args, invocation):
        nonlocal active, saw_activation
        if sender != owner:
            invocation.return_dbus_error(f"{INTERFACE}.Sender", "Expected KWin")
            return
        try:
            epoch, pid = map(int, args.unpack())
            if not 0 <= pid <= 2147483647 or epoch < 0 or (active and epoch <= active[0]):
                raise ValueError
        except ValueError:
            invocation.return_dbus_error(f"{INTERFACE}.Activation", "Invalid activation")
            return
        active = (epoch, pid)
        saw_activation = True
        print(json.dumps({"event": "activation", "epoch": epoch, "kwin_pid": pid,
                          "monotonic_ms": round(time.monotonic() * 1000)}), flush=True)
        invocation.return_value(None)

    def owner_changed(_bus, _sender, _path, _interface, _signal, args):
        nonlocal owner_lost
        if args.unpack()[1] == owner:
            owner_lost = True
            loop.quit()

    def tick():
        nonlocal in_flight
        if in_flight:
            try:
                atspi_pid, field, matches, error = results.get_nowait()
            except Empty:
                return True
            before, started = in_flight
            status = error or classify_focus(before, active, bool(field), matches)
            field_number = fields.setdefault(field, len(fields) + 1) if field else None
            now = time.monotonic()
            print(json.dumps({"event": "atspi", "epoch": before[0], "kwin_pid": before[1],
                              "atspi_pid": atspi_pid, "field": field_number, "status": status,
                              "monotonic_ms": round(now * 1000),
                              "query_ms": round((now - started) * 1000)}), flush=True)
            in_flight = None
        if active and active[1]:
            in_flight = (active, time.monotonic())
            threading.Thread(target=sample, args=(results, active[1]), daemon=True).start()
        return True

    def quit_loop():
        loop.quit()
        return GLib.SOURCE_CONTINUE

    node = Gio.DBusNodeInfo.new_for_xml(XML)
    registration = bus.register_object(PATH, node.interfaces[0], activated, None, None)
    watch = bus.signal_subscribe("org.freedesktop.DBus", "org.freedesktop.DBus",
                                 "NameOwnerChanged", "/org/freedesktop/DBus",
                                 KWIN, Gio.DBusSignalFlags.NONE, owner_changed)
    try:
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        with tempfile.TemporaryDirectory(prefix=label, dir=runtime) as temp:
            script = Path(temp) / "focus.js"
            script.write_text(f"""
var epoch = 0;
function report(window) {{
    var pid = window && !window.deleted && window.pid > 0 ? window.pid : 0;
    callDBus({json.dumps(bus.get_unique_name())}, "{PATH}", "{INTERFACE}",
             "Activated", String(epoch++), String(pid));
}}
workspace.windowActivated.connect(report);
report(workspace.activeWindow);
""", encoding="utf-8")
            script_id, = call(owner, "/Scripting", SCRIPTING, "loadScript",
                              "(ss)", (str(script), label))
            if script_id < 0:
                raise RuntimeError("KWin rejected the focus script")
            loaded = True
            call(owner, f"/Scripting/Script{script_id}", "org.kde.kwin.Script", "run", "()", ())
            timers.append(GLib.timeout_add(25, tick))
            timers.append(GLib.timeout_add(round(seconds * 1000), quit_loop))
            timers.append(GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, quit_loop))
            timers.append(GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, quit_loop))
            loop.run()
    finally:
        for timer in timers:
            GLib.source_remove(timer)
        try:
            if loaded and not owner_lost:
                call(owner, "/Scripting", SCRIPTING, "unloadScript", "(s)", (label,))
        finally:
            bus.signal_unsubscribe(watch)
            bus.unregister_object(registration)
    if owner_lost:
        raise RuntimeError("KWin restarted during the audit")
    if not saw_activation:
        raise RuntimeError("KWin did not report an activation")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=15)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 180:
        parser.error("--seconds must be between 1 and 180")
    try:
        audit(args.seconds)
    except Exception as error:
        print(f"Focus audit failed ({type(error).__name__}): {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

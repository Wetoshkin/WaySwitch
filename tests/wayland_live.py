"""Проверка на настоящих полях в изолированном сеансе tests/wayland_live.sh."""

import multiprocessing
import os
import sys
import time
from pathlib import Path

from wayswitch import keycodes as kc
from wayswitch.a11y import AtspiProbe
from wayswitch.backends.gnome_shell import GnomeShellBackend, ShellTypist
from wayswitch.config import Config
from wayswitch.controller import Controller
from wayswitch.detector import Detector, LanguageModel
from wayswitch.keymap import XkbKeymap


def field(channel, toolkit):
    if toolkit == "gtk":
        import gi
        gi.require_version("Gtk", "4.0")
        from gi.repository import GLib, Gtk

        GLib.set_prgname("wayswitch-field")
        app = Gtk.Application(application_id="org.example.WaySwitchField")

        def activate(app):
            win = Gtk.ApplicationWindow(application=app, default_width=580)
            normal, secret = Gtk.Entry(), Gtk.PasswordEntry()
            entry = normal
            other = Gtk.Entry(text="untouched")
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            for widget in (normal, secret, other):
                box.append(widget)
            win.set_child(box)
            win.present()
            entry.grab_focus()
            clipboard = entry.get_clipboard()
            marker = None

            def tick():
                nonlocal marker, entry
                if channel.poll() and win.is_active():
                    if marker is None:
                        clipboard.set("marker")
                        marker = clipboard.get_content()
                        assert marker is not None
                    data = channel.recv()
                    if data:
                        text, select, password = data
                        entry = secret if password else normal
                        entry.grab_focus()
                        entry.set_text(text)
                        entry.set_position(-1)
                        if select:
                            entry.select_region(0, -1)
                    channel.send((win.is_active(), entry.get_text(), entry.get_position(),
                                  entry.get_selection_bounds(), other.get_text(),
                                  clipboard.get_content() == marker))
                return True

            GLib.timeout_add(10, tick)

        app.connect("activate", activate)
        app.run([])
    else:
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication, QLineEdit, QVBoxLayout, QWidget

        app = QApplication([])
        win = QWidget()
        box = QVBoxLayout(win)
        entry, other = QLineEdit(), QLineEdit("untouched")
        box.addWidget(entry)
        box.addWidget(other)
        win.show()
        entry.setFocus()
        clipboard = app.clipboard()
        initialized = False

        def tick():
            nonlocal initialized
            if channel.poll() and win.isActiveWindow():
                if not initialized:
                    clipboard.setText("marker")
                    initialized = True
                data = channel.recv()
                if data:
                    text, select, password = data
                    entry.setEchoMode(QLineEdit.Password if password else QLineEdit.Normal)
                    entry.setText(text)
                    if select:
                        entry.selectAll()
                pos = len(entry.text().encode("utf-16-le")[:entry.cursorPosition() * 2]
                          .decode("utf-16-le"))
                bounds = ((entry.selectionStart(), entry.selectionEnd())
                          if entry.hasSelectedText() else ())
                channel.send((win.isActiveWindow(), entry.text(), pos, bounds,
                              other.text(), clipboard.text() == "marker"))

        timer = QTimer()
        timer.timeout.connect(tick)
        timer.start(10)
        app.exec()


def check(toolkit, shell_pid):
    from gi.repository import Gio, GLib

    backend = GnomeShellBackend()
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)

    def dbus(method, args):
        return bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus",
                             "org.freedesktop.DBus", method, args, None, 0, 1000, None).unpack()

    owner = backend._proxy.get_name_owner()
    pid, = dbus("GetConnectionUnixProcessID", GLib.Variant("(s)", (owner,)))
    if (pid != shell_pid or b"--headless" not in Path(f"/proc/{pid}/cmdline").read_bytes()
            or os.environ.get("WAYLAND_DISPLAY") != "ws-test" or not __debug__):
        raise RuntimeError("An isolated headless test session is required")
    name = "io.github.Wetoshkin.WaySwitch"
    assert dbus("RequestName", GLib.Variant("(su)", (name, 4))) == (1,)
    km = XkbKeymap.from_names(backend.layouts(), backend.xkb_options())
    detector = Detector(km, {lang: LanguageModel.load(lang) for lang in ("en", "ru")})
    ctx = multiprocessing.get_context("spawn")
    channel, child = ctx.Pipe()
    window = ctx.Process(target=field, args=(child, toolkit))
    window.start()
    probe = AtspiProbe()

    def pause(seconds):
        end = time.monotonic() + seconds
        context = GLib.MainContext.default()
        while time.monotonic() < end:
            while context.pending():
                context.iteration(False)
            time.sleep(.005)

    def state(request=None):
        channel.send(request)
        assert channel.poll(8), "field did not respond"
        active, text, caret, selection, other, clipboard = channel.recv()
        assert other == "untouched", "neighbor changed"
        assert clipboard, "clipboard changed"
        return active, text, caret, selection

    def focus():
        assert backend._proxy.get_name_owner() == owner
        info = backend._proxy.call_sync("GetFocusedContext", None, 0, 1000, None).unpack()
        assert info[-1] == window.pid and not info[1], "focus left test window"

    def expect(text, group, selected=False):
        end = time.monotonic() + 2
        while True:
            pause(.03)
            got = state()
            if got == (True, text, len(text), (0, len(text)) if selected else ()):
                break
            assert time.monotonic() < end, (text, got)
        focus()
        assert backend._query() == group

    pending = []

    def setup(text, group=0, *, select=False, password=False, auto=True):
        focus()
        backend.set(group)
        assert backend.wait_applied(group, 1)
        state((text, select, password))
        probe.refresh()
        pause(.25)
        expect(text, group, select)
        cfg = Config()
        cfg.general.auto_correct = auto
        cfg.general.skip_password_fields = True
        cfg.gesture.manual = "pause_key"
        return Controller(cfg, km, detector, backend, ShellTypist(backend), probe=probe,
                          schedule=pending.append, pump=lambda: pause(.005))

    def tap(ctrl, code):
        ctrl.on_key(code, 1, 1)
        ctrl.on_key(code, 0, 1)
        while pending:
            pending.pop(0)()

    def feed(ctrl, text):
        for ch in text:
            code, shift = km.key_for(ch, backend.current())
            if shift:
                ctrl.on_key(kc.KEY_LEFTSHIFT, 1, 1)
            tap(ctrl, code)
            if shift:
                ctrl.on_key(kc.KEY_LEFTSHIFT, 0, 1)

    try:
        state()
        probe.poke()
        pause(.5)
        ctrl = setup("😀 ghbdtn,  ", auto=False)
        feed(ctrl, "ghbdtn,  ")
        for delay in (.2, 0):
            for step in range(10):
                pause(delay)
                focus()
                tap(ctrl, kc.KEY_PAUSE)
                expect("😀 ghbdtn,  " if step % 2 else "😀 привет,  ", 1 - step % 2)
            print("PASS Pause x10, delay", delay, flush=True)
        for source, result, group in [
                ("ghbdtn, ", "привет, ", 0), ("ghbdtn. ", "привет. ", 0),
                ("[kt, ", "хлеб ", 0), ("k.,k. ", "люблю ", 0),
                ("file.txt ", "file.txt ", 0), ("цщклекуу ", "worktree ", 1)]:
            ctrl = setup(source, group)
            feed(ctrl, source)
            expect(result, group if result == source else 1 - group)
        for delay in (0, 1.1, 3):
            for edit in (kc.KEY_LEFT, kc.KEY_BACKSPACE):
                ctrl = setup("ghbdtn ")
                if edit == kc.KEY_LEFT:
                    feed(ctrl, "abc")
                tap(ctrl, edit)
                pause(delay)
                feed(ctrl, "ghbdtn ")
                pause(.1)
                expect("ghbdtn ", 0)
        print("PASS layout, filenames and editing", flush=True)
        for mode, before, after in [("sentence", "ПРИВЕТ МИР", "Привет мир"),
                                    ("invert", "пРИВЕТ", "Привет")]:
            ctrl = setup(before, 1, select=True)
            assert ctrl.transform_selection("case", target=mode)
            expect(after, 1)
        ctrl = setup("ghbdtn", select=True, password=True)
        for _ in range(20):
            if probe.snapshot().password:
                break
            pause(.05)
        assert probe.snapshot().password, probe.snapshot()
        assert not ctrl.transform_selection("case", target="invert")
        expect("ghbdtn", 0, True)
        print("PASS", toolkit, "selection, password, clipboard and neighbor", flush=True)
        ctrl = setup("ghbdtn, ")
        feed(ctrl, "ghbdtn,")
        ctrl.on_key(kc.KEY_SPACE, 1, 1)
        ctrl.on_key(kc.KEY_SPACE, 0, 1)
        assert pending
        window.terminate()
        window.join(3)
        assert not window.is_alive()
        probe.refresh()
        pause(.5)
        while pending:
            pending.pop(0)()
        assert backend._query() == 0
        print("PASS", toolkit, "closed editor", flush=True)
    finally:
        probe.close(wait=True)
        window.terminate()
        window.join(3)


if __name__ == "__main__":
    check(sys.argv[1], int(sys.argv[2]))

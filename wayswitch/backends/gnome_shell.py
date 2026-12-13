"""Раскладка и печать через наше расширение GNOME Shell (D-Bus)."""

from __future__ import annotations

import os
import time
from collections.abc import Callable

from wayswitch.backends import gnome_common
from wayswitch.backends.base import BackendError, LayoutBackend
from wayswitch.keymap import LayoutSpec

BUS_NAME = "io.github.Wetoshkin.WaySwitch.Shell"
OBJECT_PATH = "/io/github/Wetoshkin/WaySwitch/Shell"
INTERFACE = "io.github.Wetoshkin.WaySwitch.Shell"
TYPING_PROTOCOL_VERSION = 4


def shell_extension_present() -> bool:
    # Variant/VariantType живут в пространстве GLib, а не Gio: обращение к ним
    # через Gio даёт AttributeError (кросс-namespace-поиска в gi нет).
    from gi.repository import Gio, GLib

    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    reply = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                          "NameHasOwner", GLib.Variant("(s)", (BUS_NAME,)),
                          GLib.VariantType("(b)"), Gio.DBusCallFlags.NONE, 1000, None)
    return bool(reply.unpack()[0])


def extension_version() -> int | None:
    """Версия протокола загруженного расширения (None — старое, без GetVersion)."""
    from gi.repository import Gio, GLib

    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    try:
        reply = bus.call_sync(BUS_NAME, OBJECT_PATH, INTERFACE, "GetVersion", None,
                              GLib.VariantType("(u)"), Gio.DBusCallFlags.NONE, 1000, None)
    except GLib.Error:
        return 1
    return int(reply.unpack()[0])


class GnomeShellBackend(LayoutBackend):
    name = "shell"
    supports_auto = True
    # Устарело: для выделения используется AT-SPI; будет удалено в 2.0; не добавлять новых вызовов.
    supports_selection = True

    def __init__(self, settle_ms: int = 30):
        from gi.repository import Gio, GLib

        self._GLib = GLib
        self._settle = settle_ms
        self._specs = gnome_common.read_sources()
        self._proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SESSION, Gio.DBusProxyFlags.NONE, None, BUS_NAME, OBJECT_PATH,
            INTERFACE, None)
        if self._proxy.get_name_owner() is None:
            raise BackendError("расширение WaySwitch не активно")
        self._callbacks: list[Callable[[int, bool], None]] = []
        self._expected: int | None = None
        self._proxy.connect("g-signal", self._on_signal)
        # На экране блокировки расширение выключается (нет session-modes) и имя
        # уходит с шины; при разблокировке экспортируется заново. Пока имени
        # нет, LayoutChanged не приходит, поэтому при возвращении владельца
        # переопрашиваем раскладку — пользователь мог сменить её на экране входа.
        self._proxy.connect("notify::g-name-owner", self._on_owner_changed)
        self._current = self._query()
        self.supports_native_replace = (extension_version() or 0) >= 5
        # Человек добавил или переставил раскладку — индексы сдвинулись.
        try:
            self._sources_settings = gnome_common._settings(gnome_common.SCHEMA_SOURCES)
            self._sources_settings.connect("changed::sources",
                                           lambda *_: self.layouts_changed())
        except BackendError:
            self._sources_settings = None

    def _query(self) -> int | None:
        index, _ident = self._proxy.call_sync("GetLayout", None, 0, 1000, None).unpack()
        return index if 0 <= index < len(self._specs) else None

    _pending = None
    _ack_owner = None
    _ack = False
    _serial = 0

    def _on_owner_changed(self, proxy, _pspec) -> None:
        self._ack_owner = None
        self._expected = None
        if self._pending:
            self._pending = (None, 0, None)
        if proxy.get_name_owner() is None:
            self._current = None
            return
        try:
            index = self._query()
        except Exception:  # noqa: BLE001 — расширение только что появилось, могло не ответить
            index = None
        changed = index != self._current
        self._current = index
        if changed and index is not None:
            for cb in self._callbacks:
                cb(index, True)

    def _on_signal(self, _proxy, _sender, signal: str, params) -> None:
        if signal != "LayoutChanged":
            return
        (index,) = params.unpack()
        if not (0 <= index < len(self._specs)):
            self._current = None
            return
        if index == self._current and self._expected is None:
            return
        external = index != self._expected
        self._expected = None
        self._current = index
        for cb in self._callbacks:
            cb(index, external)

    def layouts(self) -> list[LayoutSpec]:
        return list(self._specs)

    def xkb_options(self) -> list[str]:
        return gnome_common.read_xkb_options()

    def current(self) -> int | None:
        return self._current

    def _ack_enabled(self):
        if os.environ.get("WAYSWITCH_LAYOUT_ACK") != "1":
            return False
        owner = self._proxy.get_name_owner()
        if not owner:
            raise BackendError("расширение недоступно")
        if self._ack_owner != owner:
            from gi.repository import Gio
            try:
                self._ack, = self._proxy.call_sync("HasLayoutAck", None, 0, 500, None).unpack()
            except self._GLib.Error as exc:
                if not exc.matches(Gio.dbus_error_quark(), Gio.DBusError.UNKNOWN_METHOD):
                    raise
                self._ack = False
            self._ack_owner = owner
        return self._ack

    @property
    def needs_layout_ack(self):
        return self._pending is not None

    def _cancel_layout(self):
        pending, self._pending = self._pending, None
        if pending and pending[0] and pending[0] == self._proxy.get_name_owner():
            self._proxy.call_sync("CancelLayout", self._GLib.Variant("(u)", (pending[1],)),
                                  0, 250, None)

    def set(self, index: int) -> None:
        self._expected = index
        try:
            self._cancel_layout()
            if self._ack_enabled():
                self._serial = self._serial % 0xFFFFFFFF + 1
                self._pending = (self._ack_owner, self._serial, index)
                self._proxy.call_sync("BeginLayout",
                                      self._GLib.Variant("(uu)", (index, self._serial)),
                                      0, 500, None)
                return
            self._proxy.call_sync("SetLayout", self._GLib.Variant("(u)", (index,)), 0, 1000, None)
        except Exception:
            self._expected = None
            self._cancel_layout()
            raise
        self._current = index

    def wait_applied(self, index: int, timeout: float) -> bool:
        # SetLayout внутри Shell синхронен, но композитору нужно несколько
        # миллисекунд, чтобы новые события с клавиатуры уже раскладывались по
        # новому keymap: иначе первый символ уходит в прежнюю раскладку.
        if self._settle > 0:
            time.sleep(self._settle / 1000)
        if self._pending is None:
            return self._current == index
        owner, serial, expected = self._pending
        try:
            remaining = int(timeout * 1000) - self._settle
            if (not owner or owner != self._proxy.get_name_owner()
                    or expected != index or remaining <= 0):
                return False
            ok, = self._proxy.call_sync("WaitLayout", self._GLib.Variant("(u)", (serial,)),
                                        0, remaining, None).unpack()
            self._pending = None
            if ok and owner == self._proxy.get_name_owner():
                self._current = index
                return True
            return False
        finally:
            if self._pending or self._current != index:
                self._expected = None
            self._cancel_layout()

    def on_change(self, cb: Callable[[int, bool], None]) -> None:
        self._callbacks.append(cb)

    def get_selection(self) -> str | None:
        """Устарело: для выделения используется AT-SPI; удаление в 2.0."""
        try:
            (text,) = self._proxy.call_sync("GetSelection", None, 0, 1000, None).unpack()
        except self._GLib.Error as exc:
            if "UnknownMethod" in str(exc):
                # Shell держит загруженной старую копию расширения до перелогина.
                raise BackendError("расширение старой версии: выйдите из сеанса и "
                                   "войдите снова") from exc
            raise
        return text or None

    def backspace(self, count: int) -> None:
        self._proxy.call_sync("Backspace", self._GLib.Variant("(u)", (count,)), 0, 2000, None)

    def type_text(self, text: str) -> None:
        self._proxy.call_sync("TypeText", self._GLib.Variant("(s)", (text,)), 0, 2000, None)

    def prepare_replacement(self, pid: int, source: str, target: str) -> int:
        return self._proxy.call_sync(
            "PrepareReplacement", self._GLib.Variant("(uss)", (pid, source, target)),
            0, 1000, None).unpack()[0]

    def commit_replacement(self, token: int, group: int | None) -> bool:
        self._expected = group
        try:
            accepted = self._proxy.call_sync(
                "CommitReplacement", self._GLib.Variant(
                    "(uu)", (token, group if group is not None else 0xFFFFFFFF)),
                0, 1000, None).unpack()[0]
            if accepted and group is not None:
                self._current = group
            if not accepted:
                self._expected = None
            return bool(accepted)
        except Exception:
            self._expected = None
            raise


class ShellTypist:
    """Печать через расширение: keysym-ы не зависят от раскладки."""

    def __init__(self, backend: GnomeShellBackend, keys=None):
        self._backend = backend
        # uinput-устройство демона: им нажимаем Caps Lock (расширение печатает
        # keysym-ами и Caps Lock не трогает).
        self._keys = keys

    def toggle_caps(self) -> bool:
        """Нажать Caps Lock; False — нечем (нет uinput-устройства)."""
        if self._keys is None:
            return False
        from wayswitch import keycodes as kc

        for value in (1, 0):
            self._keys.key(kc.KEY_CAPSLOCK, value)
            self._keys.syn()
        return True

    def backspace(self, count: int) -> None:
        self._backend.backspace(count)

    def type_text(self, text: str) -> None:
        self._backend.type_text(text)


def make_typist(backend, keys, mode):
    if mode == "extension" and (extension_version() or 0) >= TYPING_PROTOCOL_VERSION:
        return ShellTypist(backend, keys=keys)
    return keys

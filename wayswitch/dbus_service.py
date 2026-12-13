"""D-Bus-сервис демона: управление и статус для CLI и GUI."""

from __future__ import annotations

import logging
from collections.abc import Callable

from wayswitch import __version__

BUS_NAME = "io.github.Wetoshkin.WaySwitch"
OBJECT_PATH = "/io/github/Wetoshkin/WaySwitch"
INTERFACE = "io.github.Wetoshkin.WaySwitch.Daemon"
INTROSPECTION_XML = f"""
<node>
  <interface name="{INTERFACE}">
    <method name="ReportActiveWindow">
      <arg type="s" name="epoch" direction="in"/><arg type="s" name="serial" direction="in"/>
      <arg type="s" name="pid" direction="in"/><arg type="s" name="app" direction="in"/>
      <arg type="b" name="accepted" direction="out"/>
    </method>
    <method name="Pause"/>
    <method name="Resume"/>
    <method name="FixLastWord"><arg type="b" name="ok" direction="out"/></method>
    <method name="FixPhrase"><arg type="b" name="ok" direction="out"/></method>
    <method name="FixSelection"><arg type="b" name="ok" direction="out"/></method>
    <method name="TranslitSelection"><arg type="b" name="ok" direction="out"/></method>
    <method name="NumberWordsSelection"><arg type="b" name="ok" direction="out"/></method>
    <method name="ChangeCaseSelection"><arg type="b" name="ok" direction="out"/></method>
    <method name="MixedLayoutSelection">
      <arg type="s" name="target" direction="in"/>
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="Reload"/>
    <method name="GetStatus"><arg type="a{{sv}}" name="status" direction="out"/></method>
    <signal name="StatusChanged"><arg type="a{{sv}}" name="status"/></signal>
    <signal name="Corrected">
      <arg type="s" name="original"/><arg type="s" name="fixed"/><arg type="b" name="manual"/>
    </signal>
  </interface>
</node>
"""
log = logging.getLogger("wayswitch")


def _to_variant_dict(status: dict):
    from gi.repository import GLib

    out = {}
    for k, v in {**status, "version": __version__}.items():
        if isinstance(v, bool):
            out[k] = GLib.Variant("b", v)
        elif isinstance(v, int):
            out[k] = GLib.Variant("i", v)
        elif v is None:
            out[k] = GLib.Variant("i", -1)
        else:
            out[k] = GLib.Variant("s", str(v))
    return GLib.Variant("a{sv}", out)


class DaemonService:
    def __init__(self, controller, on_reload: Callable[[], None],
                 on_fatal: Callable[[int], None]):
        self.controller = controller
        self.on_reload = on_reload
        self.on_fatal = on_fatal
        self._conn = None

    def start(self) -> None:
        from gi.repository import Gio

        self._conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        if self.controller.backend.name == "kde":
            probe = self.controller.probe
            Gio.bus_watch_name_on_connection(
                self._conn, "org.kde.KWin", Gio.BusNameWatcherFlags.NONE,
                lambda bus, name, owner: probe.kwin_owner(owner),
                lambda bus, name: probe.kwin_owner(None))
        node = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML)
        self._conn.register_object(OBJECT_PATH, node.interfaces[0], self._on_call, None, None)
        # name_acquired_closure=None, name_lost_closure=self._on_name_lost —
        # последний срабатывает и когда имя вообще не удалось занять (уже
        # запущен другой экземпляр демона), не только при потере владения.
        Gio.bus_own_name_on_connection(self._conn, BUS_NAME, Gio.BusNameOwnerFlags.NONE,
                                       None, self._on_name_lost)

    def _on_name_lost(self, _conn, _name) -> None:
        # raise SystemExit здесь ненадёжен: колбэк вызывается из GI/GLib,
        # исключение не долетит до run() предсказуемо — вместо этого просим
        # демон завершиться штатно через колбэк на mainloop.
        log.error("имя %s занято — демон уже запущен", BUS_NAME)
        self.on_fatal(3)

    def _on_call(self, _conn, _sender, _path, _iface, method, params, invocation) -> None:
        from gi.repository import GLib

        c = self.controller
        if method == "ReportActiveWindow":
            accepted = c.backend.name == "kde" and c.probe.report_window(_sender, *params.unpack())
            invocation.return_value(GLib.Variant("(b)", (accepted,)))
        elif method == "Pause":
            c.pause()
            invocation.return_value(None)
        elif method == "Resume":
            if c.resume(confirm_lock=True):
                invocation.return_value(None)
            else:
                invocation.return_dbus_error(
                    BUS_NAME + ".ScreenLocked",
                    "Нельзя возобновить ввод: блокировка экрана ещё активна "
                    "или её состояние неизвестно.")
        elif method == "FixLastWord":
            invocation.return_value(GLib.Variant("(b)", (c.manual_word(),)))
        elif method == "FixPhrase":
            invocation.return_value(GLib.Variant("(b)", (c.manual_phrase(),)))
        elif method == "FixSelection":
            invocation.return_value(GLib.Variant("(b)", (c.fix_selection(),)))
        elif method == "TranslitSelection":
            invocation.return_value(GLib.Variant("(b)", (c.transform_selection("translit"),)))
        elif method == "NumberWordsSelection":
            invocation.return_value(GLib.Variant("(b)", (c.transform_selection("numbers"),)))
        elif method == "ChangeCaseSelection":
            invocation.return_value(GLib.Variant("(b)", (c.transform_selection("case"),)))
        elif method == "MixedLayoutSelection":
            target, = params.unpack()
            invocation.return_value(GLib.Variant(
                "(b)", (c.transform_selection("mixed", target=target),)))
        elif method == "Reload":
            self.on_reload()
            invocation.return_value(None)
        elif method == "GetStatus":
            invocation.return_value(GLib.Variant.new_tuple(_to_variant_dict(c.status())))
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def emit_status(self, status: dict) -> None:
        if self._conn:
            from gi.repository import GLib

            self._conn.emit_signal(None, OBJECT_PATH, INTERFACE, "StatusChanged",
                                   GLib.Variant.new_tuple(_to_variant_dict(status)))

    def emit_corrected(self, original: str, fixed: str, manual: bool) -> None:
        if self._conn:
            from gi.repository import GLib

            self._conn.emit_signal(None, OBJECT_PATH, INTERFACE, "Corrected",
                                   GLib.Variant("(ssb)", (original, fixed, manual)))

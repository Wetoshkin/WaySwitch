"""Чтение устройств ввода через evdev внутри GLib main loop.

Клавиатуры и мыши определяются по возможностям, не по имени. Hot-plug —
монитор каталога /dev/input. SYN_DROPPED → снимок зажатых клавиш.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable

from wayswitch import keycodes as kc
from wayswitch.actuator import UInputTypist

log = logging.getLogger("wayswitch")
INPUT_DIR = "/dev/input"
KEYBOARD_KEYS = {kc.KEY_A, kc.KEY_Z, kc.KEY_SPACE, kc.KEY_ENTER}
OPEN_DELAY_MS = 300
OPEN_RETRY_DELAY_MS = 1000
OPEN_RETRIES = 3


def classify(name: str, key_caps: set[int], *,
             vendor: int | None = None, product: int | None = None) -> str | None:
    # Handy republishes uinput devices under a new name, preserving their IDs.
    if (name.removeprefix("handy-keys passthrough: ") == UInputTypist.NAME
            or (vendor, product) == (UInputTypist.VENDOR, UInputTypist.PRODUCT)):
        return None
    if KEYBOARD_KEYS <= key_caps:
        return "keyboard"
    if kc.BTN_LEFT in key_caps or kc.BTN_TOUCH in key_caps:
        return "pointer"  # мышь, тачпад, сенсорный экран
    return None


class DeviceWatcher:
    def __init__(self, on_key: Callable[[int, int, int], None], on_click: Callable[[], None],
                 on_resync: Callable[[int, list[int]], None], on_gone: Callable[[int], None],
                 on_caps: Callable[[bool | None], None],
                 on_scroll: Callable[[], None] | None = None):
        self.on_key, self.on_click = on_key, on_click
        # Колесо мыши: само слово не трогает, но разрывает тап-жест (Ctrl+колесо
        # — это масштаб, а не «перевернуть слово»).
        self.on_scroll = on_scroll
        self.on_resync, self.on_gone, self.on_caps = on_resync, on_gone, on_caps
        self._devices: dict[str, tuple] = {}  # путь → (dev, device_id, kind, source_id)
        self._caps_led: set[str] = set()
        self._next_id = 1
        self._monitor = None
        self._pending_opens: dict[str, int] = {}
        self._denied: set[str] = set()  # пути, по которым уже предупредили о нехватке прав

    # --- перечисление -------------------------------------------------------------

    def devices(self) -> list[tuple[str, str, str]]:
        return [(path, d[0].name, d[2]) for path, d in self._devices.items()]

    def start(self) -> None:
        from gi.repository import Gio

        self.rescan()
        self._monitor = Gio.File.new_for_path(INPUT_DIR).monitor_directory(
            Gio.FileMonitorFlags.NONE, None)
        self._monitor.connect("changed", self._on_dir_changed)

    def stop(self) -> None:
        from gi.repository import GLib

        for source in self._pending_opens.values():
            GLib.source_remove(source)
        self._pending_opens.clear()
        for path in list(self._devices):
            self._close(path)
        if self._monitor is not None:
            self._monitor.cancel()
            self._monitor = None

    def rescan(self) -> None:
        from evdev import list_devices

        for path in list_devices():
            if path not in self._devices:
                self._open(path)

    def schedule_rescans(self, delays_sec=(5, 15, 30)) -> None:
        """После пробуждения Bluetooth-клавиатуры появляются с задержкой."""
        from gi.repository import GLib

        for d in delays_sec:
            GLib.timeout_add_seconds(d, lambda: (self.rescan(), False)[1])

    def _on_dir_changed(self, monitor, file, _other, event_type) -> None:
        from gi.repository import Gio, GLib

        if monitor is not self._monitor:
            return
        name = file.get_basename() or ""
        if not name.startswith("event"):
            return
        path = os.path.join(INPUT_DIR, name)
        if event_type == Gio.FileMonitorEvent.CREATED:
            self._schedule_open(path, OPEN_DELAY_MS, OPEN_RETRIES)
        elif event_type == Gio.FileMonitorEvent.DELETED:
            source = self._pending_opens.pop(path, None)
            if source is not None:
                GLib.source_remove(source)
            self._close(path)

    def _schedule_open(self, path: str, delay_ms: int, retries: int) -> None:
        from gi.repository import GLib

        if path in self._pending_opens or path in self._devices:
            return

        def open_device() -> bool:
            self._pending_opens.pop(path)
            self._open(path, retries=retries)
            return False

        self._pending_opens[path] = GLib.timeout_add(delay_ms, open_device)

    # --- устройства -----------------------------------------------------------

    def _open(self, path: str, *, retries: int = 0) -> None:
        from evdev import InputDevice, ecodes
        from gi.repository import GLib

        if path in self._devices:
            return
        dev = None
        try:
            dev = InputDevice(path)
            capabilities = dev.capabilities()
            caps = set(capabilities.get(ecodes.EV_KEY, []))
        except OSError as e:
            if dev is not None:
                dev.close()
            if not isinstance(e, PermissionError):
                log.debug("не открыть %s: %s", path, e)
                return
            # Нет прав на устройство (не применилось правило udev) — важная
            # причина, по которой демон может остаться без клавиатуры;
            # предупреждаем один раз на путь, а не тонем в debug-логе.
            if path not in self._denied:
                self._denied.add(path)
                log.warning("нет доступа к %s: %s (правило udev? см. wayswitch doctor)", path, e)
            # udev может выдать доступ уже после появления /dev/input/event*.
            if retries:
                self._schedule_open(path, OPEN_RETRY_DELAY_MS, retries - 1)
            return
        kind = classify(dev.name, caps, vendor=dev.info.vendor, product=dev.info.product)
        if kind is None:
            dev.close()
            return
        if kind == "keyboard" and ecodes.LED_CAPSL in capabilities.get(ecodes.EV_LED, []):
            self._caps_led.add(path)
            try:
                self.on_caps(ecodes.LED_CAPSL in dev.leds())
            except OSError:
                pass
        device_id = self._next_id
        self._next_id += 1
        condition = GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR
        source = GLib.io_add_watch(dev.fd, GLib.PRIORITY_DEFAULT, condition,
                                   self._on_readable, path)
        self._devices[path] = (dev, device_id, kind, source)
        log.info("слушаю %s: %s (%s)", kind, dev.name, path)

    def _close(self, path: str) -> None:
        from gi.repository import GLib

        entry = self._devices.pop(path, None)
        if not entry:
            return
        self._caps_led.discard(path)
        dev, device_id, kind, source = entry
        GLib.source_remove(source)
        try:
            dev.close()
        except OSError:
            pass
        if kind == "keyboard":
            self.on_gone(device_id)
        log.info("устройство отключено: %s", path)

    def _on_readable(self, _fd, condition, path: str) -> bool:
        from evdev import ecodes
        from gi.repository import GLib

        entry = self._devices.get(path)
        if not entry:
            return False
        dev, device_id, kind, _ = entry
        if condition & (GLib.IOCondition.HUP | GLib.IOCondition.ERR):
            self._close(path)
            return False
        try:
            events = list(dev.read())
        except BlockingIOError:
            # GLib разбудил колбэк по готовности fd, но evdev неблокирующим
            # read() ещё не отдал ни одного события (ложное пробуждение или
            # события уже разобраны предыдущим вызовом) — это не отключение
            # устройства, просто нечего читать прямо сейчас.
            return True
        except OSError:
            self._close(path)
            return False
        for ev in events:
            if ev.type == ecodes.EV_SYN and ev.code == ecodes.SYN_DROPPED and kind == "keyboard":
                try:
                    self.on_resync(device_id, list(dev.active_keys()))
                except OSError:
                    self._close(path)
                    return False
                continue
            # Композитор обновляет LED уже после отпускания Caps Lock.
            if ev.type == ecodes.EV_LED and kind == "keyboard" and ev.code == ecodes.LED_CAPSL:
                self.on_caps(bool(ev.value))
                continue
            if ev.type == ecodes.EV_REL:
                if ev.code in kc.WHEEL_AXES and self.on_scroll is not None:
                    self.on_scroll()
                continue
            if ev.type != ecodes.EV_KEY:
                continue
            if kc.is_pointer_button(ev.code):
                if ev.value == 1:
                    self.on_click()
                continue
            if kind != "keyboard":
                continue
            self.on_key(ev.code, ev.value, device_id)
            if ev.code != kc.KEY_CAPSLOCK:
                continue
            if ev.value == 1 and not self._caps_led:
                self.on_caps(None)
            elif ev.value == 0 and path in self._caps_led:
                try:
                    self.on_caps(ecodes.LED_CAPSL in dev.leds())
                except OSError:
                    pass
        return True

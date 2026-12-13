"""Hyprland: раскладка через IPC композитора.

- ``.socket.sock`` — запросы: ``j/devices`` (клавиатуры и текущая раскладка),
  ``j/getoption input:kb_layout`` (список раскладок), ``switchxkblayout all N``;
- ``.socket2.sock`` — события строками, нам нужно ``activelayout>>клавиатура,описание``.

Печать — через uinput, как в KDE и Sway.
"""

from __future__ import annotations

import glob
import json
import os
import socket
import time
from collections.abc import Callable

from wayswitch.backends import xkbnames
from wayswitch.backends.base import BackendError, LayoutBackend
from wayswitch.config import is_layer_namespace
from wayswitch.keymap import LayoutSpec


def find_dir(env=None) -> str | None:
    """Каталог сокетов текущего экземпляра Hyprland."""
    env = os.environ if env is None else env
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    sig = env.get("HYPRLAND_INSTANCE_SIGNATURE")
    if sig:
        path = os.path.join(runtime, "hypr", sig)
        if os.path.exists(os.path.join(path, ".socket.sock")):
            return path
        # Переменная от прошлого сеанса (менеджер systemd пережил перелогин) —
        # ищем живой экземпляр ниже.
    # Служба systemd могла стартовать без переменной: берём самый свежий экземпляр.
    found = sorted(glob.glob(os.path.join(runtime, "hypr", "*", ".socket.sock")),
                   key=os.path.getmtime)
    return os.path.dirname(found[-1]) if found else None


class HyprIpc:
    def __init__(self, directory: str):
        self.directory = directory

    def request(self, command: str) -> str:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.05 if command == "j/monitors" else 2.0)
            sock.connect(os.path.join(self.directory, ".socket.sock"))
            sock.sendall(command.encode("utf-8"))
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace")

    def json(self, command: str):
        return json.loads(self.request("j/" + command))

    def events(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(os.path.join(self.directory, ".socket2.sock"))
        return sock


# Наша виртуальная клавиатура uinput («WaySwitch Virtual Keyboard»): Hyprland
# пишет имена в нижнем регистре через дефис.
VIRTUAL = "wayswitch-virtual-keyboard"


def _is_virtual(name) -> bool:
    return str(name or "").lower().replace(" ", "-") == VIRTUAL


def main_keyboard(devices: dict, prefer: str | None = None) -> dict | None:
    # «main» в Hyprland — клавиатура, которая последней печатала или
    # подключилась; наша виртуальная становится ею сразу при старте демона.
    keyboards = [kb for kb in devices.get("keyboards") or [] if not _is_virtual(kb.get("name"))]
    for kb in keyboards:
        if kb.get("main"):
            return kb
    for kb in keyboards:
        if prefer and kb.get("name") == prefer:
            return kb  # последняя настоящая «main», на которой печатали
    # «main» — наша виртуальная (после печати без физических нажатий):
    # берём клавиатуру с несколькими раскладками, а не цифровой блок с одной.
    for kb in keyboards:
        if "," in str(kb.get("layout") or ""):
            return kb
    return keyboards[0] if keyboards else None


def index_of(spec: LayoutSpec | None, specs: list[LayoutSpec]) -> int | None:
    if spec is None:
        return None
    for i, s in enumerate(specs):
        if s == spec:
            return i
    for i, s in enumerate(specs):  # вариант мог не совпасть по написанию
        if s.layout == spec.layout:
            return i
    return None


def parse_event(line: str, known=None) -> tuple[str, str] | None:
    """«activelayout>>kbd,Russian» → ("kbd", "Russian").

    Запятые бывают и в имени устройства, и в описании раскладки («English
    (US, intl., with dead keys)»): если передан known(описание) -> bool, берём
    ту запятую, после которой стоит известное описание.
    """
    name, sep, data = line.partition(">>")
    if name != "activelayout" or not sep:
        return None
    if known is not None:
        for i, ch in enumerate(data):
            if ch == "," and known(data[i + 1:]):
                return data[:i], data[i + 1:]
    keyboard, _, layout = data.partition(",")
    return keyboard, layout


def parse_layer_event(line: str) -> tuple[str, str] | None:
    event, _, namespace = line.partition(">>")
    if event in {"openlayer", "closelayer"} and is_layer_namespace(namespace):
        return event, namespace
    return None


class HyprlandBackend(LayoutBackend):
    name = "hyprland"
    supports_auto = True
    always_switch = True

    def __init__(self, settle_ms: int = 120, ipc=None, watch=None, rules=None):
        self._settle = settle_ms
        self._rules = rules
        if ipc is None:
            directory = find_dir()
            if directory is None:
                raise BackendError("нет сокета Hyprland (HYPRLAND_INSTANCE_SIGNATURE)")
            ipc = HyprIpc(directory)
        self._ipc = ipc
        try:
            layout = ipc.json("getoption input:kb_layout").get("str", "")
            variant = ipc.json("getoption input:kb_variant").get("str", "")
            options = ipc.json("getoption input:kb_options").get("str", "")
        except (OSError, ValueError, AttributeError) as e:
            raise BackendError(f"Hyprland не отвечает: {e}") from None
        self._specs = xkbnames.parse_layout_list(_clean(layout), _clean(variant))
        if not self._specs:
            raise BackendError("в Hyprland не найдены раскладки (input:kb_layout)")
        self._options = [o for o in _clean(options).split(",") if o]
        self._expected: int | None = None
        self._callbacks: list[Callable[[int, bool], None]] = []
        self._last_main: str | None = None
        self._layer_names: frozenset[str] = frozenset()
        self._layer_callback: Callable[[bool], None] | None = None
        self._layer_active = False
        self._cancel_layer_retry: Callable[[], None] | None = None
        self._current = self._query()
        self._unwatch = (watch or _glib_watch)(self._ipc, self._on_line)

    def _index_of_desc(self, desc: str) -> int | None:
        return index_of(xkbnames.spec_for_description(desc, self._rules), self._specs)

    def _query(self) -> int | None:
        try:
            kb = main_keyboard(self._ipc.json("devices"), self._last_main)
        except (OSError, ValueError):
            return None
        if kb is None:
            return None
        self._last_main = kb.get("name")
        if isinstance(kb.get("active_layout_index"), int):
            return kb["active_layout_index"]
        return self._index_of_desc(str(kb.get("active_keymap") or ""))

    def layouts(self) -> list[LayoutSpec]:
        return list(self._specs)

    def xkb_options(self) -> list[str]:
        return list(self._options)

    def current(self) -> int | None:
        return self._current

    def set(self, index: int) -> None:
        self._expected = index
        try:
            reply = self._ipc.request(f"switchxkblayout all {int(index)}")
        except OSError as e:
            self._expected = None
            raise BackendError(f"Hyprland: переключение не удалось: {e}") from None
        if reply.strip() != "ok" and self._query() != index:
            # С «all» Hyprland жалуется на клавиатуры с одной раскладкой
            # («layout idx out of range»), хотя остальные уже переключил —
            # отказом считаем только то, что наша раскладка не сменилась.
            self._expected = None
            raise BackendError(f"Hyprland отказал в переключении: {reply.strip()}")
        self._current = index

    def wait_applied(self, index: int, timeout: float) -> bool:
        if self._settle > 0:
            time.sleep(self._settle / 1000)
        self._current = self._query()
        return self._current == index

    def on_change(self, cb: Callable[[int, bool], None]) -> None:
        self._callbacks.append(cb)

    def input_locked(self) -> bool:
        """Блокировка Omarchy использует ext-session-lock, а не слой панели."""
        monitors = self._ipc.json("monitors")
        if not isinstance(monitors, list):
            return True
        readable = False
        for monitor in monitors:
            reasons = monitor.get("solitaryBlockedBy") if isinstance(monitor, dict) else None
            if not isinstance(reasons, list) or not all(isinstance(x, str) for x in reasons):
                return True
            if "LOCK" in reasons:
                return True
            # На мониторе без рабочего стола Hyprland прерывает проверку до LOCK.
            if "WORKSPACE" not in reasons:
                readable = True
        return not readable

    def watch_layers(self, names: frozenset[str], callback: Callable[[bool], None]) -> None:
        self._layer_names = names
        self._layer_callback = callback
        self._sync_layers()

    def _stop_layer_retry(self) -> None:
        if self._cancel_layer_retry is not None:
            self._cancel_layer_retry()
            self._cancel_layer_retry = None

    def _poll_layers(self) -> bool:
        active = self._layers_active() if self._layer_names else False
        self._set_layer_active(active is not False)
        if active is None:
            return True
        self._cancel_layer_retry = None
        return False

    def _sync_layers(self) -> None:
        self._stop_layer_retry()
        if self._poll_layers():
            self._cancel_layer_retry = _schedule_layer_retry(self._poll_layers)

    def _set_layer_active(self, active: bool) -> None:
        if self._layer_active != active:
            self._layer_active = active
            if self._layer_callback is not None:
                self._layer_callback(active)

    def _layers_active(self) -> bool | None:
        try:
            monitors = self._ipc.json("layers")
            if not isinstance(monitors, dict) or not monitors:
                return None
            for monitor in monitors.values():
                levels = monitor["levels"]
                if not isinstance(levels, dict):
                    return None
                for surfaces in levels.values():
                    if not isinstance(surfaces, list):
                        return None
                    for surface in surfaces:
                        namespace = surface["namespace"]
                        if not isinstance(namespace, str):
                            return None
                        if namespace in self._layer_names:
                            return True
            return False
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _on_line(self, line: str) -> None:
        if self._layer_names:
            if line == "*restart*":
                self._stop_layer_retry()
                self._set_layer_active(True)
            elif line.startswith("configreloaded>>"):
                self._sync_layers()
            elif (layer := parse_layer_event(line)) and layer[1] in self._layer_names:
                # Hyprland передаёт только namespace, а не ID слоя.
                # open блокирует сразу, close требует полной сверки инстансов.
                if layer[0] == "openlayer":
                    self._set_layer_active(True)
                else:
                    self._sync_layers()
                return
        if line.startswith("configreloaded>>") or line == "*restart*":
            self.layouts_changed()  # раскладки могли поменяться в конфиге
            return
        parsed = parse_event(line, lambda d: self._index_of_desc(d) is not None)
        if parsed is None:
            return
        if _is_virtual(parsed[0]):
            return  # наша виртуальная клавиатура со своей раскладкой
        # Раскладка в Hyprland у каждой клавиатуры своя: принимаем событие от
        # любой настоящей — человек мог переключить на внешней клавиатуре.
        index = self._index_of_desc(parsed[1])
        if index == self._current and self._expected is None:
            return
        external = index is None or index != self._expected
        self._expected = None
        self._current = index
        for cb in self._callbacks:
            cb(index, external)

    def close(self) -> None:
        self._stop_layer_retry()
        if self._unwatch is not None:
            self._unwatch()


def _clean(value: str) -> str:
    # getoption отдаёт "[[EMPTY]]" для пустых строковых опций.
    return "" if value.strip() in ("[[EMPTY]]", "") else value.strip()


def _schedule_layer_retry(callback):
    from gi.repository import GLib

    source = GLib.timeout_add_seconds(1, callback)
    return lambda: GLib.source_remove(source)


def _glib_watch(ipc: HyprIpc, on_line):
    from gi.repository import GLib

    sock = ipc.events()
    buf = {"data": b""}

    def readable(_fd, _cond):
        try:
            chunk = sock.recv(65536)
        except OSError:
            chunk = b""
        if not chunk:
            # Hyprland закрыл сокет событий — без перезапуска раскладка устареет.
            on_line("*restart*")
            return GLib.SOURCE_REMOVE
        buf["data"] += chunk
        *lines, buf["data"] = buf["data"].split(b"\n")
        for line in lines:
            on_line(line.decode("utf-8", errors="replace"))
        return GLib.SOURCE_CONTINUE

    source = GLib.io_add_watch(sock.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN, readable)

    def stop():
        GLib.source_remove(source)
        sock.close()

    return stop


def available() -> bool:
    return find_dir() is not None

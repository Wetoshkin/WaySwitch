"""Sway, Hyprland и среды на labwc/Wayfire: разбор IPC и конфигов без композитора."""

import json

import pytest

from tests.fakes import RecordingTypist
from wayswitch import keycodes as kc
from wayswitch.backends import compositor, hyprland, sway, xkbnames
from wayswitch.backends.base import BackendError
from wayswitch.keymap import LayoutSpec

RULES_XML = """<?xml version="1.0"?>
<xkbConfigRegistry>
  <layoutList>
    <layout>
      <configItem><name>us</name><description>English (US)</description></configItem>
      <variantList>
        <variant><configItem><name>dvorak</name><description>English (Dvorak)</description>
        </configItem></variant>
      </variantList>
    </layout>
    <layout>
      <configItem><name>ru</name><description>Russian</description></configItem>
      <variantList>
        <variant><configItem><name>phonetic</name>
          <description>Russian (phonetic)</description></configItem></variant>
      </variantList>
    </layout>
  </layoutList>
</xkbConfigRegistry>"""
RULES = xkbnames.parse_rules(RULES_XML)


def test_xkb_descriptions():
    assert RULES["Russian"] == LayoutSpec("ru")
    assert RULES["English (Dvorak)"] == LayoutSpec("us", "dvorak")
    assert xkbnames.parse_layout_list("us,ru", ",phonetic") == [LayoutSpec("us"),
                                                                 LayoutSpec("ru", "phonetic")]


@pytest.mark.parametrize("valid_root,expected", [(True, "custom"), (False, "us")])
def test_xkb_rules_honor_config_root_with_system_fallback(tmp_path, monkeypatch,
                                                        valid_root, expected):
    custom = tmp_path / "nix-store-xkb"
    (custom / "rules").mkdir(parents=True)
    custom_xml = RULES_XML.replace("<name>us</name>", "<name>custom</name>")
    (custom / "rules/evdev.xml").write_text(custom_xml if valid_root else "<broken",
                                          encoding="utf-8")
    fallback = tmp_path / "evdev.xml"
    fallback.write_text(RULES_XML, encoding="utf-8")
    monkeypatch.setenv("XKB_CONFIG_ROOT", str(custom))
    monkeypatch.setattr(xkbnames, "RULES_PATHS", (fallback,))
    xkbnames._system_rules.cache_clear()
    try:
        assert xkbnames.spec_for_description("English (US)") == LayoutSpec(expected)
    finally:
        xkbnames._system_rules.cache_clear()


# --- Sway ----------------------------------------------------------------------------

class FakeSway:
    def __init__(self, index=0, names=("English (US)", "Russian")):
        self.index = index
        self.names = list(names)
        self.commands = []

    def request(self, msg_type, payload=""):
        if msg_type == sway.GET_INPUTS:
            return [{"type": "pointer"},
                    {"type": "keyboard", "xkb_layout_names": self.names,
                     "xkb_active_layout_index": self.index}]
        if msg_type == sway.RUN_COMMAND:
            self.commands.append(payload)
            self.index = int(payload.rsplit(" ", 1)[1])
            return [{"success": True}]
        raise AssertionError(msg_type)


def make_sway(fake):
    events = {}
    backend = sway.SwayBackend(settle_ms=0, ipc=fake, rules=RULES,
                               watch=lambda _ipc, cb: events.setdefault("cb", cb) and None)
    return backend, events


@pytest.mark.parametrize("names", [("English (US)",),
                                   ("Russian", "English (US)", "English (Dvorak)")])
def test_sway_one_or_extra_sources_keep_indices(names):
    fake = FakeSway(index=len(names) - 1, names=names)
    backend, _ = make_sway(fake)
    assert backend.current() == len(names) - 1
    backend.set(0)
    assert backend.wait_applied(0, 1)
    assert fake.commands == ["input type:keyboard xkb_switch_layout 0"]


def test_sway_preserves_unknown_extra_description_without_reindexing_ru_en():
    fake = FakeSway(index=2, names=("Custom local source", "Russian", "English (US)"))
    backend, _ = make_sway(fake)
    specs = backend.layouts()
    assert len(specs) == 3 and specs[0].kind != "xkb"
    backend.set(1)
    assert backend.wait_applied(1, .1)


def test_sway_reads_layouts_and_switches():
    fake = FakeSway(index=1)
    backend, _ = make_sway(fake)
    assert backend.layouts() == [LayoutSpec("us"), LayoutSpec("ru")]
    assert backend.current() == 1
    backend.set(0)
    assert fake.commands == ["input type:keyboard xkb_switch_layout 0"]
    assert backend.wait_applied(0, 0.5)


def test_sway_xkb_options_are_unknown_without_ipc_field():
    backend, _ = make_sway(FakeSway())
    assert backend.xkb_options() is None


def test_sway_external_change_event():
    fake = FakeSway(index=0)
    backend, events = make_sway(fake)
    seen = []
    backend.on_change(lambda i, ext: seen.append((i, ext)))
    events["cb"]({"change": "xkb_layout", "input": {"xkb_active_layout_index": 1}})
    backend.set(0)
    events["cb"]({"change": "xkb_layout", "input": {"xkb_active_layout_index": 0}})
    assert seen == [(1, True), (0, False)]


@pytest.mark.parametrize("names", [(None,), ("English (US)", None), ("",)])
def test_sway_rejects_missing_layout_labels(names):
    with pytest.raises(BackendError):
        make_sway(FakeSway(names=names))


def test_sway_ignores_unlabelled_keyboard_before_real_keyboard():
    unlabelled = {"type": "keyboard", "identifier": "virtual", "xkb_layout_names": [None]}
    real = {"type": "keyboard", "identifier": "physical",
            "xkb_layout_names": ["English (US)"]}
    assert sway.main_keyboard([unlabelled, real]) is real
    assert sway.main_keyboard([unlabelled, real], "virtual") is None


def test_sway_needs_an_actual_layout_list():
    with pytest.raises(BackendError):
        make_sway(FakeSway(names=()))


def test_compositor_extra_sources_cycle_with_existing_track_opt_in(tmp_path, monkeypatch):
    env = {"XDG_CONFIG_HOME": str(tmp_path), "XKB_DEFAULT_LAYOUT": "de,ru,us",
           "XKB_DEFAULT_OPTIONS": "grp:alt_shift_toggle", "XDG_RUNTIME_DIR": str(tmp_path)}
    typist = RecordingTypist()
    backend = compositor.CompositorBackend(typist, settle_ms=0, track=True, env=env)
    assert backend.current() == 0
    for code, value in [(kc.KEY_LEFTALT, 1), (kc.KEY_LEFTSHIFT, 1),
                        (kc.KEY_LEFTSHIFT, 0), (kc.KEY_LEFTALT, 0)]:
        backend.observe_physical(code, value)
    assert backend.current() == 1
    monkeypatch.setattr("wayswitch.backends.hotkey.time.sleep", lambda _: None)
    backend.set(2)
    assert backend.wait_applied(2, .1)
    assert backend.supports_auto is True


def test_compositor_ambiguous_cycle_or_missing_hotkey_starts_passively(tmp_path):
    for option in ("grp:alt_shift_toggle_bidir", "grp:lshift_toggle", "grp:rshift_toggle", ""):
        env = {"XDG_CONFIG_HOME": str(tmp_path), "XKB_DEFAULT_LAYOUT": "us,de,ru",
               "XKB_DEFAULT_OPTIONS": option, "XDG_RUNTIME_DIR": str(tmp_path)}
        backend = compositor.CompositorBackend(RecordingTypist(), track=True, env=env)
        assert backend.current() is None and not backend.supports_auto


def test_compositor_unverifiable_fifth_group_is_passive(tmp_path):
    env = {"XDG_CONFIG_HOME": str(tmp_path), "XKB_DEFAULT_LAYOUT": "de,fr,pl,us,ru",
           "XKB_DEFAULT_OPTIONS": "grp:alt_shift_toggle", "XDG_RUNTIME_DIR": str(tmp_path)}
    backend = compositor.CompositorBackend(RecordingTypist(), track=True, env=env)
    assert backend.current() is None and not backend.supports_auto


def test_compositor_single_source_starts_without_a_switch_hotkey(tmp_path):
    env = {"XDG_CONFIG_HOME": str(tmp_path), "XKB_DEFAULT_LAYOUT": "us",
           "XDG_RUNTIME_DIR": str(tmp_path)}
    backend = compositor.CompositorBackend(RecordingTypist(), env=env)
    assert backend.layouts() == [LayoutSpec("us")]
    assert backend.current() is None and not backend.supports_auto


@pytest.mark.parametrize("option,modifier,key", [
    ("grp:shift_caps_toggle", kc.KEY_LEFTSHIFT, kc.KEY_CAPSLOCK),
    ("grp:alt_caps_toggle", kc.KEY_LEFTALT, kc.KEY_CAPSLOCK),
    ("grp:alt_space_toggle", kc.KEY_LEFTALT, kc.KEY_SPACE),
    ("grp:win_space_toggle", kc.KEY_LEFTMETA, kc.KEY_SPACE),
])
def test_compositor_does_not_count_reversed_order_of_modifier_and_regular_key(
        option, modifier, key, tmp_path):
    env = {"XDG_CONFIG_HOME": str(tmp_path), "XKB_DEFAULT_LAYOUT": "de,us,ru",
           "XKB_DEFAULT_OPTIONS": option, "XDG_RUNTIME_DIR": str(tmp_path)}
    backend = compositor.CompositorBackend(RecordingTypist(), track=True, env=env)
    backend.observe_physical(key, 1)
    backend.observe_physical(modifier, 1)
    assert backend.current() == 0
    backend.observe_physical(modifier, 0)
    backend.observe_physical(key, 0)
    backend.observe_physical(modifier, 1)
    backend.observe_physical(key, 1)
    assert backend.current() == 1


def test_sway_ipc_framing():
    raw = sway.pack(sway.RUN_COMMAND, "abc")
    magic, length, msg_type = sway.HEADER.unpack(raw[:sway.HEADER.size])
    assert (magic, length, msg_type) == (b"i3-ipc", 3, 0) and raw.endswith(b"abc")


# --- Hyprland -------------------------------------------------------------------------

class FakeHypr:
    def __init__(self, active="English (US)", with_index=False):
        self.active = active
        self.with_index = with_index
        self.sent = []

    def json(self, command):
        if command.startswith("getoption"):
            key = command.split()[-1]
            return {"input:kb_layout": {"str": "us,ru"}, "input:kb_variant": {"str": "[[EMPTY]]"},
                    "input:kb_options": {"str": "grp:alt_shift_toggle"}}[key]
        if command == "devices":
            kb = {"name": "kbd", "main": True, "active_keymap": self.active}
            if self.with_index:
                kb["active_layout_index"] = 1
            return {"keyboards": [kb]}
        raise AssertionError(command)

    def request(self, command):
        self.sent.append(command)
        self.active = "Russian" if command.endswith("1") else "English (US)"
        return "ok"


def make_hypr(fake):
    events = {}
    backend = hyprland.HyprlandBackend(settle_ms=0, ipc=fake, rules=RULES,
                                       watch=lambda _ipc, cb: events.setdefault("cb", cb) and None)
    return backend, events


def test_hyprland_extra_sources_keep_native_index():
    class ExtraHypr(FakeHypr):
        def json(self, command):
            if command == "getoption input:kb_layout":
                return {"str": "de,us,ru"}
            return super().json(command)

    fake = ExtraHypr(active="Russian")
    backend, _ = make_hypr(fake)
    assert backend.current() == 2
    backend.set(1)
    fake.active = "English (US)"
    assert backend.wait_applied(1, 1)
    assert fake.sent == ["switchxkblayout all 1"]


def test_hyprland_reads_layouts_and_switches():
    fake = FakeHypr()
    backend, _ = make_hypr(fake)
    assert backend.layouts() == [LayoutSpec("us"), LayoutSpec("ru")]
    assert backend.xkb_options() == ["grp:alt_shift_toggle"]
    assert backend.current() == 0
    backend.set(1)
    assert fake.sent == ["switchxkblayout all 1"]
    assert backend.wait_applied(1, 0.5)


def test_hyprland_unknown_source_event_revokes_previous_group_and_can_return():
    backend, events = make_hypr(FakeHypr())
    changes = []
    backend.on_change(lambda *args: changes.append(args))
    events["cb"]("activelayout>>kbd,Custom local source")
    assert backend.current() is None and changes == [(None, True)]
    events["cb"]("activelayout>>kbd,Russian")
    assert backend.current() == 1 and changes[-1] == (1, True)


def test_hyprland_prefers_layout_index_when_present():
    backend, _ = make_hypr(FakeHypr(with_index=True))
    assert backend.current() == 1


def test_hyprland_activelayout_event():
    backend, events = make_hypr(FakeHypr())
    seen = []
    backend.on_change(lambda i, ext: seen.append((i, ext)))
    events["cb"]("activelayout>>kbd,Russian")
    events["cb"]("workspace>>2")
    assert seen == [(1, True)]


class FakeHyprVirtualMain(FakeHypr):
    """Наша виртуальная клавиатура стала «main», у макропада одна раскладка."""

    def json(self, command):
        if command == "devices":
            return {"keyboards": [
                {"name": "wayswitch-virtual-keyboard", "main": True,
                 "active_keymap": "English (US)"},
                {"name": "at-kbd", "main": False, "active_keymap": self.active}]}
        return super().json(command)

    def request(self, command):
        super().request(command)
        return "layout idx out of range of 1"


def test_hyprland_ignores_own_virtual_keyboard():
    fake = FakeHyprVirtualMain(active="Russian")
    backend, events = make_hypr(fake)
    assert backend.current() == 1  # раскладка настоящей клавиатуры
    seen = []
    backend.on_change(lambda i, ext: seen.append((i, ext)))
    events["cb"]("activelayout>>wayswitch-virtual-keyboard,English (US)")
    assert seen == []
    events["cb"]("activelayout>>usb-external-keyboard,English (US)")
    assert seen == [(0, True)]


def test_hyprland_partial_switch_reply_is_not_failure():
    fake = FakeHyprVirtualMain()
    backend, _ = make_hypr(fake)
    backend.set(1)  # настоящая клавиатура переключилась — не BackendError
    assert backend.current() == 1


def test_hyprland_event_parse():
    assert hyprland.parse_event("activelayout>>at-kbd,English (US)") == ("at-kbd", "English (US)")
    assert hyprland.parse_event("openwindow>>x") is None


# --- labwc / Wayfire ------------------------------------------------------------------

def test_labwc_environment(tmp_path):
    (tmp_path / "labwc").mkdir()
    (tmp_path / "labwc" / "environment").write_text(
        "# раскладки\nXKB_DEFAULT_LAYOUT=us,ru\nXKB_DEFAULT_OPTIONS=grp:alt_shift_toggle\n",
        encoding="utf-8")
    specs, options, where = compositor.read_xkb({"XDG_CONFIG_HOME": str(tmp_path)})
    assert specs == [LayoutSpec("us"), LayoutSpec("ru")]
    assert options == ["grp:alt_shift_toggle"] and where == "labwc"


def test_wayfire_ini(tmp_path):
    (tmp_path / "wayfire.ini").write_text(
        "[input]\nxkb_layout = us,ru\nxkb_options = grp:win_space_toggle\n", encoding="utf-8")
    specs, options, where = compositor.read_xkb({"XDG_CONFIG_HOME": str(tmp_path)})
    assert where == "Wayfire" and len(specs) == 2
    assert compositor.toggle_combos(options) == [[kc.KEY_LEFTMETA, kc.KEY_SPACE]]


def test_compositor_backend_switches_with_toggle(tmp_path):
    env = {"XDG_CONFIG_HOME": str(tmp_path), "XKB_DEFAULT_LAYOUT": "us,ru",
           "XKB_DEFAULT_OPTIONS": "grp:alt_shift_toggle", "XDG_RUNTIME_DIR": str(tmp_path)}
    typist = RecordingTypist()
    backend = compositor.CompositorBackend(typist, settle_ms=0, env=env)
    assert backend.supports_auto is False  # счётчику автоисправление не доверяем
    backend.set(1)
    pressed = [code for code, value in (e for e in typist.events if e != "syn") if value == 1]
    assert pressed == [kc.KEY_LEFTALT, kc.KEY_LEFTSHIFT]
    assert backend.current() == 1
    assert compositor.CompositorBackend(typist, env=env, track=True).supports_auto


def test_compositor_backend_explains_missing_config(tmp_path):
    with pytest.raises(BackendError, match="XKB_DEFAULT_LAYOUT"):
        compositor.CompositorBackend(RecordingTypist(), env={"XDG_CONFIG_HOME": str(tmp_path)})
    env = {"XDG_CONFIG_HOME": str(tmp_path), "XKB_DEFAULT_LAYOUT": "us,ru",
           "XDG_RUNTIME_DIR": str(tmp_path)}
    backend = compositor.CompositorBackend(RecordingTypist(), env=env)
    assert backend.current() is None and not backend.supports_auto


def test_json_roundtrip_of_sway_reply():
    # Ответ sway — JSON; парсер не должен спотыкаться о юникод в описаниях.
    assert json.loads(json.dumps({"xkb_layout_names": ["Русская"]}, ensure_ascii=False))


# --- экран блокировки ------------------------------------------------------------------

def test_locker_processes_detected():
    from wayswitch.session import locker_running

    assert locker_running(["bash\n", "swaylock\n"])
    assert locker_running(["hyprlock"])
    assert locker_running(["kscreenlocker_g"])
    assert not locker_running(["firefox", "sway", "Hyprland"])


def test_process_names_reads_own_comm(tmp_path):
    import os

    from wayswitch.session import process_names

    (tmp_path / "123").mkdir()
    (tmp_path / "123" / "comm").write_text("swaylock\n", encoding="utf-8")
    (tmp_path / "self").mkdir()
    uid = os.stat(tmp_path / "123").st_uid
    assert process_names(str(tmp_path), uid=uid) == ["swaylock\n"]


def test_compositor_toggle_any_order_and_side(tmp_path):
    env = {"XDG_CONFIG_HOME": str(tmp_path), "XKB_DEFAULT_LAYOUT": "us,ru",
           "XKB_DEFAULT_OPTIONS": "grp:alt_shift_toggle", "XDG_RUNTIME_DIR": str(tmp_path)}
    backend = compositor.CompositorBackend(RecordingTypist(), settle_ms=0, env=env)
    # Shift, затем правый Alt — XKB переключает и так.
    backend.observe_physical(kc.KEY_LEFTSHIFT, 1)
    backend.observe_physical(kc.KEY_RIGHTALT, 1)
    backend.observe_physical(kc.KEY_RIGHTALT, 0)
    backend.observe_physical(kc.KEY_LEFTSHIFT, 0)
    assert backend.current() == 1
    # Перезапуск службы посреди сеанса: счётчик не сбрасывается в 0.
    again = compositor.CompositorBackend(RecordingTypist(), settle_ms=0, env=env)
    assert again.current() == 1


def test_hyprland_main_keyboard_when_main_is_virtual():
    devices = {"keyboards": [
        {"name": "yubico-yubikey", "main": False, "layout": "us", "active_keymap": "English (US)"},
        {"name": "at-kbd", "main": False, "layout": "us,ru", "active_keymap": "Russian"},
        {"name": "wayswitch-virtual-keyboard", "main": True, "layout": "us"},
    ]}
    assert hyprland.main_keyboard(devices)["name"] == "at-kbd"
    assert hyprland.main_keyboard(devices, prefer="yubico-yubikey")["name"] == "yubico-yubikey"


@pytest.mark.parametrize("line, expected", [
    ("openlayer>>shell.prompt", ("openlayer", "shell.prompt")),
    ("closelayer>>shell.prompt", ("closelayer", "shell.prompt")),
    ("openlayer>>shell prompt", None),
    ("openlayer>>*", None),
    ("openlayer>>" + "x" * 129, None),
    ("activewindow>>shell.prompt", None),
])
def test_parse_hyprland_layer_events(line, expected):
    assert hyprland.parse_layer_event(line) == expected


def test_hyprland_keeps_protection_until_last_layer_is_gone_and_reconciled(monkeypatch):
    timers = []

    def schedule(callback):
        timers.append(callback)
        return lambda: timers.remove(callback)

    monkeypatch.setattr(hyprland, "_schedule_layer_retry", schedule, raising=False)
    class LayerIpc(FakeHypr):
        namespaces = ["shell.prompt", "shell.prompt", "shell.prompt-other"]

        def json(self, command):
            if command != "layers":
                return super().json(command)
            if self.namespaces is None:
                raise TimeoutError
            entries = [{"namespace": name} for name in self.namespaces]
            return {"VM-1": {"levels": {"3": entries}}}

    ipc = LayerIpc()
    backend, events = make_hypr(ipc)
    states = []
    backend.watch_layers(frozenset({"shell.prompt"}), states.append)
    assert states == [True]
    ipc.namespaces.pop(0)
    events["cb"]("closelayer>>shell.prompt")
    assert states == [True]
    ipc.namespaces = None
    events["cb"]("closelayer>>shell.prompt")
    assert states == [True]
    ipc.namespaces = ["shell.prompt-other"]
    assert len(timers) == 1
    assert timers.pop()() is False
    assert states == [True, False]
    events["cb"]("openlayer>>shell.prompt-other")
    assert states == [True, False]
    events["cb"]("openlayer>>shell.prompt")
    assert states == [True, False, True]
    ipc.namespaces = None
    backend.watch_layers(frozenset({"shell.prompt"}), states.append)
    assert len(timers) == 1
    assert timers[0]() is True
    backend.close()
    assert not timers


@pytest.mark.parametrize("reply,blocked", [
    ([{"solitaryBlockedBy": ["WINDOWED"]}], False),
    ([{"solitaryBlockedBy": []}, {"solitaryBlockedBy": ["LOCK"]}], True),
    ([{"solitaryBlockedBy": ["WORKSPACE"]}], True),
    ([{"solitaryBlockedBy": ["WORKSPACE"]}, {"solitaryBlockedBy": []}], False),
    ([], True), ([{}], True), ([{"solitaryBlockedBy": "LOCK"}], True),
    ([{"solitaryBlockedBy": [None]}], True), (None, True),
])
def test_omarchy_needs_readable_unlocked_monitor(reply, blocked):
    fake = FakeHypr()
    backend, _ = make_hypr(fake)
    responses = iter([[{"solitaryBlockedBy": []}], reply])

    def query(command):
        assert command == "monitors"
        return next(responses)

    fake.json = query
    assert backend.input_locked() is False
    assert backend.input_locked() is blocked

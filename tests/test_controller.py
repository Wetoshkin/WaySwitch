import pytest

from tests.fakes import (
    RU,
    US,
    FakeBackend,
    RecordingTypist,
    SafeProbe,
    make_keymap,
    run_after_key,
)
from wayswitch import controller as controller_mod
from wayswitch import keycodes as kc
from wayswitch.a11y import FocusSnapshot
from wayswitch.config import Config
from wayswitch.controller import Controller
from wayswitch.detector import Detector, LanguageModel

RU_WORDS = [("я", 1000.0), ("не", 900.0), ("это", 800.0), ("привет", 500.0), ("мир", 400.0),
            ("буква", 100.0), ("книга", 120.0), ("пока", 200.0), ("спасибо", 250.0)]
EN_WORDS = [("the", 1000.0), ("hello", 500.0), ("world", 400.0), ("book", 300.0),
            ("this", 350.0), ("a", 900.0), ("i", 950.0)]


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


@pytest.fixture
def env():
    km = make_keymap()
    det = Detector(km, {
        "ru": LanguageModel.from_words("ru", RU_WORDS, "абвгдеёжзийклмнопрстуфхцчшщъыьэюя"),
        "en": LanguageModel.from_words("en", EN_WORDS, "abcdefghijklmnopqrstuvwxyz"),
    })
    backend, typist, clock = FakeBackend(current=US), RecordingTypist(), Clock()
    corrected, exceptions = [], []
    ctrl = Controller(Config(), km, det, backend, typist, clock=clock,
                      on_corrected=lambda o, f, m: corrected.append((o, f, m)),
                      persist_exception=exceptions.append, probe=SafeProbe(clock))
    return dict(km=km, ctrl=ctrl, backend=backend, typist=typist, clock=clock,
                corrected=corrected, exceptions=exceptions,
                default_schedule=ctrl.schedule)


def _run_or_defer(env, send):
    """Пропустить физическое нажатие через модель idle, если тест не задал
    собственную очередь. `deferred(env)` подменяет schedule — тогда решение
    остаётся за тестом, и помощник ничего не исполняет сам."""
    ctrl = env["ctrl"]
    if ctrl.schedule is env["default_schedule"]:
        run_after_key(ctrl, send)
    else:
        send()


def type_text(env, text, group=None, dev=1):
    """Печатает текст физическими нажатиями в текущей раскладке бэкенда.

    Фиксы, запланированные из колбэка нажатия, исполняются после отпускания
    клавиши (как GLib idle после evdev), а не посреди ещё зажатой клавиши.
    """
    group = env["backend"].current() if group is None else group
    for ch in text:
        code, shift = env["km"].key_for(ch, group)

        def press(code=code, shift=shift):
            if shift:
                env["ctrl"].on_key(kc.KEY_LEFTSHIFT, 1, dev)
            env["ctrl"].on_key(code, 1, dev)
            env["ctrl"].on_key(code, 0, dev)
            if shift:
                env["ctrl"].on_key(kc.KEY_LEFTSHIFT, 0, dev)

        _run_or_defer(env, press)
        env["clock"].now += 0.05


def tap(env, code, dev=1):
    """Нажать и отпустить одну клавишу, исполняя фикс уже после key-up."""
    def press():
        env["ctrl"].on_key(code, 1, dev)
        env["ctrl"].on_key(code, 0, dev)

    _run_or_defer(env, press)


def double_shift(env, times=2):
    for _ in range(times):
        env["ctrl"].on_key(kc.KEY_RIGHTSHIFT, 1, 1)
        env["ctrl"].on_key(kc.KEY_RIGHTSHIFT, 0, 1)
        env["clock"].now += 0.1


def require_focus_guard(env):
    """Проверяемая предпосылка тестов ожидания фокуса: защита включена."""
    env["ctrl"].config.general.skip_password_fields = True


def typed_text(env):
    """Что реально напечатал виртуальный демон (после Backspace-ов), в целевой раскладке.

    Декодирует ВСЕ нажатия в ФИНАЛЬНОЙ (на момент вызова) раскладке бэкенда —
    если по ходу теста было больше одного исправления с переключением
    раскладки туда-обратно, ранние нажатия декодируются неверно. Сравнение
    результата с полной строкой имеет смысл только для сценариев с одним
    исправлением; для остальных используйте endswith()/частичные проверки.
    """
    taps = env["typist"].taps()
    out = []
    for code, shift in taps:
        if code == kc.KEY_BACKSPACE:
            out.append("\b")
        else:
            out.append(env["km"].char(code, env["backend"].current(), shift))
    return "".join(out)


@pytest.mark.parametrize("with_ctrl", [False, True])
def test_pause_key_corrects_last_word_without_command_modifier(env, with_ctrl):
    config = Config()
    config.general.auto_correct = False
    config.gesture.manual = "pause_key"
    config.gesture.pause_hotkey = ""
    env["ctrl"].reload_config(config)
    type_text(env, "ghbdtn")
    if with_ctrl:
        env["ctrl"].on_key(kc.KEY_LEFTCTRL, 1, 1)
    tap(env, kc.KEY_PAUSE)
    if with_ctrl:
        env["ctrl"].on_key(kc.KEY_LEFTCTRL, 0, 1)

    assert typed_text(env) == ("" if with_ctrl else "\b" * 6 + "привет")
    if not with_ctrl:
        assert env["backend"].set_calls == [RU]
    assert not env["ctrl"].buffer.held_physical()


def test_auto_fix_on_space(env):
    type_text(env, "ghbdtn ")
    assert env["backend"].set_calls == [RU]
    assert typed_text(env) == "\b" * 7 + "привет "
    assert env["corrected"] == [("ghbdtn", "привет", False)]
    word, tail = env["ctrl"].buffer.last_word_with_tail()
    assert env["km"].decode(word, RU) == "привет" and tail == 1
    assert env["ctrl"].status()["corrections_total"] == 1


def test_dictionary_word_kept(env):
    type_text(env, "hello ")
    assert env["typist"].events == [] and env["backend"].set_calls == []


@pytest.mark.parametrize("enabled", [False, True])
def test_short_words_option_applies_after_reload(env, enabled):
    ctrl = env["ctrl"]
    ctrl.detector.models = {lang: LanguageModel.load(lang) for lang in ("ru", "en")}
    cfg = Config()
    cfg.general.short_words_fix = enabled
    ctrl.reload_config(cfg)
    type_text(env, "lf ")
    assert env["corrected"] == ([("lf", "да", False)] if enabled else [])
    assert typed_text(env) == ("\b" * 3 + "да " if enabled else "")


def test_fix_skipped_when_backend_layout_is_untrusted(env):
    # IBus на GNOME 46+ меняет свой движок, а раскладка компоузитора остаётся
    # прежней: перепечатка легла бы в старую раскладку, поэтому не трогаем текст.
    env["backend"].layout_trusted = False
    type_text(env, "ghbdtn ")
    assert env["typist"].events == [] and env["backend"].set_calls == []
    assert env["corrected"] == []
    assert env["ctrl"].status()["corrections_total"] == 0


def test_manual_double_shift_without_space(env):
    type_text(env, "ghbdtn")
    double_shift(env)
    assert typed_text(env) == "\b" * 6 + "привет"
    assert env["corrected"][-1][2] is True


def test_manual_double_shift_with_empty_buffer_just_switches(env):
    double_shift(env)
    assert env["backend"].set_calls == [RU] and env["typist"].taps() == []


def test_triple_shift_fixes_phrase(env):
    env["ctrl"].config.general.auto_correct = False  # вся фраза набрана в одной неверной раскладке
    type_text(env, "ghbdtn vbh")
    double_shift(env, times=3)
    # второй Shift исправил «мир» и переключил раскладку, третий — переписал
    # всю фразу в уже переключённой раскладке; в итоге напечатано «привет мир»
    assert typed_text(env).endswith("привет мир")
    assert env["km"].decode(env["ctrl"].buffer.phrase(), RU) == "привет мир"
    assert env["backend"].current() == RU


@pytest.mark.parametrize(
    ("start", "typed", "target", "fixed"),
    [(US, "ghbdtn vbh", RU, "привет мир"), (RU, "привет мир", US, "ghbdtn vbh")],
)
def test_direct_manual_phrase_converts_to_opposite_layout(env, start, typed, target, fixed):
    """D-Bus FixPhrase приходит мимо второго Shift: фразу нужно перевести,
    а не перепечатать в той же раскладке."""
    env["ctrl"].config.general.auto_correct = False
    env["backend"].current_index = start
    type_text(env, typed)
    assert env["ctrl"].manual_phrase() is True
    assert env["backend"].current() == target
    assert typed_text(env).endswith(fixed)
    assert env["ctrl"].stats["manual"] == 1
    assert env["corrected"] == [(typed, fixed, True)]


def test_direct_manual_phrase_empty_buffer_is_noop(env):
    ctrl = env["ctrl"]
    statuses = []
    ctrl.on_status = statuses.append
    assert ctrl.manual_phrase() is False
    assert env["typist"].events == [] and env["backend"].set_calls == []
    assert ctrl.stats == {"corrections": 0, "manual": 0, "undo": 0}
    assert env["corrected"] == [] and statuses == []


def test_direct_manual_phrase_expired_buffer_is_noop(env):
    ctrl = env["ctrl"]
    ctrl.config.general.auto_correct = False
    type_text(env, "ghbdtn vbh")
    env["clock"].now += 9  # phrase_timeout_sec = 8
    statuses = []
    ctrl.on_status = statuses.append
    assert ctrl.manual_phrase() is False
    assert env["typist"].events == [] and env["backend"].set_calls == []
    assert ctrl.stats == {"corrections": 0, "manual": 0, "undo": 0}
    assert env["corrected"] == [] and statuses == []
    assert ctrl.buffer.is_empty()


def test_deferred_manual_phrase_expires_before_execution(env):
    ctrl = env["ctrl"]
    ctrl.config.general.auto_correct = False
    queue = deferred(env)
    type_text(env, "ghbdtn vbh")
    assert ctrl.manual_phrase() is True  # решение принято и запланировано
    assert len(queue) == 1
    env["clock"].now += 9
    drain(queue)
    assert env["typist"].events == [] and env["backend"].set_calls == []
    assert ctrl.stats == {"corrections": 0, "manual": 0, "undo": 0}
    assert env["corrected"] == []
    assert ctrl.buffer.is_empty()


def test_manual_phrase_expiry_during_release_wait_prevents_write(env):
    ctrl = env["ctrl"]
    ctrl.config.general.auto_correct = False
    type_text(env, "ghbdtn vbh")
    ctrl.buffer.note_press(kc.KEY_LEFTSHIFT, 2)  # Shift держит вторая клавиатура
    fired = []

    def pump():
        if not fired:
            fired.append(True)
            env["clock"].now += 9  # фраза устаревает, пока ждём отпускания
            ctrl.buffer.note_release(kc.KEY_LEFTSHIFT, 2)

    ctrl.pump = pump
    statuses = []
    ctrl.on_status = statuses.append
    assert ctrl.manual_phrase() is True
    assert fired
    assert kc.KEY_BACKSPACE not in [code for code, _shift in env["typist"].taps()]
    assert ctrl.stats["manual"] == 0
    assert env["corrected"] == [] and statuses == []
    assert ctrl.buffer.is_empty()


def test_failed_second_tap_does_not_drive_third_shift_phrase(env):
    ctrl = env["ctrl"]
    ctrl.config.general.auto_correct = False
    type_text(env, "ghbdtn vbh")
    real_apply = ctrl._apply_fix
    failed = []

    def fail_once(*args, **kwargs):
        if not failed:
            failed.append(True)
            return False  # второй тап не изменил ни экран, ни буфер
        return real_apply(*args, **kwargs)

    ctrl._apply_fix = fail_once
    double_shift(env, times=2)
    assert failed
    keys_before = list(ctrl.buffer.phrase())
    before_events = list(env["typist"].events)
    double_shift(env, times=1)  # третий тап после неудачного второго
    assert env["typist"].events == before_events
    assert ctrl.buffer.phrase() == keys_before
    assert env["backend"].current() == US


@pytest.mark.parametrize("change", ["external", "invalidate", "after-ack"])
def test_cosmic_layout_changes_abort_before_first_edit(env, change):
    from tests.test_cosmic import backend

    ctrl = env["ctrl"]
    obj = backend()
    env["backend"] = ctrl.backend = obj
    obj.on_change(ctrl.on_layout_changed)
    type_text(env, "hello")

    def pump():
        if change == "external":
            obj.group(1)
        elif change == "invalidate":
            obj.invalidate("keymap replaced")
        elif obj.current() == 1:
            obj.group(0)
    ctrl.pump = pump
    if change == "after-ack":
        obj.transport.set_group = lambda i: obj.transport.events.append(lambda: obj.group(i))
        ctrl.manual_word()
    else:
        ctrl.manual_phrase()
    assert not env["typist"].taps() and not env["corrected"]


@pytest.mark.parametrize("fails_on_set", [False, True])
def test_empty_fix_last_word_requires_confirmed_switch(env, fails_on_set):
    from wayswitch.backends.base import BackendError

    def fail(_index):
        raise BackendError("transport closed")

    if fails_on_set:
        env["backend"].set = fail
    env["backend"].wait_applied = lambda *_: False
    assert env["ctrl"].manual_word() is False
    assert not env["ctrl"].busy


def test_screen_lock_during_retype_stops_output_and_discards_input(env):
    ctrl = env["ctrl"]
    def read_lock():
        if not ctrl.locked and env["typist"].taps():
            ctrl.set_locked(True)
        return ctrl.locked

    ctrl.screen_locked = read_lock
    type_text(env, "ghbdtn ")
    ctrl.on_key(kc.KEY_A, 1, 1)
    assert env["typist"].taps() == [(kc.KEY_BACKSPACE, False)]
    assert not ctrl.buffer.phrase() and not ctrl._busy_keys and not env["corrected"]


def test_lock_marker_keeps_physical_modifiers_but_discards_password_keys(env):
    ctrl = env["ctrl"]
    ctrl.screen_locked = lambda: ctrl.locked
    ctrl.on_key(kc.KEY_LEFTSHIFT, 1, 1)
    ctrl.set_locked(True)
    ctrl.on_key(kc.KEY_LEFTSHIFT, 0, 1)
    ctrl.on_key(kc.KEY_A, 1, 1)
    assert not ctrl.buffer.held_physical() and not ctrl.buffer.phrase()
    ctrl.on_key(kc.KEY_A, 0, 1)
    ctrl.set_locked(False)
    type_text(env, "a")
    assert env["km"].decode(ctrl.buffer.phrase(), US) == "a"


def test_external_group_after_first_backspace_discards_partial_fix(env):
    ctrl = env["ctrl"]
    type_text(env, "hello")
    delivered = []
    def pump():
        if not delivered and env["typist"].taps():
            delivered.append(True)
            ctrl.on_layout_changed(RU, True)
    ctrl.pump = pump
    ctrl.manual_phrase()
    assert delivered and env["typist"].taps() == [(kc.KEY_BACKSPACE, False)]
    assert not ctrl.buffer.phrase() and not env["corrected"]


def test_lock_filters_nonmodifiers_on_resync(env):
    ctrl = env["ctrl"]
    ctrl.set_locked(True)
    ctrl.on_resync(1, [kc.KEY_LEFTSHIFT, kc.KEY_A])
    assert ctrl.buffer.held_physical() == {(1, kc.KEY_LEFTSHIFT)}


@pytest.mark.parametrize("resume_in_pump", [False, True])
def test_fast_lock_cycle_permanently_stops_current_edit(env, resume_in_pump):
    ctrl = env["ctrl"]
    ctrl._require_lock_confirmation = True
    type_text(env, "hello")
    delivered = []

    def pump():
        if not delivered and env["typist"].taps():
            delivered.append(True)
            ctrl.set_locked(True)
            ctrl.set_locked(False)
            if resume_in_pump:
                assert ctrl.resume(confirm_lock=True)

    ctrl.pump = pump
    ctrl.manual_phrase()
    assert delivered and env["typist"].taps() == [(kc.KEY_BACKSPACE, False)]
    assert not ctrl.buffer.phrase() and not env["corrected"]
    assert ctrl.paused is not resume_in_pump


def test_resume_checks_new_marker_after_confirmation(env):
    ctrl = Controller(Config(), env["km"], env["ctrl"].detector, env["backend"], env["typist"],
                      require_lock_confirmation=True)
    assert ctrl.resume(confirm_lock=True)
    ctrl.pause()
    assert not ctrl.lock_confirmation_required

    def new_marker():
        ctrl.set_locked(True)
        return True

    ctrl.screen_locked = new_marker
    assert not ctrl.resume(confirm_lock=True)
    assert ctrl.lock_confirmation_required and ctrl.paused


def test_cosmic_cold_start_and_unlock_need_explicit_confirmation(env):
    ctrl = Controller(Config(), env["km"], env["ctrl"].detector, env["backend"], env["typist"],
                      require_lock_confirmation=True)
    assert ctrl.status()["lock_confirmation_required"] and ctrl.paused
    assert not ctrl.resume() and not ctrl.manual_word()
    assert ctrl.resume(confirm_lock=True) and not ctrl.paused
    ctrl.set_locked(True)
    assert ctrl.paused and not ctrl.resume(confirm_lock=True)
    ctrl.set_locked(False)
    assert ctrl.paused and ctrl.status()["lock_confirmation_required"]
    assert not ctrl.resume() and ctrl.resume(confirm_lock=True)


def test_triple_shift_after_auto_fix_keeps_fixed_word(env):
    # «ghbdtn » авто-исправляется на «привет », раскладка переключается на RU.
    type_text(env, "ghbdtn ")
    # «vbh» набирается физическими клавишами US-букв, пока раскладка уже RU —
    # на экране это «мир», без необходимости исправления.
    type_text(env, "vbh", group=US)
    # Три Shift подряд (в пределах окна жеста): второй переворачивает последнее
    # слово («мир» → «vbh», раскладка переключается на US), третий переписывает
    # всю фразу в уже переключённой (US) группе: «привет» → «ghbdtn», «vbh» как есть.
    double_shift(env, times=3)
    assert typed_text(env).endswith("ghbdtn vbh")
    assert env["backend"].current() == US


def test_two_capitals_undo_restores_both_capitals(env):
    type_text(env, "GHbdtn ")
    assert env["corrected"] == [("GHbdtn", "Привет", False)]
    double_shift(env)
    # Первая серия — автозамена, вторая — откат; регистр отката проверяем хвостом.
    assert typed_text(env).endswith(chr(8) * 7 + "GHbdtn ")


def test_undo_by_gesture_adds_exception_after_second_undo(env):
    type_text(env, "ghbdtn ")
    env["typist"].events.clear()
    double_shift(env)
    assert typed_text(env) == "\b" * 7 + "ghbdtn "
    # Одна отмена бывает случайной — слово ещё не запоминаем.
    assert env["exceptions"] == []
    assert env["ctrl"].status()["undo_total"] == 1
    assert env["backend"].current() == US
    env["clock"].now += 10
    type_text(env, "ghbdtn ")  # снова исправилось
    assert env["corrected"][-1] == ("ghbdtn", "привет", False)
    double_shift(env)
    assert env["exceptions"] == ["ghbdtn"]  # вторая отмена — запомнили
    env["clock"].now += 10
    n = len(env["corrected"])
    type_text(env, "ghbdtn ")
    assert len(env["corrected"]) == n  # больше не трогаем


def test_learn_after_one_undo_when_configured(env):
    env["ctrl"].config.general.learn_after_undos = 1
    type_text(env, "ghbdtn ")
    double_shift(env)
    assert env["exceptions"] == ["ghbdtn"]


def test_gesture_after_undo_window_is_plain_manual(env):
    type_text(env, "ghbdtn ")
    env["clock"].now += 10
    double_shift(env)
    assert env["exceptions"] == []


def test_early_url_trigger(env):
    probe = LateFieldProbe(env["clock"])
    probe.confirmed = True
    env["ctrl"].set_probe(probe)
    env["ctrl"].native_replacer = RecordingReplacer()
    env["backend"].current_index = RU
    type_text(env, "реезыЖ..")
    assert env["ctrl"].native_replacer.native == [("реезыЖ..", "https://")]
    assert not env["typist"].taps()
    assert env["backend"].current() == US


def test_abort_on_physical_key_during_fix(env):
    class Interrupting(RecordingTypist):
        def key(self, code, value):
            super().key(code, value)
            if len(self.events) == 6:
                env["ctrl"].on_key(kc.KEY_A, 1, 1)  # пользователь нажал клавишу
    env["typist"] = Interrupting()
    env["ctrl"].typist = env["typist"]
    type_text(env, "ghbdtn ")
    assert env["typist"].stuck() == set()
    # Экран не тронут: буфер — то, что на нём, вместе с нажатой «a».
    assert env["km"].decode(env["ctrl"].buffer.phrase(), US) == "ghbdtn a"
    assert env["corrected"] == []


def test_click_and_external_layout_change_reset(env):
    type_text(env, "ghbdtn")
    env["ctrl"].on_click()
    assert env["ctrl"].buffer.is_empty()
    type_text(env, "ghbdtn")
    env["backend"].emit_external_change(RU)
    env["ctrl"].on_layout_changed(RU, True)
    assert env["ctrl"].buffer.is_empty()


def test_pause_and_lock_disable_auto(env):
    env["ctrl"].pause()
    type_text(env, "ghbdtn ")
    assert env["typist"].events == []
    env["ctrl"].resume()
    env["ctrl"].set_locked(True)
    type_text(env, "ghbdtn ")
    assert env["typist"].events == []


def test_dry_run_does_not_touch_anything(env):
    env["ctrl"].dry_run = True
    type_text(env, "ghbdtn ")
    assert env["typist"].events == [] and env["backend"].set_calls == []


def test_held_non_modifier_key_cancels_fix(env):
    env["ctrl"].on_key(kc.KEY_Q, 1, 2)  # вторая клавиатура держит клавишу
    env["clock"].now += 1
    type_text(env, "ghbdtn ")
    assert env["typist"].events == []


def test_context_languages_tracked(env):
    type_text(env, "hello world ")
    assert list(env["ctrl"].context) == ["en", "en"]
    type_text(env, "ghbdtn ")
    assert list(env["ctrl"].context) == ["en", "ru"]


def test_timeout_clears_context(env):
    type_text(env, "hello world ")
    assert list(env["ctrl"].context) == ["en", "en"]
    env["clock"].now += 20  # пауза дольше phrase_timeout
    type_text(env, "ghbdtn ")
    assert list(env["ctrl"].context) == ["ru"]


def test_layout_change_by_daemon_does_not_reset(env):
    type_text(env, "ghbdtn ")
    env["ctrl"].on_layout_changed(RU, False)
    assert not env["ctrl"].buffer.is_empty()


def test_manual_word_plain_switch_busy_guard_swallows_reentrant_key(env):
    """wait_applied может реентрантно прокрутить главный цикл и доставить колбэки;
    busy должен быть выставлен уже на пустом plain-switch пути, иначе физическое
    нажатие клавиши, пришедшее прямо из wait_applied, попадёт в обычную обработку.
    """
    ctrl = env["ctrl"]

    class ReentrantBackend(FakeBackend):
        def __init__(self, ctrl):
            super().__init__(current=US)
            self._ctrl = ctrl

        def wait_applied(self, index: int, timeout: float) -> bool:
            self._ctrl.on_key(kc.KEY_A, 1, 1)  # реентрантное физическое нажатие
            return super().wait_applied(index, timeout)

    backend = ReentrantBackend(ctrl)
    ctrl.backend = backend
    env["backend"] = backend

    assert ctrl.manual_word() is True
    assert ctrl.buffer.is_empty()
    assert backend.set_calls == [RU]


def test_first_short_word_does_not_crash(env):
    """В начале сессии context пуст (deque() без элементов), а Detector.decide()
    для коротких слов читает context[-1] — без дополнения до 2-tuple это IndexError."""
    type_text(env, "z ")
    assert typed_text(env) == "\b" * 2 + "я "


def test_gestures_blocked_while_paused_or_locked(env):
    type_text(env, "ghbdtn")
    env["ctrl"].pause()
    double_shift(env)
    assert env["typist"].events == [] and env["backend"].set_calls == []
    env["ctrl"].resume()
    env["ctrl"].set_locked(True)
    type_text(env, "ghbdtn")  # буфер пуст после lock — печатаем заново
    double_shift(env)
    assert env["typist"].events == [] and env["backend"].set_calls == []


def test_failed_fix_leaves_context_empty(env):
    env["backend"] = FakeBackend(current=US, fail_switch=True)
    env["ctrl"].backend = env["backend"]
    type_text(env, "ghbdtn ")
    assert list(env["ctrl"].context) == []
    assert env["ctrl"].buffer.is_empty()


def test_callback_pause_does_not_repopulate_context(env):
    ctrl = env["ctrl"]
    ctrl.on_fixed = lambda manual: ctrl.pause()
    type_text(env, "HEllo ")
    assert ctrl.paused
    assert list(ctrl.context) == []


def test_callback_click_does_not_repopulate_context(env):
    ctrl = env["ctrl"]
    ctrl.on_fixed = lambda manual: ctrl.on_click()
    type_text(env, "HEllo ")
    assert ctrl.buffer.is_empty()
    assert list(ctrl.context) == []


def test_callback_focus_boundary_does_not_repopulate_context(env):
    ctrl = env["ctrl"]
    snap = {"current": ctrl.probe.snapshot()}
    ctrl.probe.snapshot = lambda: snap["current"]

    def focus_boundary(manual):
        snap["current"] = snap["current"]._replace(
            field=(":test", "/field"), generation=1)
        assert ctrl._sync_focus() is False

    ctrl.on_fixed = focus_boundary
    type_text(env, "HEllo ")
    assert list(ctrl.context) == []


def test_nested_success_before_outer_done_does_not_restore_invalidated_context(env):
    ctrl = env["ctrl"]
    fired = []

    def on_fixed(manual):
        if fired:
            return
        fired.append(True)
        ctrl.pause()
        assert ctrl.resume()
        type_text(env, "ghbdtn ")  # успешный вложенный фикс до outer done

    ctrl.on_fixed = on_fixed
    type_text(env, "HEllo ")
    assert fired
    assert list(ctrl.context) == ["ru"]


# --- исполнение вне диспатча evdev (schedule) -------------------------------

def deferred(env):
    """Подменяет schedule на очередь: решения принимаются сразу, печать — по drain()."""
    queue: list = []
    env["ctrl"].schedule = queue.append
    return queue


def drain(queue):
    while queue:
        queue.pop(0)()


class CollisionTypist(RecordingTypist):
    """GTK/libinput aggregation: a synthetic key-down is lost while the physical
    key of the same code is still held."""

    def __init__(self, held):
        super().__init__()
        self.held = held
        self.suppressed = []

    def key(self, code, value):
        if value == 1 and any(c == code for _, c in self.held()):
            self.suppressed.append(code)
            return
        super().key(code, value)


def start_held_trigger_fix(env, typed, group, key=kc.KEY_SPACE, dev=1):
    """Набрать слово, нажать терминатор и оставить его физически зажатым."""
    ctrl = env["ctrl"]
    env["backend"].current_index = group
    typist = CollisionTypist(lambda: ctrl.buffer.held_physical())
    env["typist"] = ctrl.typist = typist
    queue = deferred(env)
    type_text(env, typed)  # schedule уже очередь: ни один фикс не исполнен
    ctrl.on_key(key, 1, dev)
    assert len(queue) == 1
    return ctrl, typist, queue, (dev, key)


def release_key(ctrl, pair):
    ctrl.on_key(pair[1], 0, pair[0])


def release_all(ctrl, held):
    for dev, code in held:
        ctrl.on_key(code, 0, dev)


@pytest.mark.parametrize(
    ("group", "typed", "expected", "old"),
    [(RU, "ПРивет", "Привет ", "ПРивет"),
     (US, "ghbdtn", "привет ", "ghbdtn"),
     (RU, "руддщ", "hello ", "руддщ")],
)
def test_trigger_release_prevents_lost_space(env, group, typed, expected, old):
    ctrl, typist, queue, trigger = start_held_trigger_fix(env, typed, group)
    order = []
    real_key = typist.key

    def recording_key(code, value):
        order.append(("write", code, value))
        real_key(code, value)

    typist.key = recording_key
    pumps = []

    def pump():
        pumps.append(True)
        if len(pumps) == 2:
            order.append(("release",))
            release_key(ctrl, trigger)

    ctrl.pump = pump
    drain(queue)
    writes = [i for i, event in enumerate(order) if event[0] == "write"]
    assert writes and order.index(("release",)) < writes[0]
    assert typist.suppressed == []          # синтетический пробел не потерян
    assert typed_text(env).endswith(expected)
    assert env["corrected"] == [(old, expected.rstrip(), False)]
    assert ctrl.stats["corrections"] == 1


def test_trigger_release_timeout_fails_closed_before_write(env, monkeypatch):
    monkeypatch.setattr(controller_mod, "RELEASE_WAIT", 0.02)
    ctrl, typist, queue, _trigger = start_held_trigger_fix(env, "ПРивет", RU)
    ctrl.pump = lambda: None  # key-up never delivered
    drain(queue)
    assert typist.events == [] and typist.suppressed == []
    assert env["corrected"] == []
    assert ctrl.stats == {"corrections": 0, "manual": 0, "undo": 0}
    assert not ctrl.busy


def test_other_device_key_held_still_cancels_triggered_fix(env, monkeypatch):
    monkeypatch.setattr(controller_mod, "RELEASE_WAIT", 0.02)
    ctrl, typist, queue, trigger = start_held_trigger_fix(env, "ПРивет", RU)
    fired = []

    def pump():
        if not fired:
            fired.append(1)
            ctrl.on_key(kc.KEY_Q, 1, 2)  # другая клавиатура держит клавишу
            release_key(ctrl, trigger)

    ctrl.pump = pump
    drain(queue)
    assert fired  # даже отпущенный триггер не отменяет чужую зажатую клавишу
    assert (2, kc.KEY_Q) in ctrl.buffer.held_physical()
    assert typist.events == [] and typist.suppressed == []
    assert env["corrected"] == [] and ctrl.stats["corrections"] == 0


def test_physical_input_during_trigger_wait_aborts(env, monkeypatch):
    monkeypatch.setattr(controller_mod, "RELEASE_WAIT", 0.02)
    ctrl, typist, queue, trigger = start_held_trigger_fix(env, "ПРивет", RU)
    fired = []

    def pump():
        if not fired:
            fired.append(1)
            ctrl.on_key(kc.KEY_X, 1, 1)
            ctrl.on_key(kc.KEY_X, 0, 1)
            release_key(ctrl, trigger)

    ctrl.pump = pump
    drain(queue)
    assert fired
    assert typist.events == [] and typist.suppressed == []
    assert env["corrected"] == [] and ctrl.stats["corrections"] == 0


def test_focus_change_during_trigger_wait_aborts(env, monkeypatch):
    monkeypatch.setattr(controller_mod, "RELEASE_WAIT", 0.02)
    ctrl, typist, queue, trigger = start_held_trigger_fix(env, "ПРивет", RU)
    original = ctrl.probe.snapshot()
    changed = []

    def pump():
        if not changed:
            changed.append(1)
            ctrl.probe.snapshot = lambda: original._replace(
                field=(":test", "/another"), generation=original.generation + 1)
            release_key(ctrl, trigger)

    ctrl.pump = pump
    drain(queue)
    assert changed
    assert typist.events == [] and typist.suppressed == []
    assert env["corrected"] == [] and ctrl.stats["corrections"] == 0


@pytest.mark.parametrize("how", ["pause", "lock", "click"])
def test_invalidated_input_during_trigger_wait_aborts(env, monkeypatch, how):
    monkeypatch.setattr(controller_mod, "RELEASE_WAIT", 0.02)
    ctrl, typist, queue, trigger = start_held_trigger_fix(env, "ПРивет", RU)
    fired = []

    def pump():
        if not fired:
            fired.append(1)
            if how == "pause":
                ctrl.pause()
            elif how == "lock":
                ctrl.set_locked(True)
            else:
                ctrl.on_click()
            release_key(ctrl, trigger)

    ctrl.pump = pump
    drain(queue)
    assert fired
    assert typist.events == [] and typist.suppressed == []
    assert env["corrected"] == [] and ctrl.stats["corrections"] == 0


def start_held_early_url_fix(env):
    """Дойти до раннего URL-триггера и оставить клавишу-триггер зажатой."""
    ctrl = env["ctrl"]
    probe = LateFieldProbe(env["clock"])
    probe.confirmed = True
    native = RecordingReplacer()
    ctrl.set_probe(probe)
    ctrl.native_replacer = native
    env["backend"].current_index = RU
    queue = deferred(env)
    for ch in "реезыЖ..":
        code, shift = env["km"].key_for(ch, RU)
        if shift:
            ctrl.on_key(kc.KEY_LEFTSHIFT, 1, 1)
        ctrl.on_key(code, 1, 1)
        if queue:
            held = [(1, code)]
            if shift:
                held.append((1, kc.KEY_LEFTSHIFT))
            return ctrl, native, queue, held
        ctrl.on_key(code, 0, 1)
        if shift:
            ctrl.on_key(kc.KEY_LEFTSHIFT, 0, 1)
        env["clock"].now += 0.05
    raise AssertionError("ранний триггер не сработал")


def test_native_early_trigger_release_ordering(env):
    ctrl, native, queue, held = start_held_early_url_fix(env)
    order = []
    released = []

    def pump():
        if not released:
            released.append(True)
            order.append(("release",))
            release_all(ctrl, held)

    ctrl.pump = pump
    drain(queue)
    assert order == [("release",)]
    assert native.native == [("реезыЖ..", "https://")]
    assert ctrl.stats["corrections"] == 1


def test_native_early_trigger_timeout_fails_closed(env, monkeypatch):
    monkeypatch.setattr(controller_mod, "RELEASE_WAIT", 0.02)
    ctrl, native, queue, _held = start_held_early_url_fix(env)
    ctrl.pump = lambda: None
    drain(queue)
    assert native.native == []
    assert env["corrected"] == []
    assert ctrl.stats == {"corrections": 0, "manual": 0, "undo": 0}


def test_fix_is_scheduled_not_executed_in_dispatch(env):
    queue = deferred(env)
    type_text(env, "ghbdtn ")
    # Решение принято, но ничего не напечатано и раскладка не тронута.
    assert env["typist"].events == [] and env["backend"].set_calls == []
    assert env["corrected"] == [] and len(queue) == 1
    drain(queue)
    assert typed_text(env) == "\b" * 7 + "привет "
    assert env["corrected"] == [("ghbdtn", "привет", False)]
    assert list(env["ctrl"].context) == ["ru"]


def test_scheduled_fix_skipped_when_buffer_changed(env):
    queue = deferred(env)
    type_text(env, "ghbdtn ")
    type_text(env, "x")  # пользователь продолжил печатать до idle
    drain(queue)
    assert env["typist"].events == [] and env["backend"].set_calls == []
    assert env["corrected"] == []
    assert list(env["ctrl"].context) == []


def test_rejected_rule_fix_does_not_repopulate_context(env):
    type_text(env, "hello world ")
    ctrl = env["ctrl"]
    queue = deferred(env)
    env["backend"].current_index = RU
    type_text(env, "чтото ", group=RU)  # частицы: «что-то» в RU
    assert len(queue) == 1
    type_text(env, "ч", group=RU)  # буфер изменился до idle — фикс отклонён
    drain(queue)
    assert list(ctrl.context) == ["en", "en"]
    assert env["corrected"] == []

    ctrl.schedule = lambda fn: fn()
    env["backend"].current_index = US
    type_text(env, "z ", group=US)  # короткое «я» требует контекста RU
    assert env["corrected"] == []
    assert env["backend"].current() == US


def test_successful_rule_context_drives_later_short_word(env):
    type_text(env, "hello world ")
    ctrl = env["ctrl"]
    env["backend"].current_index = RU
    type_text(env, "чтото ", group=RU)
    assert list(ctrl.context) == ["en", "ru"]

    env["backend"].current_index = US
    type_text(env, "z ", group=US)
    assert env["corrected"][-1] == ("z", "я", False)
    assert env["backend"].current() == RU


def test_scheduled_early_url_and_manual_fixes_are_deferred_too(env):
    probe = LateFieldProbe(env["clock"])
    probe.confirmed = True
    env["ctrl"].set_probe(probe)
    env["ctrl"].native_replacer = RecordingReplacer()
    queue = deferred(env)
    env["backend"].current_index = RU
    type_text(env, "реезыЖ..")
    assert env["ctrl"].native_replacer.native == [] and len(queue) == 1
    drain(queue)
    assert env["ctrl"].native_replacer.native == [("реезыЖ..", "https://")]
    env["ctrl"].native_replacer = None
    env["ctrl"].typist = env["typist"] = RecordingTypist()
    env["backend"].current_index = US
    env["ctrl"].buffer.reset()
    type_text(env, "ghbdtn")
    assert env["ctrl"].manual_word() is True
    assert env["typist"].events == []
    drain(queue)
    assert typed_text(env) == "\b" * 6 + "привет"


def test_third_shift_queued_behind_pending_word_gesture_runs_after_it(env):
    """Второй тап ждал в очереди за автофиксом, третий пришёл следом.
    Фраза не должна потерять слово: оно выбирает группу, затем идёт фраза."""
    ctrl = env["ctrl"]
    queue = deferred(env)
    type_text(env, "ghbdtn ")
    assert ctrl._pending == 1
    type_text(env, "vbh", group=US)
    double_shift(env, times=3)
    assert ctrl._pending_gesture == "word" and ctrl._pending_after == "phrase"
    drain(queue)
    assert ctrl._pending_gesture is None and ctrl._pending_after is None
    assert env["backend"].current() == RU
    assert env["km"].decode(ctrl.buffer.phrase(), RU) == "привет мир"
    assert typed_text(env).endswith("привет мир")


def test_third_shift_tap_before_scheduled_word_fix_runs_becomes_phrase(env):
    """Третий тап пришёл, пока фикс второго ещё ждал idle: жест не теряется и
    не даёт лишнего переворота раскладки — фраза перепечатывается после слова."""
    env["ctrl"].config.general.auto_correct = False
    queue = deferred(env)
    type_text(env, "ghbdtn vbh")
    double_shift(env, times=3)
    assert len(queue) == 1  # фраза ждёт исполнения слова
    drain(queue)
    assert typed_text(env).endswith("привет мир")
    assert env["km"].decode(env["ctrl"].buffer.phrase(), RU) == "привет мир"
    assert env["backend"].set_calls == [RU]
    assert env["typist"].stuck() == set()


def test_pending_gesture_survives_guard_failure_while_other_fix_still_queued(env):
    """Жест, пришедший при self._pending == 2 (два фикса ещё не исполнены),
    не должен теряться, когда исполнение первого фикса не проходит гвард
    _run_pending_gesture (второй фикс всё ещё в очереди): жест обязан
    дождаться исполнения второго и сработать тогда."""
    ctrl = env["ctrl"]
    queue = deferred(env)
    type_text(env, "ghbdtn ")
    type_text(env, "vbh ")
    assert ctrl._pending == 2 and len(queue) == 2

    double_shift(env)  # второй фикс ещё не исполнен → жест уходит в _pending_gesture
    assert ctrl._pending_gesture == "word"

    drain_one = queue.pop(0)
    drain_one()  # первый фикс исполнен, но второй ещё в очереди — гвард не пройден
    assert ctrl._pending == 1
    assert ctrl._pending_gesture == "word", "жест не должен теряться при неудачном гварде"

    drain_one = queue.pop(0)
    drain_one()  # второй фикс исполнен, гвард пройден — жест применяется
    assert ctrl._pending_gesture is None
    assert ctrl._pending == 1  # manual_word() из жеста запланировал третий фикс
    assert len(queue) == 1
    drain(queue)
    assert ctrl._pending == 0
    # Первый фикс ("ghbdtn") отменён самим run() — буфер успел уйти вперёд
    # (набрано "vbh ") к моменту его исполнения; это не связано с багом
    # гварда и ожидаемо. Важно, что жест таки применился, а не потерялся:
    # второй (авто) фикс "vbh"→"мир" исполнился, а следом отработал жест
    # (мануальный, из _pending_gesture), откатив его обратно на "vbh".
    assert [c[2] for c in env["corrected"]] == [False, True]
    assert env["corrected"][0] == ("vbh", "мир", False)
    assert env["corrected"][1][1] == "vbh"  # жест вернул слово обратно


# --- гонки во время исполнения (I2/I3/I4) -------------------------------------

def reenter_during_fix(env, action, at_event=6):
    """Typist, который при записи at_event-го события вызывает action() —
    имитация события, доставленного pump()'ом посреди перепечатки."""
    class Reentrant(RecordingTypist):
        fired = False

        def key(self, code, value):
            super().key(code, value)
            if not self.fired and len(self.events) >= at_event:
                self.fired = True
                action()
    env["typist"] = Reentrant()
    env["ctrl"].typist = env["typist"]


def test_shift_press_during_fix_does_not_abort(env):
    ctrl = env["ctrl"]

    def tap_shift():
        ctrl.on_key(kc.KEY_LEFTSHIFT, 1, 1)
        ctrl.on_key(kc.KEY_LEFTSHIFT, 0, 1)

    reenter_during_fix(env, tap_shift)
    type_text(env, "ghbdtn ")
    assert typed_text(env) == "\b" * 7 + "привет "
    assert env["corrected"] == [("ghbdtn", "привет", False)]
    assert env["typist"].stuck() == set()


def test_shift_held_during_fix_is_not_typed_through(env, monkeypatch):
    # Shift следующего слова («ghbdtn Dfcz») зажат до первого Backspace:
    # модификаторы общие для сеанса, и «привет» вышло бы «ПРИВЕТ». Не дождались
    # отпускания — исправление прерывается, ничего не стёрто.
    monkeypatch.setattr(controller_mod, "RELEASE_WAIT", 0.02)
    ctrl = env["ctrl"]
    reenter_during_fix(env, lambda: ctrl.on_key(kc.KEY_LEFTSHIFT, 1, 1))
    type_text(env, "ghbdtn ")
    assert env["corrected"] == []
    assert kc.KEY_BACKSPACE not in [c for c, _ in env["typist"].taps()]
    assert ctrl.buffer.shift_held()  # нажат во время фикса, не отпущен — зажат


def test_key_typed_before_first_backspace_is_kept_in_buffer(env):
    # Буква следующего слова, нажатая до первого Backspace, прерывает
    # исправление: экран не тронут, и нажатие досылается в буфер. Иначе
    # «gjrf» осталось бы в буфере как «jrf», и исправление стёрло бы на
    # символ меньше («gока»).
    ctrl = env["ctrl"]

    def press_g():
        ctrl.on_key(kc.KEY_G, 1, 1)
        ctrl.on_key(kc.KEY_G, 0, 1)

    reenter_during_fix(env, press_g)
    type_text(env, "ghbdtn ")
    assert env["corrected"] == []
    assert kc.KEY_BACKSPACE not in [c for c, _ in env["typist"].taps()]
    type_text(env, "jrf ")
    assert env["corrected"] == [("gjrf", "пока", False)]
    assert [c for c, _ in env["typist"].taps()].count(kc.KEY_BACKSPACE) == len("gjrf ")


def test_key_typed_after_first_backspace_skips_rest_of_word(env):
    # После точки невозврата буква легла посреди перепечатки: слово на экране
    # и в буфере разошлись — до пробела его не трогаем ни авто, ни жестом.
    ctrl = env["ctrl"]

    def press_g():
        ctrl.on_key(kc.KEY_G, 1, 1)
        ctrl.on_key(kc.KEY_G, 0, 1)

    reenter_during_fix(env, press_g, at_event=60)
    type_text(env, "ghbdtn ")
    assert env["corrected"] == []
    assert ctrl.stats["corrections"] == 0
    before = len(env["typist"].taps())
    type_text(env, "кот")  # раскладка уже русская
    assert not ctrl.manual_word()
    type_text(env, " ")
    assert len(env["typist"].taps()) == before  # слово не тронуто
    assert ctrl.buffer.is_empty()  # на пробеле буфер начат заново


def test_third_shift_tap_during_word_fix_execution_yields_phrase(env):
    ctrl = env["ctrl"]
    ctrl.config.general.auto_correct = False

    def tap_shift():
        ctrl.on_key(kc.KEY_RIGHTSHIFT, 1, 1)
        ctrl.on_key(kc.KEY_RIGHTSHIFT, 0, 1)

    reenter_during_fix(env, tap_shift)
    type_text(env, "ghbdtn vbh")
    double_shift(env)  # второй тап запускает фикс слова; третий приходит во время него
    assert typed_text(env).endswith("привет мир")
    assert env["km"].decode(ctrl.buffer.phrase(), RU) == "привет мир"
    assert env["backend"].set_calls == [RU]
    assert env["typist"].stuck() == set()


def test_abort_by_click_resets_gesture(env):
    ctrl = env["ctrl"]
    ctrl.config.general.auto_correct = False
    reenter_during_fix(env, ctrl.on_click)
    type_text(env, "ghbdtn")
    double_shift(env)  # фикс слова прерван кликом (сам клик серию Shift не трогает)
    assert ctrl.buffer.is_empty() and env["backend"].set_calls == []
    # Серия начата заново: свежий двойной Shift — обычный переворот раскладки,
    # а не «третий/четвёртый тап» старой серии (которые дали бы пустую фразу).
    double_shift(env)
    assert env["backend"].set_calls == [RU]


def test_manual_fix_reentrant_during_fix_is_rejected(env):
    ctrl = env["ctrl"]
    results = []

    def pump():
        if ctrl.busy:
            results.append(ctrl.manual_word())
            results.append(ctrl.manual_phrase())

    ctrl.pump = pump
    type_text(env, "ghbdtn ")
    assert results and set(results) == {False}
    assert typed_text(env) == "\b" * 7 + "привет "  # напечатано ровно один раз
    assert env["corrected"] == [("ghbdtn", "привет", False)]


def test_manual_fix_rejected_while_paused_or_locked(env):
    ctrl = env["ctrl"]
    type_text(env, "ghbdtn")
    ctrl.pause()
    assert ctrl.manual_word() is False and ctrl.manual_phrase() is False
    ctrl.resume()
    ctrl.set_locked(True)
    assert ctrl.manual_word() is False and ctrl.manual_phrase() is False
    # На экране блокировки даже раскладка не переключается (буфер пуст).
    assert env["typist"].events == [] and env["backend"].set_calls == []


def test_click_during_fix_aborts(env):
    reenter_during_fix(env, env["ctrl"].on_click)
    type_text(env, "ghbdtn ")
    assert env["typist"].stuck() == set()
    assert env["ctrl"].buffer.is_empty()
    assert env["corrected"] == []


def test_pause_during_fix_aborts(env):
    reenter_during_fix(env, env["ctrl"].pause)
    type_text(env, "ghbdtn ")
    assert env["typist"].stuck() == set()
    assert env["ctrl"].buffer.is_empty()
    assert env["corrected"] == [] and env["ctrl"].paused


def test_held_physical_shift_cancels_fix(env, monkeypatch):
    monkeypatch.setattr(controller_mod, "RELEASE_WAIT", 0.02)
    type_text(env, "ghbdtn")
    env["ctrl"].on_key(kc.KEY_LEFTSHIFT, 1, 2)  # Shift зажат на второй клавиатуре
    type_text(env, " ")
    assert env["typist"].events == [] and env["backend"].set_calls == []


def test_fix_waits_for_physical_shift_release(env):
    ctrl = env["ctrl"]
    type_text(env, "ghbdtn")
    ctrl.on_key(kc.KEY_LEFTSHIFT, 1, 2)
    ctrl.pump = lambda: ctrl.on_key(kc.KEY_LEFTSHIFT, 0, 2)  # отпускание приходит в ожидании
    type_text(env, " ")
    assert typed_text(env) == "\b" * 7 + "привет "


def enable_ctrl_gesture(env):
    """Переключить жест на одиночный тап левого Ctrl (через reload_config)."""
    cfg = Config()
    cfg.gesture.manual = "tap_key"
    env["ctrl"].reload_config(cfg)


def ctrl_tap(env, times=1):
    for _ in range(times):
        env["ctrl"].on_key(kc.KEY_LEFTCTRL, 1, 1)
        env["ctrl"].on_key(kc.KEY_LEFTCTRL, 0, 1)
        env["clock"].now += 0.1


def test_ctrl_tap_fixes_last_word(env):
    enable_ctrl_gesture(env)
    type_text(env, "ghbdtn")
    ctrl_tap(env)
    assert typed_text(env) == "\b" * 6 + "привет"
    assert env["corrected"][-1][2] is True


def test_ctrl_tap_undoes_auto_fix(env):
    enable_ctrl_gesture(env)
    type_text(env, "ghbdtn ")
    env["typist"].events.clear()
    ctrl_tap(env)
    assert typed_text(env) == "\b" * 7 + "ghbdtn "
    assert env["ctrl"].status()["undo_total"] == 1
    assert env["exceptions"] == []  # запомним со второй отмены


def test_ctrl_with_letter_is_shortcut_not_gesture(env):
    enable_ctrl_gesture(env)
    type_text(env, "ghbdtn")
    env["typist"].events.clear()
    env["ctrl"].on_key(kc.KEY_LEFTCTRL, 1, 1)
    env["ctrl"].on_key(kc.KEY_A, 1, 1)
    env["ctrl"].on_key(kc.KEY_A, 0, 1)
    env["ctrl"].on_key(kc.KEY_LEFTCTRL, 0, 1)
    assert [e for e in env["typist"].events if e[0] == kc.KEY_BACKSPACE] == []


def test_ctrl_tap_with_empty_buffer_just_switches(env):
    enable_ctrl_gesture(env)
    ctrl_tap(env)
    assert env["backend"].set_calls == [RU]


def test_gesture_rebuilt_by_reload_config(env):
    from wayswitch.gesture import ShiftGesture, TapKeyGesture

    assert isinstance(env["ctrl"].gesture, ShiftGesture)
    enable_ctrl_gesture(env)
    assert isinstance(env["ctrl"].gesture, TapKeyGesture)
    env["ctrl"].reload_config(Config())
    assert isinstance(env["ctrl"].gesture, ShiftGesture)


def test_tap_key_custom_key_works(env):
    """Клавиша жеста настраивается: проверяем на ScrollLock."""
    cfg = Config()
    cfg.gesture.manual = "tap_key"
    cfg.gesture.tap_key = "scrolllock"
    env["ctrl"].reload_config(cfg)
    type_text(env, "ghbdtn")
    env["ctrl"].on_key(kc.KEY_SCROLLLOCK, 1, 1)
    env["ctrl"].on_key(kc.KEY_SCROLLLOCK, 0, 1)
    assert typed_text(env) == "\b" * 6 + "привет"


def test_tap_key_printscreen_is_bound_to_sysrq_and_discards_unsafe_buffer(env):
    """PrintScreen привязывается к KEY_SYSRQ, а не к запасному левому Ctrl."""
    cfg = Config()
    cfg.gesture.manual = "tap_key"
    cfg.gesture.tap_key = "printscreen"
    env["ctrl"].reload_config(cfg)
    assert env["ctrl"].gesture.keys == frozenset({kc.KEY_SYSRQ})
    type_text(env, "ghbdtn")
    env["ctrl"].on_key(kc.KEY_SYSRQ, 1, 1)
    env["ctrl"].on_key(kc.KEY_SYSRQ, 0, 1)
    assert env["typist"].taps() == []
    assert env["backend"].set_calls == [RU]
    assert env["corrected"] == []
    assert env["ctrl"].buffer.is_empty()


def test_left_ctrl_is_not_gesture_when_another_key_mapped(env):
    cfg = Config()
    cfg.gesture.manual = "tap_key"
    cfg.gesture.tap_key = "scrolllock"
    env["ctrl"].reload_config(cfg)
    type_text(env, "ghbdtn")
    env["typist"].events.clear()
    ctrl_tap(env)  # левый Ctrl больше не жест
    assert [e for e in env["typist"].events if e[0] == kc.KEY_BACKSPACE] == []


def test_enter_after_lost_key_releases_gesture(env):
    # Буква легла посреди перепечатки — слово пропускаем, но Enter его
    # заканчивает: жест на пустом буфере снова просто переключает раскладку.
    ctrl = env["ctrl"]

    def press_g():
        ctrl.on_key(kc.KEY_G, 1, 1)
        ctrl.on_key(kc.KEY_G, 0, 1)

    reenter_during_fix(env, press_g, at_event=60)
    type_text(env, "ghbdtn ")
    ctrl.on_key(kc.KEY_ENTER, 1, 1)
    ctrl.on_key(kc.KEY_ENTER, 0, 1)
    sets = list(env["backend"].set_calls)
    double_shift(env)
    assert env["backend"].set_calls != sets


def test_space_typed_during_fix_does_not_skip_next_word(env):
    ctrl = env["ctrl"]

    def type_word():
        for code in (kc.KEY_G, kc.KEY_SPACE):
            ctrl.on_key(code, 1, 1)
            ctrl.on_key(code, 0, 1)

    reenter_during_fix(env, type_word, at_event=60)
    type_text(env, "ghbdtn ")
    assert not ctrl._skip_word


def test_fixed_callback_fires_even_when_text_is_secret(env):
    from wayswitch.a11y import FocusSnapshot

    class PasswordProbe:
        def snapshot(self):
            return FocusSnapshot("firefox", True, env["clock"]())

        def poke(self):
            pass

    fixed = []
    ctrl = env["ctrl"]
    ctrl.probe = PasswordProbe()
    ctrl.config.general.skip_password_fields = False  # исправлять, но молчать
    ctrl.on_fixed = fixed.append
    type_text(env, "ghbdtn ")
    assert env["corrected"] == [] and fixed == [False]


def test_device_gone_during_fix_does_not_resurrect_held_shift(env, monkeypatch):
    # Shift зажат на второй клавиатуре, её выдернули посреди ожидания: снимок
    # зажатых клавиш на входе в исправление устарел и не должен вернуться.
    monkeypatch.setattr(controller_mod, "RELEASE_WAIT", 0.05)
    ctrl = env["ctrl"]
    type_text(env, "ghbdtn")
    ctrl.on_key(kc.KEY_LEFTSHIFT, 1, 2)
    fired = []

    def pump():
        if not fired:
            fired.append(1)
            ctrl.on_device_gone(2)
            ctrl.on_key(kc.KEY_G, 1, 1)
            ctrl.on_key(kc.KEY_G, 0, 1)

    ctrl.pump = pump
    tap(env, kc.KEY_SPACE)
    assert fired
    assert (2, kc.KEY_LEFTSHIFT) not in ctrl.buffer.held_physical()

# --- исправление после простоя опроса at-spi -----------------------------------


class IdleProbe(SafeProbe):
    """Снимок фокуса после простоя пуст; оживает асинхронно после poke."""

    def __init__(self, clock):
        super().__init__(clock)
        self.pokes = 0
        self.fresh = True
        self.generation = 1

    def snapshot(self):
        if not self.fresh:
            return FocusSnapshot(generation=self.generation)
        return FocusSnapshot("editor", False, self.clock(), generation=self.generation)

    def poke(self):
        self.pokes += 1

    def go_idle(self):
        self.fresh = False
        self.generation += 1

    def wake(self):
        if not self.fresh:
            self.fresh = True
            self.generation += 1


def idle_env(env):
    """Как env, но опрос фокуса «спит»; рабудит его только pump/sleep."""
    probe = IdleProbe(env["clock"])
    env["ctrl"].set_probe(probe)
    env["ctrl"].pump = lambda: None
    env["ctrl"].sleep = lambda _delay: probe.wake()
    probe.go_idle()
    return probe


def test_first_auto_fix_after_idle_waits_for_fresh_focus(env):
    require_focus_guard(env)
    probe = idle_env(env)
    type_text(env, "ghbdtn ")
    assert probe.pokes >= 1
    assert env["backend"].set_calls == [RU]
    assert env["corrected"] == [("ghbdtn", "привет", False)]


@pytest.mark.parametrize("first, caps, expected", [
    (kc.KEY_LEFTSHIFT, False, "ha"), (kc.KEY_G, False, "gha"), (kc.KEY_G, True, "ghA"),
])
def test_second_focus_wait_after_alt_tab_preserves_key_order(env, first, caps, expected):
    require_focus_guard(env)
    ctrl = env["ctrl"]
    env["backend"].name = "kde"
    probe = idle_env(env)
    probe.invalidate = probe.go_idle
    batches = iter([1, 2])

    def pump():
        if next(batches) == 1:
            ctrl.on_key(kc.KEY_TAB, 1, 1)
            ctrl.on_key(kc.KEY_TAB, 0, 1)
            ctrl.on_key(kc.KEY_LEFTALT, 0, 1)
            for code in (first, kc.KEY_H):
                ctrl.on_key(code, 1, 1)
                ctrl.on_key(code, 0, 1)
            ctrl.set_caps(caps)
        else:
            ctrl.on_key(kc.KEY_A, 1, 2)
            ctrl.on_key(kc.KEY_A, 0, 2)

    ctrl.pump = pump
    ctrl.on_key(kc.KEY_LEFTALT, 1, 1)
    assert env["km"].decode(ctrl.buffer.current_word(), US) == expected
    assert not ctrl.buffer.held_physical()
    assert not env["typist"].events


def test_first_word_waits_for_focus_after_young_empty_editor_snapshot(env):
    require_focus_guard(env)

    class EmptyEditorProbe(IdleProbe):
        def snapshot(self):
            snap = super().snapshot()
            return snap if self.fresh else snap._replace(taken_at=self.clock())

    probe = EmptyEditorProbe(env["clock"])
    probe.go_idle()
    ctrl = env["ctrl"]
    ctrl.set_probe(probe)
    ctrl.sleep = lambda _delay: probe.wake()
    type_text(env, "g")
    probe.wake()
    type_text(env, "hbdtn ")
    assert env["corrected"] == [("ghbdtn", "привет", False)]


def test_click_during_idle_wake_drops_trigger_key_instead_of_misplacing_it(env):
    require_focus_guard(env)
    probe = idle_env(env)
    clicks = []

    def pump():
        if not clicks:
            clicks.append(1)
            env["ctrl"].on_click()

    env["ctrl"].pump = pump
    type_text(env, "ghbdtn ")
    assert clicks and probe.pokes >= 1
    # Клик во время ожидания — граница: клавиша-триггер не должна попасть
    # в новый буфер, иначе автофикс сделает лишний Backspace по чужому месту.
    assert env["corrected"] == []
    assert chr(8) not in typed_text(env)


def test_manual_gesture_after_idle_waits_for_fresh_focus(env):
    require_focus_guard(env)
    probe = idle_env(env)
    type_text(env, "ghbdtn")
    probe.go_idle()
    double_shift(env)
    assert probe.pokes >= 1
    assert typed_text(env) == chr(8) * 6 + "привет"
    assert env["corrected"][-1][2] is True

def test_manual_word_call_after_idle_waits_for_fresh_focus(env):
    require_focus_guard(env)
    probe = idle_env(env)
    type_text(env, "ghbdtn")
    probe.go_idle()
    assert env["ctrl"].manual_word()
    assert typed_text(env) == chr(8) * 6 + "привет"
    assert probe.pokes >= 1



def test_auto_fix_after_idle_unresponsive_probe_is_skipped(env, monkeypatch):
    require_focus_guard(env)
    monkeypatch.setattr(controller_mod, "SELECTION_FOCUS_WAIT", 0.05)
    probe = IdleProbe(env["clock"])
    env["ctrl"].set_probe(probe)
    env["ctrl"].pump = lambda: None
    env["ctrl"].sleep = lambda _delay: None
    probe.go_idle()
    type_text(env, "ghbdtn ")
    assert env["corrected"] == [] and env["backend"].set_calls == []
    assert env["ctrl"].stats["corrections"] == 0


@pytest.mark.parametrize("broken", ["poke", "snapshot"])
def test_auto_fix_after_idle_probe_error_is_contained(env, monkeypatch, broken):
    require_focus_guard(env)
    monkeypatch.setattr(controller_mod, "SELECTION_FOCUS_WAIT", 0.05)
    probe = IdleProbe(env["clock"])
    original = probe.snapshot
    calls = []

    if broken == "poke":
        def poke():
            raise RuntimeError("private probe payload")
        probe.poke = poke
    else:
        def snapshot():
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("private probe payload")
            return original()
        probe.snapshot = snapshot
    env["ctrl"].set_probe(probe)
    env["ctrl"].pump = lambda: None
    env["ctrl"].sleep = lambda _delay: None
    probe.go_idle()
    type_text(env, "ghbdtn ")
    assert env["corrected"] == [] and env["backend"].set_calls == []


@pytest.mark.parametrize("how", ["pause", "lock"])
def test_pause_or_lock_cancels_idle_wake(env, how):
    require_focus_guard(env)
    probe = IdleProbe(env["clock"])
    probe.go_idle()
    env["ctrl"].set_probe(probe)
    env["ctrl"].sleep = lambda _delay: None
    if how == "pause":
        env["ctrl"].pump = env["ctrl"].pause
    else:
        env["ctrl"].pump = lambda: env["ctrl"].set_locked(True)
    type_text(env, "ghbdtn ")
    assert probe.pokes >= 1
    assert env["ctrl"].paused is (how == "pause")
    assert env["ctrl"].locked is (how == "lock")
    assert env["corrected"] == [] and env["backend"].set_calls == []


@pytest.mark.parametrize("how", ["pause", "lock"])
def test_pause_or_lock_cancels_manual_wake(env, how):
    require_focus_guard(env)
    probe = idle_env(env)
    type_text(env, "ghbdtn")
    probe.go_idle()
    env["ctrl"].sleep = lambda _delay: None
    if how == "pause":
        env["ctrl"].pump = env["ctrl"].pause
    else:
        env["ctrl"].pump = lambda: env["ctrl"].set_locked(True)
    double_shift(env)
    assert probe.pokes >= 1
    assert env["ctrl"].paused is (how == "pause")
    assert env["ctrl"].locked is (how == "lock")
    assert env["corrected"] == [] and env["backend"].set_calls == []


def test_password_field_after_idle_is_still_protected(env):
    env["ctrl"].config.general.skip_password_fields = True  # проверяемая предпосылка

    class PasswordIdleProbe(IdleProbe):
        def snapshot(self):
            snap = super().snapshot()
            return snap._replace(password=True) if snap.app else snap

    probe = PasswordIdleProbe(env["clock"])
    probe.go_idle()
    env["ctrl"].set_probe(probe)
    env["ctrl"].pump = lambda: None
    env["ctrl"].sleep = lambda _delay: probe.wake()
    type_text(env, "ghbdtn ")
    assert env["corrected"] == [] and env["typist"].events == []
    assert env["ctrl"].stats["corrections"] == 0



# --- прямой ввод до появления подтверждённого поля (редактор ячейки Calc) ---


class AppearingProbe(SafeProbe):
    """Поле подтверждается не сразу: до первого символа его ещё нет."""

    def __init__(self, clock):
        super().__init__(clock)
        self.visible = False

    def snapshot(self):
        field = (":1.1", "/org/a11y/atspi/accessible/1") if self.visible else None
        return FocusSnapshot("editor", False, self.clock(), field=field, generation=1)

    def poke(self):
        pass


class RecordingReplacer:
    def __init__(self):
        self.native = []

    def __call__(self, focus, source, target, begin, stop):
        if not begin():
            return None
        from wayswitch.editable import SpanResult

        self.native.append((source, target))
        return SpanResult("done", True)


def test_third_shift_after_second_tap_uses_screen_source_for_native_span(env):
    """После второго тапа экран — смесь: первое слово осталось в US («ghbdtn»),
    последнее уже в RU («мир»). Native-замена обязана получить именно этот
    источник, а не декодирование всей фразы в одной группе."""
    probe = LateFieldProbe(env["clock"])
    probe.confirmed = True
    replacer = RecordingReplacer()
    ctrl = env["ctrl"]
    ctrl.set_probe(probe)
    ctrl.native_replacer = replacer
    ctrl.config.general.auto_correct = False
    type_text(env, "ghbdtn vbh")
    double_shift(env, times=3)
    assert replacer.native[-1] == ("ghbdtn мир", "привет мир")
    assert env["backend"].current() == RU
    assert env["km"].decode(ctrl.buffer.phrase(), RU) == "привет мир"


def test_direct_typing_keeps_buffer_and_uses_verified_span(env):
    require_focus_guard(env)
    probe = AppearingProbe(env["clock"])
    replacer = RecordingReplacer()
    ctrl = env["ctrl"]
    ctrl.set_probe(probe)
    ctrl.native_replacer = replacer
    type_text(env, "g")  # поле ещё не подтверждено
    probe.visible = True
    type_text(env, "hbdtn ")
    assert replacer.native == [("ghbdtn ", "привет ")]
    assert env["typist"].taps() == []
    assert env["corrected"] == [("ghbdtn", "привет", False)]


def test_direct_typing_without_native_never_writes_keys(env):
    require_focus_guard(env)
    probe = AppearingProbe(env["clock"])
    env["ctrl"].set_probe(probe)
    type_text(env, "g")
    probe.visible = True
    type_text(env, "hbdtn ")
    assert env["typist"].events == []
    assert env["backend"].set_calls == []
    assert env["corrected"] == []



def test_kde_firefox_lost_field_cannot_fall_back_to_keys(env):
    class BrowserProbe(SafeProbe):
        visible = True

        def snapshot(self):
            if not self.visible:
                return FocusSnapshot(taken_at=self.clock(), generation=2)
            return FocusSnapshot("Firefox", False, self.clock(), field=(":1.1", "/field"),
                                 generation=1)

    probe = BrowserProbe(env["clock"])
    ctrl = env["ctrl"]
    ctrl.set_probe(probe)
    ctrl.config.general.early_switch = False
    env["backend"].name = "kde"
    pending = deferred(env)
    type_text(env, "ghbdtn ")
    assert len(pending) == 1
    probe.visible = False
    pending.pop(0)()
    assert env["typist"].taps() == []
    assert env["backend"].set_calls == []


class TwoFieldsProbe(SafeProbe):
    """Поле сначала A, затем тот же app, но новый field B (редактор пересоздан)."""

    def __init__(self, clock):
        super().__init__(clock)
        self.second = False

    def snapshot(self):
        field = (":1.1", "/field-b") if self.second else (":1.1", "/field-a")
        return FocusSnapshot("soffice.bin", False, self.clock(), field=field, generation=2,
                             window="Book — LibreOffice Calc")

    def poke(self):
        pass


def test_recreated_field_keeps_buffer_and_uses_verified_span(env):
    probe = TwoFieldsProbe(env["clock"])
    native = RecordingReplacer()
    ctrl = env["ctrl"]
    ctrl.set_probe(probe)
    ctrl.native_replacer = native
    type_text(env, "g")  # поле A
    probe.second = True  # редактор пересоздан: field B
    type_text(env, "hbdtn ")
    assert native.native == [("ghbdtn ", "привет ")]
    assert env["typist"].taps() == []
    assert env["corrected"] == [("ghbdtn", "привет", False)]


@pytest.mark.parametrize("guarded,app_ids", [
    (False, ("libreoffice-calc",)),
    (False, ("calc", "libreoffice-calc")),
    (True, ("libreoffice-calc",)),
])
def test_recreated_field_with_shell_identity_uses_verified_span(env, guarded, app_ids):
    class IdentifiedProbe(TwoFieldsProbe):
        def snapshot(self):
            return super().snapshot()._replace(app_ids=app_ids)

    if guarded:
        require_focus_guard(env)
    probe = IdentifiedProbe(env["clock"])
    native = RecordingReplacer()
    env["ctrl"].set_probe(probe)
    env["ctrl"].native_replacer = native
    type_text(env, "g")
    probe.second = True
    type_text(env, "hbdtn ")
    assert native.native == [("ghbdtn ", "привет ")]
    assert env["typist"].taps() == []
    assert env["corrected"] == [("ghbdtn", "привет", False)]


def test_recreated_field_without_native_never_writes_keys(env):
    probe = TwoFieldsProbe(env["clock"])
    env["ctrl"].set_probe(probe)
    type_text(env, "g")
    probe.second = True
    type_text(env, "hbdtn ")
    assert env["typist"].events == []
    assert env["backend"].set_calls == []
    assert env["corrected"] == []



class GenerationProbe(SafeProbe):
    """Поколение растёт, пока поле не подтверждено; затем появляется поле."""

    def __init__(self, clock):
        super().__init__(clock)
        self.generation = 0
        self.confirmed = False

    def snapshot(self):
        if self.confirmed:
            return FocusSnapshot("editor", False, self.clock(),
                                 field=(":1.1", "/confirmed"), generation=self.generation)
        return FocusSnapshot(None, False, self.clock(), generation=self.generation)

    def bump(self):
        """Событие окна/поллинга без смены поля."""
        self.generation += 1

    def poke(self):
        pass


def test_generation_bump_during_typing_keeps_buffer_and_uses_verified_span(env):
    require_focus_guard(env)
    probe = GenerationProbe(env["clock"])
    native = RecordingReplacer()
    ctrl = env["ctrl"]
    ctrl.set_probe(probe)
    ctrl.native_replacer = native
    type_text(env, "g")
    probe.bump()
    type_text(env, "hbdtn")
    probe.confirmed = True
    probe.bump()
    type_text(env, " ")
    assert native.native == [("ghbdtn ", "привет ")]
    assert env["typist"].taps() == []
    assert env["corrected"] == [("ghbdtn", "привет", False)]


def test_generation_bump_without_native_never_writes_keys(env):
    require_focus_guard(env)
    probe = GenerationProbe(env["clock"])
    env["ctrl"].set_probe(probe)
    type_text(env, "g")
    probe.bump()
    type_text(env, "hbdtn")
    probe.confirmed = True
    probe.bump()
    type_text(env, " ")
    assert env["typist"].events == []
    assert env["backend"].set_calls == []
    assert env["corrected"] == []



class LateFieldProbe(SafeProbe):
    """Поле появляется только во время pump() при ожидании свежего снимка."""

    def __init__(self, clock):
        super().__init__(clock)
        self.confirmed = False
        self.generation = 1

    def snapshot(self):
        if self.confirmed:
            return FocusSnapshot("editor", False, self.clock(),
                                 field=(":1.1", "/late"), generation=self.generation)
        return FocusSnapshot("editor", False, self.clock(), generation=self.generation)

    def bump(self):
        self.generation += 1

    def show(self):
        self.confirmed = True

    def poke(self):
        pass


def test_late_field_is_bound_before_verified_span(env):
    require_focus_guard(env)
    probe = LateFieldProbe(env["clock"])
    native = RecordingReplacer()
    ctrl = env["ctrl"]
    ctrl.set_probe(probe)
    ctrl.native_replacer = native
    ctrl.pump = probe.show
    type_text(env, "g")
    probe.bump()
    type_text(env, "hbdtn ")
    assert native.native == [("ghbdtn ", "привет ")]
    assert env["corrected"] == [("ghbdtn", "привет", False)]



def test_boundary_triggered_abort_does_not_skip_next_confirmed_word(env):
    require_focus_guard(env)
    probe = AppearingProbe(env["clock"])
    env["ctrl"].set_probe(probe)
    type_text(env, "g")
    probe.visible = True
    type_text(env, "hbdtn ")  # слово в сомнительной привязке: native нет -> отказ
    assert env["corrected"] == [] and env["typist"].events == []
    type_text(env, "ghbdtn ")  # подтверждённое поле: обычная клавиатурная замена
    assert env["corrected"] == [("ghbdtn", "привет", False)]
    assert env["typist"].taps()

@pytest.mark.parametrize("action", ["word", "phrase"])
def test_aborted_provisional_buffer_cannot_be_retyped(env, action):
    require_focus_guard(env)
    probe = AppearingProbe(env["clock"])
    env["ctrl"].set_probe(probe)
    type_text(env, "g")
    probe.visible = True
    type_text(env, "hbdtn ")
    (env["ctrl"].manual_word if action == "word" else env["ctrl"].manual_phrase)()
    assert not env["typist"].taps()
    assert not env["corrected"]


@pytest.mark.parametrize("event", ["pause", "click", "layout"])
def test_verified_focus_wait_honors_cancellation(env, event):
    require_focus_guard(env)
    probe = LateFieldProbe(env["clock"])
    native = RecordingReplacer()
    ctrl = env["ctrl"]
    ctrl.set_probe(probe)
    ctrl.typist = native

    def pump():
        if not probe.confirmed:
            probe.show()
            if event == "pause":
                ctrl.pause()
            elif event == "click":
                ctrl.on_click()
            else:
                ctrl.on_layout_changed(0, True)

    ctrl.pump = pump
    type_text(env, "g")
    probe.bump()
    type_text(env, "hbdtn ")
    assert not native.native
    assert not env["typist"].taps()
    assert not env["corrected"]


def test_partial_word_never_crosses_writer_windows(env):
    class WindowsProbe(TwoFieldsProbe):
        def snapshot(self):
            snap = super().snapshot()
            return snap._replace(
                app="soffice.bin",
                window=("B" if self.second else "A") + " — LibreOffice Writer")

    probe = WindowsProbe(env["clock"])
    native = RecordingReplacer()
    env["ctrl"].set_probe(probe)
    env["ctrl"].typist = native
    type_text(env, "g")
    probe.second = True
    type_text(env, "hbdtn ")
    assert not native.native
    assert not env["corrected"]


def test_new_failed_shift_series_cannot_reuse_previous_word_result(env):
    ctrl = env["ctrl"]
    ctrl.config.general.auto_correct = False
    type_text(env, "ghbdtn vbh")
    double_shift(env, times=2)
    env["clock"].now += 1
    ready = ctrl._ready_for_manual_focus
    ctrl._ready_for_manual_focus = lambda: False
    double_shift(env, times=2)
    ctrl._ready_for_manual_focus = ready
    events = list(env["typist"].events)
    corrected = list(env["corrected"])
    double_shift(env, times=1)
    assert env["typist"].events == events
    assert env["corrected"] == corrected


@pytest.mark.parametrize("native", [False, True])
def test_phrase_expiring_during_layout_ack_never_writes_text(env, native):
    ctrl = env["ctrl"]
    ctrl.config.general.auto_correct = False
    if native:
        probe = LateFieldProbe(env["clock"])
        probe.confirmed = True
        ctrl.set_probe(probe)
        ctrl.native_replacer = RecordingReplacer()
    type_text(env, "ghbdtn vbh")
    applied = env["backend"].wait_applied

    def wait(group, timeout):
        env["clock"].now += 9
        return applied(group, timeout)

    env["backend"].wait_applied = wait
    assert ctrl.manual_phrase()
    assert not env["typist"].taps()
    assert not env["corrected"]
    assert ctrl.stats["manual"] == 0


# --- обычная автозамена без защиты паролей и исключений -----------------------


def test_unprotected_auto_fix_does_not_wait_for_stale_focus(env):
    probe = IdleProbe(env["clock"])
    probe.go_idle()
    ctrl = env["ctrl"]
    ctrl.set_probe(probe)
    ctrl.pump = lambda: None
    delays = []
    ctrl.sleep = delays.append
    type_text(env, "ghbdtn ")
    assert ctrl.stats["corrections"] == 1
    assert typed_text(env).endswith("привет ")
    assert env["corrected"] == []  # неизвестный фокус по-прежнему скрывает историю
    assert delays == []


def test_unprotected_auto_fix_survives_unresponsive_probe(env):
    class BrokenProbe:
        def snapshot(self):
            raise RuntimeError("private payload")

        def poke(self):
            raise RuntimeError("private payload")

    ctrl = env["ctrl"]
    ctrl.set_probe(BrokenProbe())
    type_text(env, "ghbdtn ")
    assert ctrl.stats["corrections"] == 1
    assert typed_text(env).endswith("привет ")
    assert env["corrected"] == []  # снимка нет — текст наружу не отдаём


def test_unprotected_manual_gesture_does_not_wait_for_stale_focus(env):
    probe = IdleProbe(env["clock"])
    probe.go_idle()
    ctrl = env["ctrl"]
    ctrl.set_probe(probe)
    ctrl.pump = lambda: None
    delays = []
    ctrl.sleep = delays.append
    type_text(env, "ghbdtn")
    double_shift(env)
    assert ctrl.stats["manual"] == 1
    assert typed_text(env).endswith("привет")
    assert env["corrected"] == []
    assert delays == []


class FieldProbe(SafeProbe):
    """Подтверждённое поле, которое может временно пропасть из метаданных."""

    def __init__(self, clock, app="editor", field=(":1.1", "/field"),
                 app_ids=("editor",), window="Editor"):
        super().__init__(clock)
        self.app = app
        self.field = field
        self.app_ids = app_ids
        self.window = window
        self.visible = True
        self.generation = 1

    def snapshot(self):
        if not self.visible:
            return FocusSnapshot(generation=self.generation)
        return FocusSnapshot(self.app, False, self.clock(), self.app_ids,
                             self.field, self.generation, self.window)

    def bump(self):
        self.generation += 1


@pytest.mark.parametrize("change", ["same", "field", "app", "password", "click"])
@pytest.mark.parametrize("during_wake", [False, True])
def test_calc_focus_refresh_after_first_key_keeps_only_same_field(env, change, during_wake):
    from wayswitch.editable import SpanResult

    ctrl = env["ctrl"]
    ctrl.config.general.skip_password_fields = True
    env["backend"].name = "kde"
    probe = FieldProbe(env["clock"], app="soffice.bin", app_ids=(),
                       window="doc — LibreOffice Calc")
    ctrl.set_probe(probe)
    writes = []

    def native(_focus, source, target, commit, _stop):
        assert commit() is True
        writes.append((source, target))
        return SpanResult("done", True)

    ctrl.native_replacer = native
    code, _ = env["km"].key_for("g", US)
    ctrl.on_key(code, 1, 1)
    probe.visible = False
    probe.bump()
    ctrl.on_key(code, 0, 1)
    probe.visible = not during_wake
    ctrl.pump = lambda: setattr(probe, "visible", True)
    if change == "field":
        probe.field = (":1.1", "/other")
    elif change == "app":
        probe.app = "other"
    elif change == "password":
        snapshot = probe.snapshot
        probe.snapshot = lambda: snapshot()._replace(password=True)
    elif change == "click":
        ctrl.on_click()
    type_text(env, "hbdtn ")
    assert writes == ([("ghbdtn ", "привет ")] if change == "same" else [])
    assert env["typist"].taps() == []


def test_unprotected_generation_only_same_field_uses_keyboard(env):
    probe = FieldProbe(env["clock"])
    ctrl = env["ctrl"]
    ctrl.set_probe(probe)
    type_text(env, "g")
    probe.bump()
    type_text(env, "hbdtn ")
    assert ctrl.stats["corrections"] == 1
    assert env["corrected"] == [("ghbdtn", "привет", False)]
    assert env["typist"].taps()


@pytest.mark.parametrize("guarded", [False, True])
@pytest.mark.parametrize("stage", ["queued", "backspace", "word", "phrase", "undo"])
def test_confirmed_field_generation_preserves_correction(env, guarded, stage):
    ctrl = env["ctrl"]
    ctrl.config.general.skip_password_fields = guarded
    probe = FieldProbe(env["clock"])
    ctrl.set_probe(probe)
    if stage == "backspace":
        class PollingTypist(RecordingTypist):
            def key(self, code, value):
                super().key(code, value)
                if value == 0 and len(self.taps()) == 2:
                    probe.bump()

        ctrl.typist = env["typist"] = PollingTypist()
    type_text(env, "ghbdtn")
    if stage == "queued":
        queued = []
        ctrl.schedule = queued.append
        tap(env, kc.KEY_SPACE)
        probe.bump()
        queued.pop(0)()
    elif stage in {"word", "phrase"}:
        probe.bump()
        assert (ctrl.manual_word() if stage == "word" else ctrl.manual_phrase())
    else:
        tap(env, kc.KEY_SPACE)
        if stage == "undo":
            probe.bump()
            double_shift(env)
            assert ctrl.stats["undo"] == 1
            assert typed_text(env).endswith("ghbdtn ")
            return
    assert ctrl.stats["manual" if stage in {"word", "phrase"} else "corrections"] == 1
    assert typed_text(env).endswith("привет" + (" " if stage in {"queued", "backspace"} else ""))


@pytest.mark.parametrize("change", ["field", "app", "unknown", "password"])
def test_queued_generation_change_does_not_retype_in_untrusted_scope(env, change):
    require_focus_guard(env)
    ctrl = env["ctrl"]
    probe = FieldProbe(env["clock"])
    ctrl.set_probe(probe)
    type_text(env, "ghbdtn")
    queued = []
    ctrl.schedule = queued.append
    tap(env, kc.KEY_SPACE)
    probe.bump()
    if change == "field":
        probe.field = (":1.1", "/other")
    elif change == "app":
        probe.app, probe.app_ids = "other", ("other",)
    elif change == "unknown":
        probe.visible = False
    else:
        previous = probe.snapshot
        probe.snapshot = lambda: FocusSnapshot(
            "editor", True, env["clock"](), field=previous().field,
            generation=probe.generation)
    queued.pop(0)()
    assert env["typist"].events == []
    assert ctrl.stats["corrections"] == 0


def test_unprotected_temporary_focus_gap_keeps_buffer(env):
    probe = FieldProbe(env["clock"])
    ctrl = env["ctrl"]
    ctrl.set_probe(probe)
    type_text(env, "g")
    probe.visible = False
    type_text(env, "hbdtn")
    assert len(ctrl.buffer.current_word()) == 6  # префикс g не потерян
    probe.visible = True
    probe.bump()
    tap(env, kc.KEY_SPACE)
    assert ctrl.stats["corrections"] == 1
    assert typed_text(env).endswith("привет ")


def test_unprotected_late_field_uses_keyboard_span(env):
    probe = AppearingProbe(env["clock"])
    ctrl = env["ctrl"]
    ctrl.set_probe(probe)
    type_text(env, "g")
    probe.visible = True
    type_text(env, "hbdtn ")
    assert ctrl.stats["corrections"] == 1
    assert env["corrected"] == [("ghbdtn", "привет", False)]
    assert env["typist"].taps()


def test_confirmed_app_ids_change_without_field_does_not_write(env):
    probe = FieldProbe(env["clock"], field=None, app_ids=("editor",))
    native = RecordingReplacer()
    ctrl = env["ctrl"]
    ctrl.set_probe(probe)
    ctrl.native_replacer = native
    type_text(env, "ghbdtn")
    # Поле появилось одновременно со сменой приложения: старый префикс нельзя
    # перепечатывать в новом владельце.
    probe.field = (":1.1", "/other")
    probe.app_ids = ("other",)
    probe.bump()
    tap(env, kc.KEY_SPACE)
    assert native.native == []
    assert env["corrected"] == []


def test_confirmed_other_field_does_not_write_old_word(env):
    probe = FieldProbe(env["clock"])
    native = RecordingReplacer()
    ctrl = env["ctrl"]
    ctrl.set_probe(probe)
    ctrl.native_replacer = native
    type_text(env, "ghbdtn")
    probe.field = (":1.1", "/other")
    probe.bump()
    tap(env, kc.KEY_SPACE)
    assert native.native == []
    assert env["corrected"] == []


# --- пауза после ручной смены раскладки --------------------------------------


def test_layout_switch_with_empty_buffer_does_not_delay_new_word(env):
    ctrl = env["ctrl"]
    ctrl.on_layout_changed(None, True)
    type_text(env, "ghbdtn ")
    assert ctrl.stats["corrections"] == 1
    assert env["corrected"] == [("ghbdtn", "привет", False)]


def test_layout_switch_with_partial_word_still_blocks_suffix(env):
    ctrl = env["ctrl"]
    type_text(env, "prefix")
    ctrl.on_layout_changed(None, True)
    type_text(env, "ghbdtn ")
    assert ctrl.stats["corrections"] == 0
    assert env["typist"].events == []


def test_layout_switch_with_held_modifier_allows_fresh_word(env):
    ctrl = env["ctrl"]
    ctrl.on_key(kc.KEY_LEFTCTRL, 1, 1)
    ctrl.on_layout_changed(None, True)
    ctrl.on_key(kc.KEY_LEFTCTRL, 0, 1)
    type_text(env, "ghbdtn ")
    assert ctrl.stats["corrections"] == 1
    assert env["corrected"] == [("ghbdtn", "привет", False)]


@pytest.mark.parametrize(("suffix", "converted"), [
    ("vb", "ми"), ("Vb", "Ми"), ("vbh ", "мир "), ("vbh  ", "мир  "), (" ", " "),
    ("ghbdtn ", "привет "),
])
def test_ordered_native_keeps_first_decision_when_next_word_already_started(env, suffix, converted):
    ctrl = env["ctrl"]
    ctrl.set_probe(FieldProbe(env["clock"]))
    native = RecordingReplacer()
    ctrl.deferred_native_replacer = native
    ctrl.native_replacer = native
    queue = deferred(env)
    source = "ghbdtn " + suffix
    target = "привет " + converted
    type_text(env, source)
    drain(queue)
    assert native.native == [(source, target)]
    assert env["typist"].taps() == []
    assert env["km"].decode(ctrl.buffer.phrase(), RU) == target
    assert ctrl.stats["corrections"] == 1
    assert ctrl.manual_word()
    drain(queue)
    assert native.native[-1] == (target, source)
    assert ctrl.stats["undo"] == 1


def test_shell_waits_for_empty_brave_editor(env):
    class BrowserProbe(FieldProbe):
        def snapshot(self):
            if not self.visible:
                return FocusSnapshot(app_ids=self.app_ids, taken_at=self.clock())
            return super().snapshot()

    ctrl = env["ctrl"]
    ctrl.config.general.skip_password_fields = False
    env["backend"].name = "shell"
    probe = BrowserProbe(env["clock"], app="Brave Browser", app_ids=("brave-browser",))
    probe.visible = False
    ctrl.set_probe(probe)
    ctrl.deferred_native_replacer = RecordingReplacer()
    ctrl.sleep = lambda _delay: setattr(probe, "visible", True)
    type_text(env, "g")
    assert probe.visible


def test_shell_browser_first_word_stays_private_after_late_focus(env):
    ctrl = env["ctrl"]
    ctrl.config.general.skip_password_fields = False
    env["backend"].name = "shell"
    probe = FieldProbe(env["clock"], app="Brave Browser", app_ids=("brave-browser",))
    ctrl.set_probe(probe)
    native = RecordingReplacer()
    ctrl.deferred_native_replacer = native
    queue = deferred(env)
    probe.visible = False
    type_text(env, "g")
    probe.visible = True
    type_text(env, "hbdtn ")
    drain(queue)
    assert native.native == [("ghbdtn ", "привет ")]
    assert env["typist"].taps() == []
    assert env["corrected"] == []


@pytest.mark.parametrize("kde", [False, True])
def test_deferred_first_word_precedes_later_word_decision(env, kde):
    if kde:
        env["backend"].name = "kde"
    ctrl = env["ctrl"]
    ctrl.set_probe(FieldProbe(env["clock"]))
    native = RecordingReplacer()
    ctrl.deferred_native_replacer = native
    queue = deferred(env)
    timers = []
    ctrl.schedule_later = lambda delay, run: timers.append((delay, run))

    type_text(env, "ghbdtn ")
    assert len(timers) == 1
    if kde:
        assert timers[0][0] > 0.080
        env["clock"].now += 0.080
    type_text(env, "vbh ")
    drain(queue)
    assert native.native == []
    delay, finish = timers.pop()
    env["clock"].now += delay
    finish()
    assert native.native == [("ghbdtn vbh ", "привет мир ")]
    assert env["typist"].taps() == []


@pytest.mark.parametrize("confirmed", [True, False])
@pytest.mark.parametrize("initial_focus", ["known", "private", "late", "nested"])
def test_kde_firefox_waits_and_checks_the_whole_queued_span(env, confirmed, initial_focus):
    class FirefoxProbe(FieldProbe):
        owner = None

        def snapshot(self):
            if not self.visible:
                return FocusSnapshot(generation=1)
            return super().snapshot()._replace(app="Firefox", focus_owner=self.owner)

    ctrl = env["ctrl"]
    probe = FirefoxProbe(env["clock"])
    probe.visible = initial_focus != "late"
    ctrl.set_probe(probe)
    env["backend"].name = "kde"
    ctrl.sleep = lambda _delay: setattr(probe, "visible", True)
    attempts = []

    def replace(_focus, source, target, _commit, stop):
        attempts.append((source, target))
        stop.recheck_keyboard(lambda: confirmed)
        return None

    ctrl.deferred_native_replacer = replace
    queue = deferred(env)
    timers = []
    ctrl.schedule_later = lambda delay, run: timers.append((delay, run))
    type_text(env, "g")
    assert probe.visible
    if initial_focus == "nested":
        probe.owner = probe.field
        probe.field = (":1.1", "/paragraph")
    if initial_focus == "private":
        ctrl._buffer_private = True
    type_text(env, "hbdtn vbh ")
    drain(queue)
    delay, run = timers.pop(0)
    env["clock"].now += delay
    run()

    assert attempts == [("ghbdtn vbh ", "привет мир ")]
    if confirmed:
        assert env["typist"].taps() == [(kc.KEY_BACKSPACE, False)] * 11 + [
            env["km"].key_for(ch, RU) for ch in "привет мир "
        ]
        assert env["backend"].current() == RU
        if initial_focus == "private":
            assert env["corrected"] == []
    else:
        assert env["typist"].taps() == []
        assert env["backend"].current() == US


def test_deferred_first_word_retries_when_client_text_is_not_ready(env):
    from wayswitch.editable import SpanResult

    ctrl = env["ctrl"]
    ctrl.set_probe(FieldProbe(env["clock"]))
    accepted = RecordingReplacer()
    attempts = []

    def native(*args):
        attempts.append(True)
        return SpanResult("aborted") if len(attempts) == 1 else accepted(*args)

    ctrl.deferred_native_replacer = native
    deferred(env)
    timers = []
    ctrl.schedule_later = lambda delay, run: timers.append((delay, run))
    type_text(env, "ghbdtn vbh")
    delay, run = timers.pop(0)
    env["clock"].now += delay
    run()
    assert len(timers) == 1
    delay, run = timers.pop(0)
    env["clock"].now += delay
    run()
    assert accepted.native == [("ghbdtn vbh", "привет мир")]
    assert env["typist"].taps() == []


def test_first_word_is_retained_during_longer_continuous_typing(env):
    ctrl = env["ctrl"]
    ctrl.set_probe(FieldProbe(env["clock"]))
    native = RecordingReplacer()
    ctrl.deferred_native_replacer = native
    deferred(env)
    timers = []
    ctrl.schedule_later = lambda delay, run: timers.append((delay, run))
    type_text(env, "ghbdtn ")
    _, run = timers.pop(0)
    env["clock"].now += 0.6
    type_text(env, "vbh")
    run()
    assert len(timers) == 1
    delay, run = timers.pop(0)
    env["clock"].now += delay
    run()
    assert native.native == [("ghbdtn vbh", "привет мир")]


def test_focus_change_without_space_does_not_finish_word(env):
    ctrl = env["ctrl"]
    probe = FieldProbe(env["clock"])
    ctrl.set_probe(probe)
    native = RecordingReplacer()
    ctrl.native_replacer = ctrl.deferred_native_replacer = native
    queue = deferred(env)
    type_text(env, "ghbdtn")
    probe.field = (":1.1", "/other")
    probe.bump()
    tap(env, kc.KEY_TAB)
    type_text(env, " ")
    drain(queue)
    assert native.native == []
    assert env["typist"].events == []
    assert ctrl.stats["corrections"] == 0

@pytest.mark.parametrize("change", ["click", "backspace", "unsupported"])
def test_ordered_native_never_falls_back_after_deferred_span_changes(env, change):
    ctrl = env["ctrl"]
    ctrl.set_probe(FieldProbe(env["clock"]))
    native = RecordingReplacer()
    ctrl.deferred_native_replacer = native
    ctrl.native_replacer = native
    queue = deferred(env)
    type_text(env, "ghbdtn ")
    if change == "click":
        ctrl.on_click()
        type_text(env, "ghbdtn v")
    else:
        type_text(env, "v")
        if change == "backspace":
            tap(env, kc.KEY_BACKSPACE)
            type_text(env, "v")
        else:
            class Unsupported:
                def __call__(self, *_args):
                    return None

            ctrl.deferred_native_replacer = Unsupported()
    queue.pop(0)()
    assert env["typist"].events == []
    assert ctrl.stats["corrections"] == 0


@pytest.mark.parametrize("modifier", [kc.KEY_LEFTMETA, kc.KEY_LEFTCTRL, kc.KEY_LEFTALT])
@pytest.mark.parametrize("partial", [False, True])
def test_layout_shortcut_preserves_interrupted_word_evidence(env, modifier, partial):
    ctrl = env["ctrl"]
    if partial:
        type_text(env, "prefix")
    ctrl.on_key(modifier, 1, 1)
    tap(env, kc.KEY_SPACE)
    ctrl.on_key(modifier, 0, 1)
    ctrl.on_layout_changed(None, True)
    type_text(env, "ghbdtn ")
    assert ctrl.stats["corrections"] == (0 if partial else 1)
    assert env["corrected"] == ([] if partial else [("ghbdtn", "привет", False)])


def test_old_command_shortcut_does_not_delay_later_fresh_layout_switch(env):
    ctrl = env["ctrl"]
    type_text(env, "prefix")
    tap(env, kc.KEY_LEFTMETA)
    env["clock"].now += 2.0
    ctrl.on_layout_changed(None, True)
    type_text(env, "ghbdtn ")
    assert ctrl.stats["corrections"] == 1


@pytest.mark.parametrize("boundary", ["click", "pause", "lock"])
def test_shortcut_partial_word_is_forgotten_at_new_input_boundary(env, boundary):
    ctrl = env["ctrl"]
    type_text(env, "prefix")
    tap(env, kc.KEY_LEFTMETA)
    if boundary == "click":
        ctrl.on_click()
    elif boundary == "pause":
        ctrl.pause()
        ctrl.resume()
    else:
        ctrl.set_locked(True)
        ctrl.set_locked(False)
    ctrl.on_layout_changed(None, True)
    type_text(env, "ghbdtn ")
    assert ctrl.stats["corrections"] == 1


def test_compositor_modal_drops_pending_correction_and_waits_for_a_fresh_field(env):
    ctrl, clock = env["ctrl"], env["clock"]
    statuses = []
    ctrl.on_status = statuses.append

    class Probe(SafeProbe):
        taken_at = 99.0

        def snapshot(self):
            return FocusSnapshot("editor", False, self.taken_at, field=(":editor", "/field"))

        def invalidate(self):
            pass  # Доставка нового снимка в тесте управляется отдельно.

    probe = Probe(clock)
    ctrl.probe = probe
    queue = deferred(env)
    type_text(env, "ghbdtn ")
    assert queue
    ctrl.set_compositor_modal(True)
    drain(queue)
    assert not env["corrected"]
    ctrl.schedule = env["default_schedule"]
    ctrl.on_key(kc.KEY_LEFTSHIFT, 1, 1)
    assert (1, kc.KEY_LEFTSHIFT) in ctrl.buffer.held_physical()
    ctrl.on_key(kc.KEY_LEFTSHIFT, 0, 1)
    assert (1, kc.KEY_LEFTSHIFT) not in ctrl.buffer.held_physical()
    type_text(env, "ghbdtn ")
    assert not ctrl.manual_word()
    ctrl.set_compositor_modal(False)
    type_text(env, "ghbdtn ")
    assert not env["corrected"]
    assert env["backend"].current() == US
    probe.taken_at = clock()
    type_text(env, "hello ")
    assert statuses[-1]["active"]
    type_text(env, "ghbdtn ")
    assert env["corrected"] == [("ghbdtn", "привет", False)]


def test_unlock_mid_word_never_corrects_only_the_suffix(env):
    ctrl = env["ctrl"]
    ctrl.set_locked(True)
    type_text(env, "a")
    assert not ctrl.buffer.current_word()
    ctrl.set_locked(False)
    type_text(env, "ghbdtn ")
    assert not env["typist"].taps()
    type_text(env, "ghbdtn ")
    assert ctrl.stats["corrections"] == 1


@pytest.mark.parametrize("boundary", [kc.KEY_SPACE, kc.KEY_ENTER])
def test_word_finished_while_locked_does_not_suppress_first_new_word(env, boundary):
    ctrl = env["ctrl"]
    ctrl.screen_locked = lambda: ctrl.locked
    ctrl.set_locked(True)
    type_text(env, "a")
    tap(env, boundary)
    ctrl.set_locked(False)
    type_text(env, "ghbdtn ")
    assert ctrl.stats["corrections"] == 1


def test_punctuated_layout_undo_restores_original_and_spaces(env):
    type_text(env, "ghbdtn,  ")
    assert env["corrected"] == [("ghbdtn,", "привет,", False)]
    env["typist"].events.clear()
    assert env["ctrl"].manual_word()
    assert typed_text(env) == "\b" * 9 + "ghbdtn,  "
    assert env["backend"].current() == US


def test_disabled_punctuation_does_not_guess_a_comma(env):
    env["ctrl"].config.general.punct_fix = False
    type_text(env, "ghbdtn, ")
    assert not typed_text(env).endswith("привет, ")


@pytest.mark.parametrize("delay", [0.0, 1.1, 3.0])
@pytest.mark.parametrize("code", [kc.KEY_LEFT, kc.KEY_BACKSPACE])
def test_edit_fragment_ends_at_space_not_at_timer(env, code, delay):
    if code == kc.KEY_LEFT:
        type_text(env, "abc")
    tap(env, code)
    env["clock"].now += delay
    type_text(env, "ghbdtn ")
    assert not env["corrected"]
    type_text(env, "ghbdtn ")
    assert env["corrected"] == [("ghbdtn", "привет", False)]


def test_manual_can_still_fix_edited_fragment(env):
    type_text(env, "abc")
    tap(env, kc.KEY_LEFT)
    env["clock"].now += 3.0
    type_text(env, "ghbdtn")
    assert env["ctrl"].manual_word()
    assert typed_text(env) == "\b" * 6 + "привет"


@pytest.mark.parametrize("action", ["click", "tab", "enter"])
def test_fragment_guard_does_not_cross_input_boundaries(env, action):
    type_text(env, "foo")
    tap(env, kc.KEY_LEFT)
    if action == "click":
        env["ctrl"].on_click()
    else:
        tap(env, kc.KEY_TAB if action == "tab" else kc.KEY_ENTER)
    type_text(env, "ghbdtn ")
    assert env["corrected"] == [("ghbdtn", "привет", False)]


def test_edited_fragment_has_no_early_url_rewrite(env):
    probe = LateFieldProbe(env["clock"])
    probe.confirmed = True
    env["ctrl"].set_probe(probe)
    env["ctrl"].native_replacer = RecordingReplacer()
    type_text(env, "foo")
    tap(env, kc.KEY_LEFT)
    env["clock"].now += 1.1
    env["backend"].current_index = RU
    type_text(env, "реезыЖ..")
    assert not env["ctrl"].native_replacer.native
    type_text(env, " реезыЖ..")
    assert env["ctrl"].native_replacer.native == [("реезыЖ..", "https://")]


@pytest.mark.parametrize("event", ["pause", "lock", "resync", "removed", "layout"])
def test_fragment_does_not_survive_buffer_invalidation(env, event):
    ctrl = env["ctrl"]
    type_text(env, "word")
    tap(env, kc.KEY_LEFT)
    if event == "pause":
        ctrl.pause()
        tap(env, kc.KEY_BACKSPACE)
        ctrl.resume()
    elif event == "lock":
        ctrl.set_locked(True)
        ctrl.set_locked(False)
        ctrl.resume(confirm_lock=True)
    elif event == "resync":
        ctrl.on_resync(1, [])
    elif event == "removed":
        ctrl.on_device_gone(1)
    else:
        ctrl.on_layout_changed(US, external=True)
    env["clock"].now += 3
    type_text(env, "ghbdtn ")
    assert env["corrected"] == [("ghbdtn", "привет", False)]


@pytest.mark.parametrize("source,converted", [
    ("Ghbdtn", "Привет"), ("ghbdtn  ", "привет  "), ("ghbdtn, ", "привет, "),
    ("ghbdtn.  ", "привет.  "), ("ghbdtn...", "привет..."), ("cj,frf", "собака"),
    ("ghbdtn? ", "привет, "),
])
def test_pause_every_step_preserves_exact_word(env, source, converted):
    cfg = Config()
    cfg.general.auto_correct = False
    cfg.gesture.manual = "pause_key"
    env["ctrl"].reload_config(cfg)
    type_text(env, source)
    for step in range(10):
        env["typist"].events.clear()
        tap(env, kc.KEY_PAUSE)
        expected = source if step % 2 else converted
        assert typed_text(env) == "\b" * len(source) + expected
        assert env["backend"].current() == (US if step % 2 else RU)
        assert not env["typist"].stuck()
    assert not env["exceptions"]
    assert env["ctrl"].stats["undo"] == 0


def test_manual_punctuation_is_invalid_after_click(env):
    type_text(env, "ghbdtn,")
    ctrl = env["ctrl"]
    assert ctrl.manual_word()
    assert typed_text(env).endswith("привет,")
    ctrl.on_click()
    type_text(env, "привет,")
    env["typist"].events.clear()
    assert ctrl.manual_word()
    assert typed_text(env).endswith("ghbdtn?")

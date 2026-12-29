"""Bounded native replacement in verified editable fields."""

import logging
import sys
import time
from collections.abc import Callable
from contextlib import contextmanager
from typing import NamedTuple, Protocol

from wayswitch import a11y

EDITABLE = "org.a11y.atspi.EditableText"
MAX_SPAN = 512
KDE_APPS = frozenset({"soffice", "libreoffice", "soffice.bin"})
DONE, ABORTED, FAILED, UNCERTAIN, UNSUPPORTED = (
    "done", "aborted", "failed", "uncertain", "unsupported")
_OK, _ABORT, _UNSUPPORTED = "ok", "abort", UNSUPPORTED
_SELECTED = "selected"
log = logging.getLogger("wayswitch")


def _drain_thread_events() -> None:
    """Доставить ожидающие сигналы DBus в thread-default MainContext (если он активен)."""
    if "gi.repository" not in sys.modules:
        return
    try:
        from gi.repository import GLib

        ctx = GLib.MainContext.get_thread_default()
        if ctx is not None:
            while ctx.pending():
                ctx.iteration(False)
    except Exception:  # noqa: BLE001
        pass


class SpanResult(NamedTuple):
    status: str
    committed: bool = False
    source_text: str | None = None
    target_text: str | None = None


class NativeReplacer(Protocol):
    """Явный обработчик нативной замены слова в подтверждённом поле."""

    def __call__(
        self,
        focus,
        source: str,
        target: str,
        commit: Callable[[], bool | None],
        stopped: Callable[[], bool],
    ) -> SpanResult | None: ...


def is_firefox_app_name(app: str | None) -> bool:
    return (app or "").casefold() in {"firefox", "firefox esr", "firefox-esr"}


def is_firefox(focus):
    return any(app.casefold().removesuffix(".desktop") in {
                   "firefox", "firefox-beta", "org.mozilla.firefox"}
               for app in focus.app_ids)


def _writer(focus):
    return (isinstance(focus, a11y.FocusSnapshot)
            and any(app.casefold().removesuffix(".desktop") == "libreoffice-writer"
                    for app in focus.app_ids))


def _calc(focus):
    return (isinstance(focus, a11y.FocusSnapshot)
            and any(app.casefold().removesuffix(".desktop") == "libreoffice-calc"
                    for app in focus.app_ids))


def try_replace(focus, source, target, commit, stopped) -> SpanResult | None:
    if (focus is not None and focus.app
            and (focus.app.casefold() not in {"soffice", "libreoffice"}
                 or not (_writer(focus) or _calc(focus)))):
        return _try_replace_field(focus, source, target, commit, stopped)
    if not _normal(focus):
        return SpanResult("aborted")
    connection = None
    attempted = False

    def begin():
        nonlocal attempted
        result = commit()
        if result is False:
            return False
        attempted = True
        return result

    try:
        connection = a11y._new_a11y_connection()
        with _text_changes(connection, focus.field) as events:
            return _replace(a11y._DbusTree(connection), focus, source, target,
                            begin, stopped, events)
    except Exception:  # noqa: BLE001 — metadata and transport errors must not expose text
        return SpanResult("failed", attempted)
    finally:
        if connection is not None:
            try:
                connection.close_sync(None)
            except Exception:  # noqa: BLE001 — never turn teardown into a keyboard fallback
                pass


def _normal(focus):
    return ((_writer(focus) or _calc(focus) and libreoffice_component(focus) == "calc")
            and focus.field is not None
            and focus.app is not None and focus.app.casefold() in {"soffice", "libreoffice"}
            and focus.protection(time.monotonic()) is False)


def _span(text):
    # LibreOffice's bridge exposes native UTF-16 positions; BMP spans share its units.
    return (isinstance(text, str) and 0 < len(text) <= MAX_SPAN
            and all(ord(ch) <= 0xFFFF and not 0xD800 <= ord(ch) <= 0xDFFF for ch in text))


def _case_target(source, target):
    if source.isupper():
        return target.upper()
    if source.islower():
        return target.lower()
    if source == source.capitalize():
        # Редактор изменил только первый символ (автозаглавная): собственные
        # заглавные target значимы, например при отмене `GHbdtn`.
        return target[:1].upper() + target[1:]
    return None


def _edits(events, before, after, start, kind, length, count_before, count_after):
    if (not events or len(events) > 64 or type(count_before) is not int
            or type(count_after) is not int or count_before < 0 or count_after < 0):
        return False
    current_count = count_before
    for event in events:
        if (not isinstance(event, tuple) or len(event) != 3
                or event[0] not in {"insert", "delete"}
                or type(event[1]) is not int or type(event[2]) is not int
                or not 0 <= event[1] <= current_count or event[2] <= 0
                or event[0] == "delete" and event[1] + event[2] > current_count):
            return False
        current_count += event[2] if event[0] == "insert" else -event[2]
    if current_count != count_after:
        return False
    for index, (event_kind, offset, event_length) in enumerate(events):
        relative = offset - start
        larger, smaller = (after, before) if kind == "insert" else (before, after)
        if (event_kind != kind or event_length != length or relative < 0
                or relative + length > len(larger)
                or larger[:relative] + larger[relative + length:] != smaller):
            continue
        if all(i == index or k == "insert" and p >= start + len(
                before if i < index else after) for i, (k, p, _) in enumerate(events)):
            return True
    return False


def _physical_count(stopped):
    callback = getattr(stopped, "append_count", None)
    try:
        value = callback() if callable(callback) else None
    except Exception:  # noqa: BLE001 — unknown input cannot corroborate a mutation
        return None
    return value if type(value) is int and 0 <= value <= 1024 else None


def _qt_line_reset(tree, node, changes, old_count, new_count):
    """QLineEdit reports a local edit as a delete/insert of the entire line."""
    if (type(old_count) is not int or type(new_count) is not int
            or changes != [("delete", 0, old_count), ("insert", 0, new_count)]):
        return False
    state = tree.state(node)
    if not state or a11y._state_bit(state, a11y.MULTI_LINE) or tree.role(node) != 61:
        return False
    toolkit = tree.toolkit_name(node)
    return isinstance(toolkit, str) and toolkit.casefold() == "qt"


def _live_focus(stopped, expected, now):
    """Свежий снимок фокуса контроллера как доказательство того же поля.

    Полный обход a11y.find_focus в горячем пути не нужен: контроллер уже
    опрашивает фокус отдельным потоком и инвалидирует снимок событиями фокуса,
    а _stop/_sync_focus отменяют операцию при смене поля. Здесь проверяются
    только форма снимка, идентичность поля, версия и срок годности.
    """
    callback = getattr(stopped, "focus_snapshot", None)
    try:
        snapshot = callback() if callable(callback) else None
    except Exception:  # noqa: BLE001 — нет доказательства — нет доступа к тексту
        return None
    if not isinstance(snapshot, a11y.FocusSnapshot):
        return None
    # Снимок берётся уже после входа в проверку: на точных часах Linux его
    # taken_at может быть чуть позже переданного now, это не «будущее».
    checked_at = max(now, time.monotonic())
    taken_at = snapshot.taken_at
    if (snapshot.app != expected.app or snapshot.field != expected.field
            or snapshot.focus_owner != expected.focus_owner
            or snapshot.password is not False
            or snapshot.generation != expected.generation):
        return None
    if (type(taken_at) not in (int, float) or isinstance(taken_at, bool)
            or not 0 < taken_at <= checked_at):
        return None
    if snapshot.age(checked_at) > a11y.MAX_AGE_SEC or snapshot.protection(checked_at) is not False:
        return None
    return snapshot


def _append_edits(events, start, source_size, target_size, kind, appended,
                  anchor_count, anchor_caret, count, caret):
    values = (start, source_size, target_size, appended, anchor_count, anchor_caret, count, caret)
    if (not all(type(value) is int for value in values) or not events or len(events) > 64
            or not 0 <= start < anchor_caret <= anchor_count
            or not 0 < source_size <= MAX_SPAN or not 0 < target_size <= MAX_SPAN
            or start + source_size != anchor_caret or not 0 <= appended <= 1024):
        return False
    if kind == "insert":
        offset, size, delta = start, target_size, target_size
        edges = (anchor_caret, anchor_caret + target_size)
    elif kind == "delete":
        offset, size, delta = start + target_size, source_size, target_size - source_size
        edges = (anchor_caret + target_size, start + target_size)
    else:
        return False
    if (count != anchor_count + appended + delta
            or caret != anchor_caret + appended + delta):
        return False
    own = [i for i, event in enumerate(events) if event == (kind, offset, size)]
    if len(own) != 1:
        return False
    observed_appends = 0
    for i, event in enumerate(events):
        if (not isinstance(event, tuple) or len(event) != 3
                or type(event[1]) is not int or type(event[2]) is not int
                or not 0 < event[2] <= MAX_SPAN):
            return False
        if i == own[0]:
            continue
        edge = edges[i > own[0]]
        if event[0] != "insert" or not edge <= event[1] < event[1] + event[2] <= edge + appended:
            return False
        observed_appends += event[2]
    return observed_appends <= appended


def _replace(tree, focus, source, target, commit, stopped, events,
             *, context_provider=None) -> SpanResult:
    if not _normal(focus) or not _span(source) or not _span(target):
        return SpanResult("aborted")
    node = focus.field
    get_context = (context_provider if context_provider is not None
                   else lambda: a11y.query_shell_context())
    try:
        context = get_context()
    except Exception:  # noqa: BLE001 — unknown context is a failed native attempt, not a retry
        return SpanResult("failed")

    def safe():
        if stopped() or not _normal(focus):
            return False
        if _calc(focus) and (_live_focus(stopped, focus, time.monotonic()) is None
                             or _physical_count(stopped) is None):
            return False
        current = get_context()
        if (context is None or current != context or context.protected()
                or not context.ime_focus or type(context.pid) is not int or context.pid <= 0
                or not focus.app_ids or context.app_ids != focus.app_ids):
            return False
        state = tree.state(node)
        interfaces = tree.interfaces(node)
        selections = tree.selection_count(node)
        pid = tree.pid(node)
        return (bool(state) and a11y._state_bit(state, a11y.EDITABLE)
                and a11y._state_bit(state, a11y.FOCUSED) and tree.role(node) in {73, 83}
                and interfaces is not None and a11y.TEXT in interfaces
                and EDITABLE in interfaces
                and tree.input_type(node) not in {None, "password"}
                and tree.app_of(node) == focus.app and a11y._same_application(pid, context.pid)
                and type(selections) is int and selections == 0
                and not stopped() and get_context() == context)

    anchor = None
    if _calc(focus):
        if not safe():
            return SpanResult("aborted")
        anchor = _prepare_anchor(tree, focus, source, stopped)
        if anchor is None:
            return SpanResult("aborted")
    return _replace_checked(tree, focus, source, target, commit, stopped, events, safe,
                            anchor=anchor)


def _prepare_anchor(tree, focus, source, stopped):
    caret = tree.caret(focus.field)
    count = tree.character_count(focus.field)
    if (type(caret) is not int or type(count) is not int
            or caret < len(source) or count < caret):
        return None
    physical_base = _physical_count(stopped)
    fast = getattr(stopped, "use_fast_switch", None)
    if callable(fast):
        fast()
    prepare = getattr(stopped, "prepare", None)
    if callable(prepare) and prepare() is not True:
        return None
    if physical_base is not None and (stopped() or _physical_count(stopped) != physical_base):
        return None
    reserve = getattr(stopped, "reserve_anchor", None)
    if callable(reserve) and reserve() is False:
        return None
    if stopped():
        return None
    return caret - len(source), caret, count, physical_base


def _replace_checked(tree, focus, source, target, commit, stopped, events, safe,
                     anchor=None, cursor=None) -> SpanResult:
    attempted = False
    try:
        node = focus.field
        if not _span(source) or not _span(target):
            return SpanResult("aborted")

        firefox_spaces = is_firefox(focus) and "\u00a0" not in source + target

        def read(start, end):
            if not safe():
                return None
            text = tree.text_range(node, start, end)
            # contenteditable хранит набранный Space как NBSP; явный NBSP сохраняем.
            if firefox_spaces and isinstance(text, str):
                text = text.replace("\u00a0", " ")
            return text if isinstance(text, str) and len(text) == end - start and safe() else None

        if not safe():
            return SpanResult("aborted")
        physical_base = anchor[3] if anchor is not None and len(anchor) == 4 else None
        if anchor is None:
            caret = tree.caret(node)
            count = tree.character_count(node)
            if (type(caret) is not int or type(count) is not int
                    or caret < len(source) or count < caret):
                return SpanResult("aborted")
            start = caret - len(source)
        else:
            start, caret, count = anchor[:3]
            if (type(start) is not int or type(caret) is not int or type(count) is not int
                    or start < 0 or start + len(source) != caret or count < caret):
                return SpanResult("aborted")
        anchor_count, anchor_caret = count, caret

        def append_only():
            if physical_base is None:
                return True
            for _ in range(3):
                first = _physical_count(stopped)
                current_count, current_caret = tree.character_count(node), tree.caret(node)
                if stopped():
                    return False
                last = _physical_count(stopped)
                if first == last and first is not None:
                    appended = first - physical_base
                    if not 0 <= appended <= 1024:
                        return False
                    if (current_count == anchor_count + appended
                            and current_caret == anchor_caret + appended):
                        return True
                    if (type(current_count) is not int or type(current_caret) is not int
                            or not anchor_count <= current_count <= anchor_count + appended
                            or not anchor_caret <= current_caret <= anchor_caret + appended):
                        return False
                    # evdev может опередить обработку той же клавиши приложением.
                    if _ < 2:
                        time.sleep(0.01)
            return False

        if not append_only():
            return SpanResult("aborted")

        eventless = libreoffice_component(focus) == "calc"
        qt_reset = False

        def confirmed(first, before, after, kind, size, initial_count):
            nonlocal qt_reset
            if not safe():
                return False
            for _ in range(3):
                n1 = _physical_count(stopped)
                current_count, current_caret = tree.character_count(node), tree.caret(node)
                if stopped():
                    return False
                n2 = _physical_count(stopped)
                if n1 == n2:
                    break
            else:
                return False
            _drain_thread_events()
            changes = events[first:]
            if eventless:
                # Редактор Calc не даёт достоверных object:text-changed: события
                # могут отсутствовать или не совпадать с диапазоном. Доказываем
                # точным чтением результата, независимым счётчиком физического
                # ввода и арифметикой счётчика/каретки от якоря.
                if not safe() or stopped() or physical_base is None or n2 is None:
                    return False
                final_count, final_caret = tree.character_count(node), tree.caret(node)
                last_physical = _physical_count(stopped)
                if type(last_physical) is not int or last_physical < physical_base:
                    return False
                appended = last_physical - physical_base
                delta = len(target) if kind == "insert" else len(target) - size
                return (last_physical == n2
                        and type(final_count) is int and type(final_caret) is int
                        and final_count == anchor_count + appended + delta
                        and final_caret == anchor_caret + appended + delta
                        and read(start, start + len(after)) == after
                        and safe() and not stopped())
            # Qt moves the caret to the end. A reset gives no range information:
            # require the exact readback above and no concurrent input or size drift.
            if (physical_base is not None and (kind == "insert" or qt_reset)
                    and _qt_line_reset(tree, node, changes, initial_count, current_count)):
                qt_reset = True
                return (n2 == physical_base and type(current_caret) is int
                        and initial_count == anchor_count - len(source) + len(before)
                        and current_count == anchor_count - len(source) + len(after)
                        and current_caret == current_count)
            if qt_reset:  # Both steps must report the same kind of reset.
                return False
            if _edits(changes, before, after, start, kind, size, initial_count, current_count):
                return True
            # Lost outside-span notifications need independent kernel input and caret proof.
            return (physical_base is not None and n2 is not None
                    and _append_edits(changes, start, len(source), len(target), kind,
                                      n2 - physical_base, anchor_count, anchor_caret,
                                      current_count, current_caret))
        actual = read(start, caret)
        case_changed = actual != source
        if case_changed:
            if (not _span(actual) or len(actual) != len(source)
                    or actual.casefold() != source.casefold()):
                return SpanResult("aborted")
            source, target = actual, _case_target(actual, target)
        if not _span(target) or source == target:
            return SpanResult("aborted")
        if not safe():
            return SpanResult("aborted")
        if anchor is None:
            first = len(events)
        else:
            # Всё, что физически допечатано до этой точки, уже входит в счётчик;
            # события после first — только наша вставка и последующее дописывание.
            count = tree.character_count(node)
            if type(count) is not int or count < caret:
                return SpanResult("aborted")
            first = len(events)
        if not append_only():
            return SpanResult("aborted")
        if cursor is not None and (
                not 0 <= cursor <= len(target) or case_changed or _physical_count(stopped) != 0
                or tree.selection_count(node) != 0 or tree.caret(node) != caret
                or not tree.set_caret(node, caret) or tree.caret(node) != caret
                or read(start, caret) != source or not safe()):
            return SpanResult("aborted")
        if commit() is False:
            return SpanResult("aborted")
        attempted = True
        if not safe():
            return SpanResult("failed", True)
        if not append_only():
            return SpanResult("aborted")
        inserted = tree.insert_text(node, start, target)
        if inserted is a11y.NOT_SUPPORTED:
            _drain_thread_events()
            if (not safe() or stopped() or len(events) != first
                    or tree.character_count(node) != count or tree.caret(node) != caret
                    or read(start, caret) != source or not safe() or stopped()):
                return SpanResult("failed", True)
            return SpanResult(UNSUPPORTED, False)
        if inserted is not True:
            return SpanResult("failed", True)
        combined = target + source
        if read(start, start + len(combined)) != combined:
            return SpanResult("failed", True)
        if not confirmed(first, source, combined, "insert", len(target), count):
            return SpanResult("failed", True)
        # No recovery writes: uncertainty must retain the original rather than erase it.
        if read(start, start + len(combined)) != combined:
            return SpanResult("failed", True)
        second = len(events)
        delete_count = tree.character_count(node)
        if type(delete_count) is not int or not safe():
            return SpanResult("failed", True)
        if qt_reset:
            _drain_thread_events()
            if (len(events) != first + 2 or delete_count != anchor_count + len(target)
                    or tree.caret(node) != delete_count or _physical_count(stopped) != physical_base
                    or stopped()):
                return SpanResult("failed", True)
        if tree.delete_text(node, start + len(target), start + len(combined)) is not True:
            return SpanResult("failed", True)
        if read(start, start + len(target)) != target:
            return SpanResult("failed", True)
        if not confirmed(second, combined, target, "delete", len(source), delete_count):
            return SpanResult("failed", True)
        if qt_reset and anchor_caret < anchor_count:
            end = start + len(target)
            if (not safe() or tree.caret(node) != delete_count - len(source)
                    or _physical_count(stopped) != physical_base or stopped()
                    or not tree.set_caret(node, end) or tree.caret(node) != end or not safe()):
                return SpanResult("failed", True)
        if cursor is not None and (
                not safe() or _physical_count(stopped) != 0 or tree.selection_count(node) != 0
                or tree.caret(node) != start + len(target)
                or not tree.set_caret(node, start + cursor)
                or tree.caret(node) != start + cursor or not safe()):
            return SpanResult("failed", True)
        return SpanResult("done", True, source if case_changed else None,
                          target if case_changed else None)
    except Exception:  # noqa: BLE001 — never log provider errors containing field contents
        return SpanResult("failed", attempted)


_COMPONENTS = frozenset({"writer", "calc", "impress", "draw", "base", "math"})


def libreoffice_component(focus) -> str | None:
    """Финальный суффикс отделяет компонент от произвольного имени документа."""
    window = getattr(focus, "window", None)
    if not isinstance(window, str):
        return None
    name = window.casefold().strip()
    marker = "libreoffice "
    index = name.rfind(marker)
    if index < 0:
        return None
    component = name[index + len(marker):].strip()
    return component if component in _COMPONENTS else None


def _writer_window(focus) -> bool:
    return libreoffice_component(focus) == "writer"


def _kde_identity(focus) -> bool:
    return (isinstance(focus, a11y.FocusSnapshot) and type(focus.app) is str
            and focus.app.casefold() in KDE_APPS
            and libreoffice_component(focus) in {"writer", "calc"})


def _kde_field(field) -> bool:
    return (type(field) is tuple and len(field) == 2
            and all(type(part) is str and part for part in field)
            and field[1] != "/org/a11y/atspi/null")


def _kde_focus(focus, now) -> bool:
    return (_kde_identity(focus) and _kde_field(focus.field)
            and focus.app_ids == ()
            and type(focus.taken_at) in (int, float)
            and not isinstance(focus.taken_at, bool)
            and 0 < focus.taken_at <= now
            and focus.password is False
            and focus.protection(now) is False)


def _field_guard(tree, focus, context, stopped, context_provider=None, *, roles=(73, 83),
                 require_editable=True, nested_keyboard=False):
    """Живая проверка фокуса: снимок контроллера + метаданные узла.

    Полные обходы a11y.find_focus здесь не повторяются: они занимают ~0,1 с и
    физический ввод успевает отменить операцию до записи. Доказательство того
    же поля даёт инвалидируемый снимок controller.probe.snapshot(), а дешёвые
    по-узловые проверки остаются прежними.
    """
    stable_pid = None
    get_context = (context_provider if context_provider is not None
                   else lambda: a11y.query_shell_context())

    def check():
        nonlocal stable_pid
        try:
            if stopped():
                return _ABORT
            started = time.monotonic()
            if _live_focus(stopped, focus, started) is None:
                return _ABORT
            current = get_context()
            if current is None or current != context or current.protected():
                return _ABORT
            node = focus.field
            if tree.app_of(node) != focus.app:
                return _ABORT
            state = tree.state(node)
            interfaces = tree.interfaces(node)
            input_type = tree.input_type(node)
            selections = tree.selection_count(node)
            pid = tree.pid(node)
            role = tree.role(node)
            if not state or not a11y._state_bit(state, a11y.EDITABLE):
                return _ABORT
            owner = focus.focus_owner if nested_keyboard else None
            if owner is not None:
                # Browsers place focus on the editor and the caret in its embedded text.
                if (owner[0] != node[0] or not a11y._state_bit(tree.state(owner), a11y.FOCUSED)
                        or tree.selection_count(owner) != 0
                        or a11y._caret_field(tree, owner, {}, [a11y.MAX_NODES], 0)
                        != (node, False)):
                    return _ABORT
            elif not a11y._state_bit(state, a11y.FOCUSED):
                return _ABORT
            if (interfaces is None or a11y.TEXT not in interfaces
                    or require_editable and EDITABLE not in interfaces):
                return _ABORT
            if type(input_type) is not str or input_type == "password":
                return _ABORT
            if type(selections) is not int or selections < 0:
                return _ABORT
            if selections:
                return _SELECTED
            if type(pid) is not int or pid <= 0:
                return _ABORT
            if stable_pid is None:
                stable_pid = pid
            elif pid != stable_pid:
                return _ABORT
            if type(role) is not int or role not in {61, 73, 79, 83, *roles}:
                return _ABORT
            if stopped() or get_context() != context:
                return _ABORT
            if not 0 <= time.monotonic() - started <= a11y.MAX_AGE_SEC:
                return _ABORT
            if context.app_ids and (focus.app_ids != context.app_ids
                                    or not a11y._same_application(pid, context.pid)):
                return _ABORT
            # Доверие продлевает только свежий снимок в начале следующей проверки.
            return _OK if role in roles else _UNSUPPORTED
        except Exception:  # noqa: BLE001 — unknown metadata cannot authorize a read
            return _ABORT

    return check


def _replace_kde_with_tree(tree, focus, source, target, commit, stopped, events,
                           *, context_provider=None) -> SpanResult | None:
    """KDE-замена поверх уже открытого соединения/дерева AT-SPI."""
    get_context = (context_provider if context_provider is not None
                   else lambda: a11y.query_shell_context())
    try:
        context = get_context()
    except Exception:  # noqa: BLE001 — неизвестный контекст не разрешает попытку
        return SpanResult("aborted")
    if context != a11y.ShellContext():
        return SpanResult("aborted")
    check = _field_guard(tree, focus, context, stopped, context_provider=get_context)
    state = check()
    if state == _UNSUPPORTED:
        return None
    if state != _OK:
        return SpanResult("aborted")
    anchor = _prepare_anchor(tree, focus, source, stopped)
    if anchor is None:
        return SpanResult("aborted")
    return _replace_checked(
        tree, focus, source, target, commit, stopped, events,
        lambda: check() == _OK, anchor=anchor)


def _plain_field_ready(focus, source, target, stopped):
    now = time.monotonic()
    if (not isinstance(focus, a11y.FocusSnapshot) or not focus.app
            or focus.app.casefold() in KDE_APPS or not _kde_field(focus.field)
            or focus.protection(now) is not False or not _span(source) or not _span(target)
            or _live_focus(stopped, focus, now) is None or _physical_count(stopped) is None):
        return False
    return True


def shell_browser(focus):
    return is_firefox(focus) or any(app.casefold().removesuffix(".desktop") in {
        "google-chrome", "google-chrome-beta", "google-chrome-unstable",
        "chromium", "chromium-browser", "com.google.chrome",
        "org.chromium.chromium", "brave-browser"} for app in focus.app_ids)


def _replace_shell_with_tree(tree, focus, source, target, commit, stopped, shell,
                             *, context_provider, before_write):
    if not _plain_field_ready(focus, source, target, stopped) or not shell_browser(focus):
        return None
    attempted = False
    try:
        context = context_provider()
        if context is None or not context.app_ids or context.protected():
            return SpanResult(ABORTED)
        # Brave's URL bar does not provide surrounding text to GNOME IME.
        if context.purpose == 5 and any(
                app.casefold().removesuffix(".desktop") == "brave-browser"
                for app in focus.app_ids):
            return None
        roles = (61, 79, 85)
        if focus.focus_owner is not None:
            roles += (73, 83)
        elif is_firefox(focus):
            roles += (11,)  # Firefox exposes its address bar as an editable combo box.
        check = _field_guard(tree, focus, context, stopped, context_provider,
                             roles=roles, require_editable=False, nested_keyboard=True)
        if check() != _OK:
            return SpanResult(ABORTED)
        node = focus.field
        physical = _physical_count(stopped)
        caret, count = tree.caret(node), tree.character_count(node)
        if (physical is None or type(caret) is not int or type(count) is not int
                or not len(source) <= caret <= count):
            return SpanResult(ABORTED)
        start = caret - len(source)

        def unchanged():
            return (check() == _OK and _physical_count(stopped) == physical
                    and tree.caret(node) == caret and tree.character_count(node) == count
                    and tree.text_range(node, start, caret).replace("\u00a0", " ") == source
                    and check() == _OK and _physical_count(stopped) == physical)

        if not unchanged():
            return SpanResult(ABORTED)
        ticket = shell.prepare_replacement(context.pid, source, target)
        if not ticket or not unchanged():
            return SpanResult(ABORTED)
        group = stopped.defer_layout()
        if commit() is False or not unchanged() or not before_write():
            return SpanResult(ABORTED)
        attempted = True
        if not shell.commit_replacement(ticket, group):
            return SpanResult(ABORTED)
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            _drain_thread_events()
            state = check()
            # Firefox временно выделяет диапазон при уже принятой замене.
            if state == _SELECTED and is_firefox(focus):
                time.sleep(0.01)
                continue
            if state != _OK:
                break
            appended = _physical_count(stopped)
            if appended is None or appended < physical:
                break
            delta = len(target) - len(source) + appended - physical
            if (tree.text_range(node, start, start + len(target)).replace("\u00a0", " ") == target
                    and tree.caret(node) == caret + delta
                    and tree.character_count(node) == count + delta
                    and _physical_count(stopped) == appended and check() == _OK):
                return SpanResult(DONE, True)
            time.sleep(0.01)
        return SpanResult(UNCERTAIN, True)
    except Exception:  # noqa: BLE001 — не повторять запись после неопределённого ответа
        return SpanResult(UNCERTAIN if attempted else FAILED, attempted)


def _keyboard_source_matches(tree, focus, source, stopped, context_provider) -> bool:
    context = context_provider()
    if context is None:
        log.debug("uinput verification: context-unavailable")
        return False
    check = _field_guard(tree, focus, context, stopped, context_provider=context_provider,
                         roles=(11, 61, 73, 79, 83, 85), require_editable=False,
                         nested_keyboard=True)
    if check() != _OK:
        log.debug("uinput verification: field-unconfirmed")
        return False
    caret = tree.caret(focus.field)
    if type(caret) is not int or caret < len(source):
        log.debug("uinput verification: caret-unavailable")
        return False
    start = caret - len(source)
    left = max(0, start - 1)
    actual = tree.text_range(focus.field, left, caret)
    if not isinstance(actual, str) or len(actual) != caret - left:
        log.debug("uinput verification: range-unavailable")
        return False
    # A delayed focus event can leave only the end of the word in the key buffer.
    if start and (actual[0].isalnum() or actual[0] == "_"):
        log.debug("uinput verification: partial-word")
        return False
    if actual[start - left:].replace("\u00a0", " ") != source.replace("\u00a0", " "):
        log.debug("uinput verification: range-mismatch")
        return False
    if tree.caret(focus.field) != caret or check() != _OK:
        log.debug("uinput verification: field-changed")
        return False
    return True


def _replace_field_with_tree(tree, focus, source, target, commit, stopped, events,
                             *, context_provider=None, cursor=None):
    if not _plain_field_ready(focus, source, target, stopped):
        return None
    interfaces = tree.interfaces(focus.field)
    if not interfaces or a11y.TEXT not in interfaces or EDITABLE not in interfaces:
        return None
    get_context = context_provider or a11y.query_shell_context
    context = get_context()
    if context is None or context.protected():
        return SpanResult("aborted")
    check = _field_guard(tree, focus, context, stopped, context_provider=get_context,
                         roles=(61, 79))
    state = check()
    if state == _UNSUPPORTED:
        return None
    if state != _OK:
        return SpanResult("aborted")
    anchor = _prepare_anchor(tree, focus, source, stopped)
    if anchor is None:
        return SpanResult("aborted")
    return _replace_checked(tree, focus, source, target, commit, stopped, events,
                            lambda: check() == _OK, anchor=anchor, cursor=cursor)


def _try_replace_field(focus, source, target, commit, stopped):
    if not _plain_field_ready(focus, source, target, stopped):
        return None
    connection = None
    attempted = False

    def begin():
        nonlocal attempted
        result = commit()
        if result is not False:
            attempted = True
        return result

    try:
        context = a11y.query_shell_context()
        if context is None or context.protected():
            return SpanResult("aborted")
        connection = a11y._new_a11y_connection()
        tree = a11y._DbusTree(connection)
        interfaces = tree.interfaces(focus.field)
        if not interfaces or a11y.TEXT not in interfaces or EDITABLE not in interfaces:
            return None
        with _text_changes(connection, focus.field) as events:
            return _replace_field_with_tree(tree, focus, source, target, begin, stopped, events)
    except Exception:  # noqa: BLE001 — provider errors can contain private field contents
        return SpanResult("failed", attempted)
    finally:
        if connection is not None:
            try:
                connection.close_sync(None)
            except Exception:  # noqa: BLE001 — cleanup never authorizes keyboard fallback
                pass


def try_replace_kde(focus, source, target, commit, stopped) -> SpanResult | None:
    """KDE-вход: нативный span для подтверждённого редактируемого поля."""
    if not isinstance(focus, a11y.FocusSnapshot):
        return SpanResult("aborted")
    if not _kde_identity(focus):
        return (_try_replace_field(focus, source, target, commit, stopped)
                if focus.app else SpanResult("aborted"))
    if not _kde_focus(focus, time.monotonic()):
        return SpanResult("aborted")
    try:
        context = a11y.query_shell_context()
    except Exception:  # noqa: BLE001 — неизвестный контекст не разрешает попытку
        return SpanResult("aborted")
    if context != a11y.ShellContext():
        return SpanResult("aborted")
    connection = None
    attempted = False

    def begin():
        nonlocal attempted
        result = commit()
        if result is False:
            return False
        attempted = True
        return result

    try:
        connection = a11y._new_a11y_connection()
        if connection is None:
            return SpanResult("failed")
        tree = a11y._DbusTree(connection)
        check = _field_guard(tree, focus, context, stopped)
        state = check()
        if state == _UNSUPPORTED:
            # Роль/компонент не поддерживается, но живой фокус уже доказан:
            # никакой подготовки и записей не было, можно вернуться к клавишам.
            return None
        if state != _OK:
            return SpanResult("aborted")
        anchor = _prepare_anchor(tree, focus, source, stopped)
        if anchor is None:
            return SpanResult("aborted")
        with _text_changes(connection, focus.field) as events:
            return _replace_checked(
                tree, focus, source, target, begin, stopped, events,
                lambda: check() == _OK, anchor=anchor)
    except Exception:  # noqa: BLE001 — metadata and transport errors must not expose text
        return SpanResult("failed", attempted)
    finally:
        if connection is not None:
            try:
                connection.close_sync(None)
            except Exception:  # noqa: BLE001 — never turn teardown into a keyboard fallback
                pass


def try_replace_auto(focus, source, target, commit, stopped) -> SpanResult | None:
    """Выбрать нативный обработчик LibreOffice по источнику контекста фокуса."""
    if not isinstance(focus, a11y.FocusSnapshot):
        return SpanResult("aborted")
    if focus.app_ids:
        return try_replace(focus, source, target, commit, stopped)
    return try_replace_kde(focus, source, target, commit, stopped)


@contextmanager
def _text_changes(connection, node):
    if not _kde_field(node) or not node[0].startswith(":"):
        raise ValueError("требуется уникальный провайдер поля AT-SPI")
    from gi.repository import Gio, GLib

    events = []
    subscription = None
    registered = False
    registry = "org.a11y.atspi.Registry"
    event_name = "object:text-changed"

    def changed(_connection, _sender, _path, _interface, _member, params, _data):
        if len(events) > 64:
            return
        try:
            kind = params.get_child_value(0)
            start = params.get_child_value(1)
            length = params.get_child_value(2)
            if (kind.get_type_string() != "s" or start.get_type_string() != "i"
                    or length.get_type_string() != "i"):
                raise ValueError
            category = kind.get_string()
            if category not in {"insert", "delete"}:
                raise ValueError
            events.append((category, start.get_int32(), length.get_int32()))
        except Exception:  # noqa: BLE001 — payload beyond the three numeric/category fields is private
            events.append(("invalid", -1, -1))

    try:
        subscription = connection.signal_subscribe(
            node[0], "org.a11y.atspi.Event.Object", "TextChanged", node[1], None,
            Gio.DBusSignalFlags.NONE, changed, None)
        connection.call_sync(registry, "/org/a11y/atspi/registry", registry, "RegisterEvent",
                             GLib.Variant("(sass)", (event_name, [], node[0])),
                             GLib.VariantType("()"), Gio.DBusCallFlags.NONE, 1500, None)
        registered = True
        yield events
    finally:
        if subscription is not None:
            connection.signal_unsubscribe(subscription)
        if registered:
            try:
                connection.call_sync(registry, "/org/a11y/atspi/registry", registry,
                                     "DeregisterEvent",
                                     GLib.Variant("(ss)", (event_name, node[0])),
                                     GLib.VariantType("()"), Gio.DBusCallFlags.NONE, 400, None)
            except Exception:  # noqa: BLE001 — connection ownership also clears registrations
                pass

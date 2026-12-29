"""Тесты постоянного AT-SPI worker (#58)."""

import sys
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from tests.fakes import RU, US, FakeBackend, RecordingTypist, keys_for_text, make_keymap
from tests.test_focus import DictTree
from wayswitch import a11y, editable
from wayswitch.actuator import (
    ABORTED,
    UNCERTAIN,
    Backspace,
    Plan,
    SwitchLayout,
    Type,
    execute,
    plan_fix,
)
from wayswitch.atspi_worker import (
    AtspiWorker,
    CancelToken,
    _default_main_invoke,
    is_bus_closed_error,
)
from wayswitch.config import Config
from wayswitch.controller import Controller
from wayswitch.detector import Detector, LanguageModel

FIELD = (":1.9", "/field")


def test_default_main_invoke_queues_callback_without_worker_thread_fallback(monkeypatch):
    pending, calls = [], []
    glib = SimpleNamespace(idle_add=pending.append)
    repository = SimpleNamespace(GLib=glib)
    monkeypatch.setitem(sys.modules, "gi", SimpleNamespace(repository=repository))
    monkeypatch.setitem(sys.modules, "gi.repository", repository)
    _default_main_invoke(lambda: calls.append(threading.get_ident()))
    assert calls == []
    assert len(pending) == 1
    assert pending.pop()() is False
    assert calls == [threading.get_ident()]


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("phase", ["before-insert", "toolkit", "before-delete"])
def test_dbus_tree_checks_token_at_each_write_after_insert_metadata(phase, expired):
    now = [1.0]
    token = CancelToken(1, 0, 2.0, clock=lambda: now[0])
    writes = []

    def cancel():
        if expired:
            now[0] = 2.0
        else:
            token.cancel()

    def call_sync(_bus, _path, _iface, method, *_args):
        if method == "GetApplication":
            reply = (FIELD,)
        elif method == "Get":
            if phase == "toolkit":
                cancel()
            reply = ("gtk",)
        else:
            writes.append(method)
            reply = (True,)
        return SimpleNamespace(unpack=lambda: reply)

    tree = a11y._DbusTree.__new__(a11y._DbusTree)
    tree._conn = SimpleNamespace(call_sync=call_sync)
    tree._Gio = SimpleNamespace(DBusCallFlags=SimpleNamespace(NONE=0))
    tree._GLib = SimpleNamespace(
        Variant=lambda _sig, value: value, VariantType=lambda sig: sig, Error=RuntimeError)
    tree._before_write = token.begin_write
    if phase == "before-insert":
        cancel()
    inserted = tree.insert_text(FIELD, 0, "привет")
    if phase == "before-delete":
        assert inserted is True
        cancel()
        assert tree.delete_text(FIELD, 6, 12) is None
        assert writes == ["InsertText"]
        assert token.in_write is True
    else:
        assert inserted is None
        assert writes == []
        assert token.in_write is False


def _fake_conn():
    return SimpleNamespace(is_closed=lambda: False, close_sync=lambda _c: None)


class WorkerTree(DictTree):
    def __init__(self, events):
        super().__init__({
            a11y.ROOT: {"kids": []},
            FIELD: {
                "role": 73,
                "state": (a11y.FOCUSED, a11y.EDITABLE),
                "interfaces": (a11y.TEXT, editable.EDITABLE),
                "input_type": "text",
                "caret": 11,
                "app_name": "soffice",
                "pid": 123,
            },
        })
        self.events = events
        self.text = "Test ghbdtn"
        self.position = len(self.text)
        self.selections = 0
        self.bounds = (5, 11)
        self.writes = []
        self.threads = []
        self.on_insert = None
        self.on_delete = None

    def app_of(self, node):
        self.threads.append(threading.get_ident())
        return self.nodes[node].get("app_name")

    def pid(self, node):
        return self.nodes[node].get("pid")

    def character_count(self, node):
        return len(self.text)

    def caret(self, node):
        return self.position

    def selection_count(self, node):
        return self.selections

    def selection_range(self, node):
        return self.bounds

    def text_range(self, node, start, end):
        self.reads.append((node, start, end))
        return self.text[start:end]

    def insert_text(self, node, start, value):
        if not self._before_write():
            return None
        self.threads.append(threading.get_ident())
        self.writes.append(("insert", start, value))
        if self.on_insert is not None:
            return self.on_insert(start, value)
        self.text = self.text[:start] + value + self.text[start:]
        self.position += len(value)
        self.events.append(("insert", start, len(value)))
        return True

    def delete_text(self, node, start, end):
        if not self._before_write():
            return None
        self.writes.append(("delete", start, end))
        if self.on_delete is not None:
            return self.on_delete(start, end)
        self.text = self.text[:start] + self.text[end:]
        self.position -= end - start
        self.events.append(("delete", start, end - start))
        return True


def make_focus(generation=1, app="soffice", app_ids=("libreoffice-writer",)):
    return a11y.FocusSnapshot(
        app, False, time.monotonic(), app_ids, FIELD,
        window="doc — LibreOffice Writer", generation=generation,
    )


@pytest.mark.parametrize("app,ident,interfaces,deferred,cancel,role", [
    ("Google Chrome", "google-chrome", (a11y.TEXT,), False, False, 61),
    ("Google Chrome", "google-chrome", (a11y.TEXT,), True, False, 61),
    ("Google Chrome", "google-chrome", (a11y.TEXT,), True, True, 61),
    ("Firefox", "firefox", (a11y.TEXT, editable.EDITABLE), False, False, 61),
    ("Firefox", "firefox", (a11y.TEXT, editable.EDITABLE), True, False, 61),
    ("Firefox", "firefox", (a11y.TEXT, editable.EDITABLE), True, True, 61),
    ("Firefox", "firefox-beta", (a11y.TEXT, editable.EDITABLE), True, False, 61),
    ("Firefox", "org.mozilla.firefox", (a11y.TEXT, editable.EDITABLE), True, False, 61),
    ("Firefox", "org.mozilla.firefox.desktop", (a11y.TEXT, editable.EDITABLE), True, True, 61),
    ("Brave Browser", "brave-browser", (a11y.TEXT,), True, False, 61),
    ("Brave Browser", "brave-browser", (a11y.TEXT,), True, False, 79),
    ("Brave Browser", "brave-browser.desktop", (a11y.TEXT,), True, True, 61),
    ("Firefox", "org.mozilla.firefox", (a11y.TEXT, editable.EDITABLE), True, False, 11),
    ("Firefox", "org.mozilla.firefox", (a11y.TEXT, editable.EDITABLE), True, False, 73),
    ("Brave Browser", "brave-browser", (a11y.TEXT, editable.EDITABLE), True, False, 73),
    ("Brave Browser", "brave-browser", (a11y.TEXT, editable.EDITABLE), True, True, 73),
])
def test_worker_shell_replace_is_opt_in_and_cancellable(
        monkeypatch, app, ident, interfaces, deferred, cancel, role):
    tree = WorkerTree([])
    tree.nodes[FIELD].update(role=role, app_name=app, interfaces=interfaces)
    focus = make_focus(app=app, app_ids=(ident,))
    if role == 73:
        owner = (FIELD[0], "/editor")
        focus = focus._replace(focus_owner=owner)
        tree.nodes[owner] = dict(tree.nodes[FIELD])
        tree.nodes[FIELD].update(state=(a11y.EDITABLE,))
        monkeypatch.setattr(a11y, "_caret_field", lambda *_: (FIELD, False))
    url_bar = role == 79 and ident == "brave-browser"
    context = a11y.ShellContext(focus.app_ids, ime_focus=True, pid=123,
                                purpose=5 if url_bar else 0)
    monkeypatch.setattr(a11y, "_same_application", lambda a, b: a == b)
    writes = []

    class Stopped:
        def __call__(self):
            return False

        def focus_snapshot(self):
            return focus._replace(taken_at=time.monotonic())

        def append_count(self):
            return 0

        def defer_layout(self):
            return RU

    def prepare(*_args):
        if cancel:
            worker.cancel(worker._active_item.request.op_id)
        return 1

    def commit(ticket, group):
        assert worker._active_item.token.in_write
        writes.append((ticket, group))
        tree.text = "Test привет"
        return True

    @contextmanager
    def changes(*_args):
        yield []

    worker = AtspiWorker(
        connection_factory=_fake_conn, tree_factory=lambda _conn: tree,
        changes_factory=changes, context_provider=lambda: context,
        main_invoke=lambda fn: fn(),
        shell_backend=SimpleNamespace(prepare_replacement=prepare, commit_replacement=commit))
    try:
        replace = worker.replace_deferred_field if deferred else worker.replace_span
        result = replace(focus, "ghbdtn", "привет", lambda: True, Stopped())
        if url_bar:
            assert result is None and not writes and not tree.writes
            return
        assert result == (None if not deferred else editable.SpanResult(
            "aborted" if cancel else "done", not cancel))
        assert tree.writes == []
        assert writes == ([(1, RU)] if deferred and not cancel else [])
    finally:
        worker.close(timeout=1)


@pytest.mark.parametrize("component", ["writer", "calc"])
@pytest.mark.parametrize("suffix,target", [("", "привет "), ("vb", "привет ми")])
def test_deferred_libreoffice_word_uses_native_adapter(component, suffix, target):
    events, pending = [], []
    tree = WorkerTree(events)
    source = "ghbdtn " + suffix
    tree.text = "Test " + source
    tree.position = len(tree.text)
    app_ids = (f"libreoffice-{component}",)

    def snapshot():
        return make_focus(app_ids=app_ids)._replace(
            window=f"doc — LibreOffice {component.title()}")

    @contextmanager
    def changes(_conn, _field):
        yield events

    context = a11y.ShellContext(app_ids, ime_focus=True, pid=123)
    worker = AtspiWorker(
        connection_factory=_fake_conn, tree_factory=lambda _conn: tree,
        changes_factory=changes, context_provider=lambda: context,
        main_invoke=lambda fn: fn())
    km = make_keymap()
    det = Detector(km, {
        "ru": LanguageModel.from_words(
            "ru", [("привет", 900.0)], "абвгдеёжзийклмнопрстуфхцчшщъыьэюя"),
        "en": LanguageModel.from_words(
            "en", [("hello", 900.0)], "abcdefghijklmnopqrstuvwxyz"),
    })
    cfg = Config()
    cfg.general.early_switch = False
    cfg.general.skip_password_fields = True
    typist = RecordingTypist()
    ctrl = Controller(
        cfg, km, det, FakeBackend(current=US), typist,
        probe=SimpleNamespace(snapshot=snapshot, poke=lambda: None),
        schedule=pending.append, native_replacer=worker.replace_span,
        deferred_native_replacer=worker.replace_deferred_field)
    try:
        for key in keys_for_text(km, source, US):
            ctrl.on_key(key.code, 1, 1)
            ctrl.on_key(key.code, 0, 1)
        while pending:
            pending.pop(0)()
        assert tree.text == "Test " + target
        assert [write[0] for write in tree.writes] == ["insert", "delete"]
        assert typist.taps() == []
        assert ctrl.stats["corrections"] == 1
    finally:
        worker.close(timeout=1.0)


@pytest.mark.parametrize("deferred", [False, True])
def test_worker_cancel_during_final_context_query_cannot_start_insert(deferred):
    events = []
    tree = WorkerTree(events)
    committed = [False]
    final_queries = [0]
    context = a11y.ShellContext(("libreoffice-writer",), ime_focus=True, pid=123)

    def get_context():
        if committed[0]:
            final_queries[0] += 1
            if final_queries[0] == 2:
                worker.cancel(worker._active_item.request.op_id)
        return context

    def commit():
        committed[0] = True
        return True

    @contextmanager
    def changes(_conn, _field):
        yield events

    worker = AtspiWorker(
        connection_factory=_fake_conn, tree_factory=lambda _conn: tree,
        changes_factory=changes, context_provider=get_context, main_invoke=lambda fn: fn())
    try:
        replace = worker.replace_deferred_field if deferred else worker.replace_span
        result = replace(make_focus(), "ghbdtn", "привет", commit, lambda: False)
        assert result == editable.SpanResult(ABORTED)
        assert final_queries[0] == 2
        assert tree.writes == []
        assert worker.uncertain_active is False
    finally:
        worker.close(timeout=1.0)


def test_worker_reuses_single_connection_in_owner_thread_and_skips_bfs(monkeypatch):
    def forbidden_bfs(*_args, **_kwargs):
        raise AssertionError("direct selection check must not run full find_focus BFS")

    monkeypatch.setattr(a11y, "find_focus", forbidden_bfs)
    events = []
    tree = WorkerTree(events)
    tree.selections = 1
    tree.nodes[FIELD]["role"] = 61
    conns, conn_threads, closed = [], [], []

    def make_conn():
        conn_threads.append(threading.get_ident())
        conn = SimpleNamespace(
            is_closed=lambda: False,
            close_sync=lambda _c: closed.append(threading.get_ident()),
        )
        conns.append(conn)
        return conn

    @contextmanager
    def changes(_conn, _field):
        yield events

    ctx = a11y.ShellContext(("libreoffice-writer",), ime_focus=True, pid=123)
    worker = AtspiWorker(
        connection_factory=make_conn,
        tree_factory=lambda _c: tree,
        changes_factory=changes,
        context_provider=lambda: ctx,
        main_invoke=lambda fn: fn(),
    )
    try:
        focus = make_focus(generation=1)
        assert worker.read_selection(focus, lambda: True, 300) == a11y.TextSelection(
            5, 11, "ghbdtn")
        assert worker.read_selection(focus, lambda: True, 300) == a11y.TextSelection(
            5, 11, "ghbdtn")

        tree.selections = 0
        tree.nodes[FIELD]["role"] = 73
        res = worker.replace_span(focus, "ghbdtn", "привет", lambda: True, lambda: False)
        assert res == editable.SpanResult("done", True)
        assert tree.text == "Test привет"

        assert len(conns) == 1
        assert conn_threads[0] != threading.get_ident()
        assert set(tree.threads) == {conn_threads[0]}
    finally:
        worker.close(timeout=1.0)
    assert closed == conn_threads


def test_worker_provider_service_unknown_does_not_drop_bus_connection():
    events = []
    tree = WorkerTree(events)
    tree.selections = 1
    conns = []

    def make_conn():
        conn = _fake_conn()
        conns.append(conn)
        return conn

    def broken_range(*_args):
        raise RuntimeError("GDBus.Error:org.freedesktop.DBus.Error.ServiceUnknown: node gone")

    orig_range = tree.selection_range
    tree.selection_range = broken_range
    ctx = a11y.ShellContext(("libreoffice-writer",), ime_focus=True, pid=123)
    worker = AtspiWorker(
        connection_factory=make_conn,
        tree_factory=lambda _c: tree,
        context_provider=lambda: ctx,
        main_invoke=lambda fn: fn(),
    )
    try:
        focus = make_focus()
        assert worker.read_selection(focus, lambda: True, 300) is None
        tree.selection_range = orig_range
        assert worker.read_selection(focus, lambda: True, 300) == a11y.TextSelection(
            5, 11, "ghbdtn")
        assert len(conns) == 1
        assert not is_bus_closed_error(RuntimeError("org.freedesktop.DBus.Error.ServiceUnknown"))
        assert is_bus_closed_error(RuntimeError("org.freedesktop.DBus.Error.Disconnected"))
    finally:
        worker.close(timeout=1.0)


def test_worker_reconnects_after_closed_bus_connection():
    events = []
    tree = WorkerTree(events)
    tree.selections = 1
    conns = []

    def make_conn():
        conn = SimpleNamespace(
            closed=False, is_closed=lambda: conn.closed, close_sync=lambda _c: None)
        conns.append(conn)
        return conn

    ctx = a11y.ShellContext(("libreoffice-writer",), ime_focus=True, pid=123)
    worker = AtspiWorker(
        connection_factory=make_conn,
        tree_factory=lambda _c: tree,
        context_provider=lambda: ctx,
        main_invoke=lambda fn: fn(),
    )
    try:
        focus = make_focus()
        assert worker.read_selection(focus, lambda: True, 300) == a11y.TextSelection(
            5, 11, "ghbdtn")
        conns[0].closed = True
        assert worker.read_selection(focus, lambda: True, 300) == a11y.TextSelection(
            5, 11, "ghbdtn")
        assert len(conns) == 2
    finally:
        worker.close(timeout=1.0)


def test_worker_stale_focused_state_without_matching_context_refuses_read(monkeypatch):
    def forbidden(*_a, **_kw):
        raise AssertionError("BFS forbidden")

    monkeypatch.setattr(a11y, "find_focus", forbidden)
    events = []
    tree = WorkerTree(events)
    tree.selections = 1
    ctx = a11y.ShellContext(("other.desktop",), pid=123)
    worker = AtspiWorker(
        connection_factory=_fake_conn,
        tree_factory=lambda _c: tree,
        context_provider=lambda: ctx,
        main_invoke=lambda fn: fn(),
    )
    try:
        assert worker.read_selection(make_focus(), lambda: True, 300) is None
        assert tree.reads == []
    finally:
        worker.close(timeout=1.0)


def test_worker_callbacks_run_on_main_invoke_and_cancelled_before_write_never_writes():
    events = []
    tree = WorkerTree(events)
    main_calls = []

    def main_invoke(fn):
        main_calls.append(threading.get_ident())
        fn()

    @contextmanager
    def changes(_conn, _field):
        yield events

    gate = threading.Event()

    def slow_commit():
        gate.wait(timeout=1.0)
        return True

    worker = AtspiWorker(
        connection_factory=_fake_conn,
        tree_factory=lambda _c: tree,
        changes_factory=changes,
        context_provider=lambda: a11y.ShellContext(
            ("libreoffice-writer",), ime_focus=True, pid=123),
        main_invoke=main_invoke,
    )
    try:
        res = worker.replace_span(
            make_focus(), "ghbdtn", "привет", slow_commit, lambda: False, timeout=0.06
        )
        assert res == editable.SpanResult(ABORTED)
        gate.set()
        time.sleep(0.05)
        assert tree.writes == []
        assert main_calls
    finally:
        gate.set()
        worker.close(timeout=1.0)


def test_worker_inflight_write_timeout_returns_uncertain_blocks_fallback_and_new_ops():
    events = []
    tree = WorkerTree(events)
    in_insert = threading.Event()
    release_insert = threading.Event()

    def blocking_insert(start, value):
        in_insert.set()
        release_insert.wait(timeout=1.0)
        return True

    tree.on_insert = blocking_insert

    @contextmanager
    def changes(_conn, _field):
        yield events

    worker = AtspiWorker(
        connection_factory=_fake_conn,
        tree_factory=lambda _c: tree,
        changes_factory=changes,
        context_provider=lambda: a11y.ShellContext(
            ("libreoffice-writer",), ime_focus=True, pid=123),
        main_invoke=lambda fn: fn(),
    )
    try:
        focus = make_focus(generation=7)
        plan = Plan([SwitchLayout(RU), Backspace(6), Type("привет", [])],
                    source_text="ghbdtn", focus=focus)
        typist, backend = RecordingTypist(), FakeBackend(current=US)
        result = execute(
            plan, typist, backend, restore_group=US,
            native_replacer=lambda *a: worker.replace_span(*a, timeout=0.08),
        )
        assert in_insert.is_set()
        assert result == UNCERTAIN
        assert typist.taps() == []
        assert worker.uncertain_active is True
        blocked = worker.replace_span(
            focus, "ghbdtn", "привет", lambda: True, lambda: False)
        assert blocked == editable.SpanResult(ABORTED)

        release_insert.set()
        time.sleep(0.05)
        tree.on_insert = None
        next_focus = make_focus(generation=8)
        done = worker.replace_span(
            next_focus, "ghbdtn", "привет", lambda: True, lambda: False)
        assert done == editable.SpanResult("done", True)
    finally:
        release_insert.set()
        worker.close(timeout=1.0)


def test_worker_queue_limit_and_cancel_removes_pending():
    token = CancelToken(1, 0, time.monotonic() + 1.0)
    assert token.cancel("test") is True
    assert token.begin_write() is False

    events = []
    tree = WorkerTree(events)
    gate = threading.Event()

    def slow_range(*_args):
        gate.wait(timeout=1.0)
        return (5, 11)

    tree.selections = 1
    tree.selection_range = slow_range
    worker = AtspiWorker(
        connection_factory=_fake_conn,
        tree_factory=lambda _c: tree,
        context_provider=lambda: a11y.ShellContext(
            ("libreoffice-writer",), ime_focus=True, pid=123),
        main_invoke=lambda fn: fn(),
        max_queue=1,
    )
    try:
        focus = make_focus()
        results = []
        t1 = threading.Thread(
            target=lambda: results.append(worker.read_selection(focus, lambda: True, 300)))
        t1.start()
        time.sleep(0.03)
        t2 = threading.Thread(
            target=lambda: results.append(worker.read_selection(focus, lambda: True, 300)))
        t2.start()
        time.sleep(0.03)
        assert worker.read_selection(focus, lambda: True, 300) is None
        gate.set()
        t1.join(timeout=1.0)
        t2.join(timeout=1.0)
    finally:
        gate.set()
        worker.close(timeout=1.0)


def test_controller_uses_injected_selection_reader_and_blocks_uncertain_generation():
    km = make_keymap()
    det = Detector(km, {
        "ru": LanguageModel.from_words(
            "ru", [("привет", 900.0)], "абвгдеёжзийклмнопрстуфхцчшщъыьэюя"),
        "en": LanguageModel.from_words(
            "en", [("hello", 900.0)], "abcdefghijklmnopqrstuvwxyz"),
    })
    snap = make_focus(generation=3)
    probe = SimpleNamespace(snapshot=lambda: snap, poke=lambda: None)
    reads = []
    ctrl = Controller(
        Config(), km, det, FakeBackend(current=US), RecordingTypist(),
        probe=probe,
        selection_reader=lambda exp, _v, _l: (
            reads.append(exp) or a11y.TextSelection(0, 6, "ghbdtn")),
    )
    assert ctrl.fix_selection() is True
    assert len(reads) == 2


def test_worker_main_pump_prevents_deadlock_and_insert_failure_returns_uncertain():
    events = []
    tree = WorkerTree(events)
    tree.on_insert = lambda *_a: False
    pending_main = []

    @contextmanager
    def changes(_conn, _field):
        yield events

    def pump():
        while pending_main:
            pending_main.pop(0)()

    worker = AtspiWorker(
        connection_factory=_fake_conn,
        tree_factory=lambda _c: tree,
        changes_factory=changes,
        context_provider=lambda: a11y.ShellContext(
            ("libreoffice-writer",), ime_focus=True, pid=123),
        main_invoke=pending_main.append,
        main_pump=pump,
    )
    try:
        res = worker.replace_span(
            make_focus(generation=9), "ghbdtn", "привет", lambda: True, lambda: False)
        assert res == editable.SpanResult(UNCERTAIN, True)
        assert worker.uncertain_active is True
    finally:
        worker.close(timeout=1.0)


def test_repeated_main_checks_finish_within_request_deadline(monkeypatch):
    pending, calls = [], []
    main_thread = threading.get_ident()

    def read(_tree, _focus, valid, _limit, **_kwargs):
        for _ in range(500):
            if not valid():
                return None
        return a11y.TextSelection(0, 6, "ghbdtn")

    def valid():
        calls.append(threading.get_ident())
        return True

    def pump():
        while pending:
            pending.pop(0)()

    monkeypatch.setattr(a11y, "_read_selection", read)
    worker = AtspiWorker(
        connection_factory=_fake_conn,
        tree_factory=lambda _conn: SimpleNamespace(),
        main_invoke=pending.append,
        main_pump=pump,
    )
    try:
        assert worker.read_selection(make_focus(), valid, 300) == a11y.TextSelection(
            0, 6, "ghbdtn")
        assert calls == [main_thread] * 501
    finally:
        worker.close(timeout=1.0)

@pytest.mark.parametrize("app", ["Firefox", "Firefox ESR", "firefox-esr"])
@pytest.mark.parametrize("text, safe", [
    ("Test ghbdtn", True),
    ("Test ghghbdtn", False),
    ("Test wrong!", False),
])
@pytest.mark.parametrize("role", [79, 11])
def test_kde_firefox_declines_native_write_before_using_keys(app, text, safe, role):
    events = []
    tree = WorkerTree(events)
    tree.nodes[FIELD].update(role=role, app_name=app)
    tree.on_insert = lambda *_: True  # Firefox can acknowledge an unchanged field.
    tree.text = text
    tree.position = len(text)
    focus = make_focus(app=app, app_ids=())

    class Stopped:
        def __call__(self):
            return False

        def append_count(self):
            return 0

        def focus_snapshot(self):
            return focus._replace(taken_at=time.monotonic())

    @contextmanager
    def changes(_conn, _field):
        yield events

    worker = AtspiWorker(connection_factory=_fake_conn, tree_factory=lambda _conn: tree,
                         changes_factory=changes, context_provider=a11y.ShellContext,
                         main_invoke=lambda fn: fn(), kde=True)
    try:
        result = worker.replace_span(focus, "ghbdtn", "привет", lambda: True, Stopped())
        assert result == (None if safe else editable.SpanResult(ABORTED))
        assert tree.writes == []
        assert not worker.uncertain_active
    finally:
        worker.close(timeout=1)


def test_kde_firefox_cannot_switch_to_keys_with_unconfirmed_field():
    worker = AtspiWorker(kde=True, start=False)
    focus = make_focus(app="Firefox", app_ids=())._replace(field=None)
    assert worker.replace_span(focus, "ghbdtn", "привет", lambda: True, lambda: False) == (
        editable.SpanResult(ABORTED))


@pytest.mark.parametrize(("source", "target", "deferred_span"), [
    ("ghbdtn", "привет", False),
    ("ghbdtn vbh ", "привет мир ", True),
])
def test_kde_firefox_rechecks_text_after_switch_before_first_backspace(
        source, target, deferred_span):
    tree = WorkerTree([])
    tree.nodes[FIELD].update(role=79, app_name="Firefox")
    tree.text = source
    tree.position = len(source)
    focus = make_focus(app="Firefox", app_ids=())
    typist = RecordingTypist()

    class SwitchingBackend(FakeBackend):
        def set(self, index):
            super().set(index)
            if index == RU:
                tree.text = "guard"
                tree.position = len(tree.text)

    backend = SwitchingBackend(current=US)
    plan = plan_fix(len(source), target, RU, make_keymap(), False)
    plan.focus = focus
    plan.source_text = source
    plan.require_verified = plan.allow_guarded_keys = deferred_span
    worker = AtspiWorker(connection_factory=_fake_conn, tree_factory=lambda _conn: tree,
                         context_provider=a11y.ShellContext, main_invoke=lambda fn: fn(), kde=True)
    try:
        result = execute(
            plan, typist, backend, restore_group=US, native_replacer=worker.replace_span,
            native_append=lambda: 0, native_focus=lambda: focus._replace(taken_at=time.monotonic()))
        assert result == ABORTED
        assert typist.taps() == [] and not tree.writes
        assert backend.set_calls == [RU, US]
        assert backend.current() == US
    finally:
        worker.close(timeout=1)


def test_worker_plain_field_not_supported_insert_is_not_uncertain():
    events = []
    tree = WorkerTree(events)
    tree.nodes[FIELD].update(role=79, app_name="opencode")
    focus = make_focus(app="opencode", app_ids=())._replace(window="OpenCode")
    written = []

    def insert_not_supported(node, start, value):
        written.append((node, start, value))
        return a11y.NOT_SUPPORTED

    tree.insert_text = insert_not_supported
    physical = [0]

    class Stopped:
        def __call__(self):
            return False

        def focus_snapshot(self):
            return focus._replace(taken_at=time.monotonic())

        def append_count(self):
            return physical[0]

        def prepare(self, **_kwargs):
            return True

        def use_fast_switch(self):
            pass

        def reserve_anchor(self):
            return True

    @contextmanager
    def changes(_conn, _field):
        yield events

    worker = AtspiWorker(
        connection_factory=_fake_conn, tree_factory=lambda _conn: tree,
        changes_factory=changes, context_provider=lambda: a11y.ShellContext(),
        main_invoke=lambda fn: fn(),
    )
    try:
        result = worker.replace_span(focus, "ghbdtn", "привет", lambda: True, Stopped())
        assert result == editable.SpanResult(editable.UNSUPPORTED, False)
        assert written == [(FIELD, 5, "привет")]
        assert tree.text == "Test ghbdtn"
        assert worker.uncertain_active is False
    finally:
        worker.close(timeout=1.0)


@pytest.mark.parametrize("app_ids", [(), ("ordinary-editor",)])
@pytest.mark.parametrize("cancel", [False, True])
def test_worker_plain_field_preserves_append_or_cancels_in_owner_thread(app_ids, cancel):
    events = []
    tree = WorkerTree(events)
    tree.nodes[FIELD].update(role=79, app_name="ordinary-editor")
    focus = make_focus(app="ordinary-editor", app_ids=app_ids)._replace(window="Document")
    physical = [0]
    appended = []
    owner = []
    read = tree.text_range

    class Stopped:
        reserved = False

        def __call__(self):
            return False

        def append_count(self):
            return physical[0]

        def focus_snapshot(self):
            return focus._replace(taken_at=time.monotonic())

        def prepare(self, **_kwargs):
            return True

        def use_fast_switch(self):
            pass

        def reserve_anchor(self):
            self.reserved = True
            return True

    stopped = Stopped()

    def text_range(node, start, end):
        text = read(node, start, end)
        if stopped.reserved and not tree.writes and not appended:
            if cancel:
                worker.cancel(worker._active_item.request.op_id)
            else:
                tree.text += "X"
                tree.position += 1
                physical[0] += 1
            appended.append(True)
        return text

    tree.text_range = text_range

    @contextmanager
    def changes(_conn, _field):
        yield events

    def connection():
        owner.append(threading.get_ident())
        return _fake_conn()

    context = a11y.ShellContext(app_ids, ime_focus=bool(app_ids), pid=123 if app_ids else 0)
    worker = AtspiWorker(connection_factory=connection, tree_factory=lambda _conn: tree,
                         changes_factory=changes, context_provider=lambda: context,
                         main_invoke=lambda fn: fn())
    try:
        result = worker.replace_span(focus, "ghbdtn", "привет", lambda: True, stopped)
        if cancel:
            assert result == editable.SpanResult("aborted")
            assert tree.text == "Test ghbdtn" and tree.writes == []
        else:
            assert result == editable.SpanResult("done", True)
            assert tree.text == "Test приветX"
        assert len(owner) == 1 and owner[0] != threading.get_ident()
        assert set(tree.threads) == set(owner)
    finally:
        worker.close(timeout=1)


@pytest.mark.parametrize("change", [None, "focus", "caret", "password", "selection"])
def test_kde_firefox_verifies_nested_caret_before_keyboard_replacement(change):
    tree = WorkerTree([])
    owner = (FIELD[0], "/editor")
    tree.nodes.update({
        a11y.ROOT: {"kids": ["app"]},
        "app": {"name": "Firefox", "kids": ["window"]},
        "window": {"state": (a11y.ACTIVE,), "kids": [owner]},
        owner: {"role": 79, "state": (a11y.FOCUSED, a11y.EDITABLE),
                "interfaces": (a11y.TEXT, a11y.HYPERTEXT), "links": ["link"]},
        "link": {"range": (0, 1), "object": FIELD},
    })
    tree.nodes[FIELD].update(state=(a11y.EDITABLE,), app_name="Firefox")
    tree.caret = lambda node: 0 if node == owner else len(tree.text)
    focus = a11y.find_focus(tree, a11y.ROOT)
    assert focus.field == FIELD
    def stopped():
        return False

    stopped.focus_snapshot = lambda: focus._replace(taken_at=time.monotonic())

    def read(node, start, end):
        if change == "focus":
            tree.nodes[owner]["state"] = (a11y.EDITABLE,)
        elif change == "caret":
            tree.nodes["link"]["range"] = (1, 2)
        elif change == "password":
            tree.nodes[owner]["input_type"] = "password"
        elif change == "selection":
            tree.selection_count = lambda node: int(node == owner)
        return tree.text[start:end]

    tree.text_range = read
    assert editable._keyboard_source_matches(
        tree, focus, "ghbdtn", stopped, a11y.ShellContext) is (change is None)

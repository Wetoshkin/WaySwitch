from types import SimpleNamespace

import pytest

from wayswitch.backends.gnome_shell import GnomeShellBackend


@pytest.mark.parametrize("failure", ["ok", "owner", "timeout", "focus", "begin", "late"])
def test_ack_activates_once_and_never_retries(monkeypatch, failure):
    calls = []
    backend = object.__new__(GnomeShellBackend)
    backend._current = 0
    backend._settle = 0
    backend._ack_owner = ":1.2"
    backend._ack = True
    backend._GLib = SimpleNamespace(Variant=lambda sig, data: data)
    monkeypatch.setenv("WAYSWITCH_LAYOUT_ACK", "1")

    def call(method, args, flags, timeout, cancellable):
        calls.append((method, args))
        if (method, failure) in (("BeginLayout", "begin"), ("WaitLayout", "timeout")):
            raise TimeoutError
        return SimpleNamespace(unpack=lambda: (failure != "focus",))

    backend._proxy = SimpleNamespace(call_sync=call, get_name_owner=lambda: ":1.2")
    if failure == "begin":
        with pytest.raises(TimeoutError):
            backend.set(1)
    else:
        backend.set(1)
        assert backend.current() == 0
        if failure == "owner":
            backend._proxy.get_name_owner = lambda: ":1.3"
        if failure == "timeout":
            with pytest.raises(TimeoutError):
                backend.wait_applied(1, 0.5)
        else:
            assert backend.wait_applied(1, 0 if failure == "late" else 0.5) == (failure == "ok")
    assert calls[0] == ("BeginLayout", (1, 1))
    assert all(m in ("WaitLayout", "CancelLayout") and a == (1,) for m, a in calls[1:])
    assert backend._pending is None
    assert backend.current() == int(failure == "ok")

import sys
from types import SimpleNamespace

import pytest

from wayswitch import config, dbus_service, panel


def test_private_reload_needs_explicit_legacy(tmp_path):
    path = tmp_path / "config.toml"
    cfg = config.load(path)
    assert cfg.privacy.corrected_text == "detail_only"
    cfg.general.skip_password_fields = True
    config.save(cfg, path)
    assert config.load(path, keep_private=True) == cfg
    path.unlink()
    with pytest.raises(FileNotFoundError):
        config.load(path, keep_private=True)
    for data in ("", '[privacy]\ncorrected_text="typo"'):
        path.write_text(data)
        with pytest.raises(config.ConfigError):
            config.load(path, keep_private=True)
    for mode in ("detail_only", "legacy"):
        path.write_text(f'[privacy]\ncorrected_text="{mode}"')
        cfg = config.load(path, keep_private=True)
        assert cfg.privacy.corrected_text == mode
        config.save(cfg, path)
        assert config.load(path) == cfg


@pytest.mark.parametrize("marker", [""] + [f"[meta]\nschema={n}\n" for n in range(1, 6)])
def test_existing_config_without_privacy_keeps_legacy(tmp_path, marker):
    path = tmp_path / "config.toml"
    old = marker + "[general]\nearly_switch=false\n"
    path.write_text(old)
    cfg = config.load(path)
    assert cfg.privacy.corrected_text == "legacy"
    assert path.read_text() == old
    config.save(cfg, path)
    assert config.load(path) == cfg


def test_private_signals_are_addressed(monkeypatch):
    class Variant:
        def __init__(self, sig, args):
            self.args = args

        def unpack(self):
            return self.args

    monkeypatch.setitem(sys.modules, "gi.repository",
                        SimpleNamespace(GLib=SimpleNamespace(Variant=Variant)))
    cfg = config.Config()
    service = dbus_service.DaemonService(SimpleNamespace(config=cfg), None, None)
    signals = []
    service._conn = SimpleNamespace(emit_signal=lambda dest, path, iface, name, value:
                                    signals.append((dest, name, value.unpack())))
    replies = []
    invocation = SimpleNamespace(return_value=replies.append)

    def subscribe(sender, method="SubscribeCorrectedDetail"):
        service._on_call(service._conn, sender, None, None, method, None, invocation)

    data = ("before", "after", True)
    assert cfg.privacy.corrected_text == "detail_only"
    subscribe(":1.1")
    subscribe(":1.2")
    subscribe(":1.2", "UnsubscribeCorrectedDetail")
    service.emit_corrected(*data)
    assert signals == [(None, "CorrectedMetaV2", (True,)), (":1.1", "CorrectedDetail", data)]
    service._owner_changed(None, None, None, None, None, Variant("", (":1.1", ":1.1", "")))
    assert not service._subscribers
    for i in range(17):
        subscribe(f":2.{i}")
    assert replies[-1].unpack() == (False,)
    assert len(service._subscribers) == 16
    cfg.privacy.corrected_text = "legacy"
    signals.clear()
    service.emit_corrected(*data)
    assert signals == [(None, "Corrected", data)]


def test_private_waybar_hides_previous_preview():
    status = {"corrected_text": "detail_only"}
    view = panel.waybar_payload(status, panel.Flash("fixed", "before", "after"))
    assert "before" not in str(view) and "after" not in str(view)


def test_schema_5_preserves_snippets_and_delivery_mode(tmp_path):
    path = tmp_path / "config.toml"
    old = b"[meta]\nschema = 4\n[general]\nearly_switch = false\n"
    path.write_bytes(old)
    cfg = config.load(path)
    assert not cfg.general.snippets_enabled
    assert cfg.privacy.corrected_text == "legacy"
    cfg.general.snippets_enabled = True
    config.save(cfg, path)
    cfg = config.load(path)
    cfg.privacy.corrected_text = "detail_only"
    config.save(cfg, path)
    updated = config.load(path, keep_private=True)
    assert updated.general.snippets_enabled and not updated.general.early_switch
    assert updated.privacy.corrected_text == "detail_only"
    assert path.with_name("config.toml.before-schema-5").read_bytes() == old

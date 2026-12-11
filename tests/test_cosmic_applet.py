"""COSMIC panel prototype status payloads can be tested without GTK."""

import runpy
from pathlib import Path

import pytest

status_text = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "packaging/cosmic/wayswitch-cosmic-applet")
)["status_text"]


@pytest.mark.parametrize(
    ("status", "language", "expected"),
    [
        (None, "en", "Offline"),
        ({}, "en", "Unavailable"),
        ({"active": False, "paused": True}, "en", "Paused"),
        ({"active": True, "paused": True, "locked": True}, "en", "Locked"),
        ({"paused": True, "lock_confirmation_required": True}, "ru", "Подтвердите запуск"),
        ({"active": True, "layout": "ru"}, "en", "Active · RU"),
        ({"active": True, "layout": "latin"}, "ru", "Активен · EN"),
        ({"active": True, "layout": "untrusted"}, "en", "Active"),
    ],
)
def test_status_text(status, language, expected):
    assert status_text(status, language) == expected

"""COSMIC panel status and actions can be tested without GTK."""

import runpy
from pathlib import Path

import pytest

APPLET = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "packaging/cosmic/wayswitch-cosmic-applet")
)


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
    assert APPLET["status_text"](status, language) == expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (None, None),
        ({}, None),
        ({"paused": True}, None),
        ({"locked": True, "paused": True}, None),
        ({"locked": False, "paused": "true"}, None),
        ({"locked": False, "paused": False}, "Pause"),
        ({"locked": False, "paused": True, "lock_confirmation_required": True}, "Resume"),
        ({"locked": False, "paused": True}, "Resume"),
    ],
)
def test_correction_action_requires_known_unlocked_status(status, expected):
    assert APPLET["correction_action"](status) == expected

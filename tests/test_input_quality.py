"""Регрессии US/RU на поставляемых словарях и обычной чувствительности."""

import pytest

from tests.fakes import RU, US, keys_for_text, make_keymap
from wayswitch.detector import Detector, LanguageModel


@pytest.fixture(scope="module")
def detector():
    return Detector(make_keymap(), {lang: LanguageModel.load(lang) for lang in ("en", "ru")})


def decide(detector, text, group=US):
    return detector.decide(keys_for_text(detector.keymap, text, group), group, 1 - group)


@pytest.mark.parametrize("name", [
    "file.txt", "api.py", "index.html", "config.toml", "data.csv", "main.py",
    "hello.txt,", "report.pdf", "test.sh", "github.com", "docs/",
])
def test_filename_is_not_a_statistical_layout_match(detector, name):
    result = decide(detector, name)
    assert (result.action, result.target_text) == ("keep", name)


@pytest.mark.parametrize("text,expected", [("k.lb", "люди"), ("c.lf", "сюда")])
def test_dot_inside_known_word_is_still_a_letter(detector, text, expected):
    result = decide(detector, text)
    assert (result.action, result.target_text) == ("fix", expected)


@pytest.mark.parametrize("typed,expected", [
    ("ghbdtn,", "привет,"), ("Ghbdtn.", "Привет."), ("ghbdtn...", "привет..."),
    ("ghbdtn?", "привет,"), ("ghbdtn/", "привет."), ("[kt,", "хлеб"),
    ("uhb,", "гриб"), ("ltkf.", "делаю"), ("k.,k.", "люблю"), ("cj,frf", "собака"),
    ("k.,k.,", "люблю,"),
])
def test_layout_preserves_punctuation_but_prefers_complete_words(detector, typed, expected):
    result = decide(detector, typed)
    assert (result.action, result.target_text) == ("fix", expected)


def test_punctuation_respects_target_exception(detector):
    det = Detector(detector.keymap, detector.models, {"привет"})
    assert decide(det, "ghbdtn,").action == "keep"

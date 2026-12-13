"""Read-only acceptance cases for #68. No editor writes or Enter interception."""

import re

import pytest


def candidate(app, before, after, caret, word=None):
    if app != "mousepad" or caret != len(after):
        return None
    if word is None:
        if after != before + "\n":
            return None
        line = before.rsplit("\n", 1)[-1]
        match = re.fullmatch(r"([-*]|[1-9]\.) [^\W\d_]+(?: [^\W\d_]+)*", line)
        if not match:
            return None
        marker = match[1]
        return marker + " " if len(marker) == 1 else f"{int(marker[0]) + 1}. "
    if not word.isalpha() or not word.islower():
        return None
    boundary = re.fullmatch(r"([^\W\d_]{3,})([.?!]+) ", before)
    if not boundary or boundary[1].lower() in {"руб", "рис", "стр", "etc", "mrs"}:
        return None
    return word[0].upper() + word[1:]


@pytest.mark.parametrize("app,after,caret,expected", [
    ("mousepad", "- item\n", 7, "- "),
    ("geany", "- item\n", 7, None),
    ("konsole", "- item\n- item\n", 220, None),
    (None, "- item\n", 7, None),
    ("mousepad", "", 0, None),
    ("mousepad", "- item\n", 6, None),
    ("mousepad", "- item\n- ", 9, None),
])
def test_newline_evidence(app, after, caret, expected):
    assert candidate(app, "- item", after, caret) == expected


@pytest.mark.parametrize("line,expected", [
    ("* тест", "* "), ("1. word", "2. "), ("9. word", "10. "),
    ("1) word", None), ("  - nested", None), ("- ", None), ("- x=1", None),
])
def test_marker(line, expected):
    assert candidate("mousepad", line, line + "\n", len(line) + 1) == expected


@pytest.mark.parametrize("prefix,expected", [
    ("Стоп. ", "Привет"), ("Стоп! ", "Привет"), ("Стоп?! ", "Привет"),
    ("Стоп... ", "Привет"), ("Стоп? ", "Привет"), ("ул. ", None),
    ("руб. ", None), ("т. д. ", None), ("123. ", None), ("https://example.org. ", None),
    ("/home/path. ", None), ("cmd(); ", None),
])
def test_capitalization_of_layout_target(prefix, expected):
    assert candidate("mousepad", prefix, prefix, len(prefix), "привет") == expected

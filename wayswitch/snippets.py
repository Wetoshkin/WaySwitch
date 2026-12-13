"""Local, literal word expansions. No file access on the keyboard path."""

import tomllib
from dataclasses import dataclass


@dataclass(frozen=True)
class Snippet:
    text: str
    cursor: int | None
    match_case: bool

    def expand(self, typed):
        def convert(value):
            if self.match_case and typed.isupper():
                return value.upper()
            if self.match_case and typed[:1].isupper():
                return value[:1].upper() + value[1:]
            return value

        text = convert(self.text) + " "
        offset = len(text) if self.cursor is None else len(convert(self.text[:self.cursor]))
        return text, offset


def parse(text, match_case=True):
    if (not isinstance(text, str) or not text.isprintable()
            or type(match_case) is not bool):
        raise ValueError
    chars = []
    cursor = None
    it = iter(text)
    for ch in it:
        if ch == "|":
            if cursor is not None:
                raise ValueError
            cursor = len(chars)
            continue
        if ch == "\\":
            ch = next(it, None)
            if ch not in ("\\", "|"):
                raise ValueError
        chars.append(ch)
    if not 1 <= len(chars) <= 512:
        raise ValueError
    return Snippet("".join(chars), cursor, match_case)


def load(path):
    try:
        with path.open("rb") as stream:
            data = stream.read(65537)
    except FileNotFoundError:
        return {}
    if len(data) > 65536:
        raise ValueError
    config = tomllib.loads(data.decode("utf8"))
    rows = config.get("snippet", [])
    if config.keys() - {"snippet"} or not isinstance(rows, list) or len(rows) > 500:
        raise ValueError
    table = {}
    for row in rows:
        if not isinstance(row, dict) or row.keys() - {"trigger", "text", "match_case"}:
            raise ValueError
        trigger = row.get("trigger")
        if (not isinstance(trigger, str) or not 1 <= len(trigger) <= 64
                or not trigger.isprintable() or " " in trigger or trigger.casefold() in table):
            raise ValueError
        table[trigger.casefold()] = parse(row.get("text"), row.get("match_case", True))
    return table

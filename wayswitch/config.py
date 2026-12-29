"""Конфигурация демона: ~/.config/wayswitch/config.toml и список исключений.

Читаем через tomllib, пишем собственным минимальным сериализатором —
формат плоский (секция → ключ → скаляр), сторонняя библиотека не нужна.
"""

from __future__ import annotations

import os
import re
import tempfile
import tomllib
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import NamedTuple

from wayswitch.i18n import gettext as _
from wayswitch.keycodes import GESTURE_KEY_NAMES, KEY_NAMES

SENSITIVITY_NAMES = ("conservative", "normal", "aggressive")
MANUAL_MODES = ("double_shift", "tap_key", "pause_key", "none")
BACKEND_PREFS = ("auto", "shell", "kde", "ibus", "hotkey", "sway", "hyprland", "compositor",
                 "cosmic", "umbriel")
# Чем печатать символы при shell-бэкенде: клавишами расширения (keysym-ы, не
# зависят от раскладки) или сканерами через uinput (как настоящая клавиатура).
SHELL_TYPING = ("extension", "uinput")
PAUSE_HOTKEY_NAMES = ("pause", "scrolllock")


class ConfigError(ValueError):
    """Неверное значение в конфиге."""


class ConfigSchemaError(ConfigError):
    """Файл записан неизвестной или несовместимой версией WaySwitch."""


@dataclass
class General:
    auto_correct: bool = True
    sensitivity: str = "normal"
    snippets_enabled: bool = False
    short_words_fix: bool = False
    typo_fix: bool = False
    phrase_timeout_sec: float = 8.0
    undo_window_sec: float = 5.0
    # Пауза автоисправления после Backspace/стрелок/Delete и после ручной смены
    # раскладки, секунды. 0 — не замирать.
    edit_guard_sec: float = 1.0
    # «пирогб» → «пирог,»: последняя буква — знак из другой раскладки.
    punct_fix: bool = True
    # «чтото» → «что-то», «кембы» → «кем бы».
    particles_fix: bool = True
    # Защита требует распознаваемого поля, поэтому включается по желанию.
    skip_password_fields: bool = False
    # Короткий сигнал после автоисправления (как в Punto Switcher).
    sound_on_fix: bool = False
    # «сонатуБаха» → «сонату Баха»: потерянный пробел виден по регистру.
    split_words_fix: bool = True
    # Исправлять слово, законченное Tab или Enter. По умолчанию нет: в
    # терминале и IDE Tab выбирает автодополнение, и перепечатка после него
    # попадёт уже в другое место.
    fix_on_tab: bool = False
    fix_on_enter: bool = False
    # «ПРивет» → «Привет»: Shift отпущен на букву позже.
    two_capitals_fix: bool = True
    # «пРИВЕТ» → «Привет»: слово набрано с нечаянно включённым Caps Lock;
    # Caps Lock при этом выключается.
    caps_fix: bool = True
    # Переключать раскладку по началу слова («ghbd» → «прив»), не дожидаясь
    # пробела — если такого начала нет у слов текущего языка.
    early_switch: bool = True
    # Сколько раз нужно отменить исправление одного и того же слова, чтобы
    # WaySwitch его запомнил и больше не трогал. 1 — с первой отмены.
    learn_after_undos: int = 2
    # Положительное обучение только по явному выбору: 0 — выключено, 1..5 — порог.
    learn_after_converts: int = 0
    # Раз в сутки спрашивать GitHub о новой версии (только GUI, демон в сеть
    # не ходит). Отключается в Параметрах и на последнем шаге первого запуска.
    check_updates: bool = True


@dataclass
class Gesture:
    manual: str = "double_shift"
    # Клавиша для жеста manual = "tap_key": одиночный тап переворачивает
    # последнее слово (по умолчанию левый Ctrl, как в Punto Switcher).
    tap_key: str = "leftctrl"
    pause_hotkey: str = ""
    # Клавиша «Исправить выделенное» (одиночное нажатие); пусто — только
    # команда `wayswitch fix-selection` на системное сочетание.
    selection_key: str = ""
    # Транслитерация выделенного («Привет» ↔ «Privet») и число прописью
    # («125» → «сто двадцать пять») — свои клавиши, пусто — только команды
    # `wayswitch translit` и `wayswitch number-words`.
    translit_key: str = ""
    numbers_key: str = ""
    case_key: str = ""
    case_mode: str = "cycle"
    mixed_key: str = ""
    mixed_target: str = "current"


OLD_SETTLE_MS = 30  # умолчание до 2.0.0a2
# Маркер позволяет старым читателям отклонить будущий формат без перезаписи файла.
CONFIG_SCHEMA = 6
CASE_MODES = ("cycle", "sentence", "invert")
_SCHEMA_SECTION = "meta"
_SCHEMA_KEY = "schema"


@dataclass
class Typing:
    # Пауза после переключения раскладки, прежде чем печатать. Приложению нужно
    # время принять новый keymap: при 30 мс последняя клавиша серии (пробел
    # после исправленного слова) до поля не доходила - проверено на GNOME 51,
    # 120 мс дают стабильный результат.
    settle_ms: int = 120
    key_delay_ms: int = 0


@dataclass
class Backend:
    prefer: str = "auto"
    shell_typing: str = "extension"
    # labwc/Wayfire (Xfce, MATE, Budgie, LXQt): текущую раскладку ведём
    # счётчиком нажатий сочетания. Он ошибается при смене раскладки мышью,
    # поэтому автоисправление там включается только по желанию.
    track_hotkey: bool = False
    exclude_layers: str = ""


@dataclass
class Privacy:
    corrected_text: str = "detail_only"


@dataclass
class Config:
    general: General = field(default_factory=General)
    gesture: Gesture = field(default_factory=Gesture)
    typing: Typing = field(default_factory=Typing)
    backend: Backend = field(default_factory=Backend)
    privacy: Privacy = field(default_factory=Privacy)


_SECTIONS = {"general": General, "gesture": Gesture, "typing": Typing, "backend": Backend,
             "privacy": Privacy}


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "wayswitch"


def default_path() -> Path:
    return config_dir() / "config.toml"


def exceptions_path() -> Path:
    return config_dir() / "exceptions.txt"


def exceptions_masks_path() -> Path:
    return config_dir() / "exceptions_masks.txt"


def apps_path() -> Path:
    """Список исключённых приложений (по строке на приложение)."""
    return config_dir() / "apps.txt"


def load_apps(path: Path | None = None) -> list[str]:
    """Прочитать исключённые приложения; файла нет — пустой список."""
    path = path or apps_path()
    if not path.exists():
        return []
    # errors="replace": файл правят руками, и в cp1251 он не должен ронять демон.
    return [line.strip() for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


def save_apps(apps: list[str], path: Path | None = None) -> None:
    """Записать список приложений (по одному в строке, без дублей)."""
    path = path or apps_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    seen: list[str] = []
    for app in apps:
        name = app.strip()
        if name and name.lower() not in {s.lower() for s in seen}:
            seen.append(name)
    text = "\n".join(seen) + ("\n" if seen else "")
    path.write_text(text, encoding="utf-8")


def add_app(app: str, path: Path | None = None) -> bool:
    """Добавить приложение; False — уже было."""
    apps = load_apps(path)
    if any(app.strip().lower() == a.lower() for a in apps):
        return False
    apps.append(app.strip())
    save_apps(apps, path)
    return True


def remove_app(app: str, path: Path | None = None) -> bool:
    """Убрать приложение; False — такого не было."""
    apps = load_apps(path)
    left = [a for a in apps if a.lower() != app.strip().lower()]
    if len(left) == len(apps):
        return False
    save_apps(left, path)
    return True


def _section_from_dict(cls, data: dict):
    known = {f.name: f for f in fields(cls)}
    unknown = set(data) - set(known)
    if unknown:
        raise ConfigError(f"неизвестные ключи в [{cls.__name__.lower()}]: {sorted(unknown)}")
    kwargs = {}
    for name, f in known.items():
        if name not in data:
            continue
        value = data[name]
        expected = f.type if isinstance(f.type, type) else {"bool": bool, "str": str,
                                                              "int": int, "float": float}[f.type]
        if expected is float and isinstance(value, int) and not isinstance(value, bool):
            value = float(value)
        if expected is int and isinstance(value, bool):
            raise ConfigError(f"{name}: ожидалось число")
        if not isinstance(value, expected):
            raise ConfigError(f"{name}: ожидался тип {expected.__name__}")
        kwargs[name] = value
    return cls(**kwargs)


def is_layer_namespace(name: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", name) is not None


def excluded_layer_names(value: str) -> frozenset[str]:
    if not value:
        return frozenset()
    names = value.split(",")
    if (len(names) > 32 or not all(is_layer_namespace(name) for name in names)
            or len(set(names)) != len(names)):
        raise ConfigError("exclude_layers: имена слоёв через запятую, без пробелов и дублей")
    return frozenset(names)


def _validate(cfg: Config) -> None:
    if cfg.privacy.corrected_text not in ("legacy", "detail_only"):
        raise ConfigError("privacy.corrected_text: legacy, detail_only")
    g, ge, t, b = cfg.general, cfg.gesture, cfg.typing, cfg.backend
    if g.sensitivity not in SENSITIVITY_NAMES:
        raise ConfigError(f"sensitivity: допустимо {SENSITIVITY_NAMES}")
    if not 1.0 <= g.phrase_timeout_sec <= 300.0:
        raise ConfigError("phrase_timeout_sec: 1..300")
    if not 0.0 <= g.undo_window_sec <= 60.0:
        raise ConfigError("undo_window_sec: 0..60")
    if not 0.0 <= g.edit_guard_sec <= 10.0:
        raise ConfigError("edit_guard_sec: 0..10")
    if not 1 <= g.learn_after_undos <= 5:
        raise ConfigError("learn_after_undos: 1..5")
    if not 0 <= g.learn_after_converts <= 5:
        raise ConfigError("learn_after_converts: 0..5")
    if ge.manual not in MANUAL_MODES:
        raise ConfigError(f"manual: допустимо {MANUAL_MODES}")
    if ge.case_mode not in CASE_MODES:
        raise ConfigError(f"case_mode: допустимо {CASE_MODES}")
    if ge.mixed_target not in ("current", "ru", "en"):
        raise ConfigError("mixed_target: current, ru, en")
    if ge.tap_key.lower() not in GESTURE_KEY_NAMES:
        # Не только «неизвестная»: буква или цифра сломали бы жест — он бы
        # срабатывал на каждой набранной букве.
        raise ConfigError(
            f"tap_key: недопустимая клавиша жеста {ge.tap_key!r}, "
            f"можно: leftctrl, rightctrl, scrolllock, pause, f1…f12 и подобные")
    tap, pause = key_code(ge.tap_key), key_code(ge.pause_hotkey)
    for field_name in SELECTION_KEY_FIELDS:
        sel = getattr(ge, field_name).lower()
        if not sel:
            continue
        if sel not in GESTURE_KEY_NAMES:
            raise ConfigError(f"{field_name}: недопустимая клавиша {getattr(ge, field_name)!r}")
        conflict = selection_key_conflict(ge, sel, field=field_name)
        if conflict:
            raise ConfigError(f"{field_name}: {conflict}")
    if pause and ge.manual == "tap_key" and tap == pause:
        raise ConfigError("tap_key совпадает с клавишей паузы")
    if ge.pause_hotkey and ge.pause_hotkey.lower() not in KEY_NAMES:
        raise ConfigError(f"pause_hotkey: неизвестная клавиша {ge.pause_hotkey!r}")
    if pause and pause not in {key_code(name) for name in PAUSE_HOTKEY_NAMES}:
        raise ConfigError(_("pause_hotkey: allowed keys are pause and scrolllock (scroll_lock)"))
    if pause and ge.manual == "pause_key" and pause == key_code("pause"):
        raise ConfigError(_("pause_hotkey: Pause is already used by the manual gesture"))
    if not 0 <= t.settle_ms <= 2000:
        raise ConfigError("settle_ms: 0..2000")
    if not 0 <= t.key_delay_ms <= 100:
        raise ConfigError("key_delay_ms: 0..100")
    if b.prefer not in BACKEND_PREFS:
        raise ConfigError(f"prefer: допустимо {BACKEND_PREFS}")
    if b.shell_typing not in SHELL_TYPING:
        raise ConfigError(f"shell_typing: допустимо {SHELL_TYPING}")
    excluded_layer_names(b.exclude_layers)


# Клавиши действий над выделенным текстом и что они делают (для сообщений).
SELECTION_KEY_FIELDS = {"selection_key": "исправляет выделенный текст",
                        "translit_key": "делает транслитерацию",
                        "numbers_key": "пишет число прописью",
                        "case_key": "меняет регистр выделенного",
                        "mixed_key": "переводит выделенное в выбранную раскладку"}


def key_code(name: str) -> int | str | None:
    """Разрешить алиасы клавиши в код для сравнения назначений."""
    name = name.lower()
    return KEY_NAMES.get(name, name) if name else None


def selection_key_conflict(ge: Gesture, name: str, manual: str | None = None,
                           field: str = "selection_key") -> str | None:
    """С чем клавиша действия над выделенным столкнулась бы (или None).

    manual — жест, который собираются выбрать (по умолчанию текущий); field —
    какую из клавиш выделенного проверяем (с остальными она не должна
    совпадать). Общая проверка для конфига и окна «Параметры»: окно не должно
    принимать то, что конфиг потом откажется сохранить.
    """
    manual = manual or ge.manual

    if not name:
        return None
    name = key_code(name)
    for other, does in SELECTION_KEY_FIELDS.items():
        if other != field and name == key_code(getattr(ge, other)):
            return f"эта клавиша уже {does}"
    if manual == "tap_key" and name == key_code(ge.tap_key):
        return "эта клавиша уже исправляет последнее слово"
    if manual == "double_shift" and name in (key_code("leftshift"), key_code("rightshift")):
        return "Shift уже занят жестом «двойной Shift»"
    if manual == "pause_key" and name == key_code("pause"):
        return "Pause уже занята жестом «клавиша Pause»"
    if field != "pause_hotkey" and ge.pause_hotkey and name == key_code(ge.pause_hotkey):
        return "эта клавиша ставит WaySwitch на паузу"
    return None


def _schema_version(data: dict) -> int:
    """Версия формата: 0 — без маркера; старые схемы читаются, запись использует текущую.

    Неизвестные верхние секции по-прежнему игнорируются, но секция-маркер
    известна: без неё нельзя отличить старое умолчание 30 мс от явного
    выбора. Неизвестную или будущую версию не угадываем.
    """
    if _SCHEMA_SECTION not in data:
        return 0
    marker = data[_SCHEMA_SECTION]
    if not isinstance(marker, dict):
        raise ConfigSchemaError(f"[{_SCHEMA_SECTION}] должна быть секцией")
    unknown = set(marker) - {_SCHEMA_KEY}
    if unknown:
        raise ConfigSchemaError(
            f"неизвестные ключи в [{_SCHEMA_SECTION}]: {sorted(unknown)}")
    version = marker.get(_SCHEMA_KEY)
    if isinstance(version, bool) or not isinstance(version, int):
        raise ConfigSchemaError(
            f"{_SCHEMA_SECTION}.{_SCHEMA_KEY}: ожидалось целое число")
    if version not in range(1, CONFIG_SCHEMA + 1):
        if version > CONFIG_SCHEMA:
            raise ConfigSchemaError(
                f"конфиг создан более новой версией WaySwitch "
                f"(schema {version}, поддерживается {CONFIG_SCHEMA}); "
                "файл не перезаписан")
        raise ConfigSchemaError(
            f"{_SCHEMA_SECTION}.{_SCHEMA_KEY}: неподдерживаемое значение {version}")
    return version


def from_dict(data: dict) -> Config:
    """Собрать конфиг из словаря TOML. Неизвестные секции игнорируются,
    неизвестные ключи внутри известных секций — ошибка (опечатка)."""
    schema = _schema_version(data)
    kwargs = {}
    for name, cls in _SECTIONS.items():
        section = data.get(name, {})
        if not isinstance(section, dict):
            raise ConfigError(f"[{name}] должна быть секцией")
        kwargs[name] = _section_from_dict(cls, section)
    cfg = Config(**kwargs)
    # Старые файлы без настройки должны сохранить сигнал Corrected для прежних клиентов.
    if "corrected_text" not in data.get("privacy", {}):
        cfg.privacy.corrected_text = "legacy"
    if schema == 0 and cfg.typing.settle_ms == OLD_SETTLE_MS:
        # Прежние версии записывали в файл все ключи, и старое умолчание
        # 30 мс закрепилось бы навсегда — а с ним терялся пробел после слова.
        # В файле с маркером 30 — уже явный выбор человека.
        cfg.typing.settle_ms = Typing.settle_ms
    _validate(cfg)
    return cfg


def to_dict(cfg: Config) -> dict:
    # Маркер — часть формата: без него from_dict(to_dict(cfg)) принял бы
    # явные 30 мс за старое умолчание и заменил бы их на 120.
    return {_SCHEMA_SECTION: {_SCHEMA_KEY: CONFIG_SCHEMA}, **asdict(cfg)}


def _toml_scalar(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def dumps(cfg: Config) -> str:
    """Плоский TOML: [секция] и пары ключ = значение."""
    lines = ["# Конфигурация WaySwitch. Правится из GUI или руками.", ""]
    for name, section in to_dict(cfg).items():
        lines.append(f"[{name}]")
        for key, value in section.items():
            lines.append(f"{key} = {_toml_scalar(value)}")
        lines.append("")
    return "\n".join(lines)


def load(path: Path | None = None, *, keep_private=False) -> Config:
    path = path or default_path()
    if not path.exists() and not keep_private:
        return Config()
    with open(path, "rb") as f:
        try:
            data = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"{path}: {e}") from e
    cfg = from_dict(data)
    if keep_private and "corrected_text" not in data.get("privacy", {}):
        raise ConfigError("privacy.corrected_text: требуется явный выбор режима")
    return cfg


def _check_existing_schema(path: Path) -> int | None:
    """Не перезаписывать файл, маркер которого мы не понимаем."""
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (FileNotFoundError, tomllib.TOMLDecodeError):
        # Битый файл, как и раньше, можно заменить осознанной правкой в GUI.
        return
    return _schema_version(data)


def save(cfg: Config, path: Path | None = None) -> None:
    _validate(cfg)
    path = path or default_path()
    if path.exists():
        previous_schema = _check_existing_schema(path)
        versions = range(max(2, previous_schema + 1), CONFIG_SCHEMA + 1) \
            if previous_schema is not None else ()
        for version in versions:
            backup = path.with_name(path.name + f".before-schema-{version}")
            if backup.exists():
                continue
            fd, name = tempfile.mkstemp(prefix="config-backup-", dir=path.parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(path.read_bytes())
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, backup)
            finally:
                if os.path.exists(name):
                    os.unlink(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(dumps(cfg), encoding="utf-8")
    os.replace(tmp, path)


def load_exceptions(path: Path | None = None) -> set[str]:
    """Слова, которые никогда не исправляются автоматически. Регистр не важен."""
    path = path or exceptions_path()
    if not path.exists():
        return set()
    words = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        word = line.strip().lower()
        if word and not word.startswith("#"):
            words.add(word)
    return words


def _write_exceptions(words: set[str], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(sorted(words)) + ("\n" if words else ""), encoding="utf-8")


def add_exception(word: str, path: Path | None = None) -> None:
    path = path or exceptions_path()
    words = load_exceptions(path)
    words.add(word.strip().lower())
    _write_exceptions(words, path)


def remove_exception(word: str, path: Path | None = None) -> None:
    path = path or exceptions_path()
    words = load_exceptions(path)
    words.discard(word.strip().lower())
    _write_exceptions(words, path)


MASK_KINDS = ("exact", "prefix", "contains")
MAX_MASK_RULES = 1000
MAX_MASK_BYTES = 64 * 1024
_MASK_FORBIDDEN_CHARS = frozenset("*?[]()|\\")


class ExceptionMask(NamedTuple):
    kind: str
    pattern: str
    case_sensitive: bool = False


def validate_exception_mask(kind: str, pattern: str,
                            case_sensitive: bool = False) -> ExceptionMask:
    if kind not in MASK_KINDS:
        raise ConfigError(_("Unknown exception mask type"))
    if not isinstance(pattern, str) or not pattern or pattern != pattern.strip():
        raise ConfigError(_("Mask pattern must not be empty or have leading/trailing spaces"))
    min_len = 1 if kind == "exact" else 2
    if not min_len <= len(pattern) <= 64:
        raise ConfigError(_("Invalid exception mask length"))
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in _MASK_FORBIDDEN_CHARS for ch in pattern):
        raise ConfigError(_("Mask pattern contains invalid or regex characters"))
    normalized = pattern if case_sensitive else pattern.lower()
    return ExceptionMask(kind, normalized, bool(case_sensitive))


class ExceptionRules:
    """Маски исключений exact / prefix / contains с опциональным учётом регистра."""

    def __init__(self, rules: Iterable[ExceptionMask] = ()):
        dedup: list[ExceptionMask] = []
        seen: set[ExceptionMask] = set()
        for rule in rules:
            if rule not in seen:
                seen.add(rule)
                dedup.append(rule)
        self.rules: tuple[ExceptionMask, ...] = tuple(dedup)
        self.exact_case = frozenset(
            r.pattern for r in self.rules if r.kind == "exact" and r.case_sensitive)
        self.exact = frozenset(
            r.pattern for r in self.rules if r.kind == "exact" and not r.case_sensitive)
        self.prefixes_case = tuple(
            r.pattern for r in self.rules if r.kind == "prefix" and r.case_sensitive)
        self.prefixes = tuple(
            r.pattern for r in self.rules if r.kind == "prefix" and not r.case_sensitive)
        self.contains_case = tuple(
            r.pattern for r in self.rules if r.kind == "contains" and r.case_sensitive)
        self.contains = tuple(
            r.pattern for r in self.rules if r.kind == "contains" and not r.case_sensitive)

    def __bool__(self) -> bool:
        return bool(self.rules)

    def __eq__(self, other) -> bool:
        return isinstance(other, ExceptionRules) and self.rules == other.rules

    def reason(self, word: str) -> str | None:
        if not self.rules or not word:
            return None
        low = word.lower()
        if word in self.exact_case or low in self.exact:
            return "exact"
        if (any(word.startswith(p) for p in self.prefixes_case)
                or any(low.startswith(p) for p in self.prefixes)):
            return "prefix"
        if (any(c in word for c in self.contains_case)
                or any(c in low for c in self.contains)):
            return "contains"
        return None

    def matches(self, word: str) -> bool:
        return self.reason(word) is not None

    def matches_prefix(self, prefix: str, *, conservative_contains: bool = False) -> bool:
        if not self.rules or not prefix:
            return False
        low = prefix.lower()
        if (any(e.startswith(prefix) for e in self.exact_case)
                or any(e.startswith(low) for e in self.exact)):
            return True
        if (any(p.startswith(prefix) or prefix.startswith(p) for p in self.prefixes_case)
                or any(p.startswith(low) or low.startswith(p) for p in self.prefixes)):
            return True
        if conservative_contains and (self.contains_case or self.contains):
            return True
        return (any(c in prefix for c in self.contains_case)
                or any(c in low for c in self.contains))


def load_exception_masks(path: Path | None = None) -> ExceptionRules:
    """Прочитать exceptions_masks.txt; любая ошибка формата отклоняет весь файл."""
    path = path or exceptions_masks_path()
    if not path.exists():
        return ExceptionRules()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigError(_("Could not read exception masks file")) from exc
    if len(raw) > MAX_MASK_BYTES:
        raise ConfigError(_("Exception masks file exceeds size limit"))
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError(_("Exception masks file must be valid UTF-8")) from exc
    rules: list[ExceptionMask] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = line.rstrip("\r\n").split("\t")
        if len(parts) not in (2, 3):
            raise ConfigError(_("Invalid line format in exception masks file"))
        kind, pattern = parts[0], parts[1]
        case_sensitive = False
        if len(parts) == 3:
            if parts[2] != "case":
                raise ConfigError(_("Invalid case flag in exception masks file"))
            case_sensitive = True
        rules.append(validate_exception_mask(kind, pattern, case_sensitive))
        if len(rules) > MAX_MASK_RULES:
            raise ConfigError(_("Too many exception mask rules"))
    return ExceptionRules(rules)


def save_exception_masks(rules: ExceptionRules | Iterable[ExceptionMask],
                         path: Path | None = None) -> None:
    path = path or exceptions_masks_path()
    items = list(rules.rules if isinstance(rules, ExceptionRules) else rules)
    if len(items) > MAX_MASK_RULES:
        raise ConfigError(_("Too many exception mask rules"))
    validated = [validate_exception_mask(r.kind, r.pattern, r.case_sensitive) for r in items]
    lines = ["# type\tpattern[\tcase]"]
    for rule in validated:
        row = f"{rule.kind}\t{rule.pattern}"
        if rule.case_sensitive:
            row += "\tcase"
        lines.append(row)
    payload = "\n".join(lines) + "\n"
    raw = payload.encode("utf-8")
    if len(raw) > MAX_MASK_BYTES:
        raise ConfigError(_("Exception masks file exceeds size limit"))
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".masks-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def add_exception_mask(mask: ExceptionMask, path: Path | None = None) -> ExceptionRules:
    path = path or exceptions_masks_path()
    validated = validate_exception_mask(mask.kind, mask.pattern, mask.case_sensitive)
    current = load_exception_masks(path)
    updated = ExceptionRules((*current.rules, validated))
    save_exception_masks(updated, path)
    return updated


def remove_exception_mask(mask: ExceptionMask, path: Path | None = None) -> ExceptionRules:
    path = path or exceptions_masks_path()
    current = load_exception_masks(path)
    updated = ExceptionRules(r for r in current.rules if r != mask)
    save_exception_masks(updated, path)
    return updated

"""Решение «слово набрано не в той раскладке?» по двум гипотезам.

A — то, что сейчас на экране (декодировка в текущей группе), B — то же
нажатия в другой группе. Порядок проверок повторяет раздел 5.4 спецификации.
"""

from __future__ import annotations

import gzip
import math
import threading
from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cached_property
from importlib import resources
from pathlib import Path

from wayswitch import ngram
from wayswitch.config import ExceptionRules
from wayswitch.keymap import CYRILLIC, LATIN, Keymap

LANG_OF_ALPHABET = {"ru": "ru", "latin": "en"}
LETTERS = {"ru": CYRILLIC, "en": LATIN}
INNER_MARKS = {"-", "'"}
# Поиск по русскому словарю не различает «е» и «ё»: человек может набрать
# «небоскреб» вместо «небоскрёб». Это только ключ поиска — напечатанный текст
# и результат замены сохраняют ровно ту букву, которую ввели.
# Апострофы не входят в en.words.gz, но формы без них там есть. Набор
# намеренно закрытый: только частые сокращения, проверенные по словарю при
# загрузке. Общей продуктивной формулы («убрать любой апостроф») нет.
EN_CONTRACTIONS = {
    "i'm": "im", "i'd": "id", "i've": "ive", "i'll": "ill",
    "won't": "wont", "don't": "dont", "can't": "cant",
    "isn't": "isnt", "aren't": "arent", "didn't": "didnt", "doesn't": "doesnt",
    "couldn't": "couldnt", "wouldn't": "wouldnt", "shouldn't": "shouldnt",
    "it's": "its", "that's": "thats", "let's": "lets",
    "you're": "youre", "we're": "were", "they're": "theyre",
}
URL_SCHEMES = ("http://", "https://", "ftp://")
TECH_PREFIXES = URL_SCHEMES + ("ssh://", "www.", "git@")
TECH_MARKERS = ("://", "@", "--", ".com", ".ru", ".org", ".net", ".io", ".dev")
# Признаки пути проверяются только внутри слова (между первой и последней
# буквой), а не по всему тексту: в ru точка — это KEY_SLASH, и «привет.»,
# набранное в US, выглядит как «ghbdtn/»; Ё — Shift+grave, и «Ёлка» — «~krf».
# Хвостовой «/» и ведущий «~» — не путь, а пунктуация/буква другой раскладки.
PATH_MARKERS = ("/", "\\", "~")
TECH_WORDS = {
    "http", "https", "ftp", "www", "ssh", "git", "sudo", "apt", "dnf",
    "worktree", "github", "gitlab", "rebase", "diff", "grep", "config", "reflog",
}
FILE_EXTENSIONS = frozenset(
    "py js ts rs html css txt csv toml json yaml yml log pdf zip md cpp sh jpg docx git".split()
)

# Знаки, которые в чужой раскладке оказываются буквой: в русской запятая живёт
# на клавише «б», точка — на «ю». «пирогб» → «пирог,», «улю» → «ул.».
# «;» (клавиша «ж») не берём: «стаж», «морж», «метраж» стали бы «ста;».
PUNCT_FROM_OTHER = ",."
# Перед «ю»-точкой — только согласная: окончания «-ую», «-ью», «-аю» слишком
# часты («дую» → «ду.», «сталью» → «сталь.»), а сокращения с точкой
# («руб.», «ул.», «г.») кончаются согласной.
_NOT_BEFORE_DOT = frozenset("аеёиоуыэюяьъй")
# Сокращения, после которых точка ставится всегда.
ABBREVIATIONS = frozenset({"руб", "коп", "ул", "г", "гг", "др", "стр", "см", "тыс", "млн",
                           "млрд", "т", "пр", "проч", "д", "кв", "обл", "р", "ед", "шт",
                           "мин", "сек", "мес", "англ", "рус", "напр", "доп", "тел"})

# Частицы. По правилам «-то», «-либо», «-нибудь», «-ка», «-таки» пишутся через
# дефис, «бы», «же», «ли» — раздельно. Но «-ка», «-то», «бы», «же» совпадают с
# окончаниями обычных слов («раскладка», «нетто», «колбы», «строже»), а в
# словаре нет многих словоформ. Поэтому у каждой частицы — свой закрытый
# список основ, после которых она точно частица.
_PRONOUNS = ("что", "кто", "где", "куда", "откуда", "как", "когда", "какой", "какая",
             "какое", "какие", "каких", "каким", "какую", "чей", "чья", "чье", "чьё", "чьи",
             "почему", "зачем", "отчего", "сколько", "чего", "чему", "чем", "кого", "кому",
             "кем", "ком", "чём")
_PERSONAL = ("я", "ты", "он", "она", "оно", "мы", "вы", "они")
PARTICLE_STEMS = {
    "то": frozenset(_PRONOUNS),
    "либо": frozenset(_PRONOUNS),
    "нибудь": frozenset(_PRONOUNS),
    "ка": frozenset(("давай", "давайте", "дай", "дайте", "смотри", "смотрите", "ну",
                     "иди", "идите", "скажи", "скажите", "глянь", "погоди", "подожди",
                     "посмотри", "покажи", "попробуй", "принеси", "сходи", "налей",
                     "расскажи", "подумай", "постой", "пойди", "напиши", "позвони")),
    "таки": frozenset(("всё", "все", "так", "опять", "наконец", "довольно", "есть")),
    "же": frozenset(_PRONOUNS + _PERSONAL + (
        "тот", "та", "те", "так", "там", "тут", "туда", "сюда", "здесь", "сейчас", "тогда",
        "всё", "все", "это", "этот", "эта", "эти", "такой", "такая", "такое", "такие",
        "сразу", "опять", "ведь", "нет", "да", "его", "её", "их", "ему", "ей", "им",
        "меня", "тебя", "нас", "вас")),
}
# «бы» и «ли» — после местоимений и глаголов: прошедшее время на «-л(а/о/и)»,
# у «ли» ещё настоящее время. «столбы», «колбы», «вербы» не подходят: основа
# короткая или не глагольная.
_BY_WORDS = frozenset(_PRONOUNS + _PERSONAL + (
    "был", "была", "было", "были", "мог", "могла", "могли", "смог", "если", "хотя",
    "тогда", "лучше", "хорошо", "можно", "нужно", "надо"))
_BY_VERB_ENDINGS = ("ал", "ял", "ел", "ил", "ыл", "ул", "ла", "ло", "ли")
_LI_VERB_ENDINGS = ("ешь", "ишь", "ете", "ите", "ет", "ит", "ут", "ют", "ат", "ят", "ть",
                    "ся", "сь")
_LI_WORDS = frozenset(("то", "есть", "был", "была", "было", "были", "так", "верно",
                       "можно", "нужно", "надо", "много", "мало", "скоро", "давно"))
# Первые части составных названий со строчной: «мегаФон», «сберБанк».
BRAND_PREFIXES = frozenset((
    "мега", "сбер", "авто", "мото", "фото", "видео", "теле", "радио", "супер", "мини",
    "макси", "евро", "гига", "кило", "нано", "вело", "аэро", "агро", "био", "эко", "инфо",
    "медиа", "пром", "газ", "тех", "спец", "рос", "мос", "яндекс", "вкус"))


# Ранний триггер: на какой букве слова решать и сколько слов другого языка
# должно начинаться так же.
EARLY_LEN = 4
EARLY_MIN_WORDS = 3


@dataclass(frozen=True)
class Sensitivity:
    min_length: int
    margin: float
    floor: float


SENSITIVITY = {
    "conservative": Sensitivity(4, 2.5, -5.5),
    "normal": Sensitivity(3, 1.5, -6.0),
    "aggressive": Sensitivity(3, 0.8, -7.0),
}


class LanguageModel:
    def __init__(self, lang: str, words: Iterable[str], top: Iterable[str], model: dict,
                 frequencies: dict[str, float] | None = None):
        self.lang = lang
        self.words = frozenset(words)
        self.top = frozenset(top)
        self.model = model
        self._frequencies: dict[str, float] = {}
        for word, count in (frequencies or {}).items():
            key = self._lookup_key(word)
            self._frequencies[key] = self._frequencies.get(key, 0) + count
        self._total_frequency = sum(self._frequencies.values())
        # Для ru — отдельный индекс поиска с «ё» → «е»; сам words остаётся
        # исходным, поэтому top, окончания и вывод не меняются.
        self._folded_words = (frozenset(w.replace("ё", "е") for w in self.words)
                              if lang == "ru" else self.words)
        # Сокращение считается известным, только если его форма без апострофа
        # действительно есть в загруженном словаре.
        self._contractions = frozenset(form for form, key in EN_CONTRACTIONS.items()
                                       if lang == "en" and key in self.words)

    @classmethod
    def from_words(cls, lang: str, rows: list[tuple[str, float]], alphabet: str,
                   top_n: int = 300) -> LanguageModel:
        ordered = sorted(rows, key=lambda r: -r[1])
        # Вес слова — log(1 + частота): частые важнее, но не подавляют остальные.
        weighted = [(w, math.log1p(c)) for w, c in ordered]
        return cls(lang, (w for w, _ in ordered), (w for w, _ in ordered[:top_n]),
                   ngram.train(weighted, alphabet), dict(rows))

    @classmethod
    def load(cls, lang: str, data_dir: Path | None = None, top_n: int = 300) -> LanguageModel:
        base = data_dir or Path(str(resources.files("wayswitch") / "data"))
        words = []
        frequencies = {}
        with gzip.open(base / f"{lang}.words.gz", "rt", encoding="utf-8") as f:
            for line in f:
                fields = line.rstrip().split("\t", 1)
                words.append(fields[0])
                if len(fields) == 2:
                    frequencies[fields[0]] = float(fields[1])
        return cls(lang, words, words[:top_n], ngram.load(base / f"{lang}.ngrams.json.gz"),
                   frequencies)

    def _lookup_key(self, text: str) -> str:
        """Ключ поиска: в ru «ё» и «е» равнозначны, в en — только регистр."""
        low = text.lower()
        return low.replace("ё", "е") if self.lang == "ru" else low

    def is_word(self, word: str) -> bool:
        """Есть ли слово в словаре (с учётом ru ё/е и закрытых en-сокращений)."""
        low = word.lower()
        if low in self.words:
            return True
        if self.lang == "ru":
            return self._lookup_key(low) in self._folded_words
        return low in self._contractions

    @cached_property
    def endings(self) -> frozenset[str]:
        """Обычные окончания языка: две последние буквы хотя бы трёх слов словаря.

        Порог отсекает случайные слова («кгб», «люб»), иначе «пирогб» и
        «сделаюб» не исправлялись бы.
        """
        from collections import Counter

        counts = Counter(w[-2:] for w in self.words if len(w) >= 3)
        return frozenset(e for e, n in counts.items() if n >= 3)

    @cached_property
    def _sorted_words(self) -> list[str]:
        """Ключи в алфавитном порядке — для поиска по префиксу (bisect).

        В ru это свёрнутый по ё/е индекс, поэтому префикс «небоскреб» находит
        «небоскрёб» так же, как точное слово.
        """
        return sorted(self._folded_words)

    def has_prefix(self, prefix: str) -> bool:
        """Есть ли в словаре слово, начинающееся с prefix.

        Нужно для падежных форм: «сонату» в словаре нет, а «соната» есть.
        """
        prefix = self._lookup_key(prefix)
        if not prefix:
            return False
        i = bisect_left(self._sorted_words, prefix)
        return i < len(self._sorted_words) and self._sorted_words[i].startswith(prefix)

    def prefix_count(self, prefix: str, limit: int = 100) -> int:
        """Сколько слов словаря начинаются с prefix (считаем не дальше limit)."""
        prefix = self._lookup_key(prefix)
        if not prefix:
            return 0
        words = self._sorted_words
        i = bisect_left(words, prefix)
        n = 0
        while i < len(words) and n < limit and words[i].startswith(prefix):
            n += 1
            i += 1
        return n

    def looks_like_word(self, word: str) -> bool:
        """Слово или его форма: точное совпадение либо основа в словаре.

        Отбрасываем до двух последних букв — так ловятся падежи и склонения
        («сонату» → «сонат…» → «соната»), но не абракадабра.
        """
        if self.is_word(word):
            return True
        for cut in (1, 2):
            if len(word) - cut >= 3 and self.has_prefix(word[:-cut]):
                return True
        return False

    def frequency(self, word: str) -> float:
        return (self._frequencies.get(self._lookup_key(word), 0) / self._total_frequency
                if self._total_frequency else 0)

    def score(self, text: str) -> float:
        return ngram.score(self.model, text)

    def with_extra_words(self, words: Iterable[str]) -> LanguageModel:
        result = LanguageModel(self.lang, self.words | frozenset(words), self.top, self.model,
                               self._frequencies)
        result._contractions = self._contractions
        return result


@dataclass
class Hypothesis:
    text: str
    core: str
    tail: str
    lang: str | None
    valid: bool
    in_dict: bool
    score: float | None = None


@dataclass
class Decision:
    action: str
    target_text: str
    confidence: float
    reason: str
    a: Hypothesis
    b: Hypothesis
    same_layout: bool = False


MAX_TYPO_KEYS = 2_000_000


def _is_one_deletion(shorter: str, longer: str) -> bool:
    if len(shorter) + 1 != len(longer):
        return False
    i = 0
    while i < len(shorter) and shorter[i] == longer[i]:
        i += 1
    return shorter[i:] == longer[i + 1:]


def allowed_edit(a: str, b: str) -> bool:
    """Допустимая правка v1: 1 вставка, 1 удаление или 1 соседняя перестановка (без замен)."""
    la, lb = len(a), len(b)
    if la + 1 == lb:
        return _is_one_deletion(a, b)
    if la == lb + 1:
        return _is_one_deletion(b, a)
    if la == lb and la >= 2:
        for i in range(la - 1):
            if a[i] != b[i]:
                return (a[i] == b[i + 1] and a[i + 1] == b[i]
                        and a[i + 2:] == b[i + 2:])
    return False


class TypoIndex:
    """Локальный индекс одного удаления для слов длиной >= 5."""

    def __init__(self, words: Iterable[str]):
        base_words = frozenset(
            w for w in words if len(w) >= 5 and w.isalpha() and w.islower()
        )
        self.words = base_words
        buckets: dict[str, list[str]] = {}
        for word in base_words:
            for i in range(len(word)):
                key = word[:i] + word[i + 1:]
                bucket = buckets.get(key)
                if bucket is None:
                    if len(buckets) >= MAX_TYPO_KEYS:
                        raise MemoryError("typo index key limit exceeded")
                    buckets[key] = [word]
                else:
                    bucket.append(word)
        self._deletions: dict[str, tuple[str, ...]] = {
            k: tuple(v) for k, v in buckets.items()
        }

    def lookup(self, word: str) -> str | None:
        if not word or len(word) < 5 or not word.isalpha():
            return None
        low = word.lower()
        if low in self.words:
            return None
        candidates: set[str] = set()
        for cand in self._deletions.get(low, ()):
            if allowed_edit(low, cand):
                candidates.add(cand)
        for i in range(len(low)):
            key = low[:i] + low[i + 1:]
            if key in self.words and allowed_edit(low, key):
                candidates.add(key)
            for cand in self._deletions.get(key, ()):
                if allowed_edit(low, cand):
                    candidates.add(cand)
        if len(candidates) != 1:
            return None
        cand = next(iter(candidates))
        if word.isupper():
            return cand.upper()
        if word[0].isupper() and word[1:].islower():
            return cand[0].upper() + cand[1:]
        return cand


def _split_tail(text: str, letters: set[str]) -> tuple[str, str]:
    """Отделить хвостовую пунктуацию: символы в конце, не являющиеся буквами языка."""
    i = len(text)
    while i > 0 and text[i - 1].lower() not in letters and text[i - 1] not in INNER_MARKS:
        i -= 1
    return text[:i], text[i:]


def _inner(core: str, letters: set[str]) -> str:
    """Часть core от первой буквы языка (хвост уже отрезан в _split_tail)."""
    i = 0
    while i < len(core) and core[i].lower() not in letters:
        i += 1
    return core[i:]


def _is_camel(core: str) -> bool:
    return any(c.isupper() for c in core[1:]) and any(c.islower() for c in core)


def _mixed_alphabets(core: str) -> bool:
    low = set(core.lower())
    return bool(low & CYRILLIC) and bool(low & LATIN)


class Detector:
    def __init__(self, keymap: Keymap, models: dict[str, LanguageModel],
                 exceptions: set[str] | None = None,
                 sensitivity: Sensitivity = SENSITIVITY["normal"],
                 exception_masks: ExceptionRules | None = None,
                 defer_typo_build: bool = False):
        self.keymap = keymap
        self.models = models
        self.exceptions = exceptions if exceptions is not None else set()
        self.masks = exception_masks if exception_masks is not None else ExceptionRules()
        self.sensitivity = sensitivity
        self.personal_words: frozenset[tuple[str, str]] = frozenset()
        self._base_models: dict[str, LanguageModel] | None = None
        self._typo_indices: dict[str, TypoIndex] = {}
        self._typo_lock = threading.Lock()
        self._typo_failed = False
        self._defer_typo_build = defer_typo_build

    def ensure_typo_index(self) -> bool:
        """Построить индекс опечаток по базовым словарям (вне hot path)."""
        if self._typo_failed:
            return False
        with self._typo_lock:
            if self._typo_failed:
                return False
            base = self._base_models if self._base_models is not None else self.models
            if set(self._typo_indices) == set(base):
                return True
            try:
                built = {lang: TypoIndex(model.words) for lang, model in base.items()}
            except MemoryError:
                self._typo_failed = True
                self._typo_indices = {}
                return False
            self._typo_indices = built
            return True

    def typo_ready(self) -> bool:
        base = self._base_models if self._base_models is not None else self.models
        return bool(self._typo_indices) and set(self._typo_indices) == set(base)

    def typo_candidate(self, core: str, lang: str) -> str | None:
        idx = self._typo_indices.get(lang)
        if idx is None:
            return None
        return idx.lookup(core)

    def is_excluded(self, word: str) -> bool:
        """Слово запрещено точным исключением или маской."""
        if not word:
            return False
        return word.lower() in self.exceptions or self.masks.matches(word)

    def exclusion_reason(self, word: str) -> str | None:
        if not word:
            return None
        if word.lower() in self.exceptions:
            return "exact"
        return self.masks.reason(word)

    def set_personal_words(self, words) -> None:
        if self._base_models is None:
            self._base_models = dict(self.models)
        self.personal_words = frozenset(words)
        self.models = {lang: base.with_extra_words(w for language, w in self.personal_words
                                                 if language == lang)
                       for lang, base in self._base_models.items()}

    # --- вспомогательное ---------------------------------------------------

    def decode(self, keys, group: int) -> str:
        return self.keymap.decode(keys, group)

    def lang_of_group(self, group: int) -> str | None:
        return LANG_OF_ALPHABET.get(self.keymap.alphabet(group))

    def word_language(self, text: str) -> str | None:
        """Язык словарного слова или None, если слово никому не известно."""
        core = text.strip().lower()
        for lang, model in self.models.items():
            if core and model.is_word(core):
                return lang
        return None

    def hypothesis(self, keys, group: int) -> Hypothesis:
        text = self.decode(keys, group)
        lang = self.lang_of_group(group)
        if lang is None or lang not in self.models:
            return Hypothesis(text, text, "", None, False, False)
        letters = LETTERS[lang]
        core, tail = _split_tail(text, letters)
        low = core.lower()
        valid = bool(low) and all(c in letters or c in INNER_MARKS for c in low) \
            and low[0] not in INNER_MARKS and low[-1] not in INNER_MARKS
        in_dict = valid and self.models[lang].is_word(low)
        return Hypothesis(text, core, tail, lang, valid, in_dict)

    # --- решения -----------------------------------------------------------

    def early_url_target(self, keys, current_group: int, other_group: int) -> str | None:
        """Слово в другой раскладке — ровно схема URL: исправлять, не дожидаясь пробела."""
        if self.lang_of_group(other_group) != "en":
            return None
        source = self.decode(keys, current_group)
        if (any(e.startswith(source.lower()) for e in self.exceptions)
                or self.masks.matches_prefix(source)):
            return None
        b = self.decode(keys, other_group)
        return b if b.lower() in URL_SCHEMES else None

    def punctuated_word(self, source: str, target: str) -> str | None:
        """Для US → RU предпочитаем целое слово, затем основу с буквальным знаком."""
        if not source.endswith((",", ".")) or not target.endswith(("б", "ю")):
            return None
        model = self.models.get("ru")
        if model is None or model.is_word(target):
            return None
        marks = "..." if source.endswith("...") else source[-1]
        stem = target[:-len(marks)]
        if len(stem) >= 3 and model.is_word(stem):
            return stem + marks
        return None

    def punct_fix(self, keys, current_group: int, other_group: int) -> str | None:
        """Знак препинания набран буквой из другой раскладки.

        «пирогб» → «пирог,». Чиним только когда без последней буквы получается
        известное слово, а с ней — неизвестное: иначе «гриб» стал бы «гри,».
        """
        if len(keys) < 3:
            return None
        lang = self.lang_of_group(current_group)
        # Только из русской раскладки: в английской хвостовой «/» (точка в
        # русской) — это почти всегда путь в терминале: «build/», «docs/».
        if lang != "ru" or lang not in self.models:
            return None
        last = keys[-1]
        if last.shift:  # со Shift в другой раскладке знак был бы другим
            return None
        mark = self.keymap.decode([last], other_group)
        if mark not in PUNCT_FROM_OTHER:
            return None
        letters = LETTERS[lang]
        model = self.models[lang]
        stem = self.keymap.decode(keys[:-1], current_group).lower()
        full = self.keymap.decode(keys, current_group).lower()
        if not stem or any(c not in letters for c in stem):
            return None
        if model.is_word(full):
            return None
        if mark == "." and stem in ABBREVIATIONS:
            return mark  # «рубю» → «руб.», «улю» → «ул.»
        if mark == "." and stem[-1] in _NOT_BEFORE_DOT:
            return None
        if not model.is_word(stem) or len(stem) < 3:
            return None  # «изб» → «из,» — двухбуквенная основа слишком случайна
        # Последние две буквы — частое окончание настоящих слов («ромб»,
        # «горб», «мелю», «парю»): тогда это слово, которого просто нет в
        # словаре, а не знак из другой раскладки. «пирогб» («гб») и
        # «сделаюб» («юб») так не кончается ни одно слово.
        if full[-2:] in model.endings:
            return None
        return mark

    def particles_fix(self, keys, current_group: int) -> str | None:
        """Слипшиеся частицы: «чтото» → «что-то», «кембы» → «кем бы».

        Срабатывает, только если слова целиком нет в словаре, а основа — из
        списка тех, после которых частица точно частица (PARTICLE_STEMS,
        _BY_*, _LI_*): иначе «раскладка» стала бы «расклад-ка».
        """
        lang = self.lang_of_group(current_group)
        if lang != "ru" or lang not in self.models:
            return None
        letters = LETTERS[lang]
        model = self.models[lang]
        text = self.decode(keys, current_group).lower()
        if len(text) < 4 or any(c not in letters for c in text) or model.is_word(text):
            return None
        for particle, stems in PARTICLE_STEMS.items():
            stem = text[: -len(particle)]
            if text.endswith(particle) and stem in stems:
                sep = " " if particle == "же" else "-"
                return f"{stem}{sep}{particle}"
        if text.endswith("бы"):
            stem = text[:-2]
            if stem in _BY_WORDS or (len(stem) >= 5 and stem.endswith(_BY_VERB_ENDINGS)
                                     and model.is_word(stem)):
                return f"{stem} бы"
        if text.endswith("ли"):
            stem = text[:-2]
            if stem in _LI_WORDS or (len(stem) >= 4 and stem.endswith(_LI_VERB_ENDINGS)
                                     and model.is_word(stem)):
                return f"{stem} ли"
        return None

    def early_word_target(self, keys, current_group: int, other_group: int) -> str | None:
        """Начало слова — явно в другой раскладке: исправить, не дожидаясь пробела.

        Срабатывает ровно на EARLY_LEN-й букве: такого начала нет ни у одного
        слова текущего языка, а в другом с него начинаются хотя бы
        EARLY_MIN_WORDS слов («ghbd» → «прив»). Дальше человек допечатывает
        слово уже в правильной раскладке.
        """
        if len(keys) != EARLY_LEN:
            return None
        cur, oth = self.lang_of_group(current_group), self.lang_of_group(other_group)
        if cur not in self.models or oth not in self.models or cur == oth:
            return None
        a = self.decode(keys, current_group)
        b = self.decode(keys, other_group)
        for text, lang in ((a, cur), (b, oth)):
            if any(c.lower() not in LETTERS[lang] for c in text) or not text[1:].islower():
                return None  # знаки, цифры, «ПРив», аббревиатуры — не трогаем
        start = a.lower()
        if any(e.startswith(start) for e in self.exceptions) or self.masks.matches_prefix(a):
            return None  # «ghbdtn» в исключениях/масках — не трогать и его начало
        if any(lang == oth and word.startswith(b.lower()) and self.is_excluded(word)
               for lang, word in self.personal_words):
            return None
        if self.models[cur].has_prefix(start):
            return None
        if self.models[oth].prefix_count(b.lower(), EARLY_MIN_WORDS) < EARLY_MIN_WORDS:
            return None
        return b

    def caps_lock_fix(self, keys, current_group: int,
                      other_group: int) -> tuple[str, int] | None:
        """Слово набрано с нечаянно включённым Caps Lock: «пРИВЕТ» → «Привет».

        Признак: Caps Lock включён до слова или сразу после первой буквы.
        Первая буква — строчная, остальные — заглавные.
        Исправленное слово должно быть в словаре — в этой раскладке или в
        другой («gHBDTN» → «Привет»). Возвращает (текст, раскладка).
        """
        if len(keys) < 3 or not all(getattr(k, "caps", False) for k in keys[1:]):
            return None
        for group in (current_group, other_group):
            lang = self.lang_of_group(group)
            if lang not in self.models:
                continue
            text = self.decode(keys, group)
            if any(c.lower() not in LETTERS[lang] for c in text):
                continue
            if not (text[0].islower() and text[1:].isupper()):
                continue
            fixed = text[0].upper() + text[1:].lower()
            if self.models[lang].looks_like_word(fixed.lower()):
                return fixed, group
        return None

    def two_capitals_fix(self, keys, current_group: int) -> str | None:
        """Две заглавные в начале: «ПРивет» → «Привет», «HEllo» → «Hello».

        Shift отпустили на букву позже. Чиним, только если дальше все буквы
        строчные (не аббревиатура «ООО», не «iPhone») и слово с одной
        заглавной есть в словаре.
        """
        lang = self.lang_of_group(current_group)
        if lang is None or lang not in self.models:
            return None
        text = self.decode(keys, current_group)
        letters = LETTERS[lang]
        if len(text) < 3 or any(c.lower() not in letters for c in text):
            return None
        if not (text[0].isupper() and text[1].isupper() and text[2:].islower()):
            return None
        if len(text) < 4:
            return None  # «IDs», «PCs», «TVs» — сокращение во множественном числе
        fixed = text[0] + text[1:].lower()
        if not self.models[lang].is_word(fixed.lower()):
            return None
        return fixed

    def split_words_fix(self, keys, current_group: int) -> str | None:
        """Слипшиеся слова: «сонатуБаха» → «сонату Баха».

        Признак — строчная буква, за которой сразу идёт заглавная. Правило
        срабатывает только если обе половины есть в словаре, а целое слово —
        нет, и только когда слово начинается со строчной: иначе «WaySwitch»
        превратился бы в «Way Switch».
        """
        lang = self.lang_of_group(current_group)
        # Только русский: в английском «useState», «getName», «forEach» — это
        # camelCase в коде, а не потерянный пробел.
        if lang != "ru" or lang not in self.models:
            return None
        letters = LETTERS[lang]
        model = self.models[lang]
        text = self.decode(keys, current_group)
        if len(text) < 6 or not text[0].islower():
            return None
        # LETTERS хранит строчные буквы, а регистр здесь как раз важен.
        if any(c.lower() not in letters for c in text):
            return None
        if model.is_word(text.lower()):
            return None
        # Ровно одна граница «строчная → заглавная».
        cuts = [i for i in range(1, len(text) - 1)
                if text[i - 1].islower() and text[i].isupper()]
        if len(cuts) != 1:
            return None
        cut = cuts[0]
        left, right = text[:cut], text[cut:]
        if len(left) < 3 or len(right) < 3:
            return None
        if left.lower() in BRAND_PREFIXES:
            return None  # «мегаФон», «сберБанк» — названия, а не потерянный пробел
        if not model.looks_like_word(left.lower()) or not model.looks_like_word(right.lower()):
            return None
        # Хотя бы одна половина — словарное слово, а не только «похожа на слово».
        if not (model.is_word(left.lower()) or model.is_word(right.lower())):
            return None
        return f"{left} {right}"

    def decide(self, keys, current_group: int, other_group: int,
               context: tuple[str | None, str | None] = (None, None), *,
               two_capitals: bool = False, short_words: bool = False,
               typo_fix: bool = False, punct_fix: bool = True) -> Decision:
        a = self.hypothesis(keys, current_group)
        b = self.hypothesis(keys, other_group)
        sens = self.sensitivity
        capitals = None

        def keep(reason: str, conf: float = 0.0) -> Decision:
            return Decision("keep", a.text, conf, reason, a, b)

        def fix(reason: str, conf: float) -> Decision:
            return Decision("fix", capitals or b.core + b.tail, conf,
                            "capitals-layout" if capitals else reason, a, b)

        if a.lang is None or b.lang is None:
            return keep("unknown-alphabet")

        # 2. Технический токен в B: URL, набранный не в той раскладке.
        bl = b.text.lower()
        if (bl.startswith(TECH_PREFIXES) or "://" in bl) and not a.in_dict \
                and b.lang == "en":
            if self.is_excluded(a.text) or self.is_excluded(a.core):
                return keep("exception")
            return Decision("fix", b.text, 1.0, "url", a, b)

        # 3. Стоп-правила по тому, что на экране.
        if any(c.isdigit() for c in a.text):
            return keep("digits")
        if _mixed_alphabets(a.core):
            return keep("mixed")
        if two_capitals and not a.in_dict:
            # «ХЛеб» в US выглядит как «{Kt,»: регистр проверяем в целевой группе.
            capitals = self.two_capitals_fix(keys, other_group)
        if _is_camel(a.core) and capitals is None:
            return keep("camel")
        al = a.text.lower()
        inner = _inner(a.core, LETTERS[a.lang])
        if any(m in al for m in TECH_MARKERS) or any(m in inner for m in PATH_MARKERS) \
                or al.startswith(TECH_PREFIXES) or a.core.lower() in TECH_WORDS:
            return keep("tech")
        if 2 <= len(a.core) < 5 and a.core.isupper():
            return keep("abbrev")
        if self.is_excluded(a.core):
            return keep("exception")
        if _is_camel(b.core) and capitals is None:
            return keep("camel")

        # 4. Валидность.
        if not inner or (not a.valid and not b.valid):
            return keep("invalid")
        # В US двоеточие — Shift+ж: даже полностью заглавное слово не дополняем Ж.
        if ":" in a.tail:
            return keep("punctuation")
        if b.valid and (b.lang, b.core.lower()) in self.personal_words:
            if self.is_excluded(b.core):
                return keep("exception")
            return fix("personal", 1.0)

        # 5. Словарь.
        # Частотное короткое слово может совпасть с редким сокращением («lf» → «да»).
        if short_words and 1 <= len(b.core) <= 2 and b.valid \
                and b.core.lower() in self.models[b.lang].top \
                and a.core.lower() not in self.models[a.lang].top \
                and (a.lang, a.core.lower()) not in self.personal_words \
                and context[-1] in (None, b.lang):
            return fix("dict-short-opt-in", 0.8)
        if a.valid and a.in_dict:
            source, target = self.models[a.lang], self.models[b.lang]
            source_frequency = source.frequency(a.core)
            # Rare corpus entries need a large frequency advantage, not short-word n-grams alone.
            if (b.valid and b.in_dict and len(b.core) >= max(3, sens.min_length)
                    and b.core.lower() in target.top and a.core.lower() not in source.top
                    and 0 < source_frequency <= 0.5 / 1_000_000
                    and target.frequency(b.core) >= 1000 * source_frequency
                    and (a.lang, a.core.lower()) not in self.personal_words
                    and context[-1] in (None, b.lang) and not self.is_excluded(b.core)):
                a.score, b.score = source.score(a.core), target.score(b.core)
                if b.score >= sens.floor and b.score >= a.score - 0.5:
                    return fix("dict-frequency", 0.8)
            return keep("dict-a", 1.0)
        # Внешняя смена раскладки очищает контекст, поэтому допустим и нейтральный ввод.
        if (b.lang == "ru" and b.valid and b.core.lower() in {"кринж", "рофл"}
                and len(b.core) >= sens.min_length and context[-1] in (None, b.lang)
                and not self.is_excluded(b.core)):
            return fix("dict-colloquial", 0.8)
        short = len(b.core) < sens.min_length
        if b.valid and b.lang == "en" and not short and b.core.lower() in TECH_WORDS:
            if self.is_excluded(b.core):
                return keep("exception")
            if not b.in_dict:
                return fix("dict-tech", 1.0)
        if b.valid and b.in_dict and not short:
            return fix("dict-b", 1.0)

        # 8. Короткие слова — только частотные и только в контексте своего языка.
        if short:
            if b.valid and b.core.lower() in self.models[b.lang].top and not a.in_dict \
                    and context[-1] in (None, b.lang):
                return fix("dict-short", 0.8)
            return keep("short")

        def keep_or_typo(reason: str, conf: float = 0.0) -> Decision:
            if not typo_fix:
                return keep(reason, conf)
            ready = (self.typo_ready() if self._defer_typo_build
                     else self.ensure_typo_index())
            if (ready and a.valid and not a.in_dict and len(a.core) >= 5
                    and (a.lang, a.core.lower()) not in self.personal_words
                    and not self.is_excluded(a.core)):
                fixed = self.typo_candidate(a.core, a.lang)
                if fixed is not None and fixed != a.core:
                    return Decision("fix", fixed + a.tail, 0.75, "typo",
                                    a, b, same_layout=True)
            return keep(reason, conf)

        # Точка может означать «ю» в словарном слове (k.lb → люди).
        if a.lang == "en" and "." in a.core:
            stem, _, ext = a.core.lower().rpartition(".")
            if stem and ext in FILE_EXTENSIONS:
                return keep("filename")

        if punct_fix and a.lang == "en" and b.lang == "ru":
            punctuated = self.punctuated_word(a.text, b.text)
            if punctuated:
                if self.is_excluded(punctuated.rstrip(",.")):
                    return keep("exception")
                return Decision("fix", punctuated, 1.0, "dict-punctuation", a, b)

        # 6–7. N-граммы.
        if not b.valid:
            return keep_or_typo("b-invalid")
        if len(b.core) <= 3:
            # Три буквы триграммам не по силам: «cfg», «wtf», «xkb» выглядели
            # бы русскими словами. Короткое слово — только по словарю (выше).
            return keep_or_typo("short-ngram")
        b.score = self.models[b.lang].score(b.core)
        a.score = self.models[a.lang].score(a.core) if a.valid else None
        margin = sens.margin * (2.0 if context == (a.lang, a.lang) else 1.0)
        if b.score < sens.floor:
            return keep_or_typo(f"ngram-floor {b.score:.2f}")
        if a.score is None:
            return fix(f"ngram-only {b.score:.2f}", 0.7)
        delta = b.score - a.score
        if delta >= margin:
            return fix(f"ngram Δ={delta:.2f}", min(1.0, delta / (2 * margin)))
        return keep(f"ngram Δ={delta:.2f} < {margin:.2f}")

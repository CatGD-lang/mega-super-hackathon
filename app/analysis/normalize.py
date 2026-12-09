"""Нормализация текста перед применением правил.

Снимает то, чем обычно обходят фильтры: NFKC, невидимые символы,
диакритику, смешение кириллицы и латиницы, leet-подстановки, повторы и
разрядку вроде «у б е й».

Для ссылок отдельная функция: она дополнительно раскрывает «t . me»,
«[.]», «hxxp» и переводит кириллические омоглифы в латиницу.
"""

from __future__ import annotations

import re
import unicodedata

CYRILLIC_RE = re.compile(r"[а-яё]")
LATIN_RE = re.compile(r"[a-z]")
TOKEN_RE = re.compile(r"\w+", re.UNICODE)
# Разрядка пробелами и разделителями: «у б е й», «у-б-е-й», «у.б.е.й», «у_б_е_й».
LETTER_SEPARATORS = " .-_*"
SPACED_LETTERS_RE = re.compile(r"(?<!\w)(?:[^\W\d_][ .\-_*]){2,}[^\W\d_](?!\w)", re.UNICODE)
REPEATS_RE = re.compile(r"(\w)\1{2,}", re.UNICODE)

LATIN_TO_CYRILLIC = str.maketrans(
    {
        "a": "а",
        "b": "в",
        "c": "с",
        "e": "е",
        "h": "н",
        "k": "к",
        "m": "м",
        "o": "о",
        "p": "р",
        "t": "т",
        "x": "х",
        "y": "у",
    }
)
CYRILLIC_TO_LATIN = str.maketrans(
    {
        "а": "a",
        "в": "b",
        "е": "e",
        "к": "k",
        "м": "m",
        "н": "h",
        "о": "o",
        "р": "p",
        "с": "c",
        "т": "t",
        "у": "y",
        "х": "x",
        "А": "A",
        "В": "B",
        "Е": "E",
        "К": "K",
        "М": "M",
        "Н": "H",
        "О": "O",
        "Р": "P",
        "С": "C",
        "Т": "T",
        "У": "Y",
        "Х": "X",
    }
)

LEET_CYRILLIC = str.maketrans({"0": "о", "1": "и", "3": "е", "6": "б"})
LEET_LATIN = str.maketrans({"0": "o", "1": "i", "3": "e", "5": "s", "7": "t"})

BRACKET_DOT_RE = re.compile(r"\s*[\[({<]\s*[.。．]\s*[\])}>]\s*")
HXXP_RE = re.compile(r"\bhxxp(s?)", re.IGNORECASE)
SPACED_DOT_RE = re.compile(r"\s*(?:\.|\bdot\b|\bточка\b)\s*", re.IGNORECASE)
SPACED_SLASH_RE = re.compile(r"\s*/\s*")
# «t.me/+ AbCd»: пробел между плюсом инвайта и хешем.
INVITE_PLUS_SPACE_RE = re.compile(r"(?i:(t\.me|telegram\.me|telegram\.dog))/\+\s+(?=[\w-])")
IDEOGRAPHIC_DOTS = "。｡"


def _strip_invisible(text: str) -> str:
    """Убрать zero-width, BOM, мягкие переносы и диакритику."""
    return "".join(char for char in text if unicodedata.category(char) not in {"Cf", "Mn", "Me"})


def _scripts(token: str) -> tuple[int, int]:
    cyrillic = sum(1 for char in token if "а" <= char <= "я" or char == "ё")
    latin = sum(1 for char in token if "a" <= char <= "z")
    return cyrillic, latin


def _decode_token(token: str) -> str:
    """Раскрыть leet и омоглифы внутри одного слова."""
    cyrillic, latin = _scripts(token)
    if not cyrillic and not latin:
        return token

    value = token
    if cyrillic and latin:
        if cyrillic >= latin:
            value = value.translate(LATIN_TO_CYRILLIC)
            value = value.translate(LEET_CYRILLIC)
        else:
            value = value.translate(CYRILLIC_TO_LATIN)
            value = value.translate(LEET_LATIN)
    elif cyrillic:
        value = value.translate(LEET_CYRILLIC)
    else:
        value = value.translate(LEET_LATIN)

    letters = sum(1 for char in value if char.isalpha())
    if letters < 2 or letters * 2 < len(value):
        return token
    return REPEATS_RE.sub(r"\1", value)


def _join_spaced_letters(text: str) -> str:
    """«у б е й» -> «убей», не трогая обычные короткие слова."""
    return SPACED_LETTERS_RE.sub(
        lambda match: "".join(char for char in match.group(0) if char not in LETTER_SEPARATORS),
        text,
    )


def normalize_text(text: str) -> str:
    """Каноническая форма для keyword-правил."""
    if not text:
        return ""
    value = unicodedata.normalize("NFKC", text)
    value = _strip_invisible(value)
    value = value.casefold()
    value = _join_spaced_letters(value)
    value = TOKEN_RE.sub(lambda match: _decode_token(match.group(0)), value)
    return re.sub(r"\s+", " ", value).strip()


def normalize_link_text(text: str, *, casefold: bool = True) -> str:
    """Раскрыть обфускацию ссылок; регистр и омоглифы приводятся к ASCII.

    `casefold=False` нужен извлечению инвайтов: их hash чувствителен к
    регистру, а домены и username всё равно нормализуются отдельно.
    """
    if not text:
        return ""
    value = unicodedata.normalize("NFKC", text)
    value = _strip_invisible(value)
    for dot in IDEOGRAPHIC_DOTS:
        value = value.replace(dot, ".")
    value = HXXP_RE.sub(lambda match: "http" + match.group(1), value)
    value = BRACKET_DOT_RE.sub(".", value)
    value = SPACED_DOT_RE.sub(".", value)
    value = SPACED_SLASH_RE.sub("/", value)
    value = INVITE_PLUS_SPACE_RE.sub(lambda match: f"{match.group(1)}/+", value)
    if casefold:
        value = value.casefold()
    return value.translate(CYRILLIC_TO_LATIN)


def _looks_like_leet(token: str) -> bool:
    letters = sum(1 for char in token if char.isalpha())
    return letters >= 2 and bool(re.search(r"[^\W\d_]\d+[^\W\d_]", token, re.UNICODE))


def has_obfuscation(text: str) -> bool:
    """Есть ли признаки намеренного обхода фильтра (без разбора URL)."""
    if not text:
        return False
    if any(unicodedata.category(char) in {"Cf", "Mn"} for char in text):
        return True
    if BRACKET_DOT_RE.search(text) or HXXP_RE.search(text):
        return True
    if any(dot in text for dot in IDEOGRAPHIC_DOTS):
        return True
    if re.search(r"(?<!\S)[\w-]+\s+\.\s+[\w-]+", text, re.UNICODE):
        return True

    for token in TOKEN_RE.findall(text):
        cyrillic, latin = _scripts(token)
        if cyrillic and latin:
            return True
        if _looks_like_leet(token):
            return True
    return False

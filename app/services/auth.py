"""Аутентификация портала Phylax Chat Manager: Argon2id и непрозрачные сессии.

Модуль — тонкий слой над ``argon2-cffi`` и стандартной библиотекой: хэширование
паролей, проверка стойкости, генерация и хеширование непрозрачных токенов
сессий. Ни aiogram, ни FastAPI здесь нет — только чистые функции, поэтому
логику легко покрыть тестами без сети и без event loop.

Заменяет PBKDF2 из ``app.services.portal``: оркестратор переводит
``portal.register_account``/``portal.authenticate`` на ``hash_password`` /
``verify_password`` (см. отчёт агента A10). Старые PBKDF2-хэши продолжают
проверяться прежним кодом до перехеширования при входе.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass

from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error

# --- Параметры Argon2id ------------------------------------------------------
# Вынесены в константы: тесты собирают «старый» хэш с другими значениями и
# проверяют, что needs_rehash возвращает True.
ARGON2_TIME_COST = 3
ARGON2_MEMORY_COST = 64 * 1024  # 64 МиБ
ARGON2_PARALLELISM = 4
ARGON2_HASH_LEN = 32
ARGON2_SALT_LEN = 16

# --- Сессии ------------------------------------------------------------------
# Время жизни сессии — 12 часов; «касание» (продление активности) — раз в 5 мин.
SESSION_TTL_SECONDS = 12 * 3600
SESSION_TOUCH_SECONDS = 300

MIN_PASSWORD_LENGTH = 8

_PASSWORD_HASHER = PasswordHasher(
    time_cost=ARGON2_TIME_COST,
    memory_cost=ARGON2_MEMORY_COST,
    parallelism=ARGON2_PARALLELISM,
    hash_len=ARGON2_HASH_LEN,
    salt_len=ARGON2_SALT_LEN,
)

# 50 самых частых паролей из публичных утечек — компактный встроенный список
# без внешних зависимостей. Сравнение регистронезависимое: «Password» тоже
# считается слабым.
_COMMON_PASSWORDS: frozenset[str] = frozenset(
    {
        "123456",
        "password",
        "123456789",
        "12345678",
        "12345",
        "qwerty",
        "abc123",
        "football",
        "1234567",
        "monkey",
        "letmein",
        "111111",
        "mustang",
        "access",
        "shadow",
        "master",
        "michael",
        "superman",
        "696969",
        "123123",
        "batman",
        "trustno1",
        "dragon",
        "000000",
        "1234",
        "qwerty123",
        "password1",
        "1q2w3e4r",
        "1234567890",
        "iloveyou",
        "sunshine",
        "princess",
        "admin",
        "welcome",
        "login",
        "passw0rd",
        "hello",
        "charlie",
        "donald",
        "password123",
        "qwertyuiop",
        "1qaz2wsx",
        "654321",
        "555555",
        "666666",
        "7777777",
        "88888888",
        "121212",
        "123321",
        "zaq12wsx",
    }
)


@dataclass(frozen=True)
class VerifyResult:
    """Результат проверки пароля: верен ли он и нужен ли перехэш.

    ``ok`` — пароль совпал с хэшем; ``needs_rehash`` — хэш устарел (другие
    параметры Argon2 или алгоритм) и его стоит пересчитать при входе.
    """

    ok: bool
    needs_rehash: bool = False


# --- Пароли ------------------------------------------------------------------


def hash_password(password: str) -> str:
    """Вернуть Argon2id-хэш пароля.

    Строка самодостаточна: соль и параметры (``m``/``t``/``p``) хранятся внутри
    неё, поэтому колонка ``password_hash`` остаётся одной строкой.
    """
    return _PASSWORD_HASHER.hash(password)


def needs_rehash(stored: str) -> bool:
    """True, если хэш устарел и его надо пересчитать при следующем входе.

    Битый или нераспознанный хэш не считается «устаревшим»: возвращаем False,
    чтобы не подсказывать вызывающему коду перезаписывать мусор.
    """
    try:
        return _PASSWORD_HASHER.check_needs_rehash(stored)
    except (Argon2Error, ValueError, TypeError):
        return False


def verify_password(password: str, stored: str) -> VerifyResult:
    """Проверить пароль по хэшу; наружу не бросает ни одного исключения.

    Неверный пароль, битый формат хэша или значение не того типа дают
    ``VerifyResult(ok=False)``. При успехе флаг ``needs_rehash`` подсказывает
    оркестратору, что пора перехешировать запись.
    """
    if not password or not stored:
        return VerifyResult(ok=False)
    try:
        _PASSWORD_HASHER.verify(stored, password)
    except (Argon2Error, ValueError, TypeError):
        return VerifyResult(ok=False)
    return VerifyResult(ok=True, needs_rehash=needs_rehash(stored))


def password_strength(password: str) -> tuple[bool, str]:
    """Проверить минимальные требования к паролю.

    Возвращает ``(True, "")`` для подходящего пароля и ``(False, причина)``
    для слабого: короче 8 символов или из списка частых утечек.
    """
    if len(password) < MIN_PASSWORD_LENGTH:
        return False, "пароль короче 8 символов"
    if password.lower() in _COMMON_PASSWORDS:
        return False, "пароль слишком распространён (есть в утечках)"
    return True, ""


# --- Токены сессий -----------------------------------------------------------


def new_session_token() -> str:
    """Новый непрозрачный токен сессии: 32 байта энтропии (>=43 символов)."""
    return secrets.token_urlsafe(32)


def hash_session_token(token: str) -> str:
    """SHA-256 (hex) токена — в БД храним только этот хэш, не сам токен."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def token_fingerprint(token: str) -> str:
    """Первые 8 символов хэша токена — безопасно писать в логи."""
    return hash_session_token(token)[:8]

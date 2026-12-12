"""Strict, single-source backend selection for the data layer.

One env variable picks the store backend::

    SHIELD_STORE unset / blank  -> sqlite   (compatibility: demo is the default)
    SHIELD_STORE=sqlite|pg      -> the named backend (case/space insensitive)
    SHIELD_STORE=<anything>     -> ConfigError (fail-closed, never silently sqlite)

Callers may inject the environment mapping (``env=``); the module reads neither
``os.environ`` at import time nor stores any module-level state, so importing it
is always side-effect free. ``app/db/factory.py`` and ``scripts/run_webhook.py``
still own their own logic; point them here (``parse_backend``/``normalize``)
when the strict switch is enabled. The dedup override is a separate parameter
with its own domain (``memory``/``pg``) and must not be parsed as a store
backend.

``ConfigError`` is re-exported from ``app.utils.settings`` so startup failures
raise exactly the type ``main.py`` already turns into exit code 2.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from app.utils.settings import ConfigError

__all__ = [
    "BACKENDS",
    "ENV_STORE",
    "PG",
    "SQLITE",
    "ConfigError",
    "is_backend",
    "normalize",
    "parse_backend",
]

#: Env variable that selects the storage backend.
ENV_STORE = "SHIELD_STORE"

SQLITE = "sqlite"
PG = "pg"

#: Every value ``SHIELD_STORE`` may legitimately take.
BACKENDS: tuple[str, str] = (SQLITE, PG)


def normalize(value: str | None) -> str | None:
    """Return ``value`` stripped and lower-cased, or ``None`` if unset/blank.

    This is the shared normalisation only: it does not decide whether the
    result is an allowed backend (see ``is_backend``/``parse_backend``). The
    dedup override uses this helper for case/space only, keeping ``memory``
    outside the storage domain.
    """
    if value is None:
        return None
    text = value.strip().lower()
    return text or None


def is_backend(value: str | None) -> bool:
    """True when ``value`` normalises to one of :data:`BACKENDS`."""
    return normalize(value) in BACKENDS


def parse_backend(env: Mapping[str, str] | None = None) -> str:
    """Resolve ``SHIELD_STORE`` to ``sqlite`` or ``pg``.

    * unset or blank  -> ``sqlite`` (backwards compatible demo default);
    * ``sqlite``/``pg`` after normalisation -> that value;
    * any other non-blank value -> :class:`ConfigError`.

    ``env`` is injectable (tests, CLI parsing). When omitted, ``os.environ`` is
    read at call time, never at import time.
    """
    source = os.environ if env is None else env
    raw = source.get(ENV_STORE)
    value = normalize(raw)
    if value is None:
        return SQLITE
    if value in BACKENDS:
        return value
    allowed = ", ".join(BACKENDS)
    raise ConfigError(
        f"{ENV_STORE}={raw!r}: ожидается одно из {allowed} "
        f"(пусто = {SQLITE}), получено {value!r}"
    )
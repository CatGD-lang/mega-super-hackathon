"""Точка входа.

Запуск бота выполняет пользователь вручную. На этапе каркаса запуск
намеренно отключён, чтобы случайный `python main.py` не поднял polling.
"""

from __future__ import annotations

import sys

from app import __version__


def main() -> int:
    """Заглушка до этапа 1.4 (фабрика Bot и Dispatcher)."""
    print(
        f"app {__version__}: каркас собран, запуск бота ещё не реализован.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

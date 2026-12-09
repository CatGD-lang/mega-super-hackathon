"""Генератор docs/COMMANDS.md из реестра команд app/commands.py. Без бота и сети.

Запуск из корня проекта:

    .venv/Scripts/python.exe scripts/gen_commands_doc.py          # перезаписать файл
    .venv/Scripts/python.exe scripts/gen_commands_doc.py --check  # сверить, код 1 при расхождении
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.commands import render_markdown  # noqa: E402

DOC_PATH = ROOT / "docs" / "COMMANDS.md"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Сгенерировать docs/COMMANDS.md из реестра команд")
    parser.add_argument("--check", action="store_true", help="не писать файл, а сверить с реестром")
    args = parser.parse_args(argv)

    text = render_markdown()
    if args.check:
        current = DOC_PATH.read_text(encoding="utf-8") if DOC_PATH.exists() else ""
        if current.replace("\r\n", "\n") != text:
            print(f"{DOC_PATH.name} устарел: запусти scripts/gen_commands_doc.py", file=sys.stderr)
            return 1
        print(f"{DOC_PATH.name}: актуален")
        return 0

    # newline="\n": файл не зависит от ОС, на которой его сгенерировали.
    DOC_PATH.write_text(text, encoding="utf-8", newline="\n")
    print(f"записано: {DOC_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

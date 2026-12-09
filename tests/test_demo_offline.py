"""Офлайн-демо: 8 сообщений из docs/DEMO.md получают обещанные там вердикты."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import demo_offline  # noqa: E402


def test_demo_texts_are_quoted_verbatim_in_docs() -> None:
    doc = (ROOT / "docs" / "DEMO.md").read_text(encoding="utf-8")
    assert len(demo_offline.DEMO) == 8
    for item in demo_offline.DEMO:
        assert item.text in doc, item.text


async def test_demo_script_gives_promised_verdicts(capsys: pytest.CaptureFixture[str]) -> None:
    assert await demo_offline.main([]) == 0
    assert "Точность на демо-наборе: 8/8" in capsys.readouterr().out

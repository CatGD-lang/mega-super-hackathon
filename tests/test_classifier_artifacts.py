"""Артефакт модели и docs/CLASSIFIER.md совпадают с тем, что выдают команды обучения и сравнения."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("sklearn", reason="модель: classifier_service/requirements.txt")

from classifier_service import train  # noqa: E402
from classifier_service.dataset import load_corpus  # noqa: E402
from classifier_service.engine import METRICS_PATH, MODEL_PATH, TextClassifier  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "CLASSIFIER.md"
sys.path.insert(0, str(ROOT / "scripts"))

_OUTPUT_ROW = re.compile(
    r"^(?P<name>\S.*?)\s+(?P<a>[\d.]+%)\s+(?P<b>[\d.]+%)\s+(?P<d>[+-][\d.]+%)$"
)


def _doc_table(heading: str) -> dict[str, list[str]]:
    """Первая таблица после заголовка, начинающегося с `heading`: имя строки -> ячейки."""
    lines = DOC.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(heading))
    rows: list[list[str]] = []
    for line in lines[start + 1 :]:
        if line.startswith("|"):
            rows.append([cell.strip() for cell in line.strip().strip("|").split("|")])
        elif rows or line.startswith("#"):
            break
    return {row[0]: row[1:] for row in rows[2:]}  # без заголовка и разделителя


def test_train_cli_creates_artifact_and_repeat_gives_same_numbers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert train.main(["--out-dir", str(tmp_path)]) == 0
    printed = capsys.readouterr().out
    model_file, metrics_file = tmp_path / MODEL_PATH.name, tmp_path / METRICS_PATH.name

    fresh = json.loads(metrics_file.read_text(encoding="utf-8"))
    assert fresh == json.loads(METRICS_PATH.read_text(encoding="utf-8"))
    assert json.dumps(fresh, ensure_ascii=False, indent=2) in printed
    assert model_file.stat().st_size < 1_000_000  # поэтому артефакт лежит в репозитории
    # Свежий артефакт совпадает с закоммиченным: meta (split) и предсказания на всём корпусе.
    assert train.compare_with_saved(TextClassifier.load(model_file), fresh, load_corpus()) == []

    # Повтор (--check) обучает заново, сверяет и ничего не перезаписывает.
    written = model_file.stat().st_mtime_ns
    assert train.main(["--check", "--out-dir", str(tmp_path)]) == 0
    assert "воспроизводится" in capsys.readouterr().out
    assert model_file.stat().st_mtime_ns == written


def test_check_reports_drift(tmp_path: Path) -> None:
    committed = json.loads(METRICS_PATH.read_text(encoding="utf-8"))
    shutil.copy(MODEL_PATH, tmp_path / MODEL_PATH.name)
    drifted = {**committed, "test": {**committed["test"], "f1": 0.99}}
    (tmp_path / METRICS_PATH.name).write_text(json.dumps(drifted), encoding="utf-8")

    problems = train.compare_with_saved(
        TextClassifier.load(MODEL_PATH), committed, load_corpus(), tmp_path
    )
    assert len(problems) == 1 and problems[0].startswith("metrics.json")


def test_model_artifact_is_not_gitignored() -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git не найден")
    result = subprocess.run(
        [git, "check-ignore", "-q", "--no-index", str(MODEL_PATH)], cwd=ROOT, check=False
    )
    if result.returncode == 128:
        pytest.skip("не git-репозиторий")
    assert result.returncode == 1, ".gitignore прячет classifier_service/model/model.pkl"


def test_docs_model_metrics_match_metrics_json() -> None:
    metrics = json.loads(METRICS_PATH.read_text(encoding="utf-8"))
    test = metrics["test"]
    examples = metrics["category_examples"]
    expected = {
        "Precision": [f"{test['precision']:.3f}"],
        "Recall": [f"{test['recall']:.3f}"],
        "F1": [f"{test['f1']:.3f}"],
        "Accuracy": [f"{test['accuracy']:.3f}"],
        "TP / FP / FN / TN": [f"{test['tp']} / {test['fp']} / {test['fn']} / {test['tn']}"],
        f"Точность категории среди найденных ({examples} примеров)": [
            f"{metrics['category_accuracy_on_detected']:.2f}"
        ],
    }
    assert _doc_table("## Метрики модели") == expected
    text = DOC.read_text(encoding="utf-8")
    assert f"(отложенная часть, {metrics['test_examples']} сообщений)" in text
    assert f"{metrics['train_examples']} train / {metrics['test_examples']} test" in text


async def test_docs_comparison_matches_metrics_compare_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import metrics

    assert await metrics.main(["--compare"]) == 0
    output = capsys.readouterr().out
    rows = [_OUTPUT_ROW.match(line) for line in output.splitlines()]
    script = {m["name"]: [m["a"], m["b"], m["d"]] for m in rows if m}

    assert len(script) == 6
    assert "обученная" in output  # по умолчанию --compare берёт настоящую модель, не оракул
    assert _doc_table("## Сравнение") == script

"""Пакет app.analysis не зависит от aiogram и от остального приложения."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ANALYSIS_DIR = ROOT / "app" / "analysis"

IMPORT_ALL_SCRIPT = """
import importlib
import pkgutil
import sys

sys.path.insert(0, sys.argv[1])  # -I игнорирует PYTHONPATH и cwd
sys.modules["aiogram"] = None  # любой import aiogram -> ImportError
import app.analysis as package

for info in pkgutil.walk_packages(package.__path__, "app.analysis."):
    importlib.import_module(info.name)
print("ok")
"""


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.append(node.module)
    return names


def test_analysis_imports_without_aiogram() -> None:
    result = subprocess.run(  # noqa: S603 - свой интерпретатор и фиксированный код
        [sys.executable, "-I", "-c", IMPORT_ALL_SCRIPT, str(ROOT)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_analysis_sources_do_not_import_aiogram_or_app() -> None:
    files = sorted(ANALYSIS_DIR.rglob("*.py"))
    assert files

    violations: list[str] = []
    for path in files:
        for name in _imported_modules(path):
            root = name.split(".")[0]
            outside_app = name == "app" or (
                name.startswith("app.") and not name.startswith("app.analysis")
            )
            if root == "aiogram" or outside_app:
                violations.append(f"{path.relative_to(ROOT)}: {name}")
    assert not violations, violations


TRAINER_DIR = ROOT / "trainer"

TRAINER_GENERATOR_SCRIPT = """
import sys

sys.path.insert(0, sys.argv[1])
sys.modules["aiogram"] = None  # генератор тренажёра не должен тянуть aiogram
import trainer.generate as generate
import trainer.leaks  # noqa: F401

assert generate.create_manager.__module__ == "app.analysis.manager"
print("ok")
"""


def test_trainer_generator_runs_on_core_without_aiogram() -> None:
    result = subprocess.run(  # noqa: S603 - свой интерпретатор и фиксированный код
        [sys.executable, "-I", "-c", TRAINER_GENERATOR_SCRIPT, str(ROOT)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_trainer_imports_core_instead_of_copying_it() -> None:
    files = sorted(TRAINER_DIR.glob("*.py"))
    assert files

    imported: set[str] = set()
    violations: list[str] = []
    for path in files:
        for name in _imported_modules(path):
            root = name.split(".")[0]
            imported.add(name)
            if root == "aiogram":
                violations.append(f"{path.name}: {name}")
            if root == "app" and not name.startswith("app.analysis"):
                violations.append(f"{path.name}: {name}")
    assert not violations, violations
    # Вердикт считает ядро, а не локальная копия.
    assert "app.analysis.manager" in imported
    assert "app.analysis.rules" in imported

    # Нет копий правил и нормализатора: только ссылка на исходный rules.json.
    assert not list(TRAINER_DIR.rglob("rules*.json"))
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        defined = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        assert not defined & {"normalize_text", "load_ruleset", "aggregate"}, path.name


def test_analysis_has_no_relative_imports_outside_package() -> None:
    # Относительный импорт глубже пакета analysis выходит в остальное приложение.
    violations: list[str] = []
    for path in sorted(ANALYSIS_DIR.rglob("*.py")):
        depth = len(path.relative_to(ANALYSIS_DIR).parts) - 1  # вложенность в analysis
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level > depth + 1:
                violations.append(f"{path.relative_to(ROOT)}: level={node.level}")
    assert not violations, violations

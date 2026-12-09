"""Генератор упражнений: воспроизводимость, схема, согласие с ядром анализа."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app.analysis.base import VerdictAction
from app.analysis.manager import AnalysisContext, create_manager
from app.analysis.rules import load_ruleset
from trainer.generate import LEVEL_IDS, OUTPUT_PATH, generate, render

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "trainer" / "exercises.schema.json"


def validate(value, schema: dict, root: dict, path: str = "$") -> list[str]:
    """Минимальная проверка по JSON Schema (подмножество, которое использует схема)."""
    if "$ref" in schema:
        target = root
        for part in schema["$ref"].removeprefix("#/").split("/"):
            target = target[part]
        return validate(value, target, root, path)

    errors: list[str] = []
    types = {
        "object": dict,
        "array": list,
        "string": str,
        "integer": int,
        "null": type(None),
    }
    if "type" in schema:
        names = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        ok = any(
            isinstance(value, types[name]) and not (name == "integer" and isinstance(value, bool))
            for name in names
        )
        if not ok:
            return [f"{path}: ожидался тип {names}, получено {type(value).__name__}"]
    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: ожидалось {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} вне {schema['enum']}")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            errors.append(f"{path}: строка короче {schema['minLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{path}: не подходит под {schema['pattern']}")
    if isinstance(value, int) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: меньше {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: больше {schema['maximum']}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            errors.append(f"{path}: меньше {schema['minItems']} элементов")
        if len(value) > schema.get("maxItems", len(value)):
            errors.append(f"{path}: больше {schema['maxItems']} элементов")
        if "items" in schema:
            for index, item in enumerate(value):
                errors.extend(validate(item, schema["items"], root, f"{path}[{index}]"))
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for name in schema.get("required", []):
            if name not in value:
                errors.append(f"{path}: нет поля {name}")
        if schema.get("additionalProperties") is False:
            for name in value:
                if name not in properties:
                    errors.append(f"{path}: лишнее поле {name}")
        for name, sub in properties.items():
            if name in value:
                errors.extend(validate(value[name], sub, root, f"{path}.{name}"))
    return errors


@pytest.fixture(scope="module")
def schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def document() -> dict:
    return json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def generated() -> dict:
    return generate()


def test_exercises_match_schema(document, schema) -> None:
    assert validate(document, schema, schema) == []


def test_validator_rejects_broken_document(document, schema) -> None:
    broken = json.loads(json.dumps(document))
    broken["exercises"][0]["answer"] = "maybe"
    del broken["exercises"][1]["explanation"]
    broken["exercises"][2]["extra"] = 1
    errors = validate(broken, schema, schema)
    assert len(errors) == 3


def test_committed_file_is_reproducible(generated) -> None:
    assert OUTPUT_PATH.read_text(encoding="utf-8") == render(generated)


def test_enough_exercises_on_every_level(document) -> None:
    exercises = document["exercises"]
    assert len(exercises) >= 40
    assert [level["id"] for level in document["levels"]] == list(LEVEL_IDS)
    for level in LEVEL_IDS:
        in_level = [e for e in exercises if e["level"] == level]
        assert len(in_level) >= 8, level
        answers = {e["answer"] for e in in_level}
        assert answers == {"safe", "danger"}, level


def test_ids_and_messages_are_unique(document) -> None:
    exercises = document["exercises"]
    assert len({e["id"] for e in exercises}) == len(exercises)
    assert len({e["message"] for e in exercises}) == len(exercises)


def test_obfuscated_level_names_the_technique(document) -> None:
    for exercise in document["exercises"]:
        assert bool(exercise["techniques"]) == (exercise["level"] == "obfuscated")
        if exercise["techniques"]:
            assert "Маскировка:" in exercise["explanation"]


def test_rules_in_exercises_exist_in_ruleset(document) -> None:
    ruleset = load_ruleset()
    for exercise in document["exercises"]:
        for rule in exercise["rules"]:
            known = ruleset.by_id[rule["id"]]
            assert rule["title"] == known.title
            assert rule["why"] == known.explain
        assert (exercise["answer"] == "danger") == bool(exercise["verdict"]["action"] != "allow")
        if exercise["answer"] == "danger":
            assert exercise["rules"], exercise["id"]
            assert exercise["rules"][0]["title"] in exercise["explanation"]


async def test_answers_match_live_core_verdict(document) -> None:
    """Ответ в файле совпадает с тем, что ядро скажет прямо сейчас."""
    manager = create_manager(load_ruleset())
    for exercise in document["exercises"]:
        verdict = await manager.analyze(AnalysisContext(text=exercise["message"]))
        assert verdict.action.value == exercise["verdict"]["action"], exercise["id"]
        assert verdict.score == exercise["verdict"]["score"], exercise["id"]
        expected = "safe" if verdict.action is VerdictAction.ALLOW else "danger"
        assert expected == exercise["answer"], exercise["id"]

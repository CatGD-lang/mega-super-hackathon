"""Веб-приложение тренажёра «факт или фейк».

Запуск из корня репозитория (не из каталога trainer/, иначе этот файл
затенит пакет app ядра анализа):

    .venv/Scripts/python.exe -m uvicorn trainer.app:app

Состояние (счётчик, ответы) хранится в браузере, на сервере нет БД:
FastAPI отдаёт готовый exercises.json и статику из trainer/static/.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles

TRAINER_DIR = Path(__file__).resolve().parent
EXERCISES_PATH = TRAINER_DIR / "exercises.json"
STATIC_DIR = TRAINER_DIR / "static"


def load_document(path: Path = EXERCISES_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def create_app(exercises_path: Path = EXERCISES_PATH) -> FastAPI:
    document = load_document(exercises_path)
    levels = document["levels"]
    exercises = document["exercises"]
    level_ids = {level["id"] for level in levels}

    app = FastAPI(title="Факт или фейк", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/api/health")
    def health() -> dict:
        return {"status": "ok", "exercises": len(exercises)}

    @app.get("/api/levels")
    def get_levels() -> dict:
        items = [
            {**level, "count": sum(1 for e in exercises if e["level"] == level["id"])}
            for level in levels
        ]
        return {"levels": items, "total": len(exercises), "thresholds": document["thresholds"]}

    @app.get("/api/exercises")
    def get_exercises(level: str | None = None) -> dict:
        if level is not None and level != "all" and level not in level_ids:
            raise HTTPException(status_code=404, detail="Неизвестный уровень сложности")
        selected = [e for e in exercises if level in (None, "all") or e["level"] == level]
        return {"level": level or "all", "exercises": selected}

    # Статику монтируем последней: маршруты /api/* имеют приоритет.
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
    return app


app = create_app()

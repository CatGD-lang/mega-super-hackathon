"""HTTP-сервис классификатора.

Запуск из корня репозитория (не из каталога classifier_service/):

    .venv/Scripts/python.exe -m uvicorn classifier_service.service:app --port 8080

Контракт совпадает с адаптером бота (app/analysis/detectors/classifier.py):
    POST /classify {"text": "..."} -> {"label": str, "score": 0..1, "categories": [str]}
В боте: CLASSIFIER_URL=http://127.0.0.1:8080/classify
"""

from __future__ import annotations

from fastapi import FastAPI
from pydantic import BaseModel, Field

from classifier_service.engine import MODEL_PATH, TextClassifier

MAX_REQUEST_TEXT = 10_000


class ClassifyRequest(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_REQUEST_TEXT)


class ClassifyResponse(BaseModel):
    label: str
    score: float = Field(ge=0.0, le=1.0)
    categories: list[str]


def create_app(classifier: TextClassifier | None = None) -> FastAPI:
    """Фабрика приложения; без аргумента грузит модель из classifier_service/model/."""
    model = classifier if classifier is not None else TextClassifier.load(MODEL_PATH)
    app = FastAPI(title="Classifier service", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "model": model.meta.get("name", "tfidf-logreg")}

    # Синхронный обработчик: FastAPI гонит его в threadpool, event loop не блокируется.
    @app.post("/classify", response_model=ClassifyResponse)
    def classify(request: ClassifyRequest) -> ClassifyResponse:
        prediction = model.predict(request.text)
        return ClassifyResponse(**prediction.to_payload())

    return app


def _default_app() -> FastAPI:
    return create_app()


def __getattr__(name: str) -> FastAPI:
    # Ленивое создание `app`, чтобы импорт модуля не требовал файла модели.
    if name == "app":
        instance = _default_app()
        globals()["app"] = instance
        return instance
    raise AttributeError(name)

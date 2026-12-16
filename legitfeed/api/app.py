"""FastAPI-приложение: тонкий слой над репозиторием и пайплайном.

Эндпоинты:
    GET  /health                       — живость
    GET  /api/sources                  — реестр источников из БД
    GET  /api/stats                    — сводка (документы/аномалии/датасет)
    GET  /api/runs                     — журнал прогонов пайплайна
    GET  /api/documents                — очищенные документы (пагинация)
    GET  /api/anomalies                — аномалии с объяснениями
    GET  /api/dataset/preview          — первые N строк датасета
    GET  /api/dataset/quality          — отчёт качества датасета
    GET  /api/dataset/download/{name}  — скачать артефакт датасета
    GET  /api/configs                  — список редактируемых YAML-конфигов
    GET  /api/configs/{name}           — прочитать конфиг (+ revision)
    PUT  /api/configs/{name}           — полностью заменить конфиг (валидация + revision)
    POST /api/configs/{name}/items     — добавить элемент в список
    PATCH /api/configs/{name}/items/{item_id} — точечно обновить элемент
    DELETE /api/configs/{name}/items/{item_id} — удалить элемент
    GET  /api/configs/schemas          — JSON-схемы моделей (для форм фронтенда)
    POST /api/pipeline/run             — запустить пайплайн (выбор этапов/типов/источников)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from config.settings import get_settings
from legitfeed import __version__
from legitfeed.api import configs as cfg_service
from legitfeed.storage.repository import Repository

app = FastAPI(
    title="LegitFeed API",
    version=__version__,
    description=(
        "MVP: легитимный сбор открытых фидов, очистка, объяснимые аномалии "
        "и подготовка датасета для ML. Все источники проходят правовой аудит."
    ),
)
router = APIRouter(prefix="/api")
_repo = Repository()


# ---------- обработчики ошибок сервиса конфигов ----------


@app.exception_handler(cfg_service.ConfigNotFound)
async def _cfg_not_found(_: Request, exc: cfg_service.ConfigNotFound) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(cfg_service.ConfigConflict)
async def _cfg_conflict(_: Request, exc: cfg_service.ConfigConflict) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(cfg_service.ConfigValidationError)
async def _cfg_validation(_: Request, exc: cfg_service.ConfigValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"detail": str(exc), "errors": exc.errors},
    )


def get_repo() -> Repository:
    return _repo



@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": __version__, "database": get_settings().database_url}


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    s = _repo.summary()
    return f"""
    <html><head><meta charset="utf-8"><title>LegitFeed</title>
    <style>body{{font-family:system-ui;margin:2rem;max-width:900px}}
    code{{background:#f3f4f6;padding:.1rem .3rem;border-radius:4px}}</style></head>
    <body>
      <h1>LegitFeed v{__version__}</h1>
      <p>Легитимный сбор данных из открытых фидов и подготовка датасетов для ИИ.</p>
      <h2>Состояние</h2>
      <ul>
        <li>Документы: <b>{s['documents']}</b></li>
        <li>Аномалии: <b>{s['anomalies']}</b></li>
        <li>Строки датасета: <b>{s['dataset_rows']}</b></li>
      </ul>
      <h2>Эндпоинты</h2>
      <ul>
        <li><code>GET /docs</code> — OpenAPI UI</li>
        <li><code>GET /api/sources</code></li>
        <li><code>GET /api/documents?limit=10</code></li>
        <li><code>GET /api/anomalies?only=true</code></li>
        <li><code>GET /api/dataset/preview</code></li>
        <li><code>GET /api/dataset/quality</code></li>
        <li><code>GET /api/configs</code> — редактируемые конфиги</li>
        <li><code>GET /api/configs/{{name}}</code></li>
        <li><code>PUT /api/configs/{{name}}?revision=...</code></li>
        <li><code>PATCH /api/configs/{{name}}/items/{{item_id}}</code></li>
        <li><code>POST /api/pipeline/run</code></li>
      </ul>
    </body></html>
    """


@router.get("/sources")
def list_sources() -> list[dict]:
    return get_repo().list_sources()


@router.get("/stats")
def stats() -> dict:
    return get_repo().summary()


@router.get("/runs")
def runs(limit: int = Query(20, ge=1, le=200)) -> list[dict]:
    return get_repo().last_runs(limit)


@router.get("/documents")
def documents(
    source_id: str | None = None,
    limit: int = Query(20, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict:
    docs = get_repo().load_documents(source_id)
    page = docs[offset : offset + limit]
    return {
        "total": len(docs),
        "limit": limit,
        "offset": offset,
        "items": [
            {
                "doc_id": d.doc_id,
                "source_id": d.source_id,
                "title": d.title,
                "url": d.url,
                "language": d.language,
                "published_at": d.published_at,
                "word_count": d.word_count,
                "pii_masked": d.pii_masked,
                "excerpt": d.summary[:300],
            }
            for d in page
        ],
    }


@router.get("/anomalies")
def anomalies(only: bool = False, limit: int = Query(50, ge=1, le=500)) -> list[dict]:
    return get_repo().load_anomalies(only_anomalies=only)[:limit]


@router.get("/dataset/preview")
def dataset_preview(limit: int = Query(10, ge=1, le=200)) -> dict:
    rows = get_repo().load_dataset()
    return {"total": len(rows), "items": rows[:limit]}


@router.get("/dataset/quality")
def dataset_quality() -> JSONResponse:
    path = get_settings().path("datasets") / "quality_report.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail="quality_report.json не найден — запустите пайплайн")
    return JSONResponse(json.loads(path.read_text(encoding="utf-8")))


@router.get("/dataset/download/{name}")
def dataset_download(name: str) -> FileResponse:
    allowed = {"dataset.jsonl", "dataset.csv", "train.jsonl", "val.jsonl", "test.jsonl",
               "dataset_meta.json", "dataset_card.md", "quality_report.json"}
    if name not in allowed:
        raise HTTPException(status_code=404, detail="неизвестный артефакт")
    path: Path = get_settings().path("datasets") / name
    if not path.exists():
        raise HTTPException(status_code=404, detail="файл не найден")
    return FileResponse(path, filename=name)


@router.post("/pipeline/run")
def pipeline_run(
    offline: bool = True,
    strict_audit: bool = True,
    stages: str | None = None,
    collect_types: str | None = None,
    source_ids: str | None = None,
    live_log: bool = False,
) -> dict:
    """Запустить пайплайн.

    Args:
        offline: без выхода в сеть (фикстуры) — по умолчанию True.
        strict_audit: требовать правовой аудит источника.
        stages: этапы через запятую (audit,collect,clean,detect,dataset).
        collect_types: типы сбора через запятую (rss,api,pages,datasets,crawl).
        source_ids: ограничить источники списком source_id через запятую.
        live_log: вернуть live-лог сбора (url, status, title) в ответе.
    """
    import os

    from config.settings import reset_settings_cache

    os.environ["LEGITFEED_OFFLINE"] = "true" if offline else "false"
    reset_settings_cache()

    from legitfeed.pipeline.runner import Pipeline

    stage_tuple = tuple(s.strip() for s in stages.split(",") if s.strip()) if stages else (
        "audit", "collect", "clean", "detect", "dataset"
    )
    type_list = [s.strip() for s in collect_types.split(",") if s.strip()] if collect_types else None
    allowed_ids = {s.strip() for s in source_ids.split(",") if s.strip()} if source_ids else None

    live_events: list[dict] = []

    def _live(url, status, title) -> None:  # noqa: ANN001 - колбэк пайплайна
        live_events.append({"url": url, "status": status, "title": title})

    pipeline = Pipeline()
    if allowed_ids:
        pipeline = _restrict_sources(pipeline, allowed_ids)

    result = pipeline.run(
        stages=stage_tuple,
        strict_audit=strict_audit,
        collect_types=type_list,
        live_callback=_live if live_log else None,
    )
    summary = result.summary()
    summary["live_log"] = live_events if live_log else None
    return summary


def _restrict_sources(pipeline, allowed_ids: set[str]):
    """Оставить в реестре/спецификациях только выбранные source_id."""
    from legitfeed.collect.specs import (
        load_api_specs,
        load_crawl_specs,
        load_dataset_specs,
        load_page_specs,
    )
    from legitfeed.legal.registry import SourceRegistry

    registry = pipeline.registry
    sources = {sid: s for sid, s in registry.sources.items() if sid in allowed_ids}
    feeds = [f for f in registry.feeds if f.source_id in allowed_ids]
    pipeline.registry = SourceRegistry(sources, feeds)

    # Спецификации API/страниц/датасетов/краула загружаются внутри пайплайна:
    # подменяем загрузчики, чтобы «лишние» источники не собирались.
    loaders = {
        "load_api_specs": lambda: [s for s in load_api_specs() if s.source_id in allowed_ids],
        "load_page_specs": lambda: [s for s in load_page_specs() if s.source_id in allowed_ids],
        "load_dataset_specs": lambda: [s for s in load_dataset_specs() if s.source_id in allowed_ids],
        "load_crawl_specs": lambda: [s for s in load_crawl_specs() if s.source_id in allowed_ids],
    }
    pipeline._spec_loaders = loaders
    return pipeline


# ---------- конфиги (editable YAML) ----------


@router.get("/configs")
def configs_list() -> list[dict]:
    """Список редактируемых конфигов с ревизией и количеством элементов."""
    return cfg_service.list_configs()


@router.get("/configs/schemas")
def configs_schemas() -> dict[str, Any]:
    """JSON-схемы моделей конфигов (для автогенерации форм на фронтенде)."""
    return cfg_service.describe_models()


@router.get("/configs/{name}")
def configs_get(name: str) -> dict:
    """Прочитать конфиг: list-конфиги -> items, legal_policy -> data."""
    return cfg_service.get_config(name)


@router.put("/configs/{name}")
def configs_replace(
    name: str,
    payload: dict = Body(...),
    revision: str | None = Query(None, description="ревизия из GET (оптимистичная блокировка)"),
) -> dict:
    """Полностью заменить конфиг. Тело: ``{"items": [...]}``, список или объект (legal_policy)."""
    return cfg_service.replace_config(name, payload, revision=revision)


@router.patch("/configs/{name}")
def configs_patch_object(
    name: str,
    patch: dict = Body(...),
    revision: str | None = Query(None, description="ревизия из GET (оптимистичная блокировка)"),
) -> dict:
    """Точечно обновить объект-конфиг (``legal_policy``): ``{"attribution": {...}}``."""
    return cfg_service.patch_item(name, "", patch, revision=revision)


@router.post("/configs/{name}/items", status_code=201)
def configs_create_item(name: str, item: dict = Body(...)) -> dict:
    """Добавить элемент в список конфига (с валидацией моделью пайплайна)."""
    return cfg_service.create_item(name, item)


@router.patch("/configs/{name}/items/{item_id}")
def configs_patch_item(
    name: str,
    item_id: str,
    patch: dict = Body(...),
    revision: str | None = Query(None, description="ревизия из GET (оптимистичная блокировка)"),
) -> dict:
    """Обновить поля элемента, например ``{"enabled": false}``."""
    return cfg_service.patch_item(name, item_id, patch, revision=revision)


@router.delete("/configs/{name}/items/{item_id}")
def configs_delete_item(name: str, item_id: str) -> dict:
    """Удалить элемент из списка конфига."""
    return cfg_service.delete_item(name, item_id)



app.include_router(router)

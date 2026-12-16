# Архитектура LegitFeed

## Обзор

Непрерывный, юридически корректный мониторинг
классифицированных открытых источников (RSS/Atom-фидов) с очисткой, объяснением
аномалий и формированием датасета для ML.

Принципы проектирования:

* **Fail-closed по умолчанию** в юридическом слое: неизвестность трактуется как
  запрет, а не разрешение.
* **Provenance everywhere**: каждая запись датасета несёт `url`, `license`,
  `license_url`, `snapshot_at`.
* **Минимизация данных (152-ФЗ)**: храним только очищенный, маскированный текст.
* **Воспроизводимость**: каждый прогон пишет JSONL-артефакты в `data/` и строку
  в `pipeline_runs`.

## Компоненты

```
                           ┌────────────────────────────────────────┐
                           │              config/                  │
                           │  sources.yaml  feeds.yaml             │
                           │  legal_policy.yaml  settings.py       │
                           └───────────────────┬────────────────────┘
                                               │
        ┌──────────────────────────────────────▼──────────────┐
        │  legal/  (этап 0 — правовой аудит)                  │
        │  robots.py        RFC 9309: группы, wildcard, $,     │
        │                   longest-match, Crawl-delay,        │
        │                   Request-rate, fail-closed          │
        │  tos.py           эвристики запрета/разрешения ToS   │
        │  policy.py        машиночитаемая политика, страж      │
        │  auditor.py       AuditResult: allowed + причины      │
        │  auditor_report.py Markdown/JSON отчёт аудита         │
        └───────────────────────┬─────────────────────────────┘
                                │ allowed?
        ┌───────────────────────▼─────────────────────────────┐
        │  collect/ (этап 1 — легитимный сбор)                 │
        │  http_client.py    RateLimiter + backoff + Retry-    │
        │                    After + дисковый кэш; НЕ умеет    │
        │                    обходить блокировки                │
        │  feed_collector.py feedparser, фикстуры, аудит-гейт  │
        │  api_collector.py  публичные JSON API (items_path)   │
        │  html_collector.py извлечение текста из HTML         │
        │  dataset_importer  локальные/URL/HuggingFace датасеты│
        │  specs.py          конфиги apis/pages/datasets.yaml  │
        │  secrets.py        секреты API из env (не из конфига) │
        │  pagination.py     многостраничный сбор (page/offset/ │
        │                    next_link)                         │
        │  browser.py        Playwright-рендер (опционально)    │
        │  crawl/spider.py   Scrapy-краулинг (опционально)      │
        └───────────────────────┬─────────────────────────────┘
                                │ RawItem[]
        ┌───────────────────────▼─────────────────────────────┐
        │  etl/ (этап 2 — очистка)                            │
        │  pii.py            маскирование ПДн (email/phone/   │
        │                    snils/passport/ip/token)         │
        │  cleaner.py        HTML→текст, Unicode-нормализация,│
        │                   язык, SimHash-дедуп, excerpt-limit│
        └───────────────────────┬─────────────────────────────┘
                                │ CleanDoc[]
        ┌───────────────────────▼─────────────────────────────┐
        │  anomaly/ (этап 3 — аномалии + объяснения)          │
        │  rules.py          детерминированные проверки       │
        │  detector.py       z-score + TF-IDF центроид +      │
        │                    объяснения на естественном языке │
        └───────────────────────┬─────────────────────────────┘
                                │ AnomalyRecord[]
        ┌───────────────────────▼─────────────────────────────┐
        │  storage/ (этап 4 — хранение)                       │
        │  models.py         ORM (sources/documents/anomalies/│
        │                    dataset_rows/pipeline_runs)      │
        │  repository.py     фасад поверх SQLAlchemy          │
        └───────────────────────┬─────────────────────────────┘
                                │
        ┌───────────────────────▼─────────────────────────────┐
        │  dataset/ (этап 5 — разметка и датасет)             │
        │  labeling.py       weak supervision, сплиты         │
        │  validation.py     Pandas-валидация (схема, ПДн,    │
        │                    дубли, leakage, баланс)          │
        │  builder.py      JSONL/CSV/train/val/test + DataCard│
        └───────────────────────┬─────────────────────────────┘
                                │
        ┌─────────────────────────▼─────────────────────────────┐
        │  api/ FastAPI    scheduler/ APScheduler   cli.py      │
        │  api/configs.py  — CRUD YAML-конфигов (валидация      │
        │  моделями, revision, атомарная запись, сброс кэшей)   │
        └───────────────────────────────────────────────────────┘
```

Оркестрация всех этапов — `pipeline/runner.py` (`Pipeline.run(...)`).

## Поток данных

1. `config/sources.yaml` → реестр источников (правовой статус обязателен).
2. `audit_source()` → `AuditResult`; если `allowed=False` — сбор не выполняется.
3. `FeedCollector.collect_one()` → вежливый HTTP-запрос (или фикстура) → `RawItem`.
4. `dedupe_raw()` → точная дедупликация внутри прогона.
5. `Cleaner.clean_many()` → `CleanDoc` (ПДн замаскированы, дубликаты отброшены).
6. `AnomalyDetector.detect_many()` → `AnomalyRecord` с объяснениями.
7. `build_dataset()` → разметка, сплиты, валидация, экспорт.

## Ключевые решения

* **Свой parser robots.txt вместо библиотеки**: правила RFC 9309 тестируемы
  построчно, что критично для юридических требований.
* **Свой TF-IDF вместо sklearn**: меньше зависимостей, детерминированные
  объяснения аномалий.
* **SQLite по умолчанию, PostgreSQL в проде** через `LEGITFEED_DATABASE_URL`
  (SQLAlchemy-абстракция, compose-файл прилагается).
* **Offline-режим** (`LEGITFEED_OFFLINE=true`): вся демонстрация и CI работают
  на фикстурах без сети.

## Развёртывание

См. `README.md` (локально) и `docker-compose.yml` (контейнер).

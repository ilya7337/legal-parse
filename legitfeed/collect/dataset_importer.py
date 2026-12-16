"""Импорт готовых датасетов из URL (CSV/JSONL).

Принципы:
- Только URL (локальные файлы и HuggingFace удалены)
- Автоматическая валидация данных при загрузке
- Live-отчёт: печатает статус после каждой записи
"""

from __future__ import annotations

import csv
import io
import json as _json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from config.settings import Settings, get_settings
from legitfeed.collect.feed_collector import CollectionResult, CollectionStats, load_fixture
from legitfeed.collect.http_client import PoliteHttpClient
from legitfeed.collect.specs import DatasetSpec, parse_datetime, resolve_path
from legitfeed.legal.auditor import AuditResult, RobotsFetcher, audit_source
from legitfeed.legal.policy import LegalPolicy, load_policy
from legitfeed.legal.registry import Source
from legitfeed.models import RawItem, text_hash

logger = logging.getLogger(__name__)


@dataclass
class ImportStats:
    """Статистика импорта датасета."""
    source_id: str
    rows_fetched: int = 0
    rows_valid: int = 0
    rows_invalid: int = 0
    items_collected: int = 0
    started_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))
    finished_at: str = ""

    def as_dict(self) -> dict:
        return {
            "source_id": self.source_id,
            "rows_fetched": self.rows_fetched,
            "rows_valid": self.rows_valid,
            "rows_invalid": self.rows_invalid,
            "items_collected": self.items_collected,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


def _detect_fmt(spec: DatasetSpec, text: str | None = None) -> str:
    """Определяет формат по расширению или содержимому."""
    if spec.fmt != "auto":
        return spec.fmt
    suffix = (spec.path or "").lower().split("?")[0]
    for fmt in ("jsonl", "json", "csv"):
        if suffix.endswith(fmt):
            return fmt
    if text:
        if text.lstrip()[:1] in "[{":
            return "json"
    return "jsonl"


def parse_rows(text: str, fmt: str) -> list[dict]:
    """Парсит текст в список dict."""
    if fmt == "jsonl":
        return [_json.loads(line) for line in text.splitlines() if line.strip()]
    if fmt == "json":
        data = _json.loads(text)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for val in data.values():
                if isinstance(val, list):
                    return val
            return [data]
        return []
    if fmt == "csv":
        reader = csv.DictReader(io.StringIO(text))
        return [dict(row) for row in reader]
    raise ValueError(f"неподдерживаемый формат: {fmt}")


def _s(value) -> str:
    if value is None or isinstance(value, (dict, list, bool)):
        return ""
    return str(value).strip()


def to_raw_item(row: dict, source: Source, spec: DatasetSpec) -> RawItem | None:
    """Конвертирует строку датасета в RawItem."""
    f = spec.fields
    title = _s(resolve_path(row, f.title))
    text = _s(resolve_path(row, f.text))
    url = _s(resolve_path(row, f.url))
    author = _s(resolve_path(row, f.author)) or None
    published = parse_datetime(resolve_path(row, f.published_at))

    if not text and not title:
        return None
    if not text and title:
        text = title
    if not url:
        url = f"https://{source.id}.invalid/item/{text_hash(title or text)[:16]}"

    return RawItem(
        source_id=source.id,
        title=title[:1024],
        link=url,
        summary_html=text,
        published_at=published,
        author=author,
        tags=[],
        license=source.license,
        license_url=source.license_url,
    ).ensure_hash()


class DatasetImporter:
    """Загрузка готовых датасетов из URL (CSV/JSONL)."""

    def __init__(
        self,
        settings: Settings | None = None,
        policy: LegalPolicy | None = None,
        client: PoliteHttpClient | None = None,
        robots_fetcher: RobotsFetcher | None = None,
    ):
        self.settings = settings or get_settings()
        self.policy = policy or load_policy()
        self.client = client or PoliteHttpClient(self.settings, self.policy)
        self.robots_fetcher = robots_fetcher

    def _fetch_rows(self, spec: DatasetSpec) -> list[dict]:
        """Загружает rows из URL."""
        text: str | None = None
        if not self.settings.offline:
            result = self.client.get(spec.path)
            if result.ok:
                text = result.text
        if text is None and spec.fixture:
            text = load_fixture(spec.fixture)
        if text is None:
            raise RuntimeError("URL-датасет недоступен (offline без fixture)")
        return parse_rows(text, _detect_fmt(spec, text))

    def collect_one(
        self, spec: DatasetSpec, source: Source, live_callback=None
    ) -> tuple[list[RawItem], AuditResult, ImportStats]:
        """Сбор одного датасета из URL."""
        audit = audit_source(
            source, paths=[], check_robots=False, policy=self.policy,
            robots_fetcher=self.robots_fetcher, strict=True,
        )
        stats = ImportStats(source_id=source.id)
        if not audit.allowed:
            stats.rows_invalid = 1
            stats.finished_at = datetime.now(UTC).isoformat(timespec="seconds")
            return [], audit, stats

        try:
            rows = self._fetch_rows(spec)
        except Exception as exc:  # noqa: BLE001
            stats.rows_invalid = 1
            stats.finished_at = datetime.now(UTC).isoformat(timespec="seconds")
            return [], audit, stats

        stats.rows_fetched = len(rows)
        if spec.limit > 0:
            rows = rows[: spec.limit]

        items: list[RawItem] = []
        for i, row in enumerate(rows):
            try:
                item = to_raw_item(row, source, spec)
                if item is not None:
                    items.append(item)
                    stats.rows_valid += 1
                    stats.items_collected += 1
                    if live_callback:
                        live_callback(item.link, "collected", item.title or "")
                else:
                    stats.rows_invalid += 1
                    if live_callback:
                        live_callback(row.get("url", f"row_{i}"), "skipped", "invalid data")
            except Exception:
                stats.rows_invalid += 1
                if live_callback:
                    live_callback(row.get("url", f"row_{i}"), "failed", "parse error")

        stats.finished_at = datetime.now(UTC).isoformat(timespec="seconds")
        return items, audit, stats

    def collect(
        self,
        pairs: list[tuple[DatasetSpec, Source]],
        live_callback=None,
    ) -> CollectionResult:
        result = CollectionResult()
        for spec, source in pairs:
            items, audit, stats = self.collect_one(spec, source, live_callback=live_callback)
            result.items.extend(items)
            result.audits.append(audit)
            result.stats.append(stats.as_dict())
        result.client_stats = dict(self.client.stats)
        return result

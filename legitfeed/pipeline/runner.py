"""Оркестратор пайплайна: связывает все этапы и сохраняет в БД.

Без промежуточных файлов — все данные обрабатываются in-memory и сохраняются
только в базу данных.
"""

from __future__ import annotations

import sys
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from config.settings import Settings, get_settings
from legitfeed.anomaly.detector import AnomalyDetector
from legitfeed.collect.api_collector import APICollector
from legitfeed.collect.crawler import Crawler
from legitfeed.collect.dataset_importer import DatasetImporter
from legitfeed.collect.feed_collector import FeedCollector, dedupe_raw
from legitfeed.collect.html_collector import HTMLCollector
from legitfeed.collect.http_client import PoliteHttpClient
from legitfeed.collect.specs import load_api_specs, load_crawl_specs, load_dataset_specs, load_page_specs
from legitfeed.dataset.builder import DatasetBundle, build_dataset
from legitfeed.etl.cleaner import Cleaner
from legitfeed.legal.auditor import AuditResult, RobotsFetcher, audit_source
from legitfeed.legal.auditor_report import build_report
from legitfeed.legal.policy import LegalPolicy, load_policy
from legitfeed.legal.registry import SourceRegistry, load_registry
from legitfeed.models import AnomalyRecord, CleanDoc, RawItem
from legitfeed.storage.repository import Repository


@dataclass
class PipelineResult:
    run_id: str
    audits: list[AuditResult] = field(default_factory=list)
    raw_items: list[RawItem] = field(default_factory=list)
    docs: list[CleanDoc] = field(default_factory=list)
    anomalies: list[AnomalyRecord] = field(default_factory=list)
    dataset: DatasetBundle | None = None
    stages: dict[str, dict] = field(default_factory=dict)

    def summary(self) -> dict:
        return {
            "run_id": self.run_id,
            "audited_sources": len(self.audits),
            "allowed_sources": sum(1 for a in self.audits if a.allowed),
            "denied_sources": sum(1 for a in self.audits if not a.allowed),
            "raw_items": len(self.raw_items),
            "clean_docs": len(self.docs),
            "anomalies": sum(1 for a in self.anomalies if a.is_anomaly),
            "dataset_rows": len(self.dataset.rows) if self.dataset else 0,
            "validation_passed": self.dataset.report.passed if self.dataset else None,
            "stages": self.stages,
        }


def _collection_stats(result) -> dict:
    """Статистика одного CollectionResult (api/page/dataset)."""
    sources = []
    for s in result.stats:
        if hasattr(s, "as_dict"):
            sources.append(s.as_dict())
        elif isinstance(s, dict):
            sources.append(s)
    return {
        "sources": sources,
        "total_items": len(result.items),
    }


class Pipeline:
    """Полный конвейер «от фида до датасета» — только in-memory + БД."""

    def __init__(
        self,
        settings: Settings | None = None,
        policy: LegalPolicy | None = None,
        registry: SourceRegistry | None = None,
        repository: Repository | None = None,
    ):
        self.settings = settings or get_settings()
        self.policy = policy or load_policy()
        self.registry = registry or load_registry()
        self.repo = repository or Repository()
        robots_fetcher = RobotsFetcher()
        client = PoliteHttpClient(self.settings, self.policy)
        self.collector = FeedCollector(self.settings, self.policy, client=client, robots_fetcher=robots_fetcher)
        self.api_collector = APICollector(self.settings, self.policy, client=client, robots_fetcher=robots_fetcher)
        self.html_collector = HTMLCollector(self.settings, self.policy, client=client, robots_fetcher=robots_fetcher)
        self.dataset_importer = DatasetImporter(self.settings, self.policy, client=client, robots_fetcher=robots_fetcher)
        self.crawler = Crawler(self.settings, self.policy, client=client, robots_fetcher=robots_fetcher)
        self.cleaner = Cleaner(self.settings, self.policy)
        self.detector = AnomalyDetector(
            z_threshold=self.settings.zscore_threshold,
            min_history=self.settings.anomaly_min_history,
            min_chars=self.settings.min_text_chars,
        )

    # ---------- этапы ----------

    def stage_audit(self, strict: bool = True) -> list[AuditResult]:
        fetcher = self.collector.robots_fetcher
        results = []
        for source in self.registry.sources.values():
            check_robots = source.kind != "dataset"
            results.append(
                audit_source(
                    source, policy=self.policy, robots_fetcher=fetcher,
                    strict=strict, check_robots=check_robots,
                )
            )
        # Сохраняем отчёт аудита в БД (не в файл)
        build_report(results, self.policy)
        return results

    def stage_collect_all(
        self,
        live_callback=None,
        collect_types: list[str] | None = None,
    ) -> tuple[list[RawItem], list[AuditResult], dict]:
        """
        Собрать данные из выбранных источников.

        Args:
            live_callback: callback(url, status, title) для live-отчёта
            collect_types: список типов источников для сбора.
                          Если None или пустой — собирает всё.
                          Возможные значения: "rss", "api", "pages", "datasets", "crawl"
        """
        if not collect_types:
            collect_types = ["rss", "api", "pages", "datasets", "crawl"]

        all_raw: list[RawItem] = []
        all_audits: list[AuditResult] = []
        stats: dict = {}

        # 1. RSS-фиды
        if "rss" in collect_types:
            feed_pairs = self.registry.enabled()
            for source, _ in feed_pairs:
                self.repo.upsert_source(source)
            feed_result = self.collector.collect(feed_pairs)
            all_raw.extend(feed_result.items)
            all_audits.extend(feed_result.audits)
            stats["feeds"] = feed_result.stats_dict()

        # 2. API
        if "api" in collect_types:
            api_pairs = self._enabled_specs(self._load_specs("api", load_api_specs))
            for _, source in api_pairs:
                self.repo.upsert_source(source)
            api_result = self.api_collector.collect(api_pairs)
            all_raw.extend(api_result.items)
            all_audits.extend(api_result.audits)
            stats["apis"] = _collection_stats(api_result)

        # 3. HTML-страницы (просто парсит указанные страницы)
        if "pages" in collect_types:
            page_pairs = self._enabled_specs(self._load_specs("pages", load_page_specs))
            for _, source in page_pairs:
                self.repo.upsert_source(source)
            page_result = self.html_collector.collect(page_pairs)
            all_raw.extend(page_result.items)
            all_audits.extend(page_result.audits)
            stats["pages"] = _collection_stats(page_result)

        # 4. Готовые датасеты (URL-based)
        if "datasets" in collect_types:
            ds_pairs = self._enabled_specs(self._load_specs("datasets", load_dataset_specs))
            for _, source in ds_pairs:
                self.repo.upsert_source(source)
            ds_result = self.dataset_importer.collect(ds_pairs, live_callback=live_callback)
            all_raw.extend(ds_result.items)
            all_audits.extend(ds_result.audits)
            stats["datasets"] = _collection_stats(ds_result)

        # 5. Краулер (паук по домену)
        if "crawl" in collect_types:
            crawl_specs = self._load_specs("crawl", load_crawl_specs)
            for spec in crawl_specs:
                if not getattr(spec, "enabled", True):
                    continue
                try:
                    source = self.registry.get(spec.source_id)
                except KeyError:
                    continue
                self.repo.upsert_source(source)
                crawl_result = self.crawler.collect(
                    source, spec.start_url, max_pages=spec.max_pages, live_callback=live_callback
                )
                all_raw.extend(crawl_result.items)
                all_audits.extend(crawl_result.audits)
                stats["crawl"] = _collection_stats(crawl_result)

        # Дедупликация
        deduped = dedupe_raw(all_raw)
        stats["total_items"] = len(deduped)
        return deduped, all_audits, stats

    def _enabled_specs(self, specs):
        """Отфильтровать включённые спецификации и подставить Source по source_id."""
        pairs = []
        for spec in specs:
            if not getattr(spec, "enabled", True):
                continue
            try:
                source = self.registry.get(spec.source_id)
            except KeyError:
                continue
            pairs.append((spec, source))
        return pairs

    def _load_specs(self, name: str, default_loader):
        """Загрузить спецификации через подменяемый загрузчик (для API-фильтра источников)."""
        loader = getattr(self, "_spec_loaders", {}).get(name, default_loader)
        return loader()

    def stage_clean(self, raw_items: list[RawItem]) -> tuple[list[CleanDoc], dict]:
        self.cleaner = Cleaner(self.settings, self.policy)
        docs, stats = self.cleaner.clean_many(raw_items)
        # Сохраняем только в БД
        inserted = self.repo.upsert_documents(docs)
        out = stats.as_dict()
        out["inserted_to_db"] = inserted
        return docs, out

    def stage_detect(self, docs: list[CleanDoc]) -> tuple[list[AnomalyRecord], dict]:
        records, profile = self.detector.detect_many(docs)
        # Сохраняем только в БД
        self.repo.upsert_anomalies(records)
        stats: dict = {
            "total": len(records),
            "anomalies": sum(1 for r in records if r.is_anomaly),
            "avg_score": round(sum(r.score for r in records) / len(records), 3)
            if records
            else 0.0,
            "corpus_top_terms": profile.global_centroid.top_terms(10)
            if profile.global_centroid
            else [],
        }
        return records, stats

    def stage_dataset(
        self, docs: list[CleanDoc], anomalies: list[AnomalyRecord]
    ) -> DatasetBundle:
        bundle = build_dataset(docs, anomalies, self.settings)
        # Сохраняем только в БД
        self.repo.replace_dataset(bundle.rows)
        return bundle

    # ---------- прогон ----------

    def run(
        self,
        *,
        stages: tuple[str, ...] = ("audit", "collect", "clean", "detect", "dataset"),
        strict_audit: bool = True,
        live_callback=None,
        collect_types: list[str] | None = None,
    ) -> PipelineResult:
        run_id = uuid.uuid4().hex[:16]
        result = PipelineResult(run_id=run_id)
        self.repo.start_run(f"{run_id}:pipeline", "pipeline")

        try:
            raw_items: list[RawItem] = []
            docs: list[CleanDoc] = []

            # 1. Аудит
            if "audit" in stages or "collect" in stages:
                audits = self.stage_audit(strict=strict_audit)
                result.audits = audits
                result.stages["audit"] = {
                    "total": len(audits),
                    "allowed": sum(1 for a in audits if a.allowed),
                    "denied": sum(1 for a in audits if not a.allowed),
                    "reasons_denied": {a.source_id: a.reasons for a in audits if not a.allowed},
                }

            # 2. Сбор
            if "collect" in stages:
                raw_items, audits, stats = self.stage_collect_all(
                    live_callback=live_callback,
                    collect_types=collect_types,
                )
                if not result.audits:
                    result.audits = audits
                result.raw_items = raw_items
                result.stages["collect"] = stats

            # 3. Очистка
            if "clean" in stages:
                if not raw_items:
                    print("Нет данных для очистки. Сначала выполните: collect", file=sys.stderr)
                    self.repo.finish_run(f"{run_id}:pipeline", "failed", result.summary(), "Нет данных для очистки")
                    return result
                docs, stats = self.stage_clean(raw_items)
                result.docs = docs
                result.stages["clean"] = stats

            # 4. Детекция аномалий
            anomalies: list[AnomalyRecord] = []
            if "detect" in stages:
                if not docs:
                    print("Нет документов для анализа. Сначала: clean", file=sys.stderr)
                    self.repo.finish_run(f"{run_id}:pipeline", "failed", result.summary(), "Нет документов для анализа")
                    return result
                anomalies, stats = self.stage_detect(docs)
                result.anomalies = anomalies
                result.stages["detect"] = stats

            # 5. Датасет
            if "dataset" in stages:
                if not docs:
                    print("Нет документов для датасета. Сначала: clean", file=sys.stderr)
                    self.repo.finish_run(f"{run_id}:pipeline", "failed", result.summary(), "Нет документов для датасета")
                    return result
                bundle = self.stage_dataset(docs, anomalies)
                result.dataset = bundle
                result.stages["dataset"] = bundle.summary()

            result.stages["run_finished_at"] = datetime.now(UTC).isoformat(timespec="seconds")
            self.repo.finish_run(f"{run_id}:pipeline", "success", result.summary())
            return result

        except Exception as exc:
            self.repo.finish_run(f"{run_id}:pipeline", "failed", result.summary(), str(exc))
            raise


def run_full_pipeline(**kwargs) -> PipelineResult:
    return Pipeline().run(**kwargs)

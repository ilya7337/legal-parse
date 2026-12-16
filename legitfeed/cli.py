"""CLI: управление пайплайном, аудитом и датасетом.

Все данные обрабатываются in-memory и сохраняются только в БД.
Никаких промежуточных файлов.

Пример:
    python -m legitfeed.cli init
    python -m legitfeed.cli collect --all        # все источники
    python -m legitfeed.cli collect --pages      # только страницы
    python -m legitfeed.cli collect --crawl      # только краулер
    python -m legitfeed.cli collect --rss        # только RSS-фиды
    python -m legitfeed.cli collect --api        # только API
    python -m legitfeed.cli collect --datasets   # только готовые датасеты
    python -m legitfeed.cli detect
    python -m legitfeed.cli dataset
    python -m legitfeed.cli status
"""

from __future__ import annotations

import argparse
import json
import os
import sys

# UTF-8 для Windows console
if sys.platform == "win32":
    import codecs
    sys.stdout = codecs.getwriter("utf-8")(sys.stdout.buffer, "strict")
    sys.stderr = codecs.getwriter("utf-8")(sys.stderr.buffer, "strict")

from config.settings import get_settings, reset_settings_cache


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _configure(args):
    """Применяем CLI-флаги к переменным окружения до создания Settings."""
    if getattr(args, "offline", False):
        os.environ["LEGITFEED_OFFLINE"] = "true"
    if getattr(args, "db", None):
        os.environ["LEGITFEED_DATABASE_URL"] = args.db
    reset_settings_cache()
    return get_settings()


def cmd_init(args) -> int:
    settings = _configure(args)
    from legitfeed.legal.registry import load_registry
    from legitfeed.storage.repository import Repository

    registry = load_registry()
    repo = Repository()
    for source in registry.sources.values():
        repo.upsert_source(source)
    _print(
        {
            "database": settings.database_url,
            "sources": len(registry),
            "summary": repo.summary(),
        }
    )
    return 0


def cmd_audit(args) -> int:
    settings = _configure(args)
    from legitfeed.pipeline.runner import Pipeline

    pipeline = Pipeline(settings=settings)
    audits = pipeline.stage_audit(strict=not args.not_strict)
    for a in audits:
        status = "ALLOWED" if a.allowed else "DENIED"
        print(f"[{status}] {a.source_id}: " + ("; ".join(a.reasons) or "ok"))
    return 0


def cmd_collect(args) -> int:
    """Полный пайплайн для выбранных источников: collect → clean → detect → dataset."""
    settings = _configure(args)
    from legitfeed.pipeline.runner import Pipeline

    # Определяем, что собирать
    types = []
    if args.all:
        types = ["rss", "api", "pages", "datasets", "crawl"]
    else:
        if args.rss:
            types.append("rss")
        if args.api:
            types.append("api")
        if args.pages:
            types.append("pages")
        if args.datasets:
            types.append("datasets")
        if args.crawl:
            types.append("crawl")

    if not types:
        print("Укажите хотя бы один источник: --all, --rss, --api, --pages, --datasets, --crawl", file=sys.stderr)
        return 1

    pipeline = Pipeline(settings=settings)
    result = pipeline.run(
        stages=("audit", "collect", "clean", "detect", "dataset"),
        strict_audit=not args.not_strict,
        live_callback=_live_callback,
        collect_types=types,
    )

    print("\n" + "=" * 60)
    print(f"  LegitFeed — полный пайплайн ({', '.join(types)})")
    print("=" * 60)

    _print_summary(result)
    _print_anomalies(result)
    _print_denied(result)

    return 0 if (result.dataset and result.dataset.report.passed) else 2


def cmd_detect(args) -> int:
    settings = _configure(args)
    from legitfeed.pipeline.runner import Pipeline

    pipeline = Pipeline(settings=settings)
    docs = pipeline.repo.load_documents()
    if not docs:
        print("Нет документов. Сначала: collect", file=sys.stderr)
        return 1
    records, stats = pipeline.stage_detect(docs)
    _print(stats)
    print("\nТоп-5 аномалий с объяснением:")
    for rec in sorted(records, key=lambda r: -r.score)[:5]:
        print(f"  {rec.doc_id} score={rec.score}: {rec.explanation}")
    return 0


def cmd_dataset(args) -> int:
    settings = _configure(args)
    from legitfeed.models import AnomalyRecord
    from legitfeed.pipeline.runner import Pipeline

    pipeline = Pipeline(settings=settings)
    docs = pipeline.repo.load_documents()
    if not docs:
        print("Нет документов. Сначала: collect", file=sys.stderr)
        return 1
    anomalies = [
        AnomalyRecord(**{k: v for k, v in a.items() if k in AnomalyRecord.model_fields})
        for a in pipeline.repo.load_anomalies()
    ]
    bundle = pipeline.stage_dataset(docs, anomalies)
    _print(bundle.summary())
    return 0 if bundle.report.passed else 2


def _seed_robots_cache(settings) -> None:
    """Демо: детерминированный robots.txt из фикстур (воспроизводимый аудит)."""
    from pathlib import Path

    from legitfeed.legal.auditor import RobotsFetcher

    fixtures = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "robots"
    cache_dir = settings.path("cache") / "robots"
    cache_dir.mkdir(parents=True, exist_ok=True)
    fetcher = RobotsFetcher(cache_dir=cache_dir)
    mapping = {
        "https://habr.com/robots.txt": "habr_robots.txt",
        "https://pythoninsider.blogspot.com/robots.txt": "arxiv_robots.txt",
        "https://arxiv.org/robots.txt": "arxiv_robots.txt",
        "https://api.github.com/robots.txt": "allow_all_robots.txt",
        "http://hn.algolia.com/robots.txt": "allow_all_robots.txt",
        "https://gitlab.com/robots.txt": "allow_all_robots.txt",
        "https://peps.python.org/robots.txt": "allow_all_robots.txt",
        "https://en.wikipedia.org/robots.txt": "allow_all_robots.txt",
    }
    for url, filename in mapping.items():
        text = (fixtures / filename).read_text(encoding="utf-8")
        fetcher._cache_path(url).write_text(
            json.dumps({"text": text, "status": 200}, ensure_ascii=False), encoding="utf-8"
        )


def _print_summary(result) -> None:
    """Компактная сводка результатов пайплайна."""
    s = result.stages
    print(f"\n{'-' * 60}")

    if 'audit' in s:
        audit = s['audit']
        print(f"  ПРАВОВОЙ АУДИТ: {audit['total']} источников -> "
              f"{audit['allowed']} разрешено, {audit['denied']} запрещено")
        if audit.get('reasons_denied'):
            for source_id, reasons in audit['reasons_denied'].items():
                print(f"    ✗ {source_id}: " + "; ".join(reasons))

    if 'collect' in s:
        c = s['collect']
        print(f"  СБОР: {c['total_items']} записей "
              f"(фиды: {c.get('feeds', {}).get('total_items', 0)}, "
              f"API: {c.get('apis', {}).get('total_items', 0)}, "
              f"страницы: {c.get('pages', {}).get('total_items', 0)}, "
              f"датасеты: {c.get('datasets', {}).get('total_items', 0)}, "
              f"краулер: {c.get('crawl', {}).get('total_items', 0)})")

    if 'clean' in s:
        print(f"  ОЧИСТКА: {s['clean']['cleaned']} документов "
              f"(отброшено: {s['clean']['dropped_short']}, "
              f"ПДн: {s['clean']['pii_masked']})")

    if 'detect' in s:
        print(f"  АНАЛИЗ: {s['detect']['total']} документов -> "
              f"{s['detect']['anomalies']} аномалий "
              f"(средний score: {s['detect']['avg_score']:.2f})")

    if result.dataset:
        ds = result.dataset
        print(f"  ДАТАСЕТ: {len(ds.rows)} строк")
        print(f"  ВАЛИДАЦИЯ: {'OK' if ds.report.passed else 'FAILED'}")

    print(f"{'-' * 60}")


def _print_anomalies(result) -> None:
    """Топ-5 аномалий с полным объяснением."""
    if not result.dataset:
        return
    top = sorted(result.dataset.rows, key=lambda r: -r.anomaly_score)[:5]
    for row in top:
        if row.anomaly_score > 0:
            print(f"  ! {row.title[:50]:<50} score={row.anomaly_score:.1f}")
            # Полное объяснение без обрезки
            print(f"    -> {row.anomaly_reasons}")


def _print_denied(result) -> None:
    """Отклонённые источники с подробными причинами."""
    denied = [a for a in result.audits if not a.allowed]
    if denied:
        print(f"\n  ИСТОЧНИКИ ОТКЛОНЕНЫ ({len(denied)}):")
        for a in denied:
            print(f"\n    ✗ {a.source_id}")
            if a.robots_url:
                print(f"      robots.txt: {a.robots_url}")
            if a.robots_status:
                print(f"      статус: HTTP {a.robots_status}")
            if a.robots_allowed_paths:
                for path, allowed in a.robots_allowed_paths.items():
                    status = "✓ разрешено" if allowed else "✗ запрещено"
                    print(f"      {status}: {path}")
            if a.tos_verdict and a.tos_verdict != "unknown":
                print(f"      ToS-вердикт: {a.tos_verdict}")
            if a.reasons:
                for reason in a.reasons:
                    print(f"      → {reason}")
            if not a.reasons:
                print(f"      → причина не указана")


def _live_callback(url, status, title) -> None:
    """Live-отчёт: печатает статус после каждого собранного документа."""
    icon = {"collected": "+", "skipped": "~", "failed": "!"}.get(status, "?")
    title_short = (title or "")[:40]
    url_short = (url or "")[:60]
    print(f"  {icon} [{status:>9}] {title_short:<42} {url_short}")


def cmd_demo(args) -> int:
    """Полная демонстрация на встроенных фикстурах, без сети."""
    os.environ["LEGITFEED_OFFLINE"] = "true"
    reset_settings_cache()
    settings = get_settings()
    _seed_robots_cache(settings)

    from legitfeed.pipeline.runner import Pipeline

    result = Pipeline(settings=settings).run(
        strict_audit=False,
        live_callback=_live_callback,
        collect_types=["rss", "api", "pages", "datasets", "crawl"],
    )

    print("\n" + "=" * 60)
    print("  LegitFeed — полный пайплайн (фикстуры)")
    print("=" * 60)

    _print_summary(result)
    _print_anomalies(result)
    _print_denied(result)

    return 0 if (result.dataset and result.dataset.report.passed) else 2


def cmd_status(args) -> int:
    _configure(args)
    from legitfeed.storage.repository import Repository

    repo = Repository()
    _print({"summary": repo.summary(), "runs": repo.last_runs(10)})
    return 0


def cmd_serve(args) -> int:
    import uvicorn

    uvicorn.run("legitfeed.api.app:app", host=args.host, port=args.port, reload=args.reload)
    return 0


def cmd_schedule(args) -> int:
    from legitfeed.scheduler import run_scheduler

    return run_scheduler(interval_minutes=args.interval, once=args.once, offline=args.offline)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="legitfeed",
        description="Легитимный сбор данных из открытых фидов и подготовка датасетов для ИИ",
    )
    parser.add_argument("--db", help="URL БД (по умолчанию SQLite в корне проекта)")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
        p.add_argument("--offline", action="store_true", help="без выхода в сеть (фикстуры)")
        return p

    common(sub.add_parser("init", help="создать схему БД и зарегистрировать источники"))
    p_audit = common(sub.add_parser("audit", help="правовой аудит источников"))
    p_audit.add_argument("--not-strict", action="store_true", help="не требовать аудит источника")

    # collect с выбором источников
    p_collect = common(sub.add_parser("collect", help="полный пайплайн для выбранных источников"))
    p_collect.add_argument("--not-strict", action="store_true", help="не требовать аудит источника")
    p_collect.add_argument("--all", action="store_true", help="все источники (rss + api + pages + datasets + crawl)")
    p_collect.add_argument("--rss", action="store_true", help="только RSS-фиды")
    p_collect.add_argument("--api", action="store_true", help="только API")
    p_collect.add_argument("--pages", action="store_true", help="только HTML-страницы")
    p_collect.add_argument("--datasets", action="store_true", help="только готовые датасеты")
    p_collect.add_argument("--crawl", action="store_true", help="только краулер (паук по домену)")

    common(sub.add_parser("detect", help="детекция и объяснение аномалий"))
    common(sub.add_parser("dataset", help="собрать и провалидировать датасет"))

    sub.add_parser("demo", help="демонстрация на встроенных фикстурах (offline)")
    common(sub.add_parser("status", help="статус БД и последние прогоны"))

    p_serve = common(sub.add_parser("serve", help="запустить API (FastAPI)"))
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--reload", action="store_true")

    p_sched = common(sub.add_parser("schedule", help="непрерывный мониторинг по расписанию"))
    p_sched.add_argument("--interval", type=int, default=60, help="минуты между прогонами")
    p_sched.add_argument("--once", action="store_true", help="один прогон и выход")

    return parser


COMMANDS = {
    "init": cmd_init,
    "audit": cmd_audit,
    "collect": cmd_collect,
    "detect": cmd_detect,
    "dataset": cmd_dataset,
    "demo": cmd_demo,
    "status": cmd_status,
    "serve": cmd_serve,
    "schedule": cmd_schedule,
}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return COMMANDS[args.command](args)
    except KeyboardInterrupt:
        print("\nПрервано пользователем", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

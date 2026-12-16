"""Паук (crawler): собирает страницы в пределах одного домена.

Принципы:
- Сканирует только один домен (site_url)
- Не выходит за пределы домена
- Уважает robots.txt
- Уважает rate limits
- Live-отчёт: печатает статус после каждой страницы
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from config.settings import Settings, get_settings
from legitfeed.collect.feed_collector import CollectionResult, CollectionStats, load_fixture
from legitfeed.collect.html_collector import extract_article
from legitfeed.collect.http_client import PoliteHttpClient
from legitfeed.legal.auditor import AuditResult, RobotsFetcher, audit_source
from legitfeed.legal.policy import LegalPolicy, load_policy
from legitfeed.legal.registry import Source
from legitfeed.models import RawItem

logger = logging.getLogger(__name__)


@dataclass
class CrawlStats:
    """Статистика паука."""
    source_id: str
    pages_scanned: int = 0
    pages_collected: int = 0
    pages_skipped: int = 0
    pages_failed: int = 0
    items_collected: int = 0
    started_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))
    finished_at: str = ""

    def as_dict(self) -> dict:
        return {
            "source_id": self.source_id,
            "pages_scanned": self.pages_scanned,
            "pages_collected": self.pages_collected,
            "pages_skipped": self.pages_skipped,
            "pages_failed": self.pages_failed,
            "items_collected": self.items_collected,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class Crawler:
    """Паук для сбора страниц в пределах одного домена."""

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
        self.robots_fetcher = robots_fetcher or RobotsFetcher()

    def _is_same_domain(self, url: str, domain: str) -> bool:
        """Проверяет, что URL принадлежит тому же домену."""
        try:
            parsed = urlsplit(url)
            return parsed.netloc == domain
        except Exception:
            return False

    def _extract_links(self, html: str, base_url: str) -> list[str]:
        """Извлекает ссылки из HTML, фильтрует по домену."""
        try:
            soup = BeautifulSoup(html, "lxml")
            domain = urlsplit(base_url).netloc
            links = []
            for a in soup.find_all("a", href=True):
                href = a["href"]
                # Пропускаем якоря, mailto, javascript
                if href.startswith(("#", "mailto:", "javascript:")):
                    continue
                # Преобразуем относительные URL в абсолютные
                full_url = urljoin(base_url, href)
                # Оставляем только те, что в том же домене
                if self._is_same_domain(full_url, domain):
                    links.append(full_url)
            return links
        except Exception:
            return []

    def _is_allowed_by_robots(self, url: str, site_url: str) -> bool:
        """Проверяет robots.txt."""
        try:
            allowed = self.robots_fetcher.is_allowed(site_url, url)
            return allowed
        except Exception:
            # Если robots.txt недоступен — пропускаем (не блокируем)
            return True

    def crawl(
        self,
        source: Source,
        start_url: str,
        max_pages: int = 50,
        live_callback=None,
    ) -> tuple[list[RawItem], AuditResult, CrawlStats]:
        """
        Сканирует домен начиная с start_url.

        Args:
            source: Источник из registry
            start_url: Начальная URL
            max_pages: Максимум страниц для сканирования
            live_callback: Функция callback(url, status, title) для live-отчёта

        Returns:
            (items, audit, stats)
        """
        domain = urlsplit(start_url).netloc
        site_url = source.site_url

        # Аудит
        audit = audit_source(
            source,
            paths=[start_url],
            policy=self.policy,
            robots_fetcher=self.robots_fetcher,
            strict=True,
        )

        stats = CrawlStats(source_id=source.id)

        if not audit.allowed:
            stats.pages_failed = 1
            stats.finished_at = datetime.now(UTC).isoformat(timespec="seconds")
            return [], audit, stats

        # BFS по страницам
        visited: set[str] = set()
        queue: deque[str] = deque([start_url])
        items: list[RawItem] = []

        while queue and len(visited) < max_pages:
            url = queue.popleft()
            if url in visited:
                continue
            visited.add(url)
            stats.pages_scanned += 1

            # Проверяем robots.txt
            if not self._is_allowed_by_robots(url, str(site_url)):
                stats.pages_skipped += 1
                if live_callback:
                    live_callback(url, "skipped", "robots.txt")
                continue

            # Скачиваем страницу
            result = self.client.get(url, host_key=domain)
            if not result.ok:
                stats.pages_failed += 1
                if live_callback:
                    live_callback(url, "failed", result.error or "HTTP error")
                continue

            # Извлекаем статью
            article = extract_article(result.text, url)
            if not article["text"].strip():
                stats.pages_skipped += 1
                if live_callback:
                    live_callback(url, "skipped", "no content")
                continue

            # Создаём RawItem
            item = RawItem(
                source_id=source.id,
                title=article["title"] or source.name,
                link=article["url"] or url,
                summary_html=article["text"],
                published_at=None,
                author=None,
                tags=[],
                license=source.license,
                license_url=source.license_url,
            ).ensure_hash()
            items.append(item)
            stats.pages_collected += 1
            stats.items_collected += 1

            if live_callback:
                live_callback(url, "collected", article["title"] or "")

            # Извлекаем ссылки и добавляем в очередь
            if len(visited) < max_pages:
                links = self._extract_links(result.text, url)
                for link in links:
                    if link not in visited:
                        queue.append(link)

        stats.finished_at = datetime.now(UTC).isoformat(timespec="seconds")
        return items, audit, stats

    def collect(
        self,
        source: Source,
        start_url: str,
        max_pages: int = 50,
        live_callback=None,
    ) -> CollectionResult:
        """Коллекция для pipeline — обёртка над crawl()."""
        items, audit, stats = self.crawl(
            source, start_url, max_pages=max_pages, live_callback=live_callback
        )
        result = CollectionResult()
        result.items.extend(items)
        result.audits.append(audit)
        result.stats.append(stats.as_dict())
        result.client_stats = dict(self.client.stats)
        return result

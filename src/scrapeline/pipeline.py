"""Orchestration: discover URLs -> queue in SQLite -> fetch + extract concurrently."""
from __future__ import annotations

import logging
import re
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlsplit

from .client import FetchError, HttpClient, Page
from .config import JobConfig
from .extractors import Skip, build_extractor
from .models import Item, normalize_url
from .sources import Context, Source, build_sources
from .store import Store

log = logging.getLogger(__name__)

Extractor = Callable[[Page, Item], dict]


@dataclass
class RunStats:
    discovered: int = 0
    new: int = 0
    ok: int = 0
    skipped: int = 0
    failed: int = 0
    error: int = 0
    elapsed: float = 0.0
    interrupted: bool = False

    def summary(self) -> str:
        return (f"discovered={self.discovered} new={self.new} | ok={self.ok} skipped={self.skipped} "
                f"failed={self.failed} retryable_errors={self.error} | {self.elapsed:.1f}s"
                + (" | INTERRUPTED (progress saved)" if self.interrupted else ""))


@dataclass
class _Result:
    item: Item
    status: str
    data: dict = field(default_factory=dict)
    error: str = ""


def _non_empty(v: Any) -> bool:
    return v not in (None, "", [], {})


def interleave_by_host(items: list[Item]) -> list[Item]:
    """Round-robin across hosts so per-host throttling doesn't leave workers idle."""
    buckets: dict[str, deque[Item]] = defaultdict(deque)
    for it in items:
        buckets[urlsplit(it.url).netloc].append(it)
    out: list[Item] = []
    while buckets:
        for host in list(buckets):
            out.append(buckets[host].popleft())
            if not buckets[host]:
                del buckets[host]
    return out


class Pipeline:
    def __init__(self, *, store: Store, client: HttpClient, sources: list[Source],
                 extractor: Extractor, workers: int = 8, max_attempts: int = 3,
                 include: Iterable[str] = (), exclude: Iterable[str] = (),
                 refresh_after_days: Optional[float] = None):
        self.store, self.client, self.sources, self.extractor = store, client, sources, extractor
        self.workers, self.max_attempts = workers, max_attempts
        self.include = [re.compile(p) for p in include]
        self.exclude = [re.compile(p) for p in exclude]
        self.refresh_after_days = refresh_after_days

    # -- phase 1: discovery ------------------------------------------------------
    def _wanted(self, url: str) -> bool:
        return (not self.include or any(p.search(url) for p in self.include)) \
            and not any(p.search(url) for p in self.exclude)

    def discover(self, *, requeue: bool = False, use_cache: bool = True,
                 stats: Optional[RunStats] = None) -> RunStats:
        stats = stats or RunStats()
        ctx = Context(self.client, self.store, use_cache=use_cache)
        for src in self.sources:
            n_total = n_new = 0
            try:
                for item in src.discover(ctx):
                    try:
                        url = normalize_url(item.url)
                    except ValueError:
                        continue
                    if not self._wanted(url):
                        continue
                    n_total += 1
                    if self.store.add_pending(replace(item, url=url), requeue=requeue):
                        n_new += 1
                    if n_total % 500 == 0:
                        self.store.commit()
            except Exception as exc:   # one broken source must not stop the others
                log.error("source %s failed: %s", src.name, exc)
            self.store.commit()
            log.info("source %-40s %5d urls (%d new)", src.name, n_total, n_new)
            stats.discovered += n_total
            stats.new += n_new
        return stats

    # -- phase 2: fetch + extract --------------------------------------------------
    def _process_one(self, item: Item) -> _Result:
        try:
            page = self.client.get(item.url)
        except FetchError as exc:
            return _Result(item, "error" if exc.retryable else "failed", error=str(exc))
        except Exception as exc:
            return _Result(item, "error", error=f"{type(exc).__name__}: {exc}")
        try:
            data = self.extractor(page, item)
        except Skip as exc:
            return _Result(item, "skipped", error=str(exc))
        except Exception as exc:
            log.debug("extractor crashed on %s", item.url, exc_info=True)
            return _Result(item, "failed", error=f"extractor {type(exc).__name__}: {exc}")
        if not data:
            return _Result(item, "skipped", error="extractor returned nothing")
        merged = {**item.meta, **{k: v for k, v in data.items() if _non_empty(v)}}
        if page.final_url != item.url:
            merged["final_url"] = page.final_url
        return _Result(item, "ok", data=merged)

    def _save(self, r: _Result, stats: RunStats) -> None:
        u = r.item.url
        r.error = r.error[:300]
        if r.status == "ok":
            self.store.mark_ok(u, r.data); stats.ok += 1
        elif r.status == "skipped":
            self.store.mark_skipped(u, r.error); stats.skipped += 1
        elif r.status == "failed":
            self.store.mark_failed(u, r.error); stats.failed += 1
            log.warning("failed  %s: %s", u, r.error)
        else:
            self.store.mark_error(u, r.error); stats.error += 1
            log.warning("error   %s: %s (will retry on a later run)", u, r.error)

    def process(self, *, limit: Optional[int] = None, stats: Optional[RunStats] = None) -> RunStats:
        stats = stats or RunStats()
        if self.refresh_after_days:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=self.refresh_after_days)).isoformat(timespec="seconds")
            n = self.store.requeue_older_than(cutoff)
            if n:
                log.info("re-queued %d stale records", n)
        todo = interleave_by_host(self.store.queue(self.max_attempts, limit))
        if not todo:
            log.info("nothing to fetch")
            return stats
        log.info("fetching %d URLs with %d workers", len(todo), self.workers)
        pool = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="scrape")
        futures = [pool.submit(self._process_one, it) for it in todo]
        started = time.monotonic()
        try:
            for n, fut in enumerate(as_completed(futures), 1):
                self._save(fut.result(), stats)
                if n % 25 == 0:
                    self.store.commit()
                    rate = n / max(time.monotonic() - started, 1e-6)
                    log.info("progress %d/%d (%.1f/s)", n, len(todo), rate)
        except KeyboardInterrupt:
            stats.interrupted = True
            log.warning("interrupted - finishing in-flight requests; progress is saved")
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
            self.store.commit()
        return stats

    # -- both ------------------------------------------------------------------
    def run(self, *, limit: Optional[int] = None, refresh: bool = False,
            discover: bool = True, fetch: bool = True) -> RunStats:
        stats = RunStats()
        t0 = time.monotonic()
        try:
            if discover:
                self.discover(requeue=refresh, stats=stats)
            if fetch:
                self.process(limit=limit, stats=stats)
        except KeyboardInterrupt:
            stats.interrupted = True
        stats.elapsed = time.monotonic() - t0
        return stats


def build_pipeline(cfg: JobConfig, store: Optional[Store] = None) -> Pipeline:
    client = HttpClient(
        user_agent=cfg.user_agent, timeout=cfg.timeout, retries=cfg.retries, backoff=cfg.backoff,
        min_delay=cfg.min_delay, respect_robots=cfg.respect_robots, max_bytes=cfg.max_bytes,
        headers=cfg.headers, proxy=cfg.proxy, pool_size=max(cfg.workers * 2, 8))
    return Pipeline(
        store=store or Store(cfg.db), client=client, sources=build_sources(cfg.sources),
        extractor=build_extractor(cfg.extractor), workers=cfg.workers, max_attempts=cfg.max_attempts,
        include=cfg.include, exclude=cfg.exclude, refresh_after_days=cfg.refresh_after_days)

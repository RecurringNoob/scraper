"""Polite HTTP client: retries, per-host throttling, robots.txt, size/type limits,
conditional GET. Thread-safe (one requests.Session per thread)."""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Mapping, Optional
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import requests
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict
from urllib3.util.retry import Retry

from ._version import __version__

log = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    f"Mozilla/5.0 (compatible; scrapeline/{__version__}; "
    "+https://github.com/RecurringNoob/scraper)"
)

# Content types we are willing to download (prefix match).
ALLOWED_TYPES = (
    "text/", "application/xml", "application/xhtml", "application/rss",
    "application/atom", "application/json", "application/ld+json",
    "application/gzip", "application/x-gzip", "application/octet-stream",
)


class FetchError(Exception):
    """A fetch failed. `retryable` says whether trying again later could help."""

    def __init__(self, message: str, *, status: Optional[int] = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class RobotsDisallowed(FetchError):
    def __init__(self, url: str):
        super().__init__(f"disallowed by robots.txt: {url}", retryable=False)


@dataclass
class Page:
    url: str                      # URL that was requested
    final_url: str                # URL after redirects
    status: int
    headers: Mapping[str, str]
    content: bytes
    not_modified: bool = False    # True when a conditional GET returned 304

    @property
    def content_type(self) -> str:
        return self.headers.get("Content-Type", "").split(";")[0].strip().lower()

    @property
    def text(self) -> str:
        m = re.search(r"charset=([\w-]+)", self.headers.get("Content-Type", ""), re.I)
        try:
            return self.content.decode(m.group(1) if m else "utf-8", errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")


class HostThrottle:
    """Guarantees at least `delay` seconds between request *starts* per host,
    across all threads, without holding a lock while sleeping."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next: dict[str, float] = {}

    def wait(self, host: str, delay: float) -> None:
        if delay <= 0:
            return
        with self._lock:
            now = time.monotonic()
            slot = max(self._next.get(host, 0.0), now)
            self._next[host] = slot + delay
        if slot > now:
            time.sleep(slot - now)


@dataclass
class _RobotsEntry:
    parser: Optional[RobotFileParser]
    error: Optional[str]
    loaded_at: float


class RobotsCache:
    OK_TTL = 3600.0
    ERROR_TTL = 60.0

    def __init__(self, fetch_raw, user_agent: str):
        self._fetch_raw = fetch_raw
        self._ua = user_agent
        self._lock = threading.Lock()
        self._cache: dict[str, _RobotsEntry] = {}

    def _entry(self, origin: str) -> _RobotsEntry:
        with self._lock:
            e = self._cache.get(origin)
            if e:
                ttl = self.ERROR_TTL if e.error else self.OK_TTL
                if time.monotonic() - e.loaded_at < ttl:
                    return e
        e = self._load(origin)
        with self._lock:
            self._cache[origin] = e
        return e

    def _load(self, origin: str) -> _RobotsEntry:
        now = time.monotonic()
        try:
            status, body = self._fetch_raw(origin + "/robots.txt")
        except requests.RequestException as exc:
            return _RobotsEntry(None, str(exc), now)
        rp = RobotFileParser()
        if 200 <= status < 300:
            rp.parse(body.decode("utf-8", errors="replace").splitlines())
        elif 400 <= status < 500:      # RFC 9309: no robots.txt => everything allowed
            rp.allow_all = True
        else:                          # RFC 9309: server errors => assume disallowed
            return _RobotsEntry(None, f"HTTP {status}", now)
        rp.modified()
        return _RobotsEntry(rp, None, now)

    def check(self, url: str) -> None:
        p = urlsplit(url)
        origin = f"{p.scheme}://{p.netloc}"
        e = self._entry(origin)
        if e.error or e.parser is None:
            raise FetchError(f"robots.txt unreachable for {origin}: {e.error}", retryable=True)
        if not e.parser.can_fetch(self._ua, url):
            raise RobotsDisallowed(url)

    def crawl_delay(self, url: str) -> Optional[float]:
        p = urlsplit(url)
        e = self._entry(f"{p.scheme}://{p.netloc}")
        if e.parser is None:
            return None
        d = e.parser.crawl_delay(self._ua)
        return float(d) if d is not None else None

    def sitemaps(self, origin: str) -> list[str]:
        e = self._entry(origin)
        return list(e.parser.site_maps() or []) if e.parser else []


class HttpClient:
    def __init__(
        self,
        *,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = 15.0,
        max_seconds: float = 60.0,
        retries: int = 3,
        backoff: float = 1.0,
        min_delay: float = 1.0,
        respect_robots: bool = True,
        max_bytes: int = 10_000_000,
        headers: Optional[Mapping[str, str]] = None,
        proxy: Optional[str] = None,
        pool_size: int = 32,
    ):
        self.user_agent = user_agent
        self.timeout = timeout
        self.max_seconds = max_seconds
        self.retries = retries
        self.backoff = backoff
        self.min_delay = min_delay
        self.respect_robots = respect_robots
        self.max_bytes = max_bytes
        self.extra_headers = dict(headers or {})
        self.proxy = proxy
        self.pool_size = pool_size
        self._local = threading.local()
        self._throttle = HostThrottle()
        self.robots = RobotsCache(self._fetch_robots, user_agent)

    # -- sessions ------------------------------------------------------------
    def _session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            retry = Retry(
                total=self.retries, connect=self.retries, read=self.retries,
                status=self.retries, backoff_factor=self.backoff,
                status_forcelist=(429, 500, 502, 503, 504),
                respect_retry_after_header=True, raise_on_status=False,
            )
            adapter = HTTPAdapter(max_retries=retry, pool_connections=self.pool_size,
                                  pool_maxsize=self.pool_size)
            s.mount("http://", adapter)
            s.mount("https://", adapter)
            s.headers.update({
                "User-Agent": self.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            })
            s.headers.update(self.extra_headers)
            if self.proxy:
                s.proxies.update({"http": self.proxy, "https": self.proxy})
            self._local.session = s
        return s

    def _fetch_robots(self, url: str):
        r = self._session().get(url, timeout=self.timeout, allow_redirects=True)
        return r.status_code, r.content[: 512 * 1024]

    # -- main entry point ----------------------------------------------------
    def get(self, url: str, *, etag: Optional[str] = None,
            last_modified: Optional[str] = None) -> Page:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise FetchError(f"unsupported URL: {url}", retryable=False)

        delay = self.min_delay
        if self.respect_robots:
            self.robots.check(url)
            delay = max(delay, self.robots.crawl_delay(url) or 0.0)
        self._throttle.wait(parts.netloc.lower(), delay)

        headers = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        try:
            resp = self._session().get(url, headers=headers, timeout=self.timeout,
                                       stream=True, allow_redirects=True)
        except requests.RequestException as exc:
            raise FetchError(f"{type(exc).__name__}: {exc}", retryable=True) from exc

        with resp:
            status = resp.status_code
            if status == 304:
                return Page(url, resp.url, 304, CaseInsensitiveDict(resp.headers), b"", True)
            if status >= 400:
                retryable = status in (408, 425, 429) or status >= 500
                raise FetchError(f"HTTP {status}", status=status, retryable=retryable)

            ctype = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if ctype and not ctype.startswith(ALLOWED_TYPES):
                raise FetchError(f"unsupported content-type {ctype}", status=status)
            declared = resp.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > self.max_bytes:
                raise FetchError(f"response too large ({declared} bytes)", status=status)

            chunks, size, started = [], 0, time.monotonic()
            try:
                for chunk in resp.iter_content(65536):
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise FetchError(f"response exceeded {self.max_bytes} bytes", status=status)
                    if time.monotonic() - started > self.max_seconds:
                        raise FetchError("download took too long", status=status, retryable=True)
                    chunks.append(chunk)
            except requests.RequestException as exc:
                raise FetchError(f"{type(exc).__name__}: {exc}", retryable=True) from exc

            return Page(url, resp.url, status, CaseInsensitiveDict(resp.headers), b"".join(chunks))

"""Sources discover URLs to scrape. Add your own with @register_source("name")."""
from __future__ import annotations

import gzip
import logging
import re
import zlib
from dataclasses import dataclass
from html import unescape
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional, Protocol
from urllib.parse import urljoin, urlsplit

import feedparser
from bs4 import BeautifulSoup
from lxml import etree

from .client import HttpClient, Page
from .models import Item
from .store import Store

log = logging.getLogger(__name__)


@dataclass
class Context:
    """What a source needs: an HTTP client and (optionally) the store for caching."""

    client: HttpClient
    store: Optional[Store] = None
    use_cache: bool = True

    def fetch(self, url: str, *, conditional: bool = False) -> Page:
        if conditional and self.use_cache and self.store:
            etag, last_mod = self.store.get_validators(url)
            return self.client.get(url, etag=etag, last_modified=last_mod)
        return self.client.get(url)

    def remember(self, page: Page) -> None:
        """Persist ETag/Last-Modified. Call only after the page was fully consumed,
        so an interrupted run never skips unprocessed items on the next 304."""
        if self.use_cache and self.store:
            self.store.set_validators(page.url, page.headers.get("ETag"), page.headers.get("Last-Modified"))


class Source(Protocol):
    name: str

    def discover(self, ctx: Context) -> Iterable[Item]: ...


SOURCES: dict[str, Callable[..., Any]] = {}


def register_source(name: str):
    """Register a factory (usually a class) returning a Source or a list of Sources."""
    def deco(factory):
        SOURCES[name] = factory
        return factory
    return deco


def build_sources(specs: list[dict]) -> list[Source]:
    out: list[Source] = []
    for spec in specs:
        spec = dict(spec)
        kind = spec.pop("type", None)
        if kind not in SOURCES:
            raise ValueError(f"unknown source type {kind!r}; available: {sorted(SOURCES)}")
        made = SOURCES[kind](**spec)
        out.extend(made if isinstance(made, list) else [made])
    return out


def _label(url: str) -> str:
    p = urlsplit(url)
    return (p.netloc + p.path).rstrip("/")


def _compile(patterns: Optional[list[str]]) -> list[re.Pattern]:
    return [re.compile(p) for p in (patterns or [])]


def _pass(url: str, inc: list[re.Pattern], exc: list[re.Pattern]) -> bool:
    return (not inc or any(p.search(url) for p in inc)) and not any(p.search(url) for p in exc)


# --------------------------------------------------------------------------- RSS
def _iso(struct) -> Optional[str]:
    if not struct:
        return None
    return datetime(*struct[:6], tzinfo=timezone.utc).isoformat(timespec="seconds")


def _strip_tags(s: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", s))).strip()


class RSSSource:
    """RSS / Atom feed. Uses conditional GET so unchanged feeds cost one 304."""

    def __init__(self, url: str, name: Optional[str] = None, max_items: Optional[int] = None):
        self.url = url
        self.name = name or _label(url)
        self.max_items = max_items

    def discover(self, ctx: Context) -> Iterator[Item]:
        page = ctx.fetch(self.url, conditional=True)
        if page.not_modified:
            log.info("%s: not modified", self.name)
            return
        parsed = feedparser.parse(page.content)
        if not parsed.entries:
            raise ValueError(f"no entries in feed ({getattr(parsed, 'bozo_exception', 'empty')})")
        for entry in parsed.entries[: self.max_items]:
            link = (entry.get("link") or "").strip()
            if not link:
                continue
            meta = {
                "title": (entry.get("title") or "").strip(),
                "published": _iso(entry.get("published_parsed") or entry.get("updated_parsed")),
                "author": (entry.get("author") or "").strip(),
                "summary": _strip_tags(entry.get("summary") or ""),
                "tags": [t.get("term") for t in entry.get("tags", []) if t.get("term")],
                "feed": self.url,
            }
            yield Item(link, self.name, {k: v for k, v in meta.items() if v})
        ctx.remember(page)


@register_source("rss")
def _rss_factory(url: Optional[str] = None, urls: Optional[list[str]] = None,
                 name: Optional[str] = None, max_items: Optional[int] = None):
    all_urls = ([url] if url else []) + list(urls or [])
    if not all_urls:
        raise ValueError("rss source needs `url` or `urls`")
    return [RSSSource(u, name=name if len(all_urls) == 1 else None, max_items=max_items) for u in all_urls]


# ----------------------------------------------------------------------- Sitemap
def _gunzip_limited(data: bytes, limit: int = 100_000_000) -> bytes:
    if data[:2] != b"\x1f\x8b":
        return data
    out = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(data, limit)
    return out


class SitemapSource:
    """sitemap.xml / sitemap index / .xml.gz / robots.txt (follows `Sitemap:` lines)."""

    def __init__(self, url: str, name: Optional[str] = None, include: Optional[list[str]] = None,
                 exclude: Optional[list[str]] = None, max_urls: Optional[int] = None, max_depth: int = 3):
        self.url = url
        self.name = name or _label(url)
        self.include, self.exclude = _compile(include), _compile(exclude)
        self.max_urls, self.max_depth = max_urls, max_depth

    def discover(self, ctx: Context) -> Iterator[Item]:
        queue: list[tuple[str, int]] = []
        if self.url.rstrip("/").endswith("robots.txt"):
            page = ctx.fetch(self.url)
            queue = [(m.group(1), 0) for m in re.finditer(r"(?im)^\s*sitemap:\s*(\S+)", page.text)]
        else:
            queue = [(self.url, 0)]
        seen: set[str] = set()
        count = 0
        while queue:
            loc, depth = queue.pop(0)
            if loc in seen:
                continue
            seen.add(loc)
            try:
                page = ctx.fetch(loc)
                root = etree.fromstring(
                    _gunzip_limited(page.content),
                    parser=etree.XMLParser(resolve_entities=False, no_network=True, recover=True))
            except Exception as exc:
                log.warning("sitemap %s failed: %s", loc, exc)
                continue
            if root is None:
                continue
            if etree.QName(root).localname == "sitemapindex":
                if depth < self.max_depth:
                    for sm in root.iter("{*}sitemap"):
                        child = (sm.findtext("{*}loc") or "").strip()
                        if child:
                            queue.append((child, depth + 1))
                continue
            for u in root.iter("{*}url"):
                href = (u.findtext("{*}loc") or "").strip()
                if not href or not _pass(href, self.include, self.exclude):
                    continue
                meta = {"lastmod": (u.findtext("{*}lastmod") or "").strip()}
                yield Item(href, self.name, {k: v for k, v in meta.items() if v})
                count += 1
                if self.max_urls and count >= self.max_urls:
                    return


register_source("sitemap")(SitemapSource)


# --------------------------------------------------------------------- URL list
class UrlsSource:
    """Explicit URLs, inline (`urls:`) and/or from a text file (`file:`, one per line)."""

    def __init__(self, urls: Optional[list[str]] = None, file: Optional[str] = None, name: str = "urls"):
        self.name = name
        self.urls = list(urls or [])
        if file:
            lines = Path(file).expanduser().read_text(encoding="utf-8").splitlines()
            self.urls += [l.strip() for l in lines if l.strip() and not l.lstrip().startswith("#")]

    def discover(self, ctx: Context) -> Iterator[Item]:
        for u in self.urls:
            yield Item(u, self.name)


register_source("urls")(UrlsSource)


# ---------------------------------------------------------------------- Listing
class ListingSource:
    """Crawl paginated listing pages and yield the detail-page links on them.

    Works for blogs, product catalogues, job boards, forums...
        item_selector: CSS selecting links (or elements containing a link)
        next_selector: CSS selecting the "next page" link
    """

    def __init__(self, start_urls: Optional[list[str]] = None, url: Optional[str] = None,
                 item_selector: str = "a", next_selector: Optional[str] = None,
                 max_pages: int = 10, name: Optional[str] = None,
                 include: Optional[list[str]] = None, exclude: Optional[list[str]] = None):
        self.starts = ([url] if url else []) + list(start_urls or [])
        if not self.starts:
            raise ValueError("listing source needs `url` or `start_urls`")
        self.name = name or _label(self.starts[0])
        self.item_selector, self.next_selector, self.max_pages = item_selector, next_selector, max_pages
        self.include, self.exclude = _compile(include), _compile(exclude)

    def discover(self, ctx: Context) -> Iterator[Item]:
        for start in self.starts:
            page_url: Optional[str] = start
            seen: set[str] = set()
            pages = 0
            while page_url and page_url not in seen and pages < self.max_pages:
                seen.add(page_url)
                pages += 1
                page = ctx.fetch(page_url)
                soup = BeautifulSoup(page.content, "lxml")
                for el in soup.select(self.item_selector):
                    a = el if el.name == "a" else el.find("a", href=True)
                    href = a.get("href") if a else None
                    if not href:
                        continue
                    full = urljoin(page.final_url, href)
                    if _pass(full, self.include, self.exclude):
                        yield Item(full, self.name)
                nxt = soup.select_one(self.next_selector) if self.next_selector else None
                page_url = urljoin(page.final_url, nxt["href"]) if nxt is not None and nxt.get("href") else None


register_source("listing")(ListingSource)

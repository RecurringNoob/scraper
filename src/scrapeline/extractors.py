"""Extractors turn a fetched Page into a dict of fields.

An extractor is any callable `(page: Page, item: Item) -> dict`.
  * raise `Skip("reason")` to record the URL as skipped (not an error)
  * register custom ones with @register_extractor("name") to use them from YAML
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Optional
from urllib.parse import urljoin

import trafilatura
from bs4 import BeautifulSoup

from .client import Page
from .models import Item

log = logging.getLogger(__name__)


class Skip(Exception):
    """Page fetched fine but isn't worth keeping (too short, wrong type, ...)."""


EXTRACTORS: dict[str, Callable[..., Callable[[Page, Item], dict]]] = {}


def register_extractor(name: str):
    def deco(factory):
        EXTRACTORS[name] = factory
        return factory
    return deco


def build_extractor(spec: dict) -> Callable[[Page, Item], dict]:
    spec = dict(spec)
    kind = spec.pop("type", "article")
    if kind not in EXTRACTORS:
        raise ValueError(f"unknown extractor type {kind!r}; available: {sorted(EXTRACTORS)}")
    return EXTRACTORS[kind](**spec)


# ------------------------------------------------------------------- article
@register_extractor("article")
class ArticleExtractor:
    """Main-text extraction for news/blog pages via trafilatura (boilerplate,
    nav, ads and cookie banners removed), with a BeautifulSoup fallback."""

    def __init__(self, min_chars: int = 200, max_chars: Optional[int] = None,
                 include_comments: bool = False, include_tables: bool = False):
        self.min_chars, self.max_chars = min_chars, max_chars
        self.include_comments, self.include_tables = include_comments, include_tables

    def __call__(self, page: Page, item: Item) -> dict:
        data: dict[str, Any] = {}
        raw = trafilatura.extract(
            page.content, url=page.final_url, output_format="json", with_metadata=True,
            include_comments=self.include_comments, include_tables=self.include_tables,
            deduplicate=True)
        if raw:
            j = json.loads(raw)
            data = {
                "title": j.get("title"), "author": j.get("author"), "text": j.get("text"),
                "site": j.get("sitename") or j.get("source-hostname"),
                "description": j.get("excerpt") or j.get("description"),
                "language": j.get("language"), "image": j.get("image"),
                "tags": j.get("tags") or j.get("categories"),
            }
            if not item.meta.get("published") and j.get("date"):
                data["published"] = j["date"]
        text = data.get("text") or self._fallback(page)
        if not text or len(text) < self.min_chars:
            raise Skip(f"text too short ({len(text or '')} < {self.min_chars} chars)")
        if self.max_chars:
            text = text[: self.max_chars]
        data["text"] = text
        data["word_count"] = len(text.split())
        return {k: v for k, v in data.items() if v not in (None, "", [])}

    @staticmethod
    def _fallback(page: Page) -> str:
        soup = BeautifulSoup(page.content, "lxml")
        for t in soup(["script", "style", "nav", "footer", "header", "aside", "form"]):
            t.decompose()
        scope = soup.find("article") or soup
        paras = [p.get_text(" ", strip=True) for p in scope.find_all("p")]
        return "\n\n".join(p for p in paras if len(p) > 40)


# ----------------------------------------------------------------------- CSS
_SPEC = re.compile(r"^(?P<css>.+?)(?P<many>\[\])?(?:@(?P<attr>[\w:-]+))?$", re.S)
_URL_ATTRS = {"href", "src", "data-src", "srcset", "action", "poster"}


@register_extractor("css")
class CssExtractor:
    """Declarative field extraction with CSS selectors.

    fields:
      title: h1                       # text of first match
      price: span.price               # (add `cast: float` in dict form)
      link: a.buy@href                # attribute (URLs made absolute)
      tags: ul.tags li[]              # [] = all matches -> list
      images: img.gallery[]@src
      sku:                            # dict form for more control
        css: "div.meta"
        regex: "SKU:\\s*(\\w+)"       # first capture group
        cast: int                     # int | float
        default: null
    required: [title]                 # Skip page if any of these is missing
    """

    def __init__(self, fields: dict[str, Any], required: Optional[list[str]] = None):
        if not fields:
            raise ValueError("css extractor needs `fields`")
        self.fields = {name: self._parse(spec) for name, spec in fields.items()}
        self.required = required or []

    @staticmethod
    def _parse(spec: Any) -> dict:
        if isinstance(spec, str):
            m = _SPEC.match(spec.strip())
            return {"css": m["css"].strip(), "many": bool(m["many"]), "attr": m["attr"]}
        d = dict(spec)
        d.setdefault("many", False)
        d.setdefault("attr", None)
        if "css" not in d:
            raise ValueError(f"field spec needs `css`: {spec!r}")
        return d

    def __call__(self, page: Page, item: Item) -> dict:
        soup = BeautifulSoup(page.content, "lxml")
        out: dict[str, Any] = {}
        for name, s in self.fields.items():
            els = soup.select(s["css"]) if s["many"] else [e for e in [soup.select_one(s["css"])] if e]
            vals = [v for v in (self._value(e, s, page) for e in els) if v not in (None, "")]
            out[name] = vals if s["many"] else (vals[0] if vals else s.get("default"))
        missing = [f for f in self.required if out.get(f) in (None, "", [])]
        if missing:
            raise Skip(f"missing required field(s): {', '.join(missing)}")
        return out

    @staticmethod
    def _value(el, s: dict, page: Page):
        attr = s["attr"]
        if attr in (None, "text"):
            v: Any = el.get_text(" ", strip=True)
        elif attr == "html":
            v = el.decode_contents()
        else:
            v = el.get(attr)
            if isinstance(v, list):
                v = " ".join(v)
            if v and attr in _URL_ATTRS:
                v = urljoin(page.final_url, v)
        if v and s.get("regex"):
            m = re.search(s["regex"], str(v))
            v = (m.group(1) if m and m.groups() else m.group(0)) if m else None
        if v is not None and s.get("cast"):
            try:
                number = float(re.sub(r"[^\d.\-]", "", str(v).replace(",", "")))
                v = int(number) if s["cast"] == "int" else number
            except ValueError:
                v = None
        return v


# ------------------------------------------------------------------- JSON-LD
@register_extractor("jsonld")
class JsonLdExtractor:
    """Pulls schema.org JSON-LD blocks (Product, Recipe, Event, JobPosting,
    NewsArticle...) - often cleaner than scraping the visible HTML."""

    def __init__(self, types: Optional[list[str]] = None):
        self.types = {t.lower() for t in (types or [])}

    def __call__(self, page: Page, item: Item) -> dict:
        soup = BeautifulSoup(page.content, "lxml")
        found: list[dict] = []
        for tag in soup.find_all("script", type="application/ld+json"):
            try:
                found.extend(self._flatten(json.loads(tag.string or tag.get_text(), strict=False)))
            except ValueError:
                continue
        if self.types:
            found = [o for o in found if self._types_of(o) & self.types]
        if not found:
            raise Skip("no matching JSON-LD")
        return {"jsonld": found}

    @staticmethod
    def _types_of(obj: dict) -> set[str]:
        t = obj.get("@type", [])
        return {x.lower() for x in ([t] if isinstance(t, str) else t)}

    @classmethod
    def _flatten(cls, obj: Any) -> list[dict]:
        if isinstance(obj, list):
            return [o for x in obj for o in cls._flatten(x)]
        if isinstance(obj, dict):
            if "@graph" in obj:
                return cls._flatten(obj["@graph"])
            return [obj]
        return []

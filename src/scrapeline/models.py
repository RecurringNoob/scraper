"""Plain data objects shared across modules."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_PARAMS = {
    "fbclid", "gclid", "yclid", "msclkid", "mc_cid", "mc_eid", "igshid",
    "ref", "ref_src", "_hsenc", "_hsmi", "cmpid", "ocid", "ncid",
}


@dataclass
class Item:
    """A URL discovered by a Source, plus any metadata known before fetching it."""

    url: str
    source: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_url(url: str) -> str:
    """Canonicalise a URL so the same page isn't stored twice.

    Lowercases scheme/host, drops fragments, default ports and tracking
    parameters (utm_*, fbclid, ...). Raises ValueError for non-http(s) URLs.
    """
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"unsupported URL: {url!r}")
    netloc = parts.netloc.lower()
    if (scheme == "http" and netloc.endswith(":80")) or (scheme == "https" and netloc.endswith(":443")):
        netloc = netloc.rsplit(":", 1)[0]
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not (k.lower().startswith("utm_") or k.lower() in _TRACKING_PARAMS)
    ]
    return urlunsplit((scheme, netloc, parts.path or "/", urlencode(query), ""))

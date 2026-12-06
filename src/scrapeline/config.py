"""Job configuration (YAML or dict)."""
from __future__ import annotations

import difflib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Optional

import yaml

from .client import DEFAULT_USER_AGENT


@dataclass
class JobConfig:
    name: str = "job"
    db: str = "scrapeline.db"
    sources: list[dict] = field(default_factory=list)
    extractor: dict = field(default_factory=lambda: {"type": "article"})

    # HTTP behaviour
    user_agent: str = DEFAULT_USER_AGENT
    timeout: float = 15.0
    retries: int = 3
    backoff: float = 1.0
    min_delay: float = 1.0          # seconds between requests to the same host
    respect_robots: bool = True
    max_bytes: int = 10_000_000
    headers: dict = field(default_factory=dict)
    proxy: Optional[str] = None

    # Pipeline behaviour
    workers: int = 8
    max_attempts: int = 3           # retryable errors are re-tried on later runs
    refresh_after_days: Optional[float] = None   # re-scrape `ok` pages older than this
    include: list[str] = field(default_factory=list)   # regexes a URL must match
    exclude: list[str] = field(default_factory=list)   # regexes that drop a URL

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "JobConfig":
        known = {f.name for f in fields(cls)}
        unknown = set(raw) - known
        if unknown:
            hints = []
            for k in sorted(unknown):
                close = difflib.get_close_matches(k, known, n=1)
                hints.append(f"{k!r}" + (f" (did you mean {close[0]!r}?)" if close else ""))
            raise ValueError("unknown config key(s): " + ", ".join(hints))
        cfg = cls(**raw)
        if not cfg.sources:
            raise ValueError("config needs at least one entry under `sources`")
        return cfg

    @classmethod
    def from_file(cls, path: str | Path) -> "JobConfig":
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"{path}: top level must be a mapping")
        return cls.from_dict(raw)

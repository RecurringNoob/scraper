"""Export stored records to CSV / JSONL / JSON / Parquet."""
from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Optional

from .store import Store

_FIRST = ["url", "source", "title", "published", "author"]


def _cell(v):
    return json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v


def export(store: Store, path: str | Path, *, fmt: Optional[str] = None,
           status: str = "ok", source: Optional[str] = None) -> int:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fmt = (fmt or path.suffix.lstrip(".") or "csv").lower()
    n = 0

    if fmt == "jsonl":
        with path.open("w", encoding="utf-8") as f:
            for row in store.iter_records(status, source):
                f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
                n += 1
    elif fmt == "json":
        rows = list(store.iter_records(status, source))
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        n = len(rows)
    elif fmt == "csv":
        columns: list[str] = []
        for row in store.iter_records(status, source):      # pass 1: union of keys
            for k in row:
                if k not in columns:
                    columns.append(k)
        order = {c: i for i, c in enumerate(columns)}        # first-seen order, stable
        columns.sort(key=lambda c: (_FIRST.index(c) if c in _FIRST else len(_FIRST), order[c]))
        with path.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
            w.writeheader()
            for row in store.iter_records(status, source):  # pass 2: write
                w.writerow({k: _cell(v) for k, v in row.items()})
                n += 1
    elif fmt == "parquet":
        try:
            import pandas as pd
        except ImportError as exc:
            raise RuntimeError("parquet export needs: pip install 'scrapeline[parquet]'") from exc
        rows = [{k: _cell(v) for k, v in r.items()} for r in store.iter_records(status, source)]
        pd.DataFrame(rows).to_parquet(path, index=False)
        n = len(rows)
    else:
        raise ValueError(f"unknown format {fmt!r} (use csv, jsonl, json, parquet)")
    return n

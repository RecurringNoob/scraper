"""Command line interface: scrapeline run|check|stats|export JOB.yaml"""
from __future__ import annotations

import argparse
import itertools
import logging
import sys
from pathlib import Path

from ._version import __version__
from .config import JobConfig
from .export import export
from .pipeline import build_pipeline
from .sources import Context
from .store import Store


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    for noisy in ("urllib3", "trafilatura", "htmldate", "charset_normalizer"):
        logging.getLogger(noisy).setLevel(logging.ERROR)


def _cmd_run(args) -> int:
    cfg = JobConfig.from_file(args.job)
    if args.db:
        cfg.db = args.db
    pipe = build_pipeline(cfg)
    if args.retry_failed:
        n = pipe.store.requeue(("failed", "error"))
        logging.info("re-queued %d failed/errored records", n)
    stats = pipe.run(limit=args.limit, refresh=args.refresh,
                     discover=not args.fetch_only, fetch=not args.discover_only)
    print("\n" + stats.summary())
    print("totals in database:", pipe.store.stats())
    pipe.store.close()
    return 130 if stats.interrupted else 0


def _cmd_check(args) -> int:
    """Dry run: test every source without touching the database."""
    cfg = JobConfig.from_file(args.job)
    pipe = build_pipeline(cfg, store=Store(":memory:"))
    ctx = Context(pipe.client, None, use_cache=False)
    bad = 0
    for src in pipe.sources:
        try:
            items = list(itertools.islice(src.discover(ctx), args.max))
            print(f"OK    {src.name}: {len(items)} URL(s)" + (f"  e.g. {items[0].url}" if items else ""))
            bad += not items
        except Exception as exc:
            print(f"FAIL  {src.name}: {exc}")
            bad += 1
    return 1 if bad else 0


def _store_for(args) -> Store:
    if args.db:
        return Store(args.db)
    return Store(JobConfig.from_file(args.job).db)


def _cmd_stats(args) -> int:
    store = _store_for(args)
    print(store.stats() or "database is empty")
    for status, url, err in store.recent_errors(args.errors):
        print(f"  {status:7} {url}  ->  {err}")
    return 0


def _cmd_export(args) -> int:
    store = _store_for(args)
    n = export(store, args.output, status=args.status, source=args.source)
    print(f"wrote {n} record(s) to {args.output}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="scrapeline", description=__doc__)
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, job_required=True):
        sp.add_argument("job", nargs=None if job_required else "?", help="job YAML file")
        sp.add_argument("--db", help="override the database path")
        sp.add_argument("-v", "--verbose", action="store_true")

    r = sub.add_parser("run", help="discover URLs, then fetch and extract them")
    common(r)
    r.add_argument("--limit", type=int, help="process at most N queued URLs this run")
    r.add_argument("--refresh", action="store_true", help="re-scrape URLs that were already done")
    r.add_argument("--retry-failed", action="store_true", help="re-queue failed/errored URLs first")
    r.add_argument("--discover-only", action="store_true")
    r.add_argument("--fetch-only", action="store_true", help="only work through the existing queue")
    r.set_defaults(fn=_cmd_run)

    c = sub.add_parser("check", help="test every source without saving anything")
    common(c)
    c.add_argument("--max", type=int, default=1000, help="max URLs to read per source")
    c.set_defaults(fn=_cmd_check)

    s = sub.add_parser("stats", help="show counts per status and recent errors")
    common(s)
    s.add_argument("--errors", type=int, default=10)
    s.set_defaults(fn=_cmd_stats)

    e = sub.add_parser("export", help="write records to csv / jsonl / json / parquet")
    common(e)
    e.add_argument("-o", "--output", required=True)
    e.add_argument("--status", default="ok")
    e.add_argument("--source")
    e.set_defaults(fn=_cmd_export)

    args = p.parse_args(argv)
    _setup_logging(args.verbose)
    try:
        return args.fn(args)
    except (ValueError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

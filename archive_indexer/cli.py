"""Command line for Archive Indexer.

    python -m archive_indexer --config config.toml            index new and changed files
    python -m archive_indexer --config config.toml --dry-run  list what would be sent, no API calls
    python -m archive_indexer --config config.toml --usage    show this month's spend
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import __version__
from .budget import Budget
from .indexer import PROGRAM, Settings, check_catalog, run
from .util import RunLock, load_books, load_toml, setup_logging


def main(argv: list[str] | None = None, client=None) -> int:
    ap = argparse.ArgumentParser(prog=PROGRAM, description="Catalog old papers and manuscripts with Claude.")
    ap.add_argument("--config", default="config.toml", help="path to config.toml")
    ap.add_argument("--dry-run", action="store_true", help="list files and estimated cost; call no API")
    ap.add_argument("--retry-failed", action="store_true", help="try again on files that failed or were declined")
    ap.add_argument("--usage", action="store_true", help="print this month's spend and exit")
    ap.add_argument("--check", action="store_true", help="read-only integrity check of catalog.json; writes nothing")
    ap.add_argument("--json", action="store_true", help="with --check, print machine-readable JSON for scripts and AI agents")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--version", action="version", version=f"{PROGRAM} {__version__}")
    args = ap.parse_args(argv)

    cfg_path = Path(args.config).resolve()
    s = Settings(load_toml(cfg_path), cfg_path.parent)
    log = setup_logging(s.state / "archive-indexer.log", args.verbose)

    if args.usage:
        b = Budget(s.state / "usage.jsonl", s.monthly_cap, s.run_cap)
        print(json.dumps({"month_spent_usd": round(b.month_spent(), 4),
                          "monthly_cap_usd": s.monthly_cap}, indent=2))
        return 0

    if args.check:
        result = check_catalog(s)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"{result['file']}: {'OK' if result['ok'] else 'PROBLEMS'}")
            for p in result["problems"]:
                print(f"  PROBLEM: {p}")
            print(f"  {result['count']} entries, statuses: {result['statuses']}, "
                  f"missing on disk (unmarked): {len(result['missing_on_disk_unmarked'])}")
        return 0 if result["ok"] else 1

    books = load_books(s.books_file)
    try:
        if client is None and not args.dry_run:
            from .ai import make_client
            client = make_client()
        with RunLock(s.state / "run.lock"):
            log.info("run started%s (model %s, caps $%.2f per run / $%.2f per month)",
                     " in dry-run mode" if args.dry_run else "", s.model, s.run_cap, s.monthly_cap)
            counts = run(s, books, client=client, dry_run=args.dry_run, retry_failed=args.retry_failed)
    except RuntimeError as e:
        log.warning(str(e))
        return 2
    except Exception as e:  # missing or wrong API key, or anything unexpected
        from .ai import is_fatal
        if is_fatal(e):
            log.error("Claude API problem that would affect every file, so the run stopped: %s. Check BACKGROUND_ANTHROPIC_API_KEY and your credit balance.", e)
            return 3
        log.exception("run stopped by an unexpected error")
        return 1
    log.info("run finished: %s", json.dumps(counts))
    print(json.dumps(counts, indent=2))
    return 0

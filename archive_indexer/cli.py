"""Command line for Archive Indexer.

    python -m archive_indexer --config config.toml            index new and changed files
    python -m archive_indexer --config config.toml --dry-run  list what would be sent, no API calls
    python -m archive_indexer --config config.toml --usage    show this month's spend
"""
from __future__ import annotations

import argparse
import json
import sys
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
    ap.add_argument("--json", action="store_true", help="with --check or --usage, print machine-readable JSON for scripts and AI agents")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--version", action="version", version=f"{PROGRAM} {__version__}")
    args = ap.parse_args(argv)

    cfg_path = Path(args.config).resolve()
    try:
        s = Settings(load_toml(cfg_path), cfg_path.parent)
    except (RuntimeError, OSError, ValueError) as e:
        print(f"{cfg_path}: {e}" if not isinstance(e, RuntimeError) else e, file=sys.stderr or sys.stdout)
        return 2
    log = setup_logging(s.state / "archive-indexer.log", args.verbose)

    if args.usage:
        import datetime as _dt
        b = Budget(s.state / "usage.jsonl", s.monthly_cap, s.run_cap)
        if not args.json:
            print(json.dumps({"month_spent_usd": round(b.month_spent(), 4),
                              "monthly_cap_usd": s.monthly_cap}, indent=2))
            return 0
        month = _dt.date.today().strftime("%Y-%m")
        rows = [r for r in b.records() if str(r.get("time", "")).startswith(month)]
        by_prog: dict[str, list[dict]] = {}
        for r in rows:
            by_prog.setdefault(r.get("program", "?"), []).append(r)
        payload = {"month": month, "calls": len(rows),
                   "total_usd": round(sum(float(r.get("cost_usd", 0) or 0) for r in rows), 6),
                   "monthly_cap_usd": s.monthly_cap,
                   "by_program": {p: {"calls": len(rs),
                                      "usd": round(sum(float(x.get("cost_usd", 0) or 0) for x in rs), 6),
                                      "input_tokens": sum(int(x.get("input_tokens", 0) or 0) for x in rs),
                                      "output_tokens": sum(int(x.get("output_tokens", 0) or 0) for x in rs)}
                                  for p, rs in sorted(by_prog.items())}}
        print(json.dumps(payload, indent=2))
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

    try:
        books = load_books(s.books_file)
    except (OSError, ValueError) as e:
        log.error("the list of books could not be read, so nothing was indexed: %s: %s", s.books_file, e)
        return 2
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

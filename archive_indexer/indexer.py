"""Archive Indexer: walk folders of old papers and manuscripts, have Claude
summarize and tag each file, and keep a catalog any AI can read.

It only reads the files it indexes. It never moves, renames, edits or deletes
them. Everything it writes goes to the output folder.
"""
from __future__ import annotations

import csv
import fnmatch
import io
import json
import logging
import os
from datetime import datetime
from pathlib import Path

from .ai import call_json, is_fatal
from .budget import Budget, CapReached, cost_of_usage, estimate_cost
from .extract import Unsupported, extract_text, fit_text
from .util import atomic_write_json, atomic_write_text, csv_safe, sha256_file

PROGRAM = "archive-indexer"
MAX_ATTEMPTS = 3
log = logging.getLogger("app")

KINDS = [
    "book manuscript", "book chapter", "book outline or plan", "academic paper",
    "essay", "review or feedback", "research notes", "song lyrics", "poem",
    "letter or email", "journal or dream record", "speech or talk", "grant or business",
    "prompt or AI instructions", "other",
]

SYSTEM = """You catalog the writing archive of Jason Moon, an author, songwriter and veteran.
For each file you read, describe it so that Jason, ChatGPT, Claude or Perplexity can later
find it from a catalog without opening it.

Rules:
- Describe only what is in the file. Do not guess facts that are not there.
- book_code: pick the code from the list below only when the file clearly belongs to that
  book (its title, chapter heading or subject matches). Otherwise use "".
- summary: 2 to 4 plain sentences on what the file is and what it says.
- topics: 3 to 8 short subject tags in lower case.
- year: the year the file appears to be from if the text states or plainly shows it, else "".
- version_hint: any version label the file gives itself (for example "Mv3", "C2v1", "Draft 3"), else "".
- If you were sent only part of a long file, still describe the whole file as best you can
  and say in the summary that it is long.

Book codes:
{books}
"""


def schema(book_codes: list[str]) -> dict:
    return {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "kind": {"type": "string", "enum": KINDS},
            "book_code": {"type": "string", "enum": [""] + book_codes},
            "summary": {"type": "string"},
            "topics": {"type": "array", "items": {"type": "string"}},
            "year": {"type": "string"},
            "version_hint": {"type": "string"},
        },
        "required": ["title", "kind", "book_code", "summary", "topics", "year", "version_hint"],
        "additionalProperties": False,
    }


class Settings:
    def __init__(self, cfg: dict, base: Path):
        def p(v: str) -> Path:
            q = Path(os.path.expandvars(os.path.expanduser(v)))
            return q if q.is_absolute() else (base / q)

        self.roots = [p(r) for r in cfg.get("roots", [])]
        self.output = p(cfg.get("output_folder", "catalog"))
        self.state = p(cfg.get("state_folder", str(self.output / "_state")))
        self.books_file = p(cfg.get("books_file", "books.toml"))
        self.extensions = {e.lower() if e.startswith(".") else "." + e.lower()
                           for e in cfg.get("extensions", [".docx", ".pdf", ".txt", ".md"])}
        self.exclude = list(cfg.get("exclude", ["~$*", "*.tmp", ".*"]))
        ai = cfg.get("claude", {})
        self.model = ai.get("model", "claude-opus-5-5")
        self.effort = ai.get("effort", "medium")
        self.use_fallbacks = bool(ai.get("use_fallbacks", True))
        self.max_chars = int(ai.get("max_chars_per_file", 400_000))
        lim = cfg.get("limits", {})
        self.monthly_cap = float(lim.get("monthly_cap_usd", 100.0))
        self.run_cap = float(lim.get("per_run_cap_usd", 20.0))
        self.max_files = int(lim.get("max_files_per_run", 0))  # 0 = no limit


def _excluded(path: Path, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(part, pat) for part in path.parts for pat in patterns)


def find_files(s: Settings) -> list[tuple[Path, Path]]:
    found = []
    out_resolved = s.output.resolve()
    for root in s.roots:
        if not root.exists():
            log.warning("folder not found, skipped: %s", root)
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            d = Path(dirpath)
            # Never index the catalog's own folder.
            dirnames[:] = sorted(n for n in dirnames
                                 if not _excluded(Path(n), s.exclude)
                                 and (d / n).resolve() != out_resolved)
            for name in sorted(filenames):
                fp = d / name
                if fp.suffix.lower() in s.extensions and not _excluded(Path(name), s.exclude):
                    found.append((root, fp))
    return found


def load_catalog(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as fh:
        rows = json.load(fh)
    return {r["path"]: r for r in rows.get("files", [])}


def check_catalog(s: Settings) -> dict:
    """Read-only integrity check of catalog.json. Never writes anything."""
    cat_path = s.output / "catalog.json"
    result: dict = {"file": str(cat_path), "exists": cat_path.exists(), "ok": False,
                    "problems": [], "count": 0, "declared_count": None,
                    "statuses": {}, "missing_on_disk_unmarked": []}
    if not cat_path.exists():
        result["problems"].append("catalog.json not found")
        return result
    data = json.loads(cat_path.read_text(encoding="utf-8"))
    files = data.get("files", [])
    result["declared_count"] = data.get("count")
    result["count"] = len(files)
    if result["declared_count"] != len(files):
        result["problems"].append(
            f"declared count {result['declared_count']} != actual entries {len(files)}")
    seen: set[str] = set()
    for r in files:
        p = r.get("path", "")
        if p in seen:
            result["problems"].append(f"duplicate path entry: {p}")
        seen.add(p)
        status = r.get("status", "?")
        result["statuses"][status] = result["statuses"].get(status, 0) + 1
        if status == "indexed":
            for field in ("title", "kind", "summary"):
                if not r.get(field):
                    result["problems"].append(f"{p}: indexed but missing {field}")
        if "missing_since" not in r and not Path(p).exists():
            result["missing_on_disk_unmarked"].append(p)
    result["ok"] = not result["problems"]
    return result


def save_catalog(s: Settings, entries: dict[str, dict]) -> None:
    rows = sorted(entries.values(), key=lambda r: r["path"].lower())
    s.output.mkdir(parents=True, exist_ok=True)
    atomic_write_json(s.output / "catalog.json", {
        "about": "Catalog of Jason Moon's writing archive, made by Archive Indexer. "
                 "One entry per file. 'path' is where the file lives on Jason's PC. "
                 "'status' is indexed, no_text, unsupported, declined or error.",
        "updated": datetime.now().isoformat(timespec="seconds"),
        "count": len(rows),
        "files": rows,
    })
    cols = ["path", "book_code", "title", "kind", "year", "version_hint", "topics",
            "summary", "status", "partial", "modified", "size_bytes", "sha256"]
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        row = {**r, "topics": "; ".join(r.get("topics", []))}
        w.writerow({k: csv_safe(v) for k, v in row.items()})
    atomic_write_text(s.output / "catalog.csv", buf.getvalue())
    atomic_write_text(s.output / "CATALOG.md", render_markdown(rows))


def render_markdown(rows: list[dict]) -> str:
    out = [
        "# Archive catalog",
        "",
        f"Updated {datetime.now():%Y-%m-%d %H:%M}. {len(rows)} files.",
        "",
        "For AIs reading this: each entry gives the file's path on Jason's PC, its book code "
        "(if it belongs to a book), what kind of writing it is, and a short summary. "
        "The same data is in catalog.json and catalog.csv beside this file.",
        "",
    ]
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(r.get("book_code") or "", []).append(r)
    for code in sorted(groups, key=lambda c: (c == "", c)):
        out.append(f"## {code if code else 'Not tied to a book'}")
        out.append("")
        for r in groups[code]:
            title = r.get("title") or Path(r["path"]).name
            bits = [b for b in (r.get("kind"), r.get("year"), r.get("version_hint")) if b]
            out.append(f"- **{title}**" + (f" ({', '.join(bits)})" if bits else ""))
            out.append(f"  - Path: `{r['path']}`")
            if r.get("status") != "indexed":
                out.append(f"  - Status: {r.get('status')} {r.get('note', '')}".rstrip())
            if r.get("summary"):
                out.append(f"  - {r['summary']}")
            if r.get("topics"):
                out.append(f"  - Topics: {', '.join(r['topics'])}")
            if r.get("partial"):
                out.append("  - Note: the file was too long to send whole; the summary is from its start, middle and end.")
        out.append("")
    return "\n".join(out)


def run(s: Settings, books: list[dict], *, client=None, dry_run: bool = False,
        retry_failed: bool = False) -> dict:
    """Index new and changed files. Returns counts for the run."""
    cat_path = s.output / "catalog.json"
    entries = load_catalog(cat_path)
    files = find_files(s)
    counts = {"seen": len(files), "indexed": 0, "unchanged": 0, "skipped": 0,
              "failed": 0, "duplicates": 0, "would_index": 0, "estimated_usd": 0.0, "spent_usd": 0.0,
              "stopped_by_cap": ""}
    # Content-hash index of already-cataloged files: identical bytes under a new name
    # are marked duplicate instead of re-sent to the API.
    digest_index = {e.get("sha256"): p for p, e in entries.items()
                    if e.get("status") == "indexed" and e.get("sha256")}
    budget = Budget(s.state / "usage.jsonl", s.monthly_cap, s.run_cap)
    book_codes = [b["code"] for b in books]
    system = SYSTEM.format(books="\n".join(
        f"- {b['code']}: {b['title']}" + (f" (also called: {', '.join(b['aliases'])})" if b.get("aliases") else "")
        for b in books))
    sch = schema(book_codes)
    done_this_run = 0
    live_paths = set()

    for root, fp in files:
        key = str(fp)
        live_paths.add(key)
        st = fp.stat()
        modified = datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")
        old = entries.get(key)
        if old and old.get("size_bytes") == st.st_size and old.get("modified") == modified:
            # API errors (network, overload) are retried on later runs, up to
            # MAX_ATTEMPTS. Declined files wait for --retry-failed.
            auto_retry = old.get("status") == "error" and old.get("attempts", 1) < MAX_ATTEMPTS
            if not (auto_retry or (retry_failed and old.get("status") in ("error", "declined"))):
                counts["unchanged"] += 1
                continue
        digest = sha256_file(fp)
        if old and old.get("sha256") == digest and old.get("status") == "indexed":
            # Same content, only the timestamp moved: keep the old entry.
            old.update(modified=modified, size_bytes=st.st_size)
            counts["unchanged"] += 1
            continue
        dup = digest_index.get(digest)
        if dup and dup != key:
            entries[key] = {"path": key, "root": str(root), "relative_path": str(fp.relative_to(root)),
                            "filename": fp.name, "ext": fp.suffix.lower(), "size_bytes": st.st_size,
                            "modified": modified, "sha256": digest,
                            "status": "duplicate", "duplicate_of": dup,
                            "note": "identical content already cataloged"}
            counts["duplicates"] += 1
            continue

        base = {"path": key, "root": str(root), "relative_path": str(fp.relative_to(root)),
                "filename": fp.name, "ext": fp.suffix.lower(), "size_bytes": st.st_size,
                "modified": modified, "sha256": digest}
        try:
            text = extract_text(fp)
        except Unsupported as e:
            entries[key] = {**base, "status": "unsupported", "note": str(e)}
            counts["skipped"] += 1
            continue
        except Exception as e:  # unreadable or damaged file
            entries[key] = {**base, "status": "error", "note": f"could not read: {e}"}
            counts["failed"] += 1
            continue
        if len(text.strip()) < 40:
            entries[key] = {**base, "status": "no_text",
                            "note": "no readable text (a scanned PDF or an empty file)"}
            counts["skipped"] += 1
            continue

        body, partial = fit_text(text, s.max_chars)
        est = estimate_cost(s.model, len(body))
        if dry_run:
            counts["would_index"] += 1
            counts["estimated_usd"] += est
            log.info("would index %s (about $%.3f)", fp, est)
            continue
        if s.max_files and done_this_run >= s.max_files:
            counts["stopped_by_cap"] = f"max_files_per_run ({s.max_files}) reached"
            break
        try:
            budget.check(est)
        except CapReached as e:
            counts["stopped_by_cap"] = str(e)
            log.info("stopping: %s", e)
            break

        prompt = (f"File name: {fp.name}\nFolder: {fp.parent}\n"
                  f"Length: {len(text):,} characters"
                  + (" (sent in part: start, middle and end)" if partial else "")
                  + f"\n\n<file_text>\n{body}\n</file_text>")
        try:
            res = call_json(client, model=s.model, effort=s.effort, system=system,
                            user_text=prompt, schema=sch, use_fallbacks=s.use_fallbacks)
        except Exception as e:
            if is_fatal(e):
                raise
            attempts = (old or {}).get("attempts", 0) + 1 if (old or {}).get("status") == "error" else 1
            entries[key] = {**base, "status": "error", "attempts": attempts,
                            "note": f"API call failed: {type(e).__name__}: {e}"}
            counts["failed"] += 1
            log.error("API call failed for %s: %s", fp, e)
            save_catalog(s, entries)
            continue
        cost = cost_of_usage(res.model, res.usage)
        budget.record(program=PROGRAM, item=key, model=res.model, usage=res.usage,
                      cost=cost, note=res.note)
        counts["spent_usd"] += cost
        done_this_run += 1
        stamp = {"model": res.model, "indexed_at": datetime.now().isoformat(timespec="seconds"),
                 "cost_usd": round(cost, 5), "partial": partial}
        if res.data is None:
            status = "declined" if res.stop_reason == "refusal" else "error"
            entries[key] = {**base, **stamp, "status": status, "note": res.note}
            counts["failed"] += 1
        else:
            d = res.data
            code = d.get("book_code", "")
            entries[key] = {**base, **stamp, "status": "indexed",
                            "title": d.get("title", "").strip(),
                            "kind": d.get("kind", ""),
                            "book_code": code if code in book_codes else "",
                            "summary": d.get("summary", "").strip(),
                            "topics": [t.strip() for t in d.get("topics", []) if t.strip()][:8],
                            "year": d.get("year", ""), "version_hint": d.get("version_hint", "")}
            counts["indexed"] += 1
            digest_index[digest] = key  # later same-content files in this run become duplicates
            log.info("indexed %s ($%.4f)", fp, cost)
        save_catalog(s, entries)  # after every file, so a stop loses nothing

    # Files that are gone from disk stay in the catalog but are marked missing.
    if not dry_run:
        scanned_roots = [str(r) for r in s.roots if r.exists()]
        for key, e in entries.items():
            if key not in live_paths and any(key.startswith(r) for r in scanned_roots) \
                    and counts["stopped_by_cap"] == "":
                e["missing_since"] = e.get("missing_since") or datetime.now().date().isoformat()
            elif key in live_paths:
                e.pop("missing_since", None)
        save_catalog(s, entries)
    counts["estimated_usd"] = round(counts["estimated_usd"], 2)
    counts["spent_usd"] = round(counts["spent_usd"], 4)
    counts["month_spent_usd"] = round(budget.month_spent(), 4)
    return counts

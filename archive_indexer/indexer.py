"""Archive Indexer: walk folders of old papers and manuscripts, have Claude
summarize and tag each file, and keep a catalog any AI can read.

It only reads the files it indexes. It never moves, renames, edits or deletes
them. Everything it writes goes to the output folder.
"""
from __future__ import annotations

import csv
import fnmatch
import hashlib
import io
import json
import logging
import math
import os
import re
from datetime import datetime
from itertools import chain
from pathlib import Path

from .ai import call_json, cost_nothing, is_fatal, worth_waiting
from .budget import Budget, CapReached, PriceUnknown, attempts, cost_of_usage, estimate_cost, price_for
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


DESCRIPTION = ("title", "kind", "book_code", "summary", "topics", "year", "version_hint")


def _limit(value, name: str, low: float) -> float:
    try:
        n = math.nan if isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        n = math.nan
    if not math.isfinite(n) or n < low:
        raise RuntimeError(f"config.toml: {name} must be a number, {low:g} or more, not {value!r}")
    return n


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
                           for e in cfg.get("extensions", [".docx", ".doc", ".pdf", ".txt", ".md"])}
        self.exclude = list(cfg.get("exclude", ["~$*", "*.tmp", ".*"]))
        ai = cfg.get("claude", {})
        self.model = ai.get("model", "claude-opus-5-5")
        self.effort = ai.get("effort", "medium")
        self.use_fallbacks = bool(ai.get("use_fallbacks", True))
        self.max_chars = int(_limit(ai.get("max_chars_per_file", 400_000), "max_chars_per_file", 1000))
        lim = cfg.get("limits", {})
        self.monthly_cap = _limit(lim.get("monthly_cap_usd", 100.0), "monthly_cap_usd", 0)
        self.run_cap = _limit(lim.get("per_run_cap_usd", 20.0), "per_run_cap_usd", 0)
        self.max_files = int(_limit(lim.get("max_files_per_run", 0), "max_files_per_run", 0))  # 0 = no limit


def _excluded(path: Path, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(part, pat) for part in path.parts for pat in patterns)


def find_files(s: Settings, unread: list[Path] | None = None) -> list[tuple[Path, Path]]:
    """Every file to catalog, each once. Folders that could not be opened are added to `unread`."""
    found: dict[Path, tuple[Path, Path]] = {}
    unread = unread if unread is not None else []

    def cannot_open(e: OSError) -> None:
        log.warning("folder could not be opened, its files are left as they are in the catalog: %s", e.filename)
        unread.append(Path(e.filename))

    out_resolved = s.output.resolve()
    for root in s.roots:
        if not root.exists():
            log.warning("folder not found, skipped: %s", root)
            unread.append(root)
            continue
        for dirpath, dirnames, filenames in os.walk(root, onerror=cannot_open):
            d = Path(dirpath)
            # Never index the catalog's own folder.
            dirnames[:] = sorted(n for n in dirnames
                                 if not _excluded(Path(n), s.exclude)
                                 and (d / n).resolve() != out_resolved)
            for name in sorted(filenames):
                fp = d / name
                if _excluded(Path(name), s.exclude):
                    continue
                if fp.suffix.lower() in s.extensions:
                    found.setdefault(fp, (root, fp))
                elif fp.suffix.lower() == ".doc":
                    log.warning("old Word document not cataloged; convert to .docx: %s", fp)
    return list(found.values())


def load_catalog(path: Path) -> dict[str, dict]:
    # exists() can also return False on access errors. Only absence means a new catalog.
    try:
        with open(path, encoding="utf-8") as fh:
            rows = json.load(fh)
    except FileNotFoundError:
        return {}
    files = rows.get("files") if isinstance(rows, dict) else None
    if not isinstance(files, list) or rows.get("count") != len(files):
        raise ValueError(f"{path}: missing files list or incorrect count; catalog left untouched")
    entries = {r["path"]: r for r in files if isinstance(r, dict) and isinstance(r.get("path"), str) and r["path"]}
    if len(entries) != len(files):
        raise ValueError(f"{path}: missing or duplicate paths; catalog left untouched")
    return entries


def check_catalog(s: Settings) -> dict:
    """Read-only integrity check of catalog.json. Never writes anything."""
    cat_path = s.output / "catalog.json"
    result: dict = {"file": str(cat_path), "exists": cat_path.exists(), "ok": False,
                    "problems": [], "count": 0, "declared_count": None,
                    "statuses": {}, "missing_on_disk_unmarked": []}
    if not cat_path.exists():
        result["problems"].append("catalog.json not found")
        return result
    try:
        data = json.loads(cat_path.read_text(encoding="utf-8"))
        files = data["files"]
        if not isinstance(files, list) or not all(isinstance(r, dict) for r in files):
            raise ValueError("files is not a list of entries")
    except (ValueError, KeyError, TypeError) as e:
        result["problems"].append(f"catalog.json is damaged: {type(e).__name__}: {e}")
        return result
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
    # Even an intermediate save must not link a copy to a replaced original.
    for i, row in enumerate(rows):
        if row.get("status") == "duplicate":
            target = entries.get(row["duplicate_of"], {})
            if row.get("_copy_changed") or target.get("sha256") != row.get("sha256") or (
                    target.get("status") == "indexed" and target.get("description_is_for_earlier_version")):
                rows[i] = {**row, "status": "error", "note": "file or original changed; recheck this copy"}
                del rows[i]["duplicate_of"]
                rows[i].pop("_copy_changed", None)
            elif row.get("summary") and target.get("status") == "indexed":
                rows[i] = {k: v for k, v in row.items() if k not in DESCRIPTION and k != "description_is_for_earlier_version"}
    s.output.mkdir(parents=True, exist_ok=True)
    atomic_write_json(s.output / "catalog.json", {
        "about": "Catalog of Jason Moon's writing archive, made by Archive Indexer. "
                 "One entry per file. 'path' is where the file lives on Jason's PC. "
                 "'status' is indexed, duplicate (see duplicate_of), no_text, unsupported, declined or error. "
                 "'description_is_for_earlier_version' means the file has changed since it was described.",
        "updated": datetime.now().isoformat(timespec="seconds"),
        "count": len(rows),
        "files": rows,
    })
    cols = ["path", "book_code", "title", "kind", "year", "version_hint", "topics",
            "summary", "status", "partial", "modified", "size_bytes", "sha256",
            "description_is_for_earlier_version", "missing_since"]
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        row = {**r, "topics": "; ".join(r.get("topics", []))}
        w.writerow({k: csv_safe(v) for k, v in row.items()})
    for name, text in (("catalog.csv", "\ufeff" + buf.getvalue()),  # the mark tells Excel it is UTF-8
                       ("CATALOG.md", render_markdown(rows))):
        try:
            atomic_write_text(s.output / name, text)
        except PermissionError:  # open in Excel or Word; catalog.json has everything, and the next save tries again
            log.warning("%s is open in another program, so it was not updated this time", name)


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
            if r.get("missing_since"):
                out.append(f"  - Missing since {r['missing_since']}")
            if r.get("duplicate_of"):
                out.append(f"  - The same file as `{r['duplicate_of']}`")
            elif r.get("status") != "indexed":
                out.append(f"  - Status: {r.get('status')} {r.get('note', '')}".rstrip())
            if r.get("summary"):
                out.append(f"  - {r['summary']}")
            if r.get("description_is_for_earlier_version"):
                out.append("  - Note: the file has changed since this description was written.")
            if r.get("topics"):
                out.append(f"  - Topics: {', '.join(r['topics'])}")
            if r.get("partial"):
                out.append("  - Note: the file was too long to send whole; the summary is from its start, middle and end.")
        out.append("")
    return "\n".join(out)


def _text(value) -> str:
    """The answer's own text; anything else (null, a number, a list) counts as empty."""
    return value.strip() if isinstance(value, str) else ""


def _entry_from_answer(base: dict, earlier: dict, a: dict, book_codes: list[str]) -> dict:
    """The catalog entry for one paid answer, fresh or kept from an earlier run."""
    stamp = {"model": a.get("model", ""), "indexed_at": a.get("indexed_at", ""),
             "cost_usd": a.get("cost_usd"), "partial": bool(a.get("partial"))}
    d = a.get("data")
    if d is not None and not _text(d.get("summary")):
        log.warning("empty summary for %s; keeping any earlier description", base["path"])
        return {**base, **earlier, **stamp, "status": "error", "attempts": a.get("attempts", 1),
                "note": "empty summary; kept the earlier description" if earlier else "empty summary"}
    if d is None:
        status = "declined" if a.get("stop_reason") == "refusal" else "error"
        entry = {**base, **earlier, **stamp, "status": status, "note": a.get("note", "")}
        if status == "error":
            entry["attempts"] = a.get("attempts", 1)
        return entry
    topics = d.get("topics")
    code = _text(d.get("book_code"))
    return {**base, **stamp, "status": "indexed",
            "title": _text(d.get("title")),
            "kind": _text(d.get("kind")),
            "book_code": code if code in book_codes else "",
            "summary": _text(d.get("summary")),
            "topics": [_text(t) for t in topics if _text(t)][:8] if isinstance(topics, list) else [],
            "year": _text(d.get("year")), "version_hint": _text(d.get("version_hint"))}


def _in_place_of(described: dict, here: dict) -> dict:
    """The entry for a file whose identical original is gone from disk: the original's description, this file's place."""
    entry = {**described, **{k: v for k, v in here.items() if k not in DESCRIPTION}, "status": "indexed"}
    for field in ("missing_since", "duplicate_of", "description_is_for_earlier_version", "_copy_changed"):
        entry.pop(field, None)
    if here.get("status") == "duplicate":
        entry.pop("note", None)
    return entry


# A paid answer is kept in the state folder before its cost is logged and before the catalog is
# saved. If the catalog cannot be saved (open in a sync program, a full disk) or the run stops,
# the next run files the kept answer instead of paying for the same file again. A kept answer
# belongs to one path with its exact content; it is removed once the catalog has it.
def _answer_path(s: Settings, key: str, digest: str) -> Path:
    tag = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
    return s.state / "answers" / f"{digest}-{tag}.json"


def _keep_answer(s: Settings, key: str, digest: str, kept: dict) -> Path | None:
    path = _answer_path(s, key, digest)
    if kept.get("displaced"):
        # Old catalogs supply this digest. It must never be interpreted as a path.
        if not re.fullmatch("[0-9a-f]{64}", digest):
            return None
        path = s.state / "previous" / f"{digest}.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, {"path": key, "sha256": digest, **kept})
        return path
    except OSError as e:
        log.error("could not keep the paid answer for %s: %s", key, e)
        return None


def _kept_answer(s: Settings, key: str, digest: str) -> dict | None:
    path = _answer_path(s, key, digest)
    previous = s.state / "previous" / f"{digest}.json"
    # A stop after fsync but before replace leaves a complete .json.tmp.
    # Also look for a moved paper's answer and a backup's displaced description.
    candidates = chain((path, path.with_suffix(".json.tmp")), path.parent.glob(f"{digest}-*.json*"), (previous,))
    for candidate in candidates:
        if not candidate.name.endswith((".json", ".json.tmp")):
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        owner = data.get("path") if isinstance(data, dict) else None
        saved = candidate.with_suffix("") if candidate.suffix == ".tmp" else candidate
        if (not isinstance(owner, str) or data.get("sha256") != digest or "data" not in data
                or saved != (previous if data.get("displaced") else _answer_path(s, owner, digest))):
            raise ValueError(f"kept answer does not match its file: {candidate}")
        if owner != key:
            data.pop("earlier", None)  # an earlier summary belongs only to the original path
        return {**data, "_saved_path": candidate}
    return None


def _drop_answer(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        log.warning("could not remove the filed answer %s: %s", path, e)


def _flag_change(fp: Path, entry: dict) -> None:
    """Do not present an unverified description as current at a checkpoint."""
    try:
        st = fp.stat()
        if (entry.get("size_bytes"), entry.get("modified_ns")) == (st.st_size, st.st_mtime_ns):
            return
    except OSError:
        pass
    if entry.get("status") == "duplicate":
        entry["_copy_changed"] = True
    entry["description_is_for_earlier_version"] = True


def run(s: Settings, books: list[dict], *, client=None, dry_run: bool = False,
        retry_failed: bool = False) -> dict:
    """Index new and changed files. Returns counts for the run."""
    cat_path = s.output / "catalog.json"
    entries = load_catalog(cat_path)
    unread: list[Path] = []
    files = find_files(s, unread)
    # Prefer the original owner of each saved answer.
    recovering = set()
    for p in (s.state / "answers").glob("*.json*"):
        try:
            recovering.add(json.loads(p.read_text(encoding="utf-8"))["path"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # Keep the file. A matching digest still stops in _kept_answer before any call.
            log.warning("could not read saved answer %s: %s", p, exc)
    counts = {"seen": len(files), "indexed": 0, "unchanged": 0, "skipped": 0,
              "failed": 0, "duplicates": 0, "would_index": 0, "estimated_usd": 0.0, "spent_usd": 0.0,
              "stopped_by_cap": "", "recovered": 0}
    # Content-hash index of already-cataloged files: identical bytes under a new name
    # are marked duplicate instead of re-sent to the API.
    on_disk = {str(fp) for _, fp in files}
    def flag_changes():
        for _, fp in files:
            entry = entries.get(str(fp))
            if entry and entry.get("status") in ("indexed", "duplicate"):
                _flag_change(fp, entry)

    flag_changes()  # a cap may stop the loop before it reaches a changed paper
    # Give copies a chance to inherit the paid description before replacing it.
    def priority(pair):
        key = str(pair[1])
        row = entries.get(key, {})
        original = entries.get(row.get("duplicate_of"), {})
        if original.get("description_is_for_earlier_version") and not row.get("description_is_for_earlier_version"):
            return 0  # inherit before filing even a recovered replacement
        return 1 if key in recovering else 2

    files.sort(key=priority)
    digest_index = {e.get("sha256"): p for p, e in sorted(entries.items(), key=lambda pe: pe[0] in on_disk)
                    if e.get("status") == "indexed" and e.get("sha256")}  # files still on disk last, so they win
    # Content that was already sent and could not be described (declined, or an answer that
    # could not be used). An identical copy under another name points to it and is not sent again;
    # --retry-failed retries the original, and the copy follows whatever the original becomes.
    # Only files still on disk can stand for their content: a copy never points to a gone file.
    tried_index = {e["sha256"]: p for p, e in entries.items()
                   if (e.get("status") == "declined" or (e.get("status") == "error" and "attempts" in e))
                   and e.get("sha256") and p in on_disk}
    gone_attempts = {e["sha256"]: e for p, e in entries.items() if p not in on_disk and e.get("sha256")
                     and (e.get("status") == "declined" or (e.get("status") == "error" and "attempts" in e))}
    budget = Budget(s.state / "usage.jsonl", s.monthly_cap, s.run_cap)
    try:
        for m in attempts(s.model, s.use_fallbacks):
            price_for(m)
    except PriceUnknown as e:
        raise RuntimeError(str(e)) from None
    if not dry_run and budget.assume_spent("an earlier run stopped during this call"):
        log.warning("an earlier run stopped in the middle of a call; the most it could have cost is counted")
        budget.run_spent = 0.0  # that was the earlier run's money
    book_codes = [b["code"] for b in books]
    system = SYSTEM.format(books="\n".join(
        f"- {b['code']}: {b['title']}" + (f" (also called: {', '.join(b['aliases'])})" if b.get("aliases") else "")
        for b in books))
    sch = schema(book_codes)
    done_this_run = 0
    live_paths = set()

    for root, fp in files:
        key = str(fp)
        try:
            key.encode("utf-8")
        except UnicodeEncodeError:  # half an emoji, left by a program that cut a long name: it can't be written down
            log.warning("skipped, its name holds a broken character; rename it to have it indexed: %a", key)
            counts["failed"] += 1
            continue
        live_paths.add(key)
        old = entries.get(key)
        try:
            st = fp.stat()
            modified = datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")
        except (OSError, ValueError, OverflowError) as e:  # moved or deleted since the folder was listed
            log.warning("skipped this time, could not be opened: %s (%s)", fp, e)
            counts["failed"] += 1
            continue
        finest = st.st_mtime_ns  # "modified" is in whole seconds, and a file can change twice in one
        if old and old.get("sha256") and "modified_ns" not in old and (old.get("size_bytes"), old.get("modified")) == (st.st_size, modified):
            # Written down before this was kept: read the file once to be sure. Nothing is sent for that.
            try:
                old["modified_ns"] = finest if sha256_file(fp) == old["sha256"] else None
            except OSError as e:
                log.warning("skipped this time, could not be read: %s (%s)", fp, e)
                counts["failed"] += 1
                continue
        same_file = bool(old) and (old.get("size_bytes"), old.get("modified_ns")) == (st.st_size, finest)
        # A copy of content that was declined or failed, whose original is gone from disk, takes the
        # original's place: it carries the same status and the tries already paid for, so --retry-failed
        # can send it and an unasked run does not pay again. A second copy points to the first.
        if old and old.get("status") == "duplicate":
            gone = old.get("duplicate_of") or ""
            target = entries.get(gone, {})
            if (gone not in on_disk and target.get("status") == "indexed" and target.get("sha256") == old.get("sha256")
                    and same_file):  # an edited copy is no heir
                heir = digest_index.get(old["sha256"])
                if heir in on_disk:
                    old["duplicate_of"] = heir
                else:  # the described file is gone, so this one carries its description from here on
                    old = _in_place_of(target, old)
                    entries[key] = old
                    digest_index[old["sha256"]] = key
            if (gone not in on_disk and target.get("status") in ("declined", "error")
                    and target.get("sha256") == old.get("sha256")
                    and same_file):
                heir = tried_index.get(old.get("sha256"))
                if heir and heir != key:
                    old["duplicate_of"] = heir
                else:
                    old = {k: v for k, v in old.items() if k != "duplicate_of"}
                    old.update(status=target["status"],
                               note=f"took the place of {gone}, which is gone from disk: {target.get('note', '')}".rstrip(": "))
                    if target["status"] == "error":
                        old["attempts"] = target.get("attempts", 1)
                    entries[key] = old
                    tried_index[old["sha256"]] = key
        # A copy is only described through its original. If that has changed since, the copy needs its own.
        copied = entries.get((old or {}).get("duplicate_of") or "", {})
        orphan = bool(old) and old.get("status") == "duplicate" and (
            copied.get("sha256") != old.get("sha256") or
            (copied.get("status") == "indexed" and copied.get("description_is_for_earlier_version")))
        if same_file and old.get("status") in ("indexed", "duplicate"):
            old.pop("_copy_changed", None)
            if old["status"] == "indexed" or not old.get("summary"):
                old.pop("description_is_for_earlier_version", None)
        if same_file and not orphan and key not in recovering:
            # API errors (network, overload) are retried on later runs, up to
            # MAX_ATTEMPTS. Declined files wait for --retry-failed.
            auto_retry = old.get("status") == "error" and old.get("attempts", 1) < MAX_ATTEMPTS
            if not (auto_retry or (retry_failed and old.get("status") in ("error", "declined"))):
                counts["unchanged"] += 1
                continue
        try:
            digest = sha256_file(fp)
        except OSError as e:  # locked by another program: leave its entry alone and try next time
            log.warning("skipped this time, could not be read: %s (%s)", fp, e)
            counts["failed"] += 1
            continue
        if old and old.get("sha256") == digest and old.get("status") == "indexed":
            # Same content, only the timestamp moved: keep the old entry.
            old.pop("description_is_for_earlier_version", None)
            old.update(modified=modified, modified_ns=finest, size_bytes=st.st_size)
            counts["unchanged"] += 1
            continue
        base = {"path": key, "root": str(root), "relative_path": str(fp.relative_to(root)),
                "filename": fp.name, "ext": fp.suffix.lower(), "size_bytes": st.st_size,
                "modified": modified, "modified_ns": finest, "sha256": digest}
        earlier = {}
        if old and old.get("summary"):
            earlier = {k: old[k] for k in DESCRIPTION if k in old}
            earlier["description_is_for_earlier_version"] = True
        # Retain the displaced answer by content, even across an intermediate save
        # or a restart before we reach a newly made backup.
        if not dry_run and old and old.get("status") == "indexed" and digest_index.get(old.get("sha256")) == key:
            stamp = {k: old[k] for k in ("model", "indexed_at", "cost_usd", "partial") if k in old}
            saved = {**stamp, "displaced": True, "data": {k: old[k] for k in DESCRIPTION if k in old}}
            if not _keep_answer(s, key, old["sha256"], saved):
                log.warning("leaving %s unchanged until its earlier answer can be saved", fp)
                counts["failed"] += 1
                continue
        try:
            kept = _kept_answer(s, key, digest)
        except (OSError, ValueError) as exc:
            log.warning("cannot verify saved answer for %s; skipping rather than paying again: %s", fp, exc)
            counts["failed"] += 1
            continue
        if kept is None and old and old.get("sha256") == digest and not retry_failed and (
                old.get("status") == "declined"
                or (old.get("status") == "error" and old.get("attempts", 1) >= MAX_ATTEMPTS)):
            # Same content, only the timestamp moved (a sync program or a backup touched it).
            # A declined file, or one already tried MAX_ATTEMPTS times, is not paid for again
            # just because its date changed. --retry-failed or a real edit sends it again.
            old.update(modified=modified, modified_ns=finest, size_bytes=st.st_size)
            counts["unchanged"] += 1
            continue
        if kept is not None:
            # Paid for by an earlier run that could not finish filing it: file it now, no new call.
            if dry_run:
                log.info("would file the answer already paid for: %s (no new charge)", fp)
                continue
            entries[key] = _entry_from_answer(base, earlier or kept.get("earlier") or {}, kept, book_codes)
            if entries[key]["status"] == "indexed":
                _flag_change(fp, entries[key])
                digest_index[digest] = key
                counts["indexed"] += 1
            else:
                tried_index.setdefault(digest, key)
                counts["failed"] += 1
            counts["recovered"] += 1
            log.info("filed %s from the answer already paid for (no new charge)", fp)
            save_catalog(s, entries)
            _drop_answer(kept["_saved_path"])
            continue
        dup = digest_index.get(digest)
        if (dup and dup != key and entries.get(dup, {}).get("sha256") == digest
                and (dup not in on_disk or entries[dup].get("description_is_for_earlier_version"))):
            # The original moved or changed; these bytes still match its old description.
            entries[key] = _in_place_of(entries[dup], base)
            digest_index[digest] = key
            counts["unchanged"] += 1
            continue
        if dup and dup != key and entries.get(dup, {}).get("sha256") == digest:
            entries[key] = {**base, "status": "duplicate", "duplicate_of": dup,
                            "note": "identical content already cataloged"}
            counts["duplicates"] += 1
            continue
        tried = tried_index.get(digest)
        if tried and tried != key and entries.get(tried, {}).get("sha256") == digest:
            entries[key] = {**base, **earlier, "status": "duplicate", "duplicate_of": tried,
                            "note": "identical content to a file that could not be described yet; not sent again"}
            counts["duplicates"] += 1
            continue

        tries = old.get("attempts", 1) if old and old.get("status") == "error" and old.get("sha256") == digest else 0
        prior = gone_attempts.get(digest)
        if prior and not retry_failed:
            tries = max(tries, prior.get("attempts", 0))
            if prior["status"] == "declined" or tries >= MAX_ATTEMPTS:
                entries[key] = {**base, **earlier, "status": prior["status"], "note": prior.get("note", "")}
                if tries:
                    entries[key]["attempts"] = tries
                tried_index[digest] = key
                counts["unchanged"] += 1
                continue
        try:
            text = extract_text(fp)
            # A sync client may replace the paper between hashing and extraction.
            if sha256_file(fp) != digest:
                raise OSError("file changed while being read; retry next run")
        except Unsupported as e:
            entries[key] = {**base, **earlier, "status": "unsupported", "note": str(e)}
            counts["skipped"] += 1
            continue
        except Exception as e:  # unreadable or damaged file
            entries[key] = {**base, **earlier, "status": "error", "note": f"could not read: {e}"}
            counts["failed"] += 1
            continue
        if len(text.strip()) < 40:
            entries[key] = {**base, **earlier, "status": "no_text",
                            "note": "no readable text (a scanned PDF or an empty file)"}
            counts["skipped"] += 1
            continue

        body, partial = fit_text(text, s.max_chars)
        prompt = (f"File name: {fp.name}\nFolder: {fp.parent}\n"
                  f"Length: {len(text):,} characters"
                  + (" (sent in part: start, middle and end)" if partial else "")
                  + f"\n\n<file_text>\n{body}\n</file_text>")
        est = estimate_cost(s.model, system + prompt + json.dumps(sch), use_fallbacks=s.use_fallbacks)
        if dry_run:
            counts["would_index"] += 1
            counts["estimated_usd"] += est
            log.info("would index %s (at most $%.3f)", fp, est)
            continue
        if s.max_files and done_this_run >= s.max_files:
            counts["stopped_by_cap"] = f"max_files_per_run ({s.max_files}) reached"
            break
        if est > s.run_cap:  # it could never fit, and must not hold up every file after it
            counts["over_run_cap"] = counts.get("over_run_cap", 0) + 1
            log.warning("skipped: it could cost $%.2f, more than per_run_cap_usd ($%.2f): %s", est, s.run_cap, fp)
            counts["skipped"] += 1
            continue
        try:
            budget.begin(est, program=PROGRAM, item=key, model=s.model)
        except CapReached as e:
            counts["stopped_by_cap"] = str(e)
            log.info("stopping: %s", e)
            break

        try:
            res = call_json(client, model=s.model, effort=s.effort, system=system,
                            user_text=prompt, schema=sch, use_fallbacks=s.use_fallbacks)
        except Exception as e:
            if cost_nothing(e):
                budget.cancel()
            else:
                counts["spent_usd"] += budget.assume_spent(type(e).__name__)
                done_this_run += 1
            if is_fatal(e):
                raise
            entries[key] = {**base, **earlier, "status": "error",
                            "attempts": tries if worth_waiting(e) else tries + 1,
                            "note": f"API call failed: {type(e).__name__}: {e}"}
            tried_index.setdefault(digest, key)
            counts["failed"] += 1
            log.error("API call failed for %s: %s", fp, e)
            save_catalog(s, entries)
            continue
        try:
            known_cost = cost_of_usage(res.model, res.usage)
        except PriceUnknown:
            known_cost = None
        answer = _keep_answer(s, key, digest, {
            "model": res.model, "stop_reason": res.stop_reason, "note": res.note, "data": res.data,
            "partial": partial, "attempts": tries + 1, "earlier": earlier,
            "cost_usd": None if known_cost is None else round(known_cost, 5),
            "indexed_at": datetime.now().isoformat(timespec="seconds")})
        try:
            cost = cost_of_usage(res.model, res.usage)
            budget.record(program=PROGRAM, item=key, model=res.model, usage=res.usage,
                          cost=cost, note=res.note)
        except PriceUnknown as e:
            cost = budget.assume_spent(f"answered by {res.model}, which has no listed price")
            log.error("%s", e)
            counts["stopped_by_cap"] = f"a call was answered by {res.model}, which has no listed price"
        counts["spent_usd"] += cost
        done_this_run += 1
        entries[key] = _entry_from_answer(base, earlier, {
            "model": res.model, "stop_reason": res.stop_reason, "note": res.note, "data": res.data,
            "partial": partial, "attempts": tries + 1, "cost_usd": round(cost, 5),
            "indexed_at": datetime.now().isoformat(timespec="seconds")}, book_codes)
        if entries[key]["status"] != "indexed":
            counts["failed"] += 1
            tried_index.setdefault(digest, key)  # later identical copies in this run point here
        else:
            counts["indexed"] += 1
            _flag_change(fp, entries[key])
            digest_index[digest] = key  # later same-content files in this run become duplicates
            log.info("indexed %s ($%.4f)", fp, cost)
        save_catalog(s, entries)  # after every file, so a stop loses nothing
        _drop_answer(answer)  # the catalog has it now
        if counts["stopped_by_cap"]:
            break

    # Files that are gone from disk stay in the catalog but are marked missing.
    if not dry_run:
        def looked_at(p: Path) -> bool:
            return (p.suffix.lower() in s.extensions
                    and any(p.is_relative_to(r) and not _excluded(p.relative_to(r), s.exclude) for r in s.roots)
                    and not any(p.is_relative_to(u) for u in unread))

        for key, e in entries.items():
            if key not in live_paths and looked_at(Path(key)) and counts["stopped_by_cap"] == "":
                e["missing_since"] = e.get("missing_since") or datetime.now().date().isoformat()
            elif key in live_paths:
                e.pop("missing_since", None)
        flag_changes()  # an earlier paper may have changed during a later call
        save_catalog(s, entries)
    counts["estimated_usd"] = round(counts["estimated_usd"], 2)
    counts["spent_usd"] = round(counts["spent_usd"], 4)
    counts["month_spent_usd"] = round(budget.month_spent(), 4)
    return counts

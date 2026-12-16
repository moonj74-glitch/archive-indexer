"""Small helpers: config loading, run lock, atomic writes, logging."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import time
import tomllib
from pathlib import Path


def load_toml(path: Path) -> dict:
    with open(path, "rb") as fh:
        return tomllib.load(fh)


_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(value) -> str:
    """Neutralize spreadsheet formula injection.

    A cell starting with = + - @ (or a tab/CR) is parsed as a formula by Excel,
    LibreOffice and Google Sheets. Prefixing with an apostrophe keeps the text
    intact but inert; the underlying value is unchanged.
    """
    text = "" if value is None else str(value)
    if text.startswith(_FORMULA_PREFIXES):
        return "'" + text
    return text


def load_books(path: Path) -> list[dict]:
    data = load_toml(path)
    books = []
    for b in data.get("books", []):
        code = str(b.get("code", "")).strip()
        if code:
            books.append({"code": code, "title": str(b.get("title", "")).strip(),
                          "folder": str(b.get("folder", "")).strip(),
                          "notes": str(b.get("notes", "")).strip(),
                          "aliases": [str(a).strip() for a in b.get("aliases", []) if str(a).strip()]})
    return books


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def atomic_write_json(path: Path, data) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False))


class RunLock:
    """Stops two runs (say, Task Scheduler firing twice) from overlapping.
    A lock older than stale_hours is treated as left over from a crash."""

    def __init__(self, path: Path, stale_hours: float = 12):
        self.path = path
        self.stale = stale_hours * 3600
        self.held = False

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and time.time() - self.path.stat().st_mtime < self.stale:
            raise RuntimeError(f"another run is going (lock file {self.path}); try again later")
        self.path.write_text(str(os.getpid()), encoding="utf-8")
        self.held = True
        return self

    def __exit__(self, *exc):
        if self.held:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
        return False


def setup_logging(log_file: Path, verbose: bool = False) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("app")
    logger.handlers.clear()
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    # pythonw.exe (no console window) has no stderr; only log to it when it exists.
    if sys.stderr is not None:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        logger.addHandler(sh)
    return logger

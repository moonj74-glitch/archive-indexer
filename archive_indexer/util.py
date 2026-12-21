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
    for wait in (0.1, 0.2, 0.5, 1, 2, None):  # Dropbox or a virus scanner may have it open for a moment
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if wait is None:
                raise
            time.sleep(wait)


def atomic_write_json(path: Path, data) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False))


class RunLock:
    """Stops two runs (say, Task Scheduler firing twice) from overlapping. The system holds the lock for as long
    as the run lives, however long that is, and lets go if it crashes. The small file stays; that is normal."""

    def __init__(self, path: Path):
        self.path = path
        self.fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            if os.name == "nt":  # pragma: no cover
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            raise RuntimeError(f"another run is going (lock file {self.path}); try again later") from None
        self.fh = fh
        return self

    def __exit__(self, *exc):
        if self.fh is not None:
            if os.name == "nt":  # pragma: no cover
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            self.fh.close()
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

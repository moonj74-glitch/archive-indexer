"""Read text out of .docx, .pdf, .txt, .md and .srt files (read-only)."""
from __future__ import annotations

from pathlib import Path

TEXT_EXTS = {".txt", ".md", ".markdown", ".srt", ".vtt"}


class Unsupported(Exception):
    pass


def extract_text(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in TEXT_EXTS:
        raw = path.read_bytes()
        for enc in ("utf-8-sig", "utf-16"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("cp1252", errors="replace")
    if ext == ".docx":
        import docx  # python-docx

        d = docx.Document(str(path))
        parts = [p.text for p in d.paragraphs]
        for table in d.tables:
            for row in table.rows:
                parts.append(" | ".join(c.text for c in row.cells))
        return "\n".join(parts)
    if ext == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        pages = []
        for i, page in enumerate(reader.pages, 1):
            try:
                pages.append(page.extract_text() or "")
            except Exception:  # damaged page: keep going
                pages.append(f"[page {i} could not be read]")
        return "\n".join(pages)
    raise Unsupported(f"no text reader for {ext} files")


def fit_text(text: str, max_chars: int) -> tuple[str, bool]:
    """Return text that fits in max_chars. Long texts keep the start, a
    middle sample and the end, with a clear marker, and report partial=True."""
    if len(text) <= max_chars:
        return text, False
    third = max_chars // 3
    mid = len(text) // 2
    marker = "\n\n[... {} characters left out here; this file was too long to send whole ...]\n\n"
    head = text[:third]
    middle = text[mid - third // 2: mid + third // 2]
    tail = text[-third:]
    skipped1 = mid - third // 2 - third
    skipped2 = len(text) - third - (mid + third // 2)
    return head + marker.format(skipped1) + middle + marker.format(skipped2) + tail, True

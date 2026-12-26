"""Read text out of .docx, .pdf, .txt, .md and .srt files (read-only)."""
from __future__ import annotations

import codecs
from pathlib import Path

TEXT_EXTS = {".txt", ".md", ".markdown", ".srt", ".vtt"}


class Unsupported(Exception):
    pass


def as_it_reads(document) -> None:
    """Changes the opened document, in memory only, to what it says with its tracked changes accepted.

    python-docx passes over text that a tracked insertion, a content control, a smart tag or a simple field holds, and
    over text boxes, without a word: "The harbor was not safe" with "not" just inserted came out as "The harbor was safe"."""
    from docx.oxml.ns import qn

    body = document.element.body
    # Word's second copy of a text box, for old versions. (python-docx does not know this prefix.)
    fallback = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
    for gone in list(body.iter(qn("w:del"), qn("w:moveFrom"), fallback)):
        if gone.getparent() is not None:
            gone.getparent().remove(gone)
    settings = {qn(f"w:{name}") for name in ("sdtPr", "sdtEndPr", "smartTagPr", "customXmlPr")}
    for holder in list(body.iter(*(qn(f"w:{name}") for name in ("ins", "moveTo", "sdt", "sdtContent", "smartTag",
                                                                "customXml", "fldSimple")))):
        parent = holder.getparent()
        at = parent.index(holder)
        parent.remove(holder)
        for child in reversed([c for c in holder if c.tag not in settings]):
            parent.insert(at, child)
    for box in reversed(list(body.iter(qn("w:txbxContent")))):  # its paragraphs follow the one it is anchored in
        anchor = box.getparent()
        while anchor is not None and anchor.tag != qn("w:p"):
            anchor = anchor.getparent()
        for child in reversed(list(box)) if anchor is not None else ():
            anchor.addnext(child)


def extract_text(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in TEXT_EXTS:
        raw = path.read_bytes()
        # Only text that says it is UTF-16 is read as UTF-16: almost any bytes "decode" as it, into nonsense
        if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            return raw.decode("utf-16", errors="replace")
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
        return raw.decode("cp1252", errors="replace")
    if ext == ".docx":
        import docx  # python-docx

        d = docx.Document(str(path))
        as_it_reads(d)
        parts = [p.text for p in d.paragraphs]
        for table in d.tables:
            for row in table.rows:
                parts.append(" | ".join(c.text for c in row.cells))
        return "\n".join(parts)
    if ext == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        pages = []
        read = damaged = 0  # letters read, pages lost
        for i, page in enumerate(reader.pages, 1):
            try:
                pages.append(page.extract_text() or "")
                read += len(pages[-1].strip())
            except Exception:  # damaged page: keep going
                pages.append(f"[page {i} could not be read]")
                damaged += 1
        if damaged and read < 40:  # little but notes about damaged pages, not worth paying to describe
            raise ValueError("almost nothing in this PDF could be read")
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

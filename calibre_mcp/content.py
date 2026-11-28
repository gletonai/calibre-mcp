"""Plain-text extraction from the book files inside a Calibre library.

EPUB is handled with the standard library (``zipfile`` + ``html.parser``); PDF
goes through ``pdftotext`` when it is installed; anything else is offered to
``ebook-convert``.  If none of that works the caller gets a clear error naming
the formats it *could* have used.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable
from xml.etree import ElementTree

__all__ = ["BookText", "pick_file", "extract"]

_NS_CONTAINER = "{urn:oasis:names:tc:opendocument:xmlns:container}"
_NS_OPF = "{http://www.idpf.org/2007/opf}"

# Extracted text is expensive to produce and never changes unless the file does,
# so cache on (path, mtime, size).  This is a *content* cache, not a library
# cache: it cannot go stale without the file's own mtime changing.
_CACHE: dict[tuple[str, float, int], "BookText"] = {}
_CACHE_LIMIT = 8


class BookText:
    """Extracted text plus the offsets needed to page through it."""

    def __init__(self, text: str, source: Path):
        self.text = text
        self.source = source

    def __len__(self) -> int:
        return len(self.text)

    def page(self, start: int = 0, length: int = 8000) -> dict[str, Any]:
        start = max(0, min(int(start), len(self.text)))
        end = min(len(self.text), start + max(1, int(length)))
        return {
            "text": self.text[start:end],
            "start": start,
            "end": end,
            "total_chars": len(self.text),
            "truncated": end < len(self.text),
            "source": str(self.source),
        }

    def find(self, pattern: str, context: int = 80, limit: int = 20) -> list[dict]:
        try:
            expression = re.compile(pattern, re.IGNORECASE | re.MULTILINE)
        except re.error as error:
            raise ValueError(f"bad pattern: {error}") from error
        hits = []
        for match in expression.finditer(self.text):
            if len(hits) >= limit:
                break
            left = max(0, match.start() - context)
            right = min(len(self.text), match.end() + context)
            hits.append(
                {
                    "start": match.start(),
                    "end": match.end(),
                    "match": match.group(0),
                    "context": _squash(self.text[left:right]),
                }
            )
        return hits


class _HTMLText(HTMLParser):
    """Minimal HTML-to-text: drop script/style, block-level elements get newlines."""

    _BLOCK = {
        "p", "div", "br", "hr", "li", "tr", "table", "section", "article",
        "header", "footer", "blockquote", "pre", "h1", "h2", "h3", "h4", "h5", "h6",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._buffer: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: Iterable[tuple[str, str]]) -> None:
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in self._BLOCK:
            self._buffer.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in self._BLOCK:
            self._buffer.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._buffer.append(data)

    def text(self) -> str:
        return _squash("".join(self._buffer))


def _squash(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def pick_file(formats: list[dict], preferred: str | None = None) -> dict:
    """Choose which book file to read: the requested format or the best default."""
    if not formats:
        raise ValueError("this book has no files attached (metadata-only record)")
    if preferred:
        wanted = preferred.upper()
        for entry in formats:
            if entry["format"].upper() == wanted:
                return entry
        available = ", ".join(entry["format"] for entry in formats)
        raise ValueError(f"book has no {wanted} file; available: {available}")
    for order in ("EPUB", "AZW3", "MOBI", "PDF", "TXT", "RTF", "HTMLZ"):
        for entry in formats:
            if entry["format"].upper() == order:
                return entry
    return formats[0]


def extract(path: Path) -> BookText:
    """Extract text from one book file, with a small content cache."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"book file missing: {path}")
    stat = path.stat()
    key = (str(path), stat.st_mtime, stat.st_size)
    cached = _CACHE.get(key)
    if cached is not None:
        return cached

    suffix = path.suffix.lower().lstrip(".")
    if suffix == "epub":
        text = _epub_text(path)
    elif suffix == "pdf":
        text = _pdftotext(path)
    else:
        text = _convert(path)

    book = BookText(_squash(text), path)
    if len(_CACHE) >= _CACHE_LIMIT:
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[key] = book
    return book


# --------------------------------------------------------------------------
# Formats
# --------------------------------------------------------------------------


def _epub_text(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        documents = _spine_documents(archive, names)
        if not documents:
            documents = sorted(
                name
                for name in names
                if name.lower().endswith((".xhtml", ".html", ".htm"))
            )
        parts = []
        for name in documents:
            try:
                raw = archive.read(name)
            except KeyError:
                continue
            parser = _HTMLText()
            parser.feed(raw.decode("utf-8", errors="replace"))
            parser.close()
            chunk = parser.text()
            if chunk:
                parts.append(chunk)
    return "\n\n".join(parts)


def _spine_documents(archive: zipfile.ZipFile, names: list[str]) -> list[str]:
    """Follow META-INF/container.xml -> OPF -> spine, in reading order."""
    container = "META-INF/container.xml"
    if container not in names:
        return []
    try:
        root = ElementTree.fromstring(archive.read(container))
    except ElementTree.ParseError:
        return []
    opf_path = None
    for element in root.iter():
        if _local(element.tag) == "rootfile":
            opf_path = element.get("full-path")
            break
    if not opf_path or opf_path not in names:
        return []
    try:
        opf = ElementTree.fromstring(archive.read(opf_path))
    except ElementTree.ParseError:
        return []

    # Match on local names: plenty of EPUBs in the wild omit or vary the
    # OPF namespace, and ElementTree.iter() does not accept path expressions.
    manifest: dict[str, str] = {}
    spine: list[str] = []
    for element in opf.iter():
        name = _local(element.tag)
        if name == "item" and element.get("id") and element.get("href"):
            manifest[element.get("id")] = element.get("href")
        elif name == "itemref" and element.get("idref"):
            spine.append(element.get("idref"))

    base = os.path.dirname(opf_path)
    documents = []
    for idref in spine:
        href = manifest.get(idref)
        if not href:
            continue
        resolved = os.path.normpath(os.path.join(base, href)) if base else href
        if resolved in names:
            documents.append(resolved)
    return documents


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _pdftotext(path: Path) -> str:
    binary = shutil.which("pdftotext")
    if not binary:
        raise RuntimeError("PDF extraction needs pdftotext (app-text/poppler)")
    completed = subprocess.run(
        [binary, "-layout", str(path), "-"],
        capture_output=True,
        timeout=180,
    )
    if completed.returncode != 0:
        message = completed.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"pdftotext failed: {message}")
    return completed.stdout.decode("utf-8", errors="replace")


def _convert(path: Path) -> str:
    binary = shutil.which("ebook-convert")
    if not binary:
        raise RuntimeError(
            f"cannot extract {path.suffix or 'this format'} without ebook-convert"
        )
    import tempfile

    with tempfile.TemporaryDirectory(prefix="calibre-mcp-") as tmp:
        target = Path(tmp) / "out.txt"
        completed = subprocess.run(
            [binary, str(path), str(target), "--enable-heuristics"],
            capture_output=True,
            timeout=600,
        )
        if completed.returncode != 0 or not target.is_file():
            message = completed.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"ebook-convert failed: {message}")
        return target.read_text(encoding="utf-8", errors="replace")

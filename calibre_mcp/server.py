"""MCP server exposing a Calibre library to an agent.

Design rules, in order of importance:

1. **Read-only.**  Nothing here writes to the library.  Metadata edits and
   imports stay in Calibre, where they are visible and undoable.
2. **No stale answers.**  The library is re-read from disk on every call; only
   the *path* is remembered.  A book added a second ago is found immediately.
3. **Calibre's query language, not a home-made one.**  ``search`` forwards to
   ``calibredb search`` whenever it is available.
4. **Say what is empty.**  Missing fields come back as ``None`` / ``[]`` /
   ``{}`` rather than being silently dropped.
"""

from __future__ import annotations

import argparse
import base64
import sys
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from . import __version__
from .content import extract, pick_file
from .library import Library, LibraryError, find_library

mcp = FastMCP(
    "calibre",
    instructions=(
        "Read-only access to a Calibre ebook library. Use search() to find "
        "book ids with Calibre's own query syntax (author:, tag:, series:, "
        "~regex, and/or/not, #custom columns), book() for full metadata, "
        "read_book() to page through the text and search_inside() to grep it."
    ),
)

# Only the resolved *path* is kept between calls — never the database.
_library_path: Path | None = None
_cli_library: str | None = None


def library() -> Library:
    global _library_path
    if _library_path is None:
        try:
            _library_path = find_library(_cli_library)
        except LibraryError as error:
            raise ToolError(str(error)) from error
    try:
        return Library(_library_path)
    except LibraryError as error:  # the directory disappeared underneath us
        _library_path = None
        raise ToolError(str(error)) from error


def _book_file(book: dict[str, Any], format: str | None) -> Path:
    try:
        entry = pick_file(book["formats"], format)
    except ValueError as error:
        raise ToolError(str(error)) from error
    return Path(entry["file"])


# --------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------


@mcp.tool()
def library_info() -> dict:
    """Describe the open library: path, size, formats, and custom columns."""
    return library().info()


@mcp.tool()
def search(
    query: str,
    limit: int = 25,
    offset: int = 0,
    sort: str | None = None,
) -> dict:
    """Search books with Calibre's query syntax.

    The query is interpreted by Calibre itself, so all of its syntax works:
    ``author:asimov``, ``tag:archaeology``, ``series:"Foundation"``,
    ``pubdate:>2000``, ``~regular expression``, ``and``/``or``/``not``,
    ``#custom_column:value`` and quoted phrases.  An empty query returns
    everything.

    Args:
        query: Calibre search expression.
        limit: Maximum results to return (default 25).
        offset: Skip this many results, for paging.
        sort: One of title, author, pubdate, timestamp, last_modified, series;
            prefix with ``-`` for descending.

    Returns:
        ``{"total": <all matches>, "offset": <offset>, "books": [...]}`` where
        each book has id, title, authors, series, pubdate, series_index and
        the file formats present.
    """
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    try:
        lib = library()
        ids = lib.search_ids(query)
        page = ids[offset : offset + limit]
        return {
            "total": len(ids),
            "offset": offset,
            "query": query,
            "books": lib.summaries(page, sort=sort),
        }
    except LibraryError as error:
        raise ToolError(str(error)) from error


@mcp.tool()
def book(book_id: int) -> dict:
    """Full metadata for one book: authors, tags, series, publisher, languages,
    identifiers, description, rating, file formats with sizes, cover path, and
    custom column values."""
    try:
        return library().book(int(book_id))
    except LibraryError as error:
        raise ToolError(str(error)) from error


@mcp.tool()
def books(book_ids: list[int]) -> list[dict]:
    """Full metadata for several books at once (one lookup each, ids preserved)."""
    lib = library()
    result = []
    for book_id in book_ids:
        try:
            result.append(lib.book(int(book_id)))
        except LibraryError as error:
            result.append({"id": int(book_id), "error": str(error)})
    return result


@mcp.tool()
def facets(field: str = "tags", limit: int = 50) -> dict:
    """Distinct values of a metadata field with book counts.

    Args:
        field: authors, tags, series, publisher, languages, formats, rating,
            or a custom column as ``#label``.
        limit: Maximum values to return, most used first.
    """
    try:
        return library().facets(field, limit=max(1, min(int(limit), 500)))
    except LibraryError as error:
        raise ToolError(str(error)) from error


@mcp.tool()
def read_book(
    book_id: int,
    start: int = 0,
    length: int = 8000,
    format: str | None = None,
) -> dict:
    """Read a slice of a book's text.

    EPUB and PDF are handled natively (EPUB needs no external tools, PDF uses
    pdftotext); other formats go through ebook-convert.  Use the returned
    ``total_chars`` and ``end`` to page through the rest.

    Args:
        book_id: Book to read.
        start: Character offset to start at.
        length: How many characters to return (default 8000).
        format: Preferred format such as ``EPUB``; defaults to the best one.
    """
    lib = library()
    try:
        metadata = lib.book(int(book_id))
    except LibraryError as error:
        raise ToolError(str(error)) from error
    path = _book_file(metadata, format)
    try:
        return extract(path).page(start=start, length=length)
    except (OSError, RuntimeError, ValueError) as error:
        raise ToolError(str(error)) from error


@mcp.tool()
def search_inside(
    book_id: int,
    pattern: str,
    context: int = 80,
    limit: int = 20,
    format: str | None = None,
) -> dict:
    """Search within one book's text using a regular expression.

    Args:
        book_id: Book to search.
        pattern: Python regular expression (case-insensitive).
        context: Characters of surrounding text per hit.
        limit: Maximum hits to return.
        format: Preferred format such as ``EPUB``; defaults to the best one.

    Returns:
        ``{"hits": [...], "total_chars": n}``; each hit has character offsets,
        the matched text and a context snippet.
    """
    lib = library()
    try:
        metadata = lib.book(int(book_id))
    except LibraryError as error:
        raise ToolError(str(error)) from error
    path = _book_file(metadata, format)
    try:
        text = extract(path)
        hits = text.find(pattern, context=max(0, int(context)), limit=max(1, int(limit)))
    except (OSError, RuntimeError, ValueError) as error:
        raise ToolError(str(error)) from error
    return {"book_id": int(book_id), "pattern": pattern, "hits": hits, "total_chars": len(text)}


@mcp.tool()
def cover(book_id: int, inline: bool = False) -> dict:
    """Locate a book's cover image; optionally return it inline as base64.

    Args:
        book_id: Book whose cover to look up.
        inline: If true, include the image bytes as base64 (omit for large art).
    """
    lib = library()
    try:
        metadata = lib.book(int(book_id))
    except LibraryError as error:
        raise ToolError(str(error)) from error
    location = metadata.get("cover")
    if not location or not Path(location).is_file():
        raise ToolError(f"book {book_id} has no cover image")
    path = Path(location)
    result: dict[str, Any] = {
        "book_id": int(book_id),
        "path": str(path),
        "bytes": path.stat().st_size,
    }
    if inline:
        result["base64"] = base64.b64encode(path.read_bytes()).decode("ascii")
    return result


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    global _cli_library
    parser = argparse.ArgumentParser(
        prog="calibre-mcp",
        description="Read-only MCP server for a Calibre ebook library.",
    )
    parser.add_argument(
        "--library",
        metavar="PATH",
        help="Calibre library directory (default: $CALIBRE_MCP_LIBRARY, "
        "$CALIBRE_LIBRARY, or the path saved in Calibre's config)",
    )
    parser.add_argument(
        "--transport",
        default="stdio",
        choices=("stdio", "sse", "streamable-http"),
        help="MCP transport (default: stdio, which has no daemon and no stale state)",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)

    _cli_library = args.library
    # Fail fast with a readable message instead of a traceback on first tool call.
    # Diagnostics go to stderr: stdout carries the JSON-RPC stream for stdio.
    try:
        resolved = find_library(_cli_library)
    except LibraryError as error:
        print(f"calibre-mcp: {error}", file=sys.stderr, flush=True)
        return 2
    print(f"calibre-mcp: library {resolved}", file=sys.stderr, flush=True)

    mcp.run(transport=args.transport)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""MCP server exposing a Calibre library to an agent.

Design rules, in order of importance:

1. **Read-only.**  Nothing here writes to the library.  Metadata edits and
   imports stay in Calibre, where they are visible and undoable.
2. **No stale answers.**  The filesystem backend re-reads ``metadata.db`` on
   every call and remembers only the path; the HTTP backend asks the running
   server each time.  Neither keeps a snapshot.
3. **Calibre's query language, not a home-made one.**  ``search`` forwards to
   ``calibredb`` or to calibre-server, so semantics are Calibre's.
4. **Say what is empty.**  Missing fields come back as ``None`` / ``[]`` /
   ``{}`` rather than being silently dropped.
5. **Fail loudly on auth.**  A rejected password is an error, never an empty
   library.
"""

from __future__ import annotations

import argparse
import base64
import os
import sys
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from . import __version__
from .backends import open_backend
from .content import extract
from .library import LibraryError

mcp = FastMCP(
    "calibre",
    instructions=(
        "Read-only access to a Calibre ebook library. Use search() to find "
        "book ids with Calibre's own query syntax (author:, tag:, series:, "
        "~regex, and/or/not, #custom columns), book() for full metadata, "
        "read_book() to page through the text and search_inside() to grep it."
    ),
)

# Only the *configuration* is remembered between calls -- never a database
# handle and never a result set.
_backend = None
_config: dict[str, Any] = {}


def backend():
    global _backend
    if _backend is None:
        try:
            _backend = open_backend(**_config)
        except LibraryError as error:
            raise ToolError(str(error)) from error
    return _backend


# --------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------


@mcp.tool()
def library_info() -> dict:
    """Describe the library: backend, counts, formats, and custom columns."""
    return backend().info()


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
        return backend().search(query, limit=limit, offset=offset, sort=sort)
    except LibraryError as error:
        raise ToolError(str(error)) from error


@mcp.tool()
def book(book_id: int) -> dict:
    """Full metadata for one book: authors, tags, series, publisher, languages,
    identifiers, description, rating, file formats with sizes, cover path, and
    custom column values."""
    try:
        return backend().book(int(book_id))
    except LibraryError as error:
        raise ToolError(str(error)) from error


@mcp.tool()
def books(book_ids: list[int]) -> list[dict]:
    """Full metadata for several books at once (ids preserved; errors inline)."""
    current = backend()
    result = []
    for book_id in book_ids:
        try:
            result.append(current.book(int(book_id)))
        except LibraryError as error:
            result.append({"id": int(book_id), "error": str(error)})
    return result


@mcp.tool()
def facets(field: str = "tags", limit: int = 50) -> dict:
    """Distinct values of a metadata field with book counts.

    Args:
        field: authors, tags, series, publisher, languages, formats, rating,
            or a custom column as ``#label`` (filesystem backend only).
        limit: Maximum values to return, most used first.
    """
    try:
        return backend().facets(field, limit=max(1, min(int(limit), 500)))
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

    EPUB is parsed natively (no external tools), PDF uses pdftotext, other
    formats go through ebook-convert.  On the HTTP backend the file is
    downloaded once and cached.  Use ``total_chars``/``end`` to page onwards.

    Args:
        book_id: Book to read.
        start: Character offset to start at.
        length: How many characters to return (default 8000).
        format: Preferred format such as ``EPUB``; defaults to the best one.
    """
    try:
        path = backend().local_file(int(book_id), format)
    except LibraryError as error:
        raise ToolError(str(error)) from error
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
    try:
        path = backend().local_file(int(book_id), format)
    except LibraryError as error:
        raise ToolError(str(error)) from error
    try:
        text = extract(path)
        hits = text.find(
            pattern, context=max(0, int(context)), limit=max(1, int(limit))
        )
    except (OSError, RuntimeError, ValueError) as error:
        raise ToolError(str(error)) from error
    return {
        "book_id": int(book_id),
        "pattern": pattern,
        "hits": hits,
        "total_chars": len(text),
    }


@mcp.tool()
def cover(book_id: int, inline: bool = False) -> dict:
    """Locate a book's cover image; optionally return it inline as base64.

    Args:
        book_id: Book whose cover to look up.
        inline: If true, include the image bytes as base64 (omit for large art).
    """
    try:
        path = backend().local_cover(int(book_id))
    except LibraryError as error:
        raise ToolError(str(error)) from error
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


def _password_from(args: argparse.Namespace) -> str | None:
    """--password wins; otherwise read the first line of --password-file."""
    if args.password is not None:
        return args.password
    if args.password_file:
        try:
            return Path(args.password_file).expanduser().read_text(
                encoding="utf-8"
            ).splitlines()[0]
        except (OSError, IndexError) as error:
            raise SystemExit(f"calibre-mcp: cannot read {args.password_file}: {error}")
    return os.environ.get("CALIBRE_MCP_PASSWORD")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="calibre-mcp",
        description="Read-only MCP server for a Calibre ebook library.",
    )
    source = parser.add_argument_group("library source")
    source.add_argument(
        "--library",
        metavar="PATH",
        help="Calibre library directory (default: $CALIBRE_MCP_LIBRARY, "
        "$CALIBRE_LIBRARY, or the path saved in Calibre's config)",
    )
    source.add_argument(
        "--url",
        metavar="URL",
        help="calibre-server base URL, e.g. http://127.0.0.1:8080. "
        "Using this selects the HTTP backend instead of reading files.",
    )
    source.add_argument("--user", help="calibre-server user (HTTP backend)")
    source.add_argument("--password", help="calibre-server password (HTTP backend)")
    source.add_argument(
        "--password-file",
        help="read the password from the first line of this file (mode 0600)",
    )
    source.add_argument("--timeout", type=float, default=30.0, help="HTTP timeout")
    source.add_argument(
        "--cache-dir",
        help="where the HTTP backend caches downloaded books "
        "(default: ~/.cache/calibre-mcp)",
    )
    parser.add_argument(
        "--transport",
        default="stdio",
        choices=("stdio", "sse", "streamable-http"),
        help="MCP transport (default: stdio, which has no daemon and no stale state)",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    args = parser.parse_args(argv)

    _config.update(
        library=args.library,
        url=args.url,
        user=args.user or os.environ.get("CALIBRE_MCP_USER"),
        password=_password_from(args),
        timeout=args.timeout,
        cache_dir=args.cache_dir,
    )

    # Fail fast with a readable message rather than on the first tool call.
    try:
        opened = backend()
    except ToolError as error:
        print(f"calibre-mcp: {error}", file=sys.stderr, flush=True)
        return 2
    target = _config.get("url") or getattr(opened, "library", None)
    print(f"calibre-mcp: {opened.name} backend -> {target}", file=sys.stderr, flush=True)

    mcp.run(transport=args.transport)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

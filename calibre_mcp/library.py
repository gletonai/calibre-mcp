"""Read-only access to a Calibre library.

The guiding rule in this module: **never cache the database**.  Every operation
opens ``metadata.db`` read-only, does its work and closes it again.  Opening a
SQLite database costs well under a millisecond, and in exchange a book that the
Calibre GUI, ``calibre-server`` or ``calibredb`` added a second ago is visible
on the very next call.

That is the one thing the older ``calibre_full_mcp_server`` got wrong: it held a
library object open, so newly imported books were invisible until the process
was restarted, and every lookup answered confidently and wrongly.

Query syntax is *not* reimplemented here.  Calibre's search DSL (``author:``,
``tag:``, ``~regex``, boolean operators, ``#custom`` columns, ``\\`` escapes) is
parsed by Calibre itself, so we hand the query to ``calibredb search`` and only
fall back to a naive ``LIKE`` scan when that binary is not installed.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

__all__ = ["Library", "LibraryError", "find_library"]

#: calibredb exits 1 for an empty result set, which is not an error for us.
_NO_MATCH = re.compile(r"no books matching", re.IGNORECASE)


class LibraryError(RuntimeError):
    """Raised for anything the caller can act on: bad path, bad query, IO."""


# --------------------------------------------------------------------------
# Locating the library
# --------------------------------------------------------------------------

_CONFIG_CANDIDATES = (
    ("~/.config/calibre/global.py.json", "json"),
    ("~/.config/calibre/global.py", "python"),
)


def _from_calibre_config() -> str | None:
    """Read the library path Calibre itself has saved, if it is readable."""
    import json

    for raw, kind in _CONFIG_CANDIDATES:
        path = Path(raw).expanduser()
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if kind == "json":
            try:
                value = json.loads(text).get("library_path")
            except ValueError:
                continue
        else:
            match = re.search(r"""library_path['"]?\s*[:=]\s*['"]([^'"]+)['"]""", text)
            value = match.group(1) if match else None
        if value:
            return value
    return None


def find_library(explicit: str | None = None) -> Path:
    """Resolve the library directory, in order: argument, env, Calibre config.

    Raises:
        LibraryError: if nothing is configured or the directory is not a library.
    """
    candidates: list[tuple[str, str]] = []
    if explicit:
        candidates.append(("argument", explicit))
    for env in ("CALIBRE_MCP_LIBRARY", "CALIBRE_LIBRARY"):
        value = os.environ.get(env)
        if value:
            candidates.append((env, value))
    configured = _from_calibre_config()
    if configured:
        candidates.append(("calibre config", configured))

    tried: list[str] = []
    for source, value in candidates:
        path = Path(value).expanduser()
        if (path / "metadata.db").is_file():
            return path
        tried.append(f"{source}: {path} (no metadata.db)")

    detail = "; ".join(tried) if tried else "no path configured at all"
    raise LibraryError(
        "cannot find a Calibre library — set CALIBRE_MCP_LIBRARY to the "
        f"directory containing metadata.db ({detail})"
    )


# --------------------------------------------------------------------------
# Column helpers
# --------------------------------------------------------------------------

#: link table -> (foreign column, ordering expression)
#: NOTE: only books_languages_link carries item_order; books_authors_link does
#: not, so author order is preserved by link row id instead.
_LINKS: dict[str, tuple[str, str]] = {
    "authors": ("author", "l.id, t.name"),
    "tags": ("tag", "t.name"),
    "series": ("series", "t.name"),
    "publishers": ("publisher", "t.name"),
    "languages": ("lang_code", "l.item_order, t.lang_code"),
}

_SORTABLE = {
    "title": "b.title COLLATE NOCASE",
    "author": "b.author_sort COLLATE NOCASE",
    "pubdate": "b.pubdate",
    "timestamp": "b.timestamp",
    "last_modified": "b.last_modified",
    "series": (
        "(SELECT s.name FROM series s "
        "JOIN books_series_link l ON l.series = s.id WHERE l.book = b.id)"
    ),
}

#: sort key -> field name on the dictionaries produced by ``_public``
_PY_SORT = {
    "title": "title",
    "author": "author_sort",
    "pubdate": "pubdate",
    "timestamp": "timestamp",
    "last_modified": "last_modified",
    "series": "series",
}


def _order_clause(sort: str | None) -> str:
    """Translate ``sort`` / ``-sort`` into SQL, rejecting anything unexpected."""
    if not sort:
        return "b.id"
    descending = sort.startswith("-")
    key = sort.lstrip("-+")
    expression = _SORTABLE.get(key)
    if expression is None:
        allowed = ", ".join(sorted(_SORTABLE))
        raise LibraryError(f"unknown sort {key!r}; choose one of: {allowed}")
    return f"{expression} {'DESC' if descending else 'ASC'}"


def _iso(value: Any) -> str | None:
    return str(value) if value not in (None, "") else None


class Library:
    """A Calibre library directory.  Holds a path, never a connection."""

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path).expanduser()
        self.db_path = self.path / "metadata.db"
        if not self.db_path.is_file():
            raise LibraryError(f"{self.path} is not a Calibre library (no metadata.db)")

    # -- connection ---------------------------------------------------------

    @contextmanager
    def db(self) -> Iterator[sqlite3.Connection]:
        """Open the metadata database read-only for the duration of one call."""
        uri = f"file:{self.db_path}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=10)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            yield connection
        finally:
            connection.close()

    # -- search -------------------------------------------------------------

    def search_ids(self, query: str) -> list[int]:
        """Return matching book ids, in Calibre's own semantics where possible."""
        query = (query or "").strip()
        if not query:
            return self._all_ids()

        calibredb = shutil.which("calibredb")
        if calibredb:
            completed = subprocess.run(
                [calibredb, "--with-library", str(self.path), "search", query],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if completed.returncode == 0:
                return [int(token) for token in completed.stdout.split()]
            message = f"{completed.stdout}\n{completed.stderr}".strip()
            # "No books matching the search expression" exits 1 but is a
            # perfectly good result: zero matches, not a failure.
            if _NO_MATCH.search(message):
                return []
            raise LibraryError(f"calibredb rejected the query: {message}")
        return self._like_ids(query)

    def _all_ids(self) -> list[int]:
        with self.db() as con:
            return [row[0] for row in con.execute("SELECT id FROM books ORDER BY id")]

    def _like_ids(self, query: str) -> list[int]:
        """Last-resort scan used only when calibredb is unavailable."""
        tokens = [token for token in query.split() if token.lower() not in ("and", "or")]
        if not tokens:
            return self._all_ids()
        clauses: list[str] = []
        params: list[str] = []
        for token in tokens:
            needle = f"%{token}%"
            clauses.append(
                "(b.title LIKE ? OR b.author_sort LIKE ?"
                " OR EXISTS (SELECT 1 FROM books_tags_link x"
                "            JOIN tags t ON t.id = x.tag"
                "            WHERE x.book = b.id AND t.name LIKE ?)"
                " OR EXISTS (SELECT 1 FROM books_series_link x"
                "            JOIN series s ON s.id = x.series"
                "            WHERE x.book = b.id AND s.name LIKE ?))"
            )
            params.extend([needle] * 4)
        sql = f"SELECT b.id FROM books b WHERE {' AND '.join(clauses)} ORDER BY b.id"
        with self.db() as con:
            return [row[0] for row in con.execute(sql, params)]

    # -- metadata -----------------------------------------------------------

    def summaries(
        self, ids: Sequence[int], sort: str | None = None
    ) -> list[dict[str, Any]]:
        """Cheap rows for search results: title, authors, series, formats."""
        wanted = list(ids)
        if not wanted:
            return []
        placeholders = ",".join("?" * len(wanted))
        rows: dict[int, dict[str, Any]] = {}
        with self.db() as con:
            for row in con.execute(
                f"""SELECT b.id, b.title, b.author_sort, b.pubdate, b.series_index,
                           b.timestamp, b.last_modified, b.path, b.has_cover
                      FROM books b WHERE b.id IN ({placeholders})""",
                wanted,
            ):
                item = dict(row)
                item["authors"] = _linked_names(con, "authors", item["id"])
                item["series"] = _linked_names(con, "series", item["id"], first=True)
                item["formats"] = [
                    entry[0]
                    for entry in con.execute(
                        "SELECT format FROM data WHERE book = ? ORDER BY format",
                        (item["id"],),
                    )
                ]
                rows[item["id"]] = item
        ordered = [self._public(rows[i]) for i in wanted if i in rows]
        if sort:
            key = sort.lstrip("-+")
            field = _PY_SORT.get(key)
            if field is None:
                allowed = ", ".join(sorted(_PY_SORT))
                raise LibraryError(f"unknown sort {key!r}; choose one of: {allowed}")
            ordered.sort(
                key=lambda item: str(item.get(field) or "").lower(),
                reverse=sort.startswith("-"),
            )
        return ordered

    def book(self, book_id: int) -> dict[str, Any]:
        """Full metadata for one book, including everything Calibre stores."""
        with self.db() as con:
            row = con.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
            if row is None:
                raise LibraryError(f"no book with id {book_id}")
            data = self._public(dict(row))
            data.update(self._details(con, row))
        return data

    def _details(self, con: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        book_id = row["id"]
        comment = con.execute(
            "SELECT text FROM comments WHERE book = ?", (book_id,)
        ).fetchone()
        rating = con.execute(
            "SELECT r.rating FROM ratings r JOIN books_ratings_link l"
            " ON l.rating = r.id WHERE l.book = ?",
            (book_id,),
        ).fetchone()
        identifiers = {
            item["type"]: item["val"]
            for item in con.execute(
                "SELECT type, val FROM identifiers WHERE book = ? ORDER BY type",
                (book_id,),
            )
        }
        formats = []
        for item in con.execute(
            "SELECT format, name, uncompressed_size FROM data"
            " WHERE book = ? ORDER BY format",
            (book_id,),
        ):
            formats.append(
                {
                    "format": item["format"].upper(),
                    "size": item["uncompressed_size"],
                    "file": str(
                        self.path / row["path"] / f"{item['name']}.{item['format'].lower()}"
                    ),
                }
            )
        return {
            "authors": _linked_names(con, "authors", book_id),
            "series": _linked_names(con, "series", book_id, first=True),
            "tags": _linked_names(con, "tags", book_id),
            "publisher": _linked_names(con, "publishers", book_id, first=True),
            "languages": _linked_names(con, "languages", book_id),
            "identifiers": identifiers,
            "comments": comment["text"] if comment else None,
            "rating": rating["rating"] / 2 if rating else None,
            "formats": formats,
            "cover": (
                str(self.path / row["path"] / "cover.jpg")
                if row["has_cover"]
                else None
            ),
            "custom": _custom_columns(con, book_id),
        }

    @staticmethod
    def _public(row: dict[str, Any]) -> dict[str, Any]:
        """Trim raw DB columns down to what a caller wants to see, keeping empties."""
        return {
            "id": row["id"],
            "title": row["title"],
            "author_sort": row.get("author_sort"),
            "pubdate": _iso(row.get("pubdate")),
            "timestamp": _iso(row.get("timestamp")),
            "last_modified": _iso(row.get("last_modified")),
            "series_index": row.get("series_index"),
            "has_cover": bool(row.get("has_cover")),
            **{
                key: row[key]
                for key in ("authors", "series", "formats", "path")
                if key in row
            },
        }

    # -- facets -------------------------------------------------------------

    def facets(self, field: str, limit: int = 50) -> dict[str, Any]:
        """Distinct values of one metadata field with book counts."""
        field = (field or "").strip().lower()
        if field.startswith("#"):
            return self._custom_facet(field[1:], limit)
        queries = {
            "authors": "SELECT t.name, COUNT(*) FROM authors t"
            " JOIN books_authors_link x ON x.author = t.id"
            " GROUP BY t.id ORDER BY COUNT(*) DESC, t.name COLLATE NOCASE",
            "tags": "SELECT t.name, COUNT(*) FROM tags t"
            " JOIN books_tags_link x ON x.tag = t.id"
            " GROUP BY t.id ORDER BY COUNT(*) DESC, t.name COLLATE NOCASE",
            "series": "SELECT t.name, COUNT(*) FROM series t"
            " JOIN books_series_link x ON x.series = t.id"
            " GROUP BY t.id ORDER BY COUNT(*) DESC, t.name COLLATE NOCASE",
            "publisher": "SELECT t.name, COUNT(*) FROM publishers t"
            " JOIN books_publishers_link x ON x.publisher = t.id"
            " GROUP BY t.id ORDER BY COUNT(*) DESC, t.name COLLATE NOCASE",
            "languages": "SELECT t.lang_code, COUNT(*) FROM languages t"
            " JOIN books_languages_link x ON x.lang_code = t.id"
            " GROUP BY t.id ORDER BY COUNT(*) DESC, t.lang_code",
            "formats": "SELECT UPPER(format), COUNT(*) FROM data"
            " GROUP BY UPPER(format) ORDER BY COUNT(*) DESC, format",
            "rating": "SELECT r.rating / 2.0, COUNT(*) FROM ratings r"
            " JOIN books_ratings_link x ON x.rating = r.id"
            " GROUP BY r.id ORDER BY r.rating DESC",
        }
        sql = queries.get(field)
        if sql is None:
            raise LibraryError(
                "unknown facet; use one of: " + ", ".join(sorted(queries)) + ", #column"
            )
        with self.db() as con:
            total = con.execute("SELECT COUNT(*) FROM books").fetchone()[0]
            values = [
                {"value": row[0], "count": row[1]}
                for row in con.execute(sql + " LIMIT ?", (int(limit),))
            ]
        return {"field": field, "total_books": total, "values": values}

    def _custom_facet(self, label: str, limit: int) -> dict[str, Any]:
        with self.db() as con:
            column = con.execute(
                "SELECT id, name, datatype FROM custom_columns"
                " WHERE label = ? AND mark_for_delete = 0",
                (label,),
            ).fetchone()
            if column is None:
                labels = [
                    row[0]
                    for row in con.execute(
                        "SELECT label FROM custom_columns WHERE mark_for_delete = 0"
                        " ORDER BY label"
                    )
                ]
                raise LibraryError(
                    f"no custom column #{label}; available: "
                    + (", ".join(f"#{item}" for item in labels) or "none")
                )
            table = f"custom_column_{column['id']}"
            link = f"books_custom_column_{column['id']}_link"
            rows = con.execute(
                f"SELECT c.value, COUNT(*) FROM {table} c"
                f" JOIN {link} x ON x.value = c.id"
                " GROUP BY c.id ORDER BY COUNT(*) DESC LIMIT ?",
                (int(limit),),
            )
            return {
                "field": f"#{label}",
                "name": column["name"],
                "datatype": column["datatype"],
                "values": [{"value": row[0], "count": row[1]} for row in rows],
            }

    # -- misc ---------------------------------------------------------------

    def info(self) -> dict[str, Any]:
        with self.db() as con:
            books = con.execute("SELECT COUNT(*) FROM books").fetchone()[0]
            authors = con.execute("SELECT COUNT(*) FROM authors").fetchone()[0]
            tags = con.execute("SELECT COUNT(*) FROM tags").fetchone()[0]
            formats = [
                row[0]
                for row in con.execute(
                    "SELECT DISTINCT UPPER(format) FROM data ORDER BY 1"
                )
            ]
            columns = [
                f"#{row[0]} ({row[1]})"
                for row in con.execute(
                    "SELECT label, datatype FROM custom_columns"
                    " WHERE mark_for_delete = 0 ORDER BY label"
                )
            ]
        return {
            "library": str(self.path),
            "books": books,
            "authors": authors,
            "tags": tags,
            "formats": formats,
            "custom_columns": columns,
            "database_mtime": self.db_path.stat().st_mtime,
            "calibredb": shutil.which("calibredb"),
        }


# --------------------------------------------------------------------------
# Module-level helpers (need a live connection)
# --------------------------------------------------------------------------


def _linked_names(
    con: sqlite3.Connection, table: str, book_id: int, first: bool = False
) -> Any:
    column, ordering = _LINKS[table]
    name_col = "lang_code" if table == "languages" else "name"
    rows = con.execute(
        f"""SELECT t.{name_col} FROM {table} t
              JOIN books_{table}_link l ON l.{column} = t.id
             WHERE l.book = ? ORDER BY {ordering}""",
        (book_id,),
    ).fetchall()
    names = [row[0] for row in rows]
    return (names[0] if names else None) if first else names


def _custom_columns(con: sqlite3.Connection, book_id: int) -> dict[str, Any]:
    """Best-effort custom column values keyed by #label."""
    values: dict[str, Any] = {}
    for column in con.execute(
        "SELECT id, label, datatype FROM custom_columns WHERE mark_for_delete = 0"
    ):
        table = f"custom_column_{column['id']}"
        link = f"books_custom_column_{column['id']}_link"
        try:
            rows = con.execute(
                f"""SELECT c.value FROM {table} c
                      JOIN {link} x ON x.value = c.id
                     WHERE x.book = ?""",
                (book_id,),
            ).fetchall()
        except sqlite3.Error:
            continue
        if not rows:
            continue
        raw = [row[0] for row in rows]
        datatype = column["datatype"]
        if datatype in ("series", "enumeration", "authors"):
            raw = [_resolve_reference(con, datatype, value) for value in raw]
        values[f"#{column['label']}"] = raw[0] if len(raw) == 1 else raw
    return values


def _resolve_reference(con: sqlite3.Connection, datatype: str, value: Any) -> Any:
    table = {"series": "series", "authors": "authors"}.get(datatype)
    if table is None:
        return value
    try:
        row = con.execute(
            f"SELECT name FROM {table} WHERE id = ?", (value,)
        ).fetchone()
    except sqlite3.Error:
        return value
    return row[0] if row else value

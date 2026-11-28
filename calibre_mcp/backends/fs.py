"""Filesystem backend: the current default, reading ``metadata.db`` directly."""

from __future__ import annotations

from pathlib import Path

from ..content import pick_file
from ..library import Library, LibraryError

__all__ = ["FsBackend"]


class FsBackend:
    """Thin adapter turning :class:`~calibre_mcp.library.Library` into a backend."""

    name = "fs"

    def __init__(self, library: Library):
        self.library = library

    def info(self) -> dict:
        return {**self.library.info(), "backend": self.name}

    def search(
        self, query: str, limit: int = 25, offset: int = 0, sort: str | None = None
    ) -> dict:
        matches = self.library.search_ids(query)
        page = matches[offset : offset + limit]
        return {
            "total": len(matches),
            "offset": offset,
            "query": query,
            "books": self.library.summaries(page, sort=sort),
        }

    def book(self, book_id: int) -> dict:
        data = self.library.book(int(book_id))
        data["backend"] = self.name
        return data

    def facets(self, field: str, limit: int = 50) -> dict:
        return self.library.facets(field, limit=limit)

    def local_file(self, book_id: int, fmt: str | None = None) -> Path:
        data = self.library.book(int(book_id))
        return Path(pick_file(data["formats"], fmt)["file"])

    def local_cover(self, book_id: int) -> Path:
        cover = self.library.book(int(book_id)).get("cover")
        if not cover or not Path(cover).is_file():
            raise LibraryError(f"book {book_id} has no cover image")
        return Path(cover)

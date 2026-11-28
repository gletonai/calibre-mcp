"""Backend selection: local library on disk, or a running calibre-server.

Both backends expose the same five operations, so the MCP tools never care
which one is in use.  The filesystem backend is the default because it needs
no credentials and no running service; the HTTP backend exists for libraries
whose files the caller cannot read (a service-owned library), and for remote
instances.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

__all__ = ["Backend", "open_backend"]


@runtime_checkable
class Backend(Protocol):
    """What the MCP tools are allowed to rely on."""

    def info(self) -> dict:
        """Describe the library: counts, formats, custom columns."""

    def search(
        self, query: str, limit: int = 25, offset: int = 0, sort: str | None = None
    ) -> dict:
        """Return ``{"total", "offset", "query", "books"}``."""

    def book(self, book_id: int) -> dict:
        """Full metadata for one book."""

    def facets(self, field: str, limit: int = 50) -> dict:
        """Distinct values with counts for one metadata field."""

    def local_file(self, book_id: int, fmt: str | None = None):
        """Return a filesystem path to the book file, downloading if needed."""

    def local_cover(self, book_id: int):
        """Return a filesystem path to the cover image."""


def open_backend(
    library: str | None = None,
    url: str | None = None,
    user: str | None = None,
    password: str | None = None,
    timeout: float = 30.0,
    cache_dir: str | None = None,
) -> Backend:
    """Pick a backend: HTTP when a URL is given, otherwise the local library."""
    if url:
        from .http import HttpBackend

        return HttpBackend(
            url, user=user, password=password, timeout=timeout, cache_dir=cache_dir
        )

    from ..library import Library, find_library
    from .fs import FsBackend

    return FsBackend(Library(find_library(library)))

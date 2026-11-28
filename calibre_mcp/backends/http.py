"""HTTP backend: talk to a running ``calibre-server`` instead of the files.

Use this when the library is owned by a service account you cannot (or would
rather not) give your own user read access to, or when the library lives on
another machine.

It uses the same JSON endpoints Calibre's own web reader uses.  Those are
internal rather than documented, so this backend is necessarily version
sensitive -- in exchange it inherits Calibre's query parser, its facet counts
and its authentication, and it never needs the ``metadata.db`` file.

Wire contract, verified against calibre 8.x ``calibre/srv``:

* ``GET  /interface-data/get-books?search=&num=&sort=&sort_order=``
  -> ``{"search_result": {"book_ids": [...], "total_num": n}, "metadata": {...}}``
* ``POST /interface-data/more-books?num=`` with
  ``{"query", "offset", "sort", "sort_order", "vl"}`` -> same shape, for paging
* ``GET  /interface-data/book-metadata/<id>`` -> one book, as JSON
* ``GET  /interface-data/tag-browser`` -> ``{"root": ..., "item_map": {...}}``
* ``GET  /ajax/library-info`` -> ``{"library_map": ..., "default_library": ...}``
* ``GET  /get/<format>/<id>`` -> the book file itself
"""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from ..content import pick_file
from ..library import LibraryError

__all__ = ["AuthError", "HttpBackend"]


class AuthError(LibraryError):
    """The server refused our credentials.  Never degrade this to "no results"."""


#: our sort names -> calibre's sortable field names
_SORT_FIELDS = {
    "title": "title",
    "author": "author_sort",
    "pubdate": "pubdate",
    "timestamp": "timestamp",
    "last_modified": "last_modified",
    "series": "series",
}

#: our facet names -> tag browser category names
_CATEGORIES = {
    "authors": "authors",
    "author": "authors",
    "tags": "tags",
    "tag": "tags",
    "series": "series",
    "publisher": "publisher",
    "publishers": "publisher",
    "languages": "languages",
    "language": "languages",
    "rating": "ratings",
    "ratings": "ratings",
    "formats": "formats",
    "format": "formats",
}


class HttpBackend:
    """A calibre-server instance as a backend."""

    name = "http"

    def __init__(
        self,
        url: str,
        user: str | None = None,
        password: str | None = None,
        timeout: float = 30.0,
        cache_dir: str | None = None,
    ):
        self.url = url.rstrip("/")
        self.timeout = float(timeout)
        self.user = user
        self._auth = None
        if user is not None:
            token = f"{user}:{password or ''}".encode("utf-8")
            self._auth = "Basic " + base64.b64encode(token).decode("ascii")
        self.cache_dir = (
            Path(cache_dir).expanduser()
            if cache_dir
            else Path.home() / ".cache" / "calibre-mcp"
        )

    # -- transport ----------------------------------------------------------

    def _request(
        self,
        path: str,
        params: dict | None = None,
        body: dict | None = None,
        raw: bool = False,
    ):
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        payload = None
        headers = {}
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self._auth:
            headers["Authorization"] = self._auth
        request = urllib.request.Request(self.url + path + query, data=payload, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                data = response.read()
        except urllib.error.HTTPError as error:
            raise self._translate(error, path) from None
        except urllib.error.URLError as error:
            raise LibraryError(
                f"cannot reach calibre-server at {self.url}: {error.reason}"
            ) from None
        return data if raw else json.loads(data)

    def _translate(self, error: urllib.error.HTTPError, path: str) -> LibraryError:
        detail = error.read().decode("utf-8", "replace").strip()
        if error.code == 401:
            return AuthError(
                "calibre-server rejected the credentials (401). Create a read-only "
                "user with `calibre-server --userdb=... --manage-users -- add USER "
                "--readonly`, then pass --user/--password (or "
                "CALIBRE_MCP_USER/CALIBRE_MCP_PASSWORD)."
            )
        if error.code == 403:
            return AuthError(f"this user may not access {path} (403): {detail}")
        if error.code == 400:
            return LibraryError(f"calibre-server rejected the query: {detail}")
        if error.code == 404:
            return LibraryError(f"not found on calibre-server: {path}")
        return LibraryError(f"calibre-server returned {error.code} for {path}: {detail}")

    @staticmethod
    def _sort_parts(sort: str | None) -> tuple[list[str], list[str]]:
        if not sort:
            return ["timestamp"], ["desc"]
        descending = sort.startswith("-")
        key = sort.lstrip("-+")
        field = _SORT_FIELDS.get(key)
        if field is None:
            allowed = ", ".join(sorted(_SORT_FIELDS))
            raise LibraryError(f"unknown sort {key!r}; choose one of: {allowed}")
        return [field], ["desc" if descending else "asc"]

    # -- backend API --------------------------------------------------------

    def info(self) -> dict:
        libraries = self._request("/ajax/library-info")
        first_page = self._request(
            "/interface-data/get-books", {"search": "", "num": 1}
        )
        return {
            "backend": self.name,
            "url": self.url,
            "user": self.user,
            "libraries": libraries.get("library_map") or {},
            "default_library": libraries.get("default_library"),
            "books": (first_page.get("search_result") or {}).get("total_num"),
            "note": "counts come from calibre-server; per-field facets use facets()",
        }

    def search(
        self, query: str, limit: int = 25, offset: int = 0, sort: str | None = None
    ) -> dict:
        sorts, orders = self._sort_parts(sort)
        if offset == 0:
            params = {"search": query, "num": int(limit)}
            if sort:
                params["sort"] = sorts[0]
                params["sort_order"] = orders[0]
            payload = self._request("/interface-data/get-books", params)
        else:
            # get-books has no offset parameter; more-books takes one in its body.
            payload = self._request(
                "/interface-data/more-books",
                {"num": int(limit)},
                body={
                    "query": query,
                    "offset": int(offset),
                    "sort": ",".join(sorts),
                    "sort_order": ",".join(orders),
                    "vl": "",
                },
            )
        result = payload.get("search_result") or {}
        metadata = payload.get("metadata") or {}
        books = [
            _summary(metadata[str(book_id)], int(book_id))
            for book_id in result.get("book_ids") or []
            if str(book_id) in metadata
        ]
        return {
            "total": result.get("total_num", len(books)),
            "offset": offset,
            "query": query,
            "books": books,
        }

    def book(self, book_id: int) -> dict:
        data = self._request(f"/interface-data/book-metadata/{int(book_id)}")
        return _normalise(data, int(book_id))

    def facets(self, field: str, limit: int = 50) -> dict:
        wanted = _CATEGORIES.get((field or "").strip().lower())
        if wanted is None:
            raise LibraryError(
                "unknown facet; use one of: "
                + ", ".join(sorted(set(_CATEGORIES)))
            )
        payload = self._request("/interface-data/tag-browser")
        items = (payload or {}).get("item_map") or {}
        values, categories = [], set()
        for item in items.values():
            category = item.get("category")
            if not category:
                continue
            categories.add(str(category).lower())
            if str(category).lower() != wanted or item.get("is_category"):
                continue
            values.append({"value": item.get("name"), "count": item.get("count", 0)})
        if not values and wanted not in categories:
            raise LibraryError(
                f"calibre-server did not report a {wanted!r} category; it offers: "
                + (", ".join(sorted(categories)) or "nothing")
            )
        values.sort(key=lambda entry: entry["count"] or 0, reverse=True)
        return {"field": field, "source": "tag-browser", "values": values[: int(limit)]}

    def local_file(self, book_id: int, fmt: str | None = None) -> Path:
        data = self.book(book_id)
        entry = pick_file(data["formats"], fmt)
        chosen = entry["format"].upper()
        target = self.cache_dir / f"book-{int(book_id)}.{chosen.lower()}"
        if not target.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            payload = self._request(
                f"/get/{chosen.lower()}/{int(book_id)}", raw=True
            )
            temporary = target.with_suffix(target.suffix + ".part")
            temporary.write_bytes(payload)
            temporary.replace(target)
        return target

    def local_cover(self, book_id: int) -> Path:
        target = self.cache_dir / f"cover-{int(book_id)}.jpg"
        if not target.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            payload = self._request(f"/get/cover/{int(book_id)}", raw=True)
            temporary = target.with_suffix(target.suffix + ".part")
            temporary.write_bytes(payload)
            temporary.replace(target)
        return target


# --------------------------------------------------------------------------
# Payload normalisation
# --------------------------------------------------------------------------


def _normalise(data: dict, book_id: int) -> dict:
    """Map calibre's book JSON onto the field names our tools promise."""
    data = dict(data)
    data.setdefault("id", book_id)
    data["backend"] = "http"
    rating = data.get("rating")
    if isinstance(rating, (int, float)) and rating:
        data["rating"] = rating / 2  # calibre stores half-stars
    sizes = data.get("format_sizes") or {}
    data["formats"] = [
        {"format": str(fmt).upper(), "size": sizes.get(fmt)}
        for fmt in data.get("formats") or []
    ]
    return data


def _summary(data: dict, book_id: int | None = None) -> dict:
    """Compact row for search results -- same keys the filesystem backend gives."""
    normalised = _normalise(data, book_id or int(data.get("id") or 0))
    return {
        "id": normalised["id"],
        "title": normalised.get("title"),
        "author_sort": normalised.get("author_sort"),
        "authors": normalised.get("authors") or [],
        "series": normalised.get("series"),
        "pubdate": normalised.get("pubdate"),
        "series_index": normalised.get("series_index"),
        "formats": [entry["format"] for entry in normalised.get("formats") or []],
    }

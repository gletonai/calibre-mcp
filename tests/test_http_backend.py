"""Tests for the HTTP backend against a fake calibre-server.

The payload shapes here are copied from calibre 8.x ``calibre/srv``: the
``search_result`` dict with ``total_num``/``book_ids``, the ``metadata`` map,
``book_as_json`` fields, the tag browser's ``item_map``, and Basic auth
returning 401.  That way the tests fail if the client drifts from the wire
format even without a Calibre install.
"""

from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from calibre_mcp.backends.http import AuthError, HttpBackend
from calibre_mcp.library import LibraryError

USER, PASSWORD = "agent", "s3cret"

BOOK = {
    "title": "Chronica Picta - Képes Krónika",
    "authors": ["Könyv-e.hu"],
    "author_sort": "Konyv-e.hu",
    "series": "Képes Krónika",
    "series_index": 1.0,
    "pubdate": "2008-02-16T21:29:31+00:00",
    "tags": ["chronicle", "illuminated"],
    "formats": ["EPUB", "PDF"],
    "format_sizes": {"EPUB": 1234, "PDF": 4321},
    "rating": 8,
    "identifiers": {"isbn": "9789630000000"},
    "languages": ["hun"],
    "comments": "A 14th century chronicle.",
    "publisher": "Könyv-e.hu",
}

FILE_BYTES = b"PK\x03\x04 fake epub bytes"


class FakeServer:
    """A threaded HTTP server that mimics the endpoints we depend on."""

    def __init__(self):
        self.seen: list[tuple[str, str, dict]] = []
        self.offset_bodies: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # silence test output
                pass

            def _authorised(self) -> bool:
                expected = "Basic " + base64.b64encode(
                    f"{USER}:{PASSWORD}".encode()
                ).decode()
                return self.headers.get("Authorization") == expected

            def _reply(self, code: int, payload, content_type="application/json"):
                body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                parts = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                outer.seen.append(("GET", parts.path, query))
                if not self._authorised():
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="calibre"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                path = parts.path
                if path == "/interface-data/get-books":
                    if "bad" in query.get("search", ""):
                        return self._reply(400, b"Invalid search expression: bad", "text/plain")
                    return self._reply(200, {
                        "search_result": {"book_ids": [1], "total_num": 7},
                        "metadata": {"1": dict(BOOK)},
                    })
                if path == "/interface-data/book-metadata/1":
                    return self._reply(200, dict(BOOK))
                if path == "/interface-data/tag-browser":
                    return self._reply(200, {
                        "root": {"id": 0, "children": [1, 2]},
                        "item_map": {
                            "1": {"name": "Hunyadi", "count": 3, "category": "tags"},
                            "2": {"name": "chronicle", "count": 1, "category": "tags"},
                            "3": {"name": "Authors", "count": 0, "category": "authors",
                                  "is_category": True},
                            "4": {"name": "Kiss, Viktoria", "count": 2, "category": "authors"},
                        },
                    })
                if path == "/ajax/library-info":
                    return self._reply(200, {"library_map": {"lib": "Calibre Library"},
                                             "default_library": "lib"})
                if path == "/get/epub/1":
                    return self._reply(200, FILE_BYTES, "application/epub+zip")
                if path == "/get/cover/1":
                    return self._reply(200, b"\xff\xd8\xff\xe0fake", "image/jpeg")
                return self._reply(404, b"not found", "text/plain")

            def do_POST(self):
                parts = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                outer.seen.append(("POST", parts.path, query))
                outer.offset_bodies.append(body)
                self._reply(200, {
                    "search_result": {"book_ids": [1], "total_num": 7, "offset": body.get("offset")},
                    "metadata": {"1": dict(BOOK)},
                })

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture()
def server():
    with FakeServer() as fake:
        yield fake


@pytest.fixture()
def backend(server, tmp_path):
    return HttpBackend(server.url, user=USER, password=PASSWORD, cache_dir=str(tmp_path))


def test_401_is_an_error_not_an_empty_library(server, tmp_path):
    wrong = HttpBackend(server.url, user=USER, password="nope", cache_dir=str(tmp_path))
    with pytest.raises(AuthError) as caught:
        wrong.search("")
    message = str(caught.value)
    assert "401" in message and "manage-users" in message


def test_search_returns_total_and_metadata(backend):
    result = backend.search("tag:chronicle", limit=5)
    assert result["total"] == 7
    assert result["offset"] == 0
    row = result["books"][0]
    assert row["id"] == 1
    assert row["title"].startswith("Chronica Picta")
    assert row["authors"] == ["Könyv-e.hu"]
    assert row["formats"] == ["EPUB", "PDF"]


def test_search_sends_query_and_num(server, backend):
    backend.search("tag:chronicle", limit=5)
    _, path, query = server.seen[-1]
    assert path == "/interface-data/get-books"
    assert query["search"] == "tag:chronicle"
    assert query["num"] == "5"


def test_invalid_expression_is_reported(backend):
    with pytest.raises(LibraryError) as caught:
        backend.search("bad")
    assert "Invalid search expression" in str(caught.value)


def test_paging_uses_more_books_with_offset(server, backend):
    backend.search("tag:chronicle", limit=5, offset=10, sort="-title")
    method, path, query = server.seen[-1]
    assert (method, path) == ("POST", "/interface-data/more-books")
    body = server.offset_bodies[-1]
    assert body["offset"] == 10
    assert body["sort"] == "title"
    assert body["sort_order"] == "desc"


def test_book_normalises_rating_and_formats(backend):
    data = backend.book(1)
    assert data["rating"] == 4.0          # calibre reports 8 half-stars
    assert data["formats"] == [
        {"format": "EPUB", "size": 1234},
        {"format": "PDF", "size": 4321},
    ]
    assert data["identifiers"] == {"isbn": "9789630000000"}
    assert data["backend"] == "http"


def test_facets_come_from_the_tag_browser(backend):
    result = backend.facets("tags")
    assert [v["value"] for v in result["values"]] == ["Hunyadi", "chronicle"]
    assert result["values"][0]["count"] == 3
    authors = backend.facets("authors")
    assert [v["value"] for v in authors["values"]] == ["Kiss, Viktoria"]


def test_unknown_facet_lists_available_categories(backend):
    with pytest.raises(LibraryError) as caught:
        backend.facets("nonsense")
    assert "unknown facet" in str(caught.value)


def test_local_file_downloads_once_then_caches(server, backend):
    first = backend.local_file(1)
    assert first.read_bytes() == FILE_BYTES
    downloads = [s for s in server.seen if s[1] == "/get/epub/1"]
    assert len(downloads) == 1
    second = backend.local_file(1)
    assert second == first
    assert len([s for s in server.seen if s[1] == "/get/epub/1"]) == 1


def test_local_file_honours_requested_format(server, backend):
    # The fake server only serves EPUB, so asking for PDF must surface a 404
    # as an error rather than silently falling back to the EPUB.
    with pytest.raises(LibraryError):
        backend.local_file(1, "PDF")


def test_cover_downloads(backend):
    path = backend.local_cover(1)
    assert path.read_bytes().startswith(b"\xff\xd8\xff")


def test_info_reports_libraries_and_count(backend):
    info = backend.info()
    assert info["backend"] == "http"
    assert info["default_library"] == "lib"
    assert info["books"] == 7

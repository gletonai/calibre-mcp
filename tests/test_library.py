"""Tests built on a synthetic library with Calibre's real schema.

Kept dependency-free: no calibre install is needed to run these, because the
database is created by hand from the same DDL Calibre itself uses.
"""

from __future__ import annotations

import sqlite3
import zipfile
from pathlib import Path

import pytest

from calibre_mcp.content import _HTMLText, extract
from calibre_mcp.library import Library, LibraryError, find_library

SCHEMA = """
CREATE TABLE books (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL DEFAULT 'Unknown' COLLATE NOCASE,
    sort TEXT COLLATE NOCASE,
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    pubdate TIMESTAMP,
    series_index REAL NOT NULL DEFAULT 1.0,
    author_sort TEXT COLLATE NOCASE,
    isbn TEXT DEFAULT '' COLLATE NOCASE,
    lccn TEXT DEFAULT '' COLLATE NOCASE,
    path TEXT NOT NULL DEFAULT '',
    flags INTEGER NOT NULL DEFAULT 1,
    uuid TEXT,
    has_cover BOOL DEFAULT 0,
    last_modified TIMESTAMP
);
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE,
                      sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
                                 author INTEGER NOT NULL, UNIQUE(book, author));
CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE,
                   link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
                              tag INTEGER NOT NULL, UNIQUE(book, tag));
CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE,
                     sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
                                series INTEGER NOT NULL, UNIQUE(book));
CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE,
                         sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
                                    publisher INTEGER NOT NULL, UNIQUE(book));
CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT NOT NULL COLLATE NOCASE,
                        link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
                                   lang_code INTEGER NOT NULL,
                                   item_order INTEGER NOT NULL DEFAULT 0,
                                   UNIQUE(book, lang_code));
CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
                          type TEXT NOT NULL DEFAULT 'isbn' COLLATE NOCASE,
                          val TEXT NOT NULL COLLATE NOCASE, UNIQUE(book, type));
CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
                       text TEXT NOT NULL COLLATE NOCASE, UNIQUE(book));
CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
                                 rating INTEGER NOT NULL, UNIQUE(book, rating));
CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
                   format TEXT NOT NULL COLLATE NOCASE,
                   uncompressed_size INTEGER NOT NULL, name TEXT NOT NULL,
                   UNIQUE(book, format));
CREATE TABLE custom_columns (id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT NOT NULL,
                             name TEXT NOT NULL, datatype TEXT NOT NULL,
                             mark_for_delete BOOL DEFAULT 0 NOT NULL);
"""


def make_library(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(root / "metadata.db")
    connection.executescript(SCHEMA)
    connection.execute(
        "INSERT INTO books (id, title, author_sort, pubdate, path, has_cover,"
        " timestamp, last_modified) VALUES"
        " (1, 'Chronica Picta', 'Konyv-e.hu', '2008-02-16 21:29:31+00:00',"
        "  'Konyv-e.hu/Chronica Picta (1)', 1,"
        "  '2026-11-28 20:00:00+00:00', '2026-11-28 20:00:00+00:00')"
    )
    connection.executescript(
        """
        INSERT INTO authors (id, name, sort) VALUES (1, 'Könyv-e.hu', 'konyv-e.hu');
        INSERT INTO books_authors_link (book, author) VALUES (1, 1);
        INSERT INTO tags (id, name) VALUES (1, 'chronicle'), (2, 'illuminated');
        INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (1, 2);
        INSERT INTO series (id, name, sort) VALUES (1, 'Képes Krónika', 'kepes kronika');
        INSERT INTO books_series_link (book, series) VALUES (1, 1);
        INSERT INTO publishers (id, name, sort) VALUES (1, 'Könyv-e.hu', 'konyv-e.hu');
        INSERT INTO books_publishers_link (book, publisher) VALUES (1, 1);
        INSERT INTO languages (id, lang_code) VALUES (1, 'hun');
        INSERT INTO books_languages_link (book, lang_code, item_order) VALUES (1, 1, 0);
        INSERT INTO identifiers (book, type, val) VALUES (1, 'isbn', '9789630000000');
        INSERT INTO comments (book, text) VALUES (1, 'A 14th century chronicle.');
        INSERT INTO ratings (id, rating) VALUES (1, 8);
        INSERT INTO books_ratings_link (book, rating) VALUES (1, 1);
        INSERT INTO data (book, format, uncompressed_size, name) VALUES
            (1, 'EPUB', 1234, 'Chronica Picta');
        """
    )
    connection.commit()
    connection.close()

    book_dir = root / "Konyv-e.hu" / "Chronica Picta (1)"
    book_dir.mkdir(parents=True)
    (book_dir / "cover.jpg").write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
    make_epub(book_dir / "Chronica Picta.epub")
    return root


def make_epub(path: Path) -> None:
    """A minimal but structurally correct EPUB, spine included."""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?>'
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        archive.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
            '<manifest>'
            '<item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="c2" href="ch2.xhtml" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="c2"/><itemref idref="c1"/></spine></package>',
        )
        archive.writestr(
            "OEBPS/ch1.xhtml",
            "<html><body><h1>Two</h1><p>It contains 147 miniatures.</p>"
            "<script>var noise = 1;</script></body></html>",
        )
        archive.writestr(
            "OEBPS/ch2.xhtml",
            "<html><body><p>Chapter One</p><p>The Képes Krónika is a chronicle.</p></body></html>",
        )
        archive.writestr("OEBPS/style.css", "p { margin: 0 }")


@pytest.fixture()
def library(tmp_path: Path) -> Library:
    return Library(make_library(tmp_path / "lib"))


def test_find_library_explicit(tmp_path: Path) -> None:
    root = make_library(tmp_path / "lib")
    assert find_library(str(root)) == root


def test_find_library_rejects_non_library(tmp_path: Path) -> None:
    with pytest.raises(LibraryError):
        find_library(str(tmp_path))


def test_full_metadata_is_not_silently_dropped(library: Library) -> None:
    data = library.book(1)
    assert data["authors"] == ["Könyv-e.hu"]
    assert data["tags"] == ["chronicle", "illuminated"]
    assert data["series"] == "Képes Krónika"
    assert data["publisher"] == "Könyv-e.hu"
    assert data["languages"] == ["hun"]
    assert data["identifiers"] == {"isbn": "9789630000000"}
    assert data["comments"] == "A 14th century chronicle."
    assert data["rating"] == 4.0  # calibre stores half-stars
    assert data["formats"][0]["format"] == "EPUB"
    assert data["formats"][0]["file"].endswith("Chronica Picta.epub")
    assert data["cover"].endswith("cover.jpg")


def test_empty_fields_are_present_not_omitted(tmp_path: Path) -> None:
    root = make_library(tmp_path / "lib")
    with sqlite3.connect(root / "metadata.db") as connection:
        connection.execute("INSERT INTO books (id, title, path) VALUES (2, 'Bare', 'Bare')")
    data = Library(root).book(2)
    assert data["tags"] == [] and data["languages"] == []
    assert data["identifiers"] == {} and data["comments"] is None
    assert data["cover"] is None and data["formats"] == []


def test_freshness_after_external_insert(library: Library) -> None:
    """A row committed by another writer is visible on the next call, no restart."""
    with sqlite3.connect(Path(library.path) / "metadata.db") as connection:
        connection.execute("INSERT INTO books (id, title, path) VALUES (3, 'New', 'New')")
    assert [item["id"] for item in library.summaries([3])] == [3]
    assert library.book(3)["title"] == "New"


def test_summaries_keep_requested_order(library: Library) -> None:
    rows = library.summaries([1])
    assert rows[0]["title"] == "Chronica Picta"
    assert rows[0]["authors"] == ["Könyv-e.hu"]
    assert rows[0]["formats"] == ["EPUB"]


def test_facets_counts(library: Library) -> None:
    tags = library.facets("tags")
    assert tags["total_books"] == 1
    assert {item["value"] for item in tags["values"]} == {"chronicle", "illuminated"}
    formats = library.facets("formats")
    assert formats["values"][0]["value"] == "EPUB"


def test_bad_sort_is_rejected(library: Library) -> None:
    with pytest.raises(LibraryError):
        library.summaries([1], sort="nonsense")


def test_epub_extraction_follows_spine_order(tmp_path: Path) -> None:
    path = tmp_path / "book.epub"
    make_epub(path)
    text = extract(path).text
    # spine lists c2 before c1, and script content must not leak
    assert text.index("Chapter One") < text.index("147 miniatures")
    assert "var noise" not in text


def test_paging_and_search_inside(tmp_path: Path) -> None:
    path = tmp_path / "book.epub"
    make_epub(path)
    book = extract(path)
    page = book.page(start=0, length=20)
    assert page["end"] == 20 and page["truncated"] is True
    hits = book.find("miniatures")
    assert hits and hits[0]["match"] == "miniatures"


def test_html_text_drops_markup() -> None:
    parser = _HTMLText()
    parser.feed("<h1>Title</h1><p>Body <b>bold</b></p><style>x{}</style>")
    parser.close()
    assert parser.text() == "Title\n\nBody bold"

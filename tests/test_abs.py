import pathlib
import re
from datetime import datetime, timezone

import pytest

from kobobridge import abs as abs_module
from kobobridge.abs import Audiobookshelf, AudiobookshelfError, Book, item_uuid

from conftest import FakeResponse, item


def test_one_door_reads_and_one_door_writes_progress():
    """The promise the README makes, checked against the source rather than trusted."""
    source = pathlib.Path(abs_module.__file__).read_text(encoding="utf-8")
    for verb in ("post", "put", "delete"):
        assert not re.search(r"\.{0}\s*\(".format(verb), source), (
            "abs.py must contain no {0} call".format(verb.upper())
        )
    assert source.count("self.session.get(") == 1, "one door for reading, not several"
    assert source.count("self.session.patch(") == 1, "one door for writing, not several"


class RecordingSession:
    def __init__(self, payload=None):
        self.headers = {}
        self.patched = []
        self.payload = payload

    def patch(self, url, json=None, **kwargs):
        self.patched.append((url, json))
        return FakeResponse()

    def get(self, url, **kwargs):
        return FakeResponse(payload=self.payload)


def test_the_only_write_is_reading_progress():
    session = RecordingSession()
    client = Audiobookshelf("http://abs.local:13378", "abs-token", session=session)
    with pytest.raises(ValueError):
        client._patch("/api/items/li_one/media", {"title": "renamed"})
    assert session.patched == []


def test_a_book_is_never_marked_unfinished():
    """Audiobookshelf answers "not finished" by setting the audiobook position to zero."""
    session = RecordingSession()
    client = Audiobookshelf("http://abs.local:13378", "abs-token", session=session)
    with pytest.raises(ValueError):
        client._patch("/api/me/progress/li_one", {"isFinished": False})
    client.update_ebook_progress(
        "li_one",
        {"isFinished": False, "ebookProgress": 0.5, "currentTime": 12, "title": "x"},
    )
    assert session.patched == [
        ("http://abs.local:13378/api/me/progress/li_one", {"ebookProgress": 0.5})
    ]


def test_progress_is_read_once_and_keyed_by_item():
    session = RecordingSession(
        payload={
            "mediaProgress": [
                {"libraryItemId": "li_one", "ebookProgress": 0.3, "episodeId": None},
                {"libraryItemId": "li_pod", "episodeId": "ep_1", "progress": 0.9},
                {"episodeId": None},
            ]
        }
    )
    client = Audiobookshelf("http://abs.local:13378", "abs-token", session=session)
    found = client.media_progress()
    assert list(found) == ["li_one"]
    assert found["li_one"]["ebookProgress"] == 0.3


def test_identifiers_are_stable_and_distinct():
    assert item_uuid("li_one") == item_uuid("li_one")
    assert item_uuid("li_one") != item_uuid("li_two")
    # The device rejects anything that is not shaped like a UUID.
    assert re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", item_uuid("li_one"))


def test_a_library_item_becomes_a_book():
    book = Book.from_item(
        item(
            "li_two",
            "Second Book",
            added=1_600_000_100_000,
            updated=1_600_000_200_000,
            series="The Expanse #3",
            fmt="kepub.epub",
            author="James Corey",
            language="en-GB",
        )
    )
    assert book.title == "Second Book"
    assert book.authors == ["James Corey"]
    assert book.series == "The Expanse"
    assert book.series_index == 3.0
    assert book.language == "en"
    assert book.is_kepub
    assert book.created == datetime(2020, 9, 13, 12, 28, 20, tzinfo=timezone.utc)
    assert book.modified > book.created


def test_a_series_without_a_number_keeps_its_name():
    book = Book.from_item(item("li_x", "Loose", series="Standalones"))
    assert book.series == "Standalones"
    assert book.series_index is None


def test_an_odd_language_falls_back_to_english():
    for value in (None, "", "English", "x", "fr_CA"):
        book = Book.from_item(item("li_x", "T", language=value))
        assert book.language in ("en", "fr")


def test_modified_never_trails_created():
    # A library item edited before it was added would walk the sync cursor backwards.
    book = Book.from_item(item("li_x", "T", added=2_000, updated=1_000))
    assert book.modified == book.created


def test_only_readable_formats_are_offered(monkeypatch):
    client = Audiobookshelf("http://abs.local", "token")
    payload = {
        "results": [
            item("li_one", "Epub", fmt="epub"),
            item("li_two", "Kepub", fmt="kepub.epub"),
            item("li_three", "Audiobook", fmt=""),
            item("li_four", "A pdf", fmt="pdf"),
        ]
    }

    class Response:
        status_code = 200

        def json(self):
            return payload

    monkeypatch.setattr(client, "_get", lambda *a, **k: Response())
    titles = [book.title for book in client.books("lib-1")]
    assert titles == ["Epub", "Kepub"]


def test_an_unknown_library_is_refused(monkeypatch):
    client = Audiobookshelf("http://abs.local", "token")
    monkeypatch.setattr(client, "libraries", lambda: [{"id": "lib-1", "mediaType": "book"}])
    assert client.book_library_ids(None) == ["lib-1"]
    with pytest.raises(AudiobookshelfError):
        client.book_library_ids("lib-missing")


def test_podcast_libraries_are_skipped(monkeypatch):
    client = Audiobookshelf("http://abs.local", "token")
    monkeypatch.setattr(
        client,
        "libraries",
        lambda: [
            {"id": "lib-1", "mediaType": "book"},
            {"id": "lib-2", "mediaType": "podcast"},
        ],
    )
    assert client.book_library_ids(None) == ["lib-1"]


def test_the_real_ebook_size_replaces_the_item_size(monkeypatch, tmp_path):
    """A listing reports the whole item; on a combined library that is the audiobook."""
    from kobobridge.state import EbookSizeStore

    sizes = EbookSizeStore(str(tmp_path / "sizes.json"))
    client = Audiobookshelf("http://abs.local", "token", sizes=sizes)
    payload = {"results": [item("li_one", "Combined", fmt="epub", size=419_340_239)]}
    asked = []

    def fake_get(path, **kwargs):
        if path.endswith("/ebook"):
            asked.append((path, kwargs.get("headers")))
            return FakeResponse(headers={"Content-Range": "bytes 0-0/716042"})
        return FakeResponse(payload=payload)

    monkeypatch.setattr(client, "_get", fake_get)
    books = client.books("lib-1")
    assert books[0].size == 716042, "the EPUB size, not the item size"
    assert asked == [("/api/items/li_one/ebook", {"Range": "bytes=0-0"})]


def test_a_known_size_is_not_fetched_twice(monkeypatch, tmp_path):
    from kobobridge.state import EbookSizeStore

    sizes = EbookSizeStore(str(tmp_path / "sizes.json"))
    client = Audiobookshelf("http://abs.local", "token", sizes=sizes)
    payload = {"results": [item("li_one", "Cached", fmt="epub", updated=1_600_000_000_000)]}
    calls = []

    def fake_get(path, **kwargs):
        if path.endswith("/ebook"):
            calls.append(path)
            return FakeResponse(headers={"Content-Range": "bytes 0-0/4242"})
        return FakeResponse(payload=payload)

    monkeypatch.setattr(client, "_get", fake_get)
    assert client.books("lib-1")[0].size == 4242
    assert client.books("lib-1")[0].size == 4242
    assert len(calls) == 1, "the second sync reads the cache"

    # A changed item invalidates its entry.
    payload["results"] = [item("li_one", "Cached", fmt="epub", updated=1_700_000_000_000)]
    client.books("lib-1")
    assert len(calls) == 2


def test_a_failed_size_lookup_keeps_the_listing_figure(monkeypatch, tmp_path):
    """Better an approximate size than a zero, which the device would read as empty."""
    from kobobridge.state import EbookSizeStore

    sizes = EbookSizeStore(str(tmp_path / "sizes.json"))
    client = Audiobookshelf("http://abs.local", "token", sizes=sizes)
    payload = {"results": [item("li_one", "Unreachable", fmt="epub", size=555)]}

    def fake_get(path, **kwargs):
        if path.endswith("/ebook"):
            raise AudiobookshelfError("upstream is down")
        return FakeResponse(payload=payload)

    monkeypatch.setattr(client, "_get", fake_get)
    assert client.books("lib-1")[0].size == 555


def test_a_kepub_is_recognised_by_its_file_name(monkeypatch, tmp_path):
    """Audiobookshelf lists a .kepub.epub as epub; the item's file name tells them apart."""
    from kobobridge.state import EbookSizeStore

    sizes = EbookSizeStore(str(tmp_path / "sizes.json"))
    client = Audiobookshelf("http://abs.local", "token", sizes=sizes)
    listing = {
        "results": [
            item("li_kepub", "Spans", fmt="epub", size=1),
            item("li_plain", "Plain", fmt="epub", size=1),
        ]
    }
    files = {
        "li_kepub": {"filename": "Spans.kepub.epub", "size": 7_000_000},
        "li_plain": {"filename": "Plain.epub", "size": 300_000},
    }
    asked = []

    def fake_get(path, **kwargs):
        asked.append(path)
        if path.startswith("/api/items/"):
            item_id = path.rsplit("/", 1)[1]
            return FakeResponse(payload={"media": {"ebookFile": {"metadata": files[item_id]}}})
        return FakeResponse(payload=listing)

    monkeypatch.setattr(client, "_get", fake_get)
    books = {book.item_id: book for book in client.books("lib-1")}
    assert books["li_kepub"].is_kepub and books["li_kepub"].size == 7_000_000
    assert not books["li_plain"].is_kepub and books["li_plain"].size == 300_000
    assert not [path for path in asked if path.endswith("/ebook")], "no ranged read needed"

    asked.clear()
    again = {book.item_id: book for book in client.books("lib-1")}
    assert again["li_kepub"].is_kepub, "remembered with the size"
    assert not [path for path in asked if path.startswith("/api/items/")]
    stamp = sizes._entries["li_kepub"]["stamp"]
    assert EbookSizeStore(str(tmp_path / "sizes.json")).is_kepub("li_kepub", stamp), "and on disk"


def test_a_server_without_ranges_falls_back_to_content_length(monkeypatch, tmp_path):
    from kobobridge.state import EbookSizeStore

    sizes = EbookSizeStore(str(tmp_path / "sizes.json"))
    client = Audiobookshelf("http://abs.local", "token", sizes=sizes)
    monkeypatch.setattr(
        client, "_get", lambda path, **kw: FakeResponse(headers={"Content-Length": "9001"})
    )
    assert client.ebook_size("li_one") == 9001


def test_a_cover_is_asked_for_as_jpeg(monkeypatch):
    """The route the device reads is image.jpg, so webp is never negotiated by accident."""
    client = Audiobookshelf("http://abs.local", "token")
    seen = {}

    def fake_get(path, **kwargs):
        seen.update(kwargs.get("params") or {})
        return FakeResponse()

    monkeypatch.setattr(client, "_get", fake_get)
    client.cover_stream("li_one", width=360)
    # Width alone. A height as well would stretch the cover to the reader's frame instead of
    # keeping its own proportions, and would make the server cache one rendering per pair of
    # dimensions rather than one per width.
    assert seen == {"format": "jpeg", "width": 360}


def test_an_item_whose_files_are_missing_is_not_offered():
    gone = dict(item("li_gone", "Gone"), isMissing=True)
    here = dict(item("li_here", "Here"), isMissing=False)

    class Session:
        headers = {}

        def get(self, url, **kwargs):
            return FakeResponse(payload={"results": [gone, here]})

    client = Audiobookshelf("http://abs.local:13378", "abs-token", session=Session())
    assert [book.item_id for book in client.books("lib-1")] == ["li_here"]

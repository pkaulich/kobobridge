import io
import json
import zipfile

import pytest

from kobobridge.app import create_app
from kobobridge.config import Config
from kobobridge.state import ReadingStateStore

TOKEN = "test-device-token"


def item(item_id, title, added=1_600_000_000_000, updated=1_600_000_000_000, fmt="epub", **kw):
    """One Audiobookshelf library item, in the shape the minified listing returns."""
    metadata = {
        "title": title,
        "authorName": kw.get("author", "A Writer"),
        "description": kw.get("description"),
        "publisher": kw.get("publisher"),
        "publishedYear": kw.get("published_year"),
        "language": kw.get("language", "en"),
        "seriesName": kw.get("series"),
    }
    return {
        "id": item_id,
        "addedAt": added,
        "updatedAt": updated,
        "media": {
            "metadata": metadata,
            "ebookFormat": fmt,
            "size": kw.get("size", 1234),
        },
    }


def make_epub(chapters=3, paragraphs=4, kepub=False, opf_dir="OEBPS"):
    """A small, valid EPUB written on the spot. Every paragraph has an id; in a kepub each
    paragraph's sentence is wrapped in a kobo span, numbered per chapter file."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" '
            'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="{0}/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>'.format(opf_dir),
        )
        manifest, spine = [], []
        for number in range(1, chapters + 1):
            manifest.append(
                '<item id="ch{0}" href="text/ch{0}.xhtml" '
                'media-type="application/xhtml+xml"/>'.format(number)
            )
            spine.append('<itemref idref="ch{0}"/>'.format(number))
            body = []
            for paragraph in range(1, paragraphs + 1):
                sentence = "Chapter {0}, paragraph {1}, says something plain.".format(
                    number, paragraph
                )
                if kepub:
                    sentence = '<span class="koboSpan" id="kobo.{0}.1">{1}</span>'.format(
                        paragraph, sentence
                    )
                body.append('<p id="c{0}p{1}">{2}</p>'.format(number, paragraph, sentence))
            archive.writestr(
                "{0}/text/ch{1}.xhtml".format(opf_dir, number),
                '<?xml version="1.0" encoding="utf-8"?><!DOCTYPE html>'
                '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Chapter {0}</title>'
                '</head><body><section id="sec{0}"><h1>Chapter {0}</h1>{1}</section>'
                "</body></html>".format(number, "".join(body)),
            )
        archive.writestr(
            "{0}/content.opf".format(opf_dir),
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
            'unique-identifier="id"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="id">x</dc:identifier><dc:title>T</dc:title></metadata>'
            "<manifest>{0}</manifest><spine>{1}</spine></package>".format(
                "".join(manifest), "".join(spine)
            ),
        )
    return buffer.getvalue()


class FakeResponse:
    def __init__(self, payload=None, body=b"", headers=None, status=200):
        self._payload = payload
        self.body = body
        self.headers = headers or {}
        self.status_code = status

    def json(self):
        return self._payload

    def iter_content(self, chunk_size=1):
        stream = io.BytesIO(self.body)
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                return
            yield chunk


class FakeAudiobookshelf:
    """Stands in for a server. Records every call so tests can assert on them."""

    def __init__(self, items=None, libraries=None):
        self.items = list(items or [])
        self.libraries_payload = libraries or [{"id": "lib-1", "mediaType": "book"}]
        self.calls = []
        self.collections = {}
        self.fail_with = None
        # Set on its own to make the cover call fail while the listing keeps working.
        self.cover_fails_with = None
        # Reading progress, kept apart from ``calls`` so the listing tests keep counting
        # exactly what they were written to count.
        self.progress = {}
        self.progress_reads = 0
        self.progress_writes = []
        self.progress_fails_with = None
        self.ebooks = {}
        self.ebook_reads = []

    # The real client exposes exactly these, and all of them are reads.
    def ping(self):
        self.calls.append(("ping",))
        return len(self.libraries_payload)

    def libraries(self):
        return list(self.libraries_payload)

    def all_books(self, only=None):
        from kobobridge.abs import EBOOK_FORMATS, Book

        self.calls.append(("all_books", only))
        if self.fail_with:
            raise self.fail_with
        books = [
            Book.from_item(raw)
            for raw in self.items
            if str((raw.get("media") or {}).get("ebookFormat") or "")
            .lower()
            .lstrip(".")
            .split(".")[0]
            in EBOOK_FORMATS
        ]
        books.sort(key=lambda book: (book.modified, book.item_id))
        return books

    def collection_item_ids(self, collection_id):
        self.calls.append(("collection_item_ids", collection_id))
        return set(self.collections.get(collection_id, ()))

    def ebook_stream(self, item_id):
        self.calls.append(("ebook_stream", item_id))
        if self.fail_with:
            raise self.fail_with
        return FakeResponse(
            body=b"PK\x03\x04 pretend epub",
            headers={"Content-Type": "application/epub+zip", "Content-Length": "20"},
        )

    def media_progress(self):
        self.progress_reads += 1
        if self.progress_fails_with:
            raise self.progress_fails_with
        return {key: dict(value) for key, value in self.progress.items()}

    def update_ebook_progress(self, item_id, payload):
        if self.progress_fails_with:
            raise self.progress_fails_with
        self.progress_writes.append((item_id, dict(payload)))
        entry = dict(self.progress.get(item_id) or {"libraryItemId": item_id})
        entry.update(payload)
        self.progress[item_id] = entry
        return FakeResponse()

    def ebook_bytes(self, item_id, limit):
        from kobobridge.abs import AudiobookshelfError

        self.ebook_reads.append(item_id)
        if item_id not in self.ebooks:
            raise AudiobookshelfError("no ebook for {0}".format(item_id), status=404)
        return self.ebooks[item_id]

    def cover_stream(self, item_id, width=None):
        self.calls.append(("cover_stream", item_id, width))
        if self.cover_fails_with or self.fail_with:
            raise self.cover_fails_with or self.fail_with
        return FakeResponse(
            body=b"jpegbytes",
            headers={"Content-Type": "image/jpeg", "Content-Length": "9"},
        )


@pytest.fixture
def config():
    return Config(
        abs_url="http://abs.local:13378",
        abs_token="abs-token",
        device_token=TOKEN,
        public_url="http://bridge.local:8484",
    )


@pytest.fixture
def upstream():
    return FakeAudiobookshelf(
        items=[
            item("li_one", "First Book", added=1_600_000_000_000, updated=1_600_000_000_000),
            item(
                "li_two",
                "Second Book",
                added=1_600_000_100_000,
                updated=1_600_000_200_000,
                series="The Expanse #3",
                fmt="kepub.epub",
            ),
            item("li_audio", "An Audiobook", fmt=""),
        ]
    )


@pytest.fixture
def app(config, upstream):
    return create_app(config, client=upstream, reading_states=ReadingStateStore(path=None))


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def kobo_url():
    def build(path):
        return "/kobo/{0}{1}".format(TOKEN, path)

    return build


def loads(response):
    return json.loads(response.data)

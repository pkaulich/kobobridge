"""A client for the Audiobookshelf API that reads the library and writes reading progress.

Every call that reads goes through :meth:`Audiobookshelf._get`. The one write is your own
ebook reading progress, through :meth:`Audiobookshelf._patch` to ``/api/me/progress``: where
you are in the book and, once you finish it, that it is finished. Nothing else is ever
written: no metadata, no files, no deletion, and never "not finished", because Audiobookshelf
answers that by resetting the audiobook position of the same item to zero. Tests assert both
doors and what may pass through the second one.
"""

import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Optional

import requests

from .logs import get_logger

# Formats the eReader reads natively. Anything else in the library is skipped rather than
# converted.
EBOOK_FORMATS = ("epub", "kepub")

# Parallelism for the one-off size lookups. Enough to keep a first sync brief without
# leaning on the server; every later sync reads the cache instead.
SIZE_LOOKUP_WORKERS = 8

# A fixed namespace, so a given library item always maps to the same identifier. The device
# expects UUIDs and Audiobookshelf hands out identifiers like "li_abc123", so they are derived
# rather than stored. No database, and the mapping survives a restart.
NAMESPACE = uuid.uuid5(uuid.NAMESPACE_DNS, "kobobridge")

_SERIES_INDEX = re.compile(r"^(?P<name>.*?)\s*#\s*(?P<index>[0-9]+(?:\.[0-9]+)?)\s*$")

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def item_uuid(item_id):
    """Map an Audiobookshelf item id onto a stable UUID."""
    return str(uuid.uuid5(NAMESPACE, str(item_id)))


def _moment(value):
    """Audiobookshelf timestamps are milliseconds since the epoch."""
    try:
        return datetime.fromtimestamp(float(value) / 1000.0, tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return EPOCH


def _language(value):
    """Reduce a free text language field to the two letter code the device expects."""
    if not value:
        return "en"
    head = str(value).strip().lower().replace("_", "-").split("-")[0]
    return head if len(head) == 2 and head.isalpha() else "en"


def _split_series(value):
    """``"The Expanse #3"`` becomes ``("The Expanse", 3.0)``."""
    if not value:
        return None, None
    match = _SERIES_INDEX.match(str(value).strip())
    if not match:
        return str(value).strip(), None
    return match.group("name"), float(match.group("index"))


@dataclass
class Book:
    """One ebook, flattened out of an Audiobookshelf library item."""

    item_id: str
    title: str
    authors: List[str] = field(default_factory=list)
    description: Optional[str] = None
    publisher: Optional[str] = None
    published: Optional[str] = None
    language: str = "en"
    series: Optional[str] = None
    series_index: Optional[float] = None
    size: int = 0
    ebook_format: str = "epub"
    created: datetime = EPOCH
    modified: datetime = EPOCH

    @property
    def uuid(self):
        return item_uuid(self.item_id)

    @property
    def is_kepub(self):
        return self.ebook_format == "kepub"

    @classmethod
    def from_item(cls, item):
        media = item.get("media") or {}
        metadata = media.get("metadata") or {}
        series, series_index = _split_series(metadata.get("seriesName"))
        published = metadata.get("publishedDate") or metadata.get("publishedYear")
        ebook_format = str(media.get("ebookFormat") or "").lower().lstrip(".")
        # Audiobookshelf reports a kepub as "kepub.epub" on some versions.
        if ebook_format.startswith("kepub"):
            ebook_format = "kepub"
        size = media.get("size") or 0
        ebook_file = media.get("ebookFile") or {}
        file_metadata = ebook_file.get("metadata") or {}
        if file_metadata.get("size"):
            size = file_metadata["size"]
        created = _moment(item.get("addedAt"))
        modified = _moment(item.get("updatedAt"))
        return cls(
            item_id=str(item.get("id") or ""),
            title=str(metadata.get("title") or "Untitled"),
            authors=[a for a in [metadata.get("authorName")] if a],
            description=metadata.get("description") or None,
            publisher=metadata.get("publisher") or None,
            published=str(published) if published else None,
            language=_language(metadata.get("language")),
            series=series,
            series_index=series_index,
            size=int(size or 0),
            ebook_format=ebook_format or "epub",
            created=created,
            # A library item whose addedAt is later than its updatedAt would make the cursor
            # walk backwards, so the modified stamp is never allowed to trail the created one.
            modified=max(modified, created),
        )


class AudiobookshelfError(RuntimeError):
    """The Audiobookshelf server refused or could not answer a request.

    ``status`` carries the code the server answered, or ``None`` when the server could not be
    reached at all. A 404 on a cover means the book has no cover art, which is a fact about
    the library and not a failure of the bridge, so callers need to tell the two apart.
    """

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class Audiobookshelf:
    """Read only access to one Audiobookshelf server."""

    def __init__(self, base_url, token, timeout=30.0, session=None, sizes=None):
        self.sizes = sizes
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = session or requests.Session()
        self.session.headers.update({"Authorization": "Bearer {0}".format(token)})

    def _get(self, path, **kwargs):
        """The only call to Audiobookshelf. Read only by construction."""
        url = "{0}{1}".format(self.base_url, path)
        logger = get_logger()
        started = time.monotonic()
        try:
            response = self.session.get(url, timeout=self.timeout, **kwargs)
        except requests.RequestException as error:
            logger.error("cannot reach %s: %s", url, error)
            raise AudiobookshelfError("cannot reach {0}: {1}".format(url, error))
        logger.debug(
            "GET %s -> %s in %.0f ms", path, response.status_code,
            (time.monotonic() - started) * 1000.0,
        )
        if response.status_code >= 400:
            raise AudiobookshelfError(
                "{0} answered {1} for {2}".format(self.base_url, response.status_code, path),
                status=response.status_code,
            )
        return response

    def _patch(self, path, payload):
        """The only write to Audiobookshelf: reading progress, and nothing else."""
        if not path.startswith("/api/me/progress/"):
            raise ValueError("the bridge only writes reading progress")
        if payload.get("isFinished") is False:
            raise ValueError("never mark a book unfinished: it resets the audiobook position")
        url = "{0}{1}".format(self.base_url, path)
        logger = get_logger()
        started = time.monotonic()
        try:
            response = self.session.patch(url, json=payload, timeout=self.timeout)
        except requests.RequestException as error:
            logger.error("cannot reach %s: %s", url, error)
            raise AudiobookshelfError("cannot reach {0}: {1}".format(url, error))
        logger.debug(
            "PATCH %s -> %s in %.0f ms", path, response.status_code,
            (time.monotonic() - started) * 1000.0,
        )
        if response.status_code >= 400:
            raise AudiobookshelfError(
                "{0} answered {1} for {2}".format(self.base_url, response.status_code, path),
                status=response.status_code,
            )
        return response

    def ping(self):
        """Confirm the token works, and return how many libraries the server exposes."""
        payload = self._get("/api/libraries").json()
        return len(payload.get("libraries") or [])

    def libraries(self):
        payload = self._get("/api/libraries").json()
        return payload.get("libraries") or []

    def book_library_ids(self, only=None):
        """Library ids worth syncing: book libraries, or just the one that was asked for."""
        libraries = self.libraries()
        if only:
            known = {library.get("id") for library in libraries}
            if only not in known:
                raise AudiobookshelfError("library {0} is not on this server".format(only))
            return [only]
        return [
            library["id"]
            for library in libraries
            if library.get("mediaType", "book") == "book" and library.get("id")
        ]

    def books(self, library_id):
        """Every ebook in one library, newest change last."""
        payload = self._get(
            "/api/libraries/{0}/items".format(library_id),
            params={"limit": 0, "minified": 1},
        ).json()
        found = []
        for item in payload.get("results") or []:
            if item.get("isMissing"):
                continue
            media = item.get("media") or {}
            fmt = str(media.get("ebookFormat") or "").lower().lstrip(".")
            if fmt.split(".")[0] not in EBOOK_FORMATS:
                continue
            book = Book.from_item(item)
            if book.item_id:
                found.append((book, str(item.get("updatedAt") or "")))
        self._resolve_sizes(found)
        found = [book for book, _ in found]
        found.sort(key=lambda book: (book.modified, book.item_id))
        return found

    def _resolve_sizes(self, pairs):
        """Replace the listing's item size with the real ebook size, cached per revision.

        One request per book is unavoidable, so results are cached against the item's
        ``updatedAt`` and only unknown or changed books are fetched. A failed lookup leaves
        the listing figure alone rather than reporting zero.
        """
        if self.sizes is None:
            return
        pending = []
        for book, stamp in pairs:
            cached = self.sizes.get(book.item_id, stamp)
            if cached is not None:
                book.size = cached
                if self.sizes.is_kepub(book.item_id, stamp):
                    book.ebook_format = "kepub"
            else:
                pending.append((book, stamp))
        if not pending:
            return

        def fetch(entry):
            book, stamp = entry
            # The item itself names its ebook file and its size, so one read answers both.
            # Only when it carries no size does the one byte ranged read still ask.
            try:
                size, kepub = self.ebook_details(book.item_id)
            except AudiobookshelfError:
                size, kepub = 0, False
            if not size:
                try:
                    size = self.ebook_size(book.item_id)
                except AudiobookshelfError:
                    size = None
            return book, stamp, size, kepub

        workers = min(SIZE_LOOKUP_WORKERS, len(pending))
        failed = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for book, stamp, size, kepub in pool.map(fetch, pending):
                if kepub:
                    book.ebook_format = "kepub"
                if size:
                    book.size = size
                    self.sizes.remember(book.item_id, stamp, size, kepub=kepub)
                else:
                    failed += 1
        self.sizes.flush()
        # A book whose size could not be read keeps the whole item size from the listing. The
        # device does its storage arithmetic on that figure, so a silent miss here is worth a
        # line: it is one of the ways a download can end without a book appearing.
        if failed:
            get_logger().warning(
                "could not read the ebook size of %s of %s books, "
                "the listing figure is used for those",
                failed,
                len(pending),
            )

    def all_books(self, only=None):
        found = []
        for library_id in self.book_library_ids(only):
            found.extend(self.books(library_id))
        found.sort(key=lambda book: (book.modified, book.item_id))
        return found

    def collection_item_ids(self, collection_id):
        """The library item ids in one collection, read from ``/api/collections/{id}``.

        Audiobookshelf answers with the collection and its ``books``, each one an expanded
        library item carrying its ``id``. Only the ids are kept: the books themselves come from
        the library listing, so a collection changes which books are sent and nothing else.
        """
        payload = self._get("/api/collections/{0}".format(collection_id)).json() or {}
        return {str(entry.get("id")) for entry in payload.get("books") or [] if entry.get("id")}

    def ebook_size(self, item_id):
        """The true EPUB length, via a one byte ranged read.

        A library listing cannot answer this: ``media.ebookFile`` is absent from
        ``/api/libraries/{id}/items`` whether or not ``minified`` or ``expanded`` is set, so
        ``media.size`` -- the whole item, audio included -- is all it offers. Asking for the
        first byte returns ``Content-Range: bytes 0-0/<total>`` and transfers one byte.
        Still a GET, so the single door to Audiobookshelf holds.
        """
        response = self._get(
            "/api/items/{0}/ebook".format(item_id), headers={"Range": "bytes=0-0"}
        )
        content_range = response.headers.get("Content-Range") or ""
        total = content_range.rpartition("/")[2].strip()
        if total.isdigit():
            return int(total)
        length = response.headers.get("Content-Length")
        return int(length) if length and length.isdigit() else 0

    def ebook_details(self, item_id):
        """The ebook file's size and whether it is a kepub, read from the item itself.

        Audiobookshelf has no kepub format of its own: a ``.kepub.epub`` file is listed with
        ``ebookFormat`` ``epub``, so only the file name tells the two apart, and the library
        listing does not carry it. ``/api/items/{id}`` does, in ``media.ebookFile.metadata``.
        A kepub matters to the device: it is drawn by the reader's own engine, and its
        positions name the exact span the reader stopped at.
        """
        payload = self._get("/api/items/{0}".format(item_id)).json() or {}
        media = payload.get("media") if isinstance(payload, dict) else None
        metadata = ((media or {}).get("ebookFile") or {}).get("metadata") or {}
        name = str(metadata.get("filename") or metadata.get("path") or "").lower()
        size = metadata.get("size") or 0
        return int(size or 0), name.endswith(".kepub.epub")

    def ebook_stream(self, item_id):
        """The ebook file itself, streamed so a large book never lands in memory."""
        return self._get("/api/items/{0}/ebook".format(item_id), stream=True)

    def cover_stream(self, item_id, width=None):
        """One cover, at one of a small fixed set of widths.

        Two details of the server decide the shape of this call, both read in its source.
        It caches a rendered cover under the exact pair of dimensions it was asked for
        (``<item>_<width>x<height>``), and it renders by spawning ffmpeg
        (``scale=<width>:<height>``). So every distinct size that is asked for costs one
        process and one cache entry, and a size that is never repeated is never a cache hit.

        Height is therefore never sent. Passing width alone gives ``scale=<width>:-1``, which
        keeps the cover's own proportions instead of stretching it to the reader's frame, and
        it leaves one cache entry per width rather than one per pair. The caller is expected
        to round the reader's request to a few fixed widths; see ``kobo.cover_width``.
        """
        # The bridge serves covers on a route the device reads as image.jpg. Audiobookshelf
        # answers webp whenever the request accepts it, and an Accept of "*/*" counts, so the
        # format is asked for rather than left to content negotiation.
        params = {"format": "jpeg"}
        if width:
            params["width"] = width
        return self._get("/api/items/{0}/cover".format(item_id), params=params, stream=True)

    # -- reading progress ---------------------------------------------------------------------

    def media_progress(self):
        """Every progress entry of the token's user, keyed by library item id.

        One request for the whole library: ``/api/me/progress`` answers with the list the
        web player keeps. Podcast episodes carry an ``episodeId`` and are left out.
        """
        payload = self._get("/api/me/progress").json() or {}
        found = {}
        for entry in payload.get("mediaProgress") or []:
            if entry.get("episodeId") or not entry.get("libraryItemId"):
                continue
            found[str(entry["libraryItemId"])] = entry
        return found

    def update_ebook_progress(self, item_id, payload):
        """Write ebook progress for one item: ``ebookLocation``, ``ebookProgress``,
        ``isFinished`` (only ever true) and ``lastUpdate``. Anything else is dropped."""
        allowed = {"ebookLocation", "ebookProgress", "isFinished", "lastUpdate"}
        body = {key: value for key, value in payload.items() if key in allowed}
        if body.get("isFinished") is not True:
            body.pop("isFinished", None)
        return self._patch("/api/me/progress/{0}".format(item_id), body)

    def ebook_bytes(self, item_id, limit):
        """The whole ebook in memory, for reading its structure. Refuses past ``limit`` bytes."""
        response = self._get("/api/items/{0}/ebook".format(item_id), stream=True)
        chunks = []
        size = 0
        for chunk in response.iter_content(chunk_size=65536):
            size += len(chunk)
            if size > limit:
                response.close()
                raise AudiobookshelfError(
                    "ebook {0} is larger than {1} bytes, not read".format(item_id, limit)
                )
            chunks.append(chunk)
        return b"".join(chunks)

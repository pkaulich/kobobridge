"""Reading progress, kept in step between the eReader and Audiobookshelf.

Both directions go through the bridge's own reading state file, which remembers, per book,
what the eReader last said and what Audiobookshelf last held (the ``Abs`` snapshot):

* The eReader pushes a position: it is stored as before, then written to Audiobookshelf as
  ``ebookProgress``, an ``ebookLocation`` CFI and, when the eReader says so, ``isFinished``.
  The write carries its own ``lastUpdate`` stamp, so the bridge recognises it when it reads
  it back and never hands the eReader its own position as news.
* Audiobookshelf moved on (you read in its web reader or app): the next time the eReader
  asks, the bridge sees that the ebook fields differ from the snapshot and are newer than
  the eReader's last push, and answers with that position instead.

Only the ebook fields count. Listening to the audiobook of the same item changes
``currentTime`` and ``lastUpdate`` but not the ebook position, so it never moves the eReader.
"Not finished" is never written, because Audiobookshelf answers it by resetting the
audiobook position.
"""

import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone

from .abs import AudiobookshelfError
from .epub import Epub, EpubError, bookmark_to_cfi, cfi_to_bookmark
from .logs import get_logger

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# How long one read of every progress entry serves. A sync is a burst of requests.
REMOTE_CACHE_SECONDS = 30

# Ebooks are read whole to place a position, so a runaway file is refused.
EPUB_BYTE_LIMIT = 100 * 1024 * 1024

# Parsed books kept in memory, most recently used last.
EPUB_CACHE_SIZE = 8

# Two progress fractions closer than this are the same position.
PROGRESS_TOLERANCE = 0.0005

def kobo_time(moment):
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value):
    """A timestamp in the shape the eReader uses, tolerating fractions of a second."""
    if not value:
        return EPOCH
    text = str(value).strip().replace("Z", "+00:00")
    if "." in text:
        head, _, tail = text.partition(".")
        zone = ""
        for marker in ("+", "-"):
            if marker in tail:
                fraction, _, rest = tail.partition(marker)
                zone = marker + rest
                break
        text = head + zone
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return EPOCH
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def to_ms(moment):
    return int(round(moment.timestamp() * 1000))


def from_ms(value):
    try:
        return datetime.fromtimestamp(float(value) / 1000.0, tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return EPOCH


def _percent_fraction(value):
    """``42`` percent becomes ``0.42``; anything that is not a number becomes ``None``."""
    try:
        return min(1.0, max(0.0, float(value) / 100.0))
    except (TypeError, ValueError):
        return None


def _fraction(value):
    try:
        return min(1.0, max(0.0, float(value)))
    except (TypeError, ValueError):
        return None


class EpubCache:
    """Parsed ebooks, keyed by item and revision, fetched from Audiobookshelf on demand."""

    def __init__(self, client, size=EPUB_CACHE_SIZE, limit=EPUB_BYTE_LIMIT):
        self.client = client
        self.size = size
        self.limit = limit
        self._lock = threading.Lock()
        self._entries = OrderedDict()

    def get(self, book):
        key = (book.item_id, book.modified)
        with self._lock:
            if key in self._entries:
                self._entries.move_to_end(key)
                return self._entries[key]
        logger = get_logger()
        try:
            parsed = Epub(self.client.ebook_bytes(book.item_id, self.limit))
        except (AudiobookshelfError, EpubError) as error:
            logger.warning("cannot read the structure of %s (%s): %s", book.title, book.item_id, error)
            parsed = None
        with self._lock:
            self._entries[key] = parsed
            self._entries.move_to_end(key)
            while len(self._entries) > self.size:
                self._entries.popitem(last=False)
        return parsed


class ProgressSync:
    """Carries reading progress both ways. With ``enabled`` off it only keeps local state."""

    def __init__(self, client, states, enabled=True, mark_finished=True, epubs=None, clock=time.monotonic):
        self.client = client
        self.states = states
        self.enabled = enabled
        self.mark_finished = mark_finished
        self.epubs = epubs if epubs is not None else EpubCache(client)
        self._clock = clock
        self._lock = threading.Lock()
        self._remote = {}
        self._remote_at = None

    # -- what Audiobookshelf holds ------------------------------------------------------------

    def remote(self, force=False):
        """Every progress entry, read at most once per cache window."""
        if not self.enabled:
            return {}
        with self._lock:
            fresh = self._remote_at is not None and self._clock() - self._remote_at < REMOTE_CACHE_SECONDS
            if fresh and not force:
                return self._remote
        try:
            found = self.client.media_progress()
        except AudiobookshelfError as error:
            get_logger().warning("reading progress from Audiobookshelf failed: %s", error)
            with self._lock:
                return self._remote
        with self._lock:
            self._remote = found
            self._remote_at = self._clock()
            return self._remote

    def _remember_remote(self, item_id, snapshot):
        """Fold a write of ours into the cached remote, so it is not read back as news."""
        with self._lock:
            entry = dict(self._remote.get(item_id) or {"libraryItemId": item_id})
            entry.update(snapshot)
            self._remote[item_id] = entry

    # -- eReader to Audiobookshelf ------------------------------------------------------------

    def push(self, book, entry):
        """Write what the eReader just reported into Audiobookshelf.

        Returns the entry as stored. A failed write is marked and retried on the next sync,
        and never fails the eReader's request: its position is already safe in the file.
        """
        if not self.enabled:
            return entry
        bookmark = entry.get("CurrentBookmark") or {}
        status = (entry.get("StatusInfo") or {}).get("Status")
        previous = entry.get("Abs") or {}
        payload = {}
        progress = _percent_fraction(bookmark.get("ProgressPercent"))
        if progress is not None:
            payload["ebookProgress"] = progress
        finished = bool(self.mark_finished and status == "Finished")
        if finished:
            payload["isFinished"] = True
        if bookmark.get("Location") or "ProgressPercent" in bookmark:
            epub = self.epubs.get(book)
            location = bookmark_to_cfi(epub, bookmark) if epub is not None else None
            if location:
                payload["ebookLocation"] = location
            else:
                get_logger().info(
                    "no position inside %s could be worked out, progress only", book.title
                )
        if not payload:
            return entry

        stamp = to_ms(parse_time(entry.get("LastModified")))
        payload["lastUpdate"] = stamp
        logger = get_logger()
        try:
            self.client.update_ebook_progress(book.item_id, payload)
        except AudiobookshelfError as error:
            logger.warning("progress of %s not written to Audiobookshelf yet: %s", book.title, error)
            stored = dict(entry)
            stored["AbsPending"] = True
            self.states.put(book.uuid, stored)
            return stored

        snapshot = {
            "lastUpdate": stamp,
            "ebookLocation": payload.get("ebookLocation", previous.get("ebookLocation")),
            "ebookProgress": payload.get("ebookProgress", previous.get("ebookProgress")),
            "isFinished": bool(finished or previous.get("isFinished")),
        }
        stored = dict(entry)
        stored.pop("AbsPending", None)
        stored["Abs"] = snapshot
        self.states.put(book.uuid, stored)
        self._remember_remote(book.item_id, snapshot)
        logger.info(
            "progress of %s written to Audiobookshelf: %s%%%s",
            book.title,
            int(round((payload.get("ebookProgress") or 0) * 100)),
            ", finished" if finished else "",
        )
        return stored

    def retry_pending(self, books):
        """Write any position that could not be written before."""
        if not self.enabled:
            return
        for book in books:
            entry = self.states.get(book.uuid)
            if entry.get("AbsPending"):
                self.push(book, entry)

    # -- Audiobookshelf to eReader ------------------------------------------------------------

    def _remote_moved(self, entry, remote):
        """Whether Audiobookshelf holds an ebook position the eReader has not seen."""
        if not remote:
            return False
        location = remote.get("ebookLocation")
        progress = _fraction(remote.get("ebookProgress"))
        if not location and not progress:
            return False
        snapshot = entry.get("Abs") or {}
        same_location = (location or None) == (snapshot.get("ebookLocation") or None)
        known = _fraction(snapshot.get("ebookProgress"))
        same_progress = (
            progress is None and known is None
        ) or (
            progress is not None and known is not None and abs(progress - known) <= PROGRESS_TOLERANCE
        )
        if same_location and same_progress:
            return False
        stamp = remote.get("lastUpdate") or 0
        if stamp and stamp == snapshot.get("lastUpdate"):
            return False
        return from_ms(stamp) > parse_time(entry.get("LastModified"))

    def _adopt(self, book, entry, remote):
        """Take Audiobookshelf's position as the reading state the eReader is given."""
        when = kobo_time(from_ms(remote.get("lastUpdate")))
        progress = _fraction(remote.get("ebookProgress")) or 0.0
        bookmark = {"LastModified": when, "ProgressPercent": int(round(progress * 100))}
        location = remote.get("ebookLocation")
        if isinstance(location, str) and location.startswith("epubcfi("):
            epub = self.epubs.get(book)
            if epub is not None:
                bookmark.update(cfi_to_bookmark(epub, location, book.is_kepub))
        status_info = dict(entry.get("StatusInfo") or {})
        if remote.get("isFinished") and progress > 0:
            status = "Finished"
        elif progress > 0:
            status = "Reading"
        else:
            status = status_info.get("Status") or "ReadyToRead"
        status_info["Status"] = status
        status_info["LastModified"] = when
        if status in ("Reading", "Finished"):
            status_info["TimesStartedReading"] = max(1, int(status_info.get("TimesStartedReading") or 0))
        adopted = dict(entry)
        adopted.update(
            {
                "LastModified": when,
                "CurrentBookmark": bookmark,
                "StatusInfo": status_info,
                "Statistics": entry.get("Statistics") or {"LastModified": when},
                "Origin": "abs",
                "Abs": {
                    "lastUpdate": remote.get("lastUpdate"),
                    "ebookLocation": location,
                    "ebookProgress": remote.get("ebookProgress"),
                    "isFinished": bool(remote.get("isFinished")),
                },
            }
        )
        adopted.pop("AbsPending", None)
        self.states.put(book.uuid, adopted)
        get_logger().info(
            "progress of %s taken from Audiobookshelf: %s%%", book.title, bookmark["ProgressPercent"]
        )
        return adopted

    def current(self, book):
        """The reading state to give the eReader: its own, or a newer one from Audiobookshelf."""
        entry = self.states.get(book.uuid)
        if not self.enabled or entry.get("AbsPending"):
            return entry
        remote = self.remote().get(book.item_id)
        if self._remote_moved(entry, remote):
            return self._adopt(book, entry, remote)
        return entry

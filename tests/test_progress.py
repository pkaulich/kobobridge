"""Reading progress carried between the eReader and Audiobookshelf, both ways."""

import time

from kobobridge.abs import AudiobookshelfError, item_uuid
from kobobridge.app import create_app
from kobobridge.config import Config, ConfigError
from kobobridge.state import ReadingStateStore
from kobobridge.synctoken import HEADER as SYNC_HEADER

import pytest

from conftest import loads, make_epub

KEPUB_BOOKMARK = {
    "ProgressPercent": 42,
    "ContentSourceProgressPercent": 60,
    "Location": {"Value": "kobo.3.1", "Type": "KoboSpan", "Source": "OEBPS/text/ch2.xhtml"},
}


def state_url(kobo_url, item_id):
    return kobo_url("/v1/library/{0}/state".format(item_uuid(item_id)))


def push(client, kobo_url, item_id, state):
    return client.put(state_url(kobo_url, item_id), json={"ReadingStates": [state]})


def later_ms(seconds=60):
    return int((time.time() + seconds) * 1000)


@pytest.fixture
def books(upstream):
    upstream.ebooks["li_one"] = make_epub()
    upstream.ebooks["li_two"] = make_epub(kepub=True)
    return upstream


# ---------------------------------------------------------------------------
# eReader to Audiobookshelf
# ---------------------------------------------------------------------------


def test_a_kepub_position_is_written_with_the_span_it_reached(client, kobo_url, books):
    response = push(
        client, kobo_url, "li_two",
        {"CurrentBookmark": KEPUB_BOOKMARK, "StatusInfo": {"Status": "Reading"}},
    )
    assert loads(response)["RequestResult"] == "Success"
    item_id, payload = books.progress_writes[-1]
    assert item_id == "li_two"
    assert payload["ebookProgress"] == 0.42
    assert payload["ebookLocation"] == "epubcfi(/6/4!/4/2[sec2]/8[c2p3]/2[kobo.3.1]/1:0)"
    assert isinstance(payload["lastUpdate"], int)
    assert "isFinished" not in payload


def test_finishing_a_book_marks_it_finished(client, kobo_url, books):
    push(
        client, kobo_url, "li_one",
        {"CurrentBookmark": {"ProgressPercent": 100}, "StatusInfo": {"Status": "Finished"}},
    )
    assert books.progress_writes[-1][1]["isFinished"] is True


def test_marking_finished_can_be_switched_off(config, books, kobo_url):
    config.mark_finished = False
    client = create_app(config, client=books, reading_states=ReadingStateStore(path=None)).test_client()
    push(
        client, kobo_url, "li_one",
        {"CurrentBookmark": {"ProgressPercent": 100}, "StatusInfo": {"Status": "Finished"}},
    )
    assert "isFinished" not in books.progress_writes[-1][1]


def test_marking_a_book_unread_on_the_reader_never_unfinishes_it(client, kobo_url, books):
    push(
        client, kobo_url, "li_one",
        {"CurrentBookmark": {"ProgressPercent": 0}, "StatusInfo": {"Status": "ReadyToRead"}},
    )
    assert "isFinished" not in books.progress_writes[-1][1]


def test_a_book_whose_file_cannot_be_read_still_has_its_progress_written(client, kobo_url, upstream):
    push(client, kobo_url, "li_one", {"CurrentBookmark": {"ProgressPercent": 30}})
    payload = upstream.progress_writes[-1][1]
    assert payload["ebookProgress"] == 0.3
    assert "ebookLocation" not in payload


def test_a_push_of_statistics_alone_keeps_the_bookmark(client, kobo_url, books):
    push(client, kobo_url, "li_two", {"CurrentBookmark": KEPUB_BOOKMARK})
    push(client, kobo_url, "li_two", {"Statistics": {"SpentReadingMinutes": 12}})
    body = loads(client.get(state_url(kobo_url, "li_two")))[0]
    assert body["CurrentBookmark"]["ProgressPercent"] == 42
    assert body["Statistics"]["SpentReadingMinutes"] == 12


def test_statistics_alone_never_restamp_an_old_position(client, kobo_url, books):
    """Otherwise a stale bookmark could overwrite a position read further on another device."""
    push(client, kobo_url, "li_two", {"CurrentBookmark": KEPUB_BOOKMARK})
    writes = len(books.progress_writes)
    push(client, kobo_url, "li_two", {"Statistics": {"SpentReadingMinutes": 30}})
    push(client, kobo_url, "li_two", {"CurrentBookmark": dict(KEPUB_BOOKMARK)})
    assert len(books.progress_writes) == writes


def test_the_reader_confirming_a_position_it_was_given_is_not_written_back(client, kobo_url, books):
    books.progress["li_two"] = {
        "libraryItemId": "li_two",
        "ebookLocation": "epubcfi(/6/6!/4/2[sec3]/6[c3p2]/2[kobo.2.1]/1:0)",
        "ebookProgress": 0.71,
        "lastUpdate": later_ms(),
    }
    given = loads(client.get(state_url(kobo_url, "li_two")))[0]
    push(client, kobo_url, "li_two", {"CurrentBookmark": given["CurrentBookmark"]})
    assert books.progress_writes == []


def test_a_failed_write_is_kept_and_retried_on_the_next_sync(client, kobo_url, books, app):
    books.progress_fails_with = AudiobookshelfError("down", status=502)
    response = push(client, kobo_url, "li_two", {"CurrentBookmark": KEPUB_BOOKMARK})
    assert loads(response)["RequestResult"] == "Success", "the reader's request never fails for it"
    states = app.extensions["kobobridge"].reading_states
    assert states.get(item_uuid("li_two"))["AbsPending"] is True

    books.progress_fails_with = None
    client.get(kobo_url("/v1/library/sync"))
    assert books.progress_writes and books.progress_writes[-1][0] == "li_two"
    assert "AbsPending" not in states.get(item_uuid("li_two"))


# ---------------------------------------------------------------------------
# Audiobookshelf to eReader
# ---------------------------------------------------------------------------


def test_a_position_read_further_in_audiobookshelf_reaches_the_reader(client, kobo_url, books):
    books.progress["li_two"] = {
        "libraryItemId": "li_two",
        "ebookLocation": "epubcfi(/6/6!/4/2[sec3]/6[c3p2]/2[kobo.2.1]/1:0)",
        "ebookProgress": 0.71,
        "isFinished": False,
        "lastUpdate": later_ms(),
    }
    body = loads(client.get(state_url(kobo_url, "li_two")))[0]
    bookmark = body["CurrentBookmark"]
    assert bookmark["ProgressPercent"] == 71
    assert bookmark["Location"] == {
        "Source": "OEBPS/text/ch3.xhtml",
        "Value": "kobo.2.1",
        "Type": "KoboSpan",
    }
    assert body["StatusInfo"]["Status"] == "Reading"
    assert "Abs" not in body and "Origin" not in body, "bookkeeping never reaches the reader"


def test_the_reader_is_not_handed_its_own_position_back(client, kobo_url, books):
    sync = client.get(kobo_url("/v1/library/sync"))
    token = sync.headers[SYNC_HEADER]
    push(client, kobo_url, "li_two", {"CurrentBookmark": KEPUB_BOOKMARK})
    again = loads(client.get(kobo_url("/v1/library/sync"), headers={SYNC_HEADER: token}))
    assert not [entry for entry in again if "ChangedReadingState" in entry]
    body = loads(client.get(state_url(kobo_url, "li_two")))[0]
    assert body["CurrentBookmark"]["Location"]["Value"] == "kobo.3.1"


def test_listening_to_the_audiobook_does_not_move_the_reader(client, kobo_url, books):
    push(client, kobo_url, "li_two", {"CurrentBookmark": KEPUB_BOOKMARK})
    books.progress["li_two"].update({"currentTime": 1234.5, "lastUpdate": later_ms(300)})
    client.get(kobo_url("/v1/library/sync"))
    body = loads(client.get(state_url(kobo_url, "li_two")))[0]
    assert body["CurrentBookmark"]["ProgressPercent"] == 42


def test_an_older_position_in_audiobookshelf_does_not_override_the_reader(client, kobo_url, books):
    books.progress["li_two"] = {
        "libraryItemId": "li_two",
        "ebookLocation": "epubcfi(/6/2!/4/2[sec1]/4[c1p1]/2[kobo.1.1]/1:0)",
        "ebookProgress": 0.05,
        "lastUpdate": 1_000_000_000_000,
    }
    push(client, kobo_url, "li_two", {"CurrentBookmark": KEPUB_BOOKMARK})
    books.progress["li_two"] = {
        "libraryItemId": "li_two",
        "ebookLocation": "epubcfi(/6/2!/4/2[sec1]/4[c1p1]/2[kobo.1.1]/1:0)",
        "ebookProgress": 0.05,
        "lastUpdate": 1_000_000_000_000,
    }
    client.get(kobo_url("/v1/library/sync"))
    body = loads(client.get(state_url(kobo_url, "li_two")))[0]
    assert body["CurrentBookmark"]["ProgressPercent"] == 42


def test_a_sync_carries_a_position_moved_in_audiobookshelf_once(client, kobo_url, books):
    first = client.get(kobo_url("/v1/library/sync"))
    token = first.headers[SYNC_HEADER]
    books.progress["li_one"] = {
        "libraryItemId": "li_one",
        "ebookLocation": "epubcfi(/6/4!/4/2[sec2]/6[c2p2]/1:0)",
        "ebookProgress": 0.5,
        "lastUpdate": later_ms(),
    }
    second = client.get(kobo_url("/v1/library/sync"), headers={SYNC_HEADER: token})
    moved = [entry["ChangedReadingState"]["ReadingState"] for entry in loads(second) if "ChangedReadingState" in entry]
    assert len(moved) == 1
    assert moved[0]["EntitlementId"] == item_uuid("li_one")
    assert moved[0]["CurrentBookmark"]["ProgressPercent"] == 50
    assert moved[0]["CurrentBookmark"]["Location"]["Source"] == "OEBPS/text/ch2.xhtml"

    third = client.get(kobo_url("/v1/library/sync"), headers={SYNC_HEADER: second.headers[SYNC_HEADER]})
    assert not [entry for entry in loads(third) if "ChangedReadingState" in entry]


def test_a_book_finished_in_audiobookshelf_shows_as_finished(client, kobo_url, books):
    books.progress["li_one"] = {
        "libraryItemId": "li_one",
        "ebookProgress": 1.0,
        "isFinished": True,
        "lastUpdate": later_ms(),
    }
    body = loads(client.get(state_url(kobo_url, "li_one")))[0]
    assert body["StatusInfo"]["Status"] == "Finished"


def test_an_audiobook_finished_without_any_ebook_reading_leaves_the_reader_alone(client, kobo_url, books):
    books.progress["li_one"] = {"libraryItemId": "li_one", "isFinished": True, "currentTime": 900, "lastUpdate": later_ms()}
    body = loads(client.get(state_url(kobo_url, "li_one")))[0]
    assert body["StatusInfo"]["Status"] == "ReadyToRead"


# ---------------------------------------------------------------------------
# Switched off
# ---------------------------------------------------------------------------


def test_with_progress_sync_off_nothing_reaches_audiobookshelf(config, books, kobo_url):
    config.sync_progress = False
    client = create_app(config, client=books, reading_states=ReadingStateStore(path=None)).test_client()
    push(client, kobo_url, "li_two", {"CurrentBookmark": KEPUB_BOOKMARK})
    client.get(kobo_url("/v1/library/sync"))
    client.get(state_url(kobo_url, "li_two"))
    assert books.progress_writes == []
    assert books.progress_reads == 0
    assert books.ebook_reads == []


def test_progress_settings_are_read_from_the_environment():
    env = {"KOBOBRIDGE_ABS_URL": "http://abs.local", "KOBOBRIDGE_ABS_TOKEN": "abc"}
    assert Config.from_env(env).sync_progress is True
    assert Config.from_env(dict(env, KOBOBRIDGE_SYNC_PROGRESS="off")).sync_progress is False
    assert Config.from_env(dict(env, KOBOBRIDGE_MARK_FINISHED="no")).mark_finished is False
    with pytest.raises(ConfigError):
        Config.from_env(dict(env, KOBOBRIDGE_SYNC_PROGRESS="maybe"))

"""Translating a position between the eReader's terms and an EPUB CFI."""

import io
import zipfile

import pytest

from kobobridge.epub import Epub, EpubError, bookmark_to_cfi, cfi_to_bookmark

from conftest import make_epub


def test_the_spine_is_read_from_the_package():
    epub = Epub(make_epub(chapters=3))
    assert [item.path for item in epub.spine] == [
        "OEBPS/text/ch1.xhtml",
        "OEBPS/text/ch2.xhtml",
        "OEBPS/text/ch3.xhtml",
    ]
    assert epub.spine_step == 6


def test_a_chapter_is_found_however_the_reader_spells_it():
    epub = Epub(make_epub(chapters=3))
    assert epub.spine_index("OEBPS/text/ch2.xhtml") == 1
    assert epub.spine_index("/OEBPS/text/ch2.xhtml#frag") == 1
    assert epub.spine_index("text/ch2.xhtml") == 1
    assert epub.spine_index("ch3.xhtml") == 2
    assert epub.spine_index("OEBPS/text/missing.xhtml") is None


def test_a_kepub_position_becomes_a_cfi_ending_on_its_span():
    epub = Epub(make_epub(kepub=True))
    bookmark = {
        "ProgressPercent": 42,
        "Location": {"Value": "kobo.3.1", "Type": "KoboSpan", "Source": "OEBPS/text/ch2.xhtml"},
    }
    assert bookmark_to_cfi(epub, bookmark) == "epubcfi(/6/4!/4/2[sec2]/8[c2p3]/2[kobo.3.1]/1:0)"


def test_a_kepub_position_survives_the_round_trip():
    epub = Epub(make_epub(kepub=True))
    cfi = bookmark_to_cfi(
        epub, {"Location": {"Value": "kobo.4.1", "Type": "KoboSpan", "Source": "OEBPS/text/ch3.xhtml"}}
    )
    back = cfi_to_bookmark(epub, cfi, is_kepub=True)
    assert back["Location"] == {"Source": "OEBPS/text/ch3.xhtml", "Value": "kobo.4.1", "Type": "KoboSpan"}
    assert 60 <= back["ContentSourceProgressPercent"] <= 95


def test_a_plain_epub_is_placed_by_how_far_through_the_chapter():
    epub = Epub(make_epub(paragraphs=4))
    cfi = bookmark_to_cfi(
        epub, {"ContentSourceProgressPercent": 50, "Location": {"Source": "OEBPS/text/ch1.xhtml"}}
    )
    assert cfi.startswith("epubcfi(/6/2!/4/2[sec1]/")
    back = cfi_to_bookmark(epub, cfi, is_kepub=False)
    assert abs(back["ContentSourceProgressPercent"] - 50) <= 25
    assert "Value" not in back["Location"], "a plain epub has no kobo span to name"


def test_without_a_chapter_the_whole_book_percentage_is_used():
    epub = Epub(make_epub(chapters=4))
    cfi = bookmark_to_cfi(epub, {"ProgressPercent": 60})
    assert cfi.startswith("epubcfi(/6/6!"), "sixty percent of four even chapters is in the third"


def test_a_bookmark_that_already_is_a_cfi_is_passed_through():
    epub = Epub(make_epub())
    cfi = "epubcfi(/6/4!/4/2/6/1:3)"
    assert bookmark_to_cfi(epub, {"Location": {"Value": cfi, "Type": "CFI"}}) == cfi
    assert bookmark_to_cfi(epub, {"Location": {"Value": "/6/4!/4/2", "Type": "CFI"}}) == "epubcfi(/6/4!/4/2)"


def test_a_range_cfi_written_by_foliate_is_read_as_its_start():
    epub = Epub(make_epub(kepub=True))
    index, node = epub.resolve_cfi("epubcfi(/6/4!/4/2[sec2],/6[c2p2]/2/1:0,/8[c2p3]/2/1:12)")
    assert index == 1
    assert node.element_id == "kobo.2.1"


def test_a_cfi_whose_path_no_longer_fits_falls_back_to_its_ids():
    epub = Epub(make_epub())
    index, node = epub.resolve_cfi("epubcfi(/6/2!/4/40/2[c1p2]/1:0)")
    assert index == 0
    assert node.element_id == "c1p2"


def replace_chapter(data, path, markup):
    """A copy of an EPUB with one file swapped, without duplicate names in the archive."""
    source = zipfile.ZipFile(io.BytesIO(data))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for info in source.infolist():
            archive.writestr(info, markup if info.filename == path else source.read(info))
    return buffer.getvalue()


def test_markup_a_strict_parser_would_reject_is_still_read():
    data = replace_chapter(
        make_epub(chapters=1),
        "OEBPS/text/ch1.xhtml",
        "<html><head><title>x</title></head><body>"
        "<p id='a'>One&nbsp;two<br>three<p id='b'>four &amp; five</body></html>",
    )
    epub = Epub(data)
    document = epub.document(0)
    assert set(document.by_id) == {"a", "b"}
    assert document.length > 0


def test_something_that_is_not_an_epub_is_refused():
    with pytest.raises(EpubError):
        Epub(b"not a zip at all")

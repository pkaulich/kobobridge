"""Just enough EPUB to translate a reading position between the eReader and Audiobookshelf.

The two sides describe a position differently. The eReader names the chapter file it is in
(``Source``), and inside a kepub the ``koboSpan`` element it reached (``kobo.12.3``), plus how
far through that chapter it is. Audiobookshelf's web reader stores an EPUB CFI such as
``epubcfi(/6/14!/4/2[chap05]/10/1:0)``: the spine item, then a path of element steps through
that chapter's markup.

Both can be translated through one shared picture of the book: the spine from the package
document, and for each chapter a light tree of its elements with their ids and how much text
comes before each one. That picture is built here from the ebook file itself, with nothing
but the standard library.

When Audiobookshelf resumes a book it first tries the element ids named in the CFI, deepest
first, then the CFI path, then the saved percentage. So every CFI written here names the ids
of the elements on its path, which for a kepub ends on the very span the reader stopped at.
"""

import io
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser
from typing import List, Optional
from urllib.parse import unquote

# Elements that never hold children, so a start tag without a matching end tag is complete.
VOID_ELEMENTS = frozenset(
    (
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
        "param", "source", "track", "wbr",
    )
)

# Text in these is not part of what is read, so it does not move a position.
SILENT_ELEMENTS = frozenset(("head", "script", "style", "title"))

KOBO_SPAN = re.compile(r"^kobo\.\d+\.\d+$")

_CFI = re.compile(r"^\s*epubcfi\((.*)\)\s*$")
_STEP = re.compile(r"/(\d+)(?:\[((?:[^\]^]|\^.)*)\])?")


class EpubError(ValueError):
    """The file is not an EPUB this module can read."""


def _local(tag):
    """``{http://www.idpf.org/2007/opf}spine`` becomes ``spine``."""
    return str(tag).rsplit("}", 1)[-1]


def _escape_assertion(value):
    """CFI assertions escape their special characters with a caret."""
    return re.sub(r"([\^\[\](),;=])", r"^\1", value)


def _unescape_assertion(value):
    return re.sub(r"\^(.)", r"\1", value)


class Node:
    """One element of a chapter, with where its text starts and ends."""

    __slots__ = ("tag", "element_id", "parent", "children", "start", "end", "order")

    def __init__(self, tag, element_id, parent, start, order):
        self.tag = tag
        self.element_id = element_id
        self.parent = parent
        self.children = []
        self.start = start
        self.end = start
        self.order = order

    def path(self):
        """The CFI steps from the document element down to this node."""
        steps = []
        node = self
        while node.parent is not None and node.parent.parent is not None:
            position = node.parent.children.index(node)
            steps.append((2 * (position + 1), node.element_id))
            node = node.parent
        steps.reverse()
        return steps


class _TreeBuilder(HTMLParser):
    """Builds the element tree of one chapter, forgiving of markup a strict parser rejects."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        # A synthetic document node above the root element, so the root has a parent.
        self.document = Node("#document", None, None, 0, -1)
        self.stack = [self.document]
        self.length = 0
        self.nodes = []
        self.silent = 0

    def _open(self, tag, attrs):
        element_id = None
        for name, value in attrs:
            if name == "id" and value:
                element_id = value
                break
        parent = self.stack[-1]
        node = Node(tag, element_id, parent, self.length, len(self.nodes))
        parent.children.append(node)
        self.nodes.append(node)
        return node

    def handle_starttag(self, tag, attrs):
        node = self._open(tag, attrs)
        if tag in VOID_ELEMENTS:
            return
        self.stack.append(node)
        if tag in SILENT_ELEMENTS:
            self.silent += 1

    def handle_startendtag(self, tag, attrs):
        self._open(tag, attrs)

    def handle_endtag(self, tag):
        for depth in range(len(self.stack) - 1, 0, -1):
            if self.stack[depth].tag == tag:
                while len(self.stack) > depth:
                    closed = self.stack.pop()
                    closed.end = self.length
                    if closed.tag in SILENT_ELEMENTS:
                        self.silent = max(0, self.silent - 1)
                return

    def handle_data(self, data):
        if not self.silent:
            self.length += len(data)

    def finish(self):
        self.close()
        while len(self.stack) > 1:
            self.stack.pop().end = self.length
        self.document.end = self.length


class Document:
    """One chapter of the book."""

    def __init__(self, path, markup):
        self.path = path
        builder = _TreeBuilder()
        builder.feed(markup)
        builder.finish()
        self.length = builder.length
        self.nodes = builder.nodes
        roots = builder.document.children
        # The document element, normally <html>. Steps in a CFI count from its children.
        self.root = roots[0] if roots else builder.document
        self.by_id = {}
        for node in self.nodes:
            if node.element_id and node.element_id not in self.by_id:
                self.by_id[node.element_id] = node

    def body(self):
        for child in self.root.children:
            if child.tag == "body":
                return child
        return self.root

    def node_at(self, offset):
        """The deepest element whose text spans ``offset`` characters into the chapter."""
        node = self.body()
        while True:
            inside = [
                child for child in node.children if child.start <= offset < child.end
            ]
            if not inside:
                return node
            node = inside[0]

    def fraction_of(self, node):
        if not self.length:
            return 0.0
        return min(1.0, max(0.0, node.start / float(self.length)))

    def kobo_span_from(self, node):
        """The first kobo span at or after ``node``, else the last one before it."""
        for candidate in self.nodes[max(node.order, 0):]:
            if candidate.element_id and KOBO_SPAN.match(candidate.element_id):
                return candidate
        for candidate in reversed(self.nodes[: max(node.order, 0)]):
            if candidate.element_id and KOBO_SPAN.match(candidate.element_id):
                return candidate
        return None


class SpineItem:
    __slots__ = ("path", "itemref_id")

    def __init__(self, path, itemref_id):
        self.path = path
        self.itemref_id = itemref_id


def _normalise(href):
    """A path inside the archive, as the eReader or a manifest might spell it."""
    href = unquote(str(href or "")).split("#", 1)[0].strip().replace("\\", "/")
    href = href.lstrip("/")
    return posixpath.normpath(href) if href else ""


class Epub:
    """The spine of one EPUB, with its chapters parsed on demand."""

    def __init__(self, data):
        try:
            self._zip = zipfile.ZipFile(io.BytesIO(data))
            container = ET.fromstring(self._zip.read("META-INF/container.xml"))
        except (zipfile.BadZipFile, KeyError, ET.ParseError) as error:
            raise EpubError("not a readable epub: {0}".format(error))
        rootfile = None
        for element in container.iter():
            if _local(element.tag) == "rootfile" and element.get("full-path"):
                rootfile = element.get("full-path")
                break
        if not rootfile:
            raise EpubError("the container names no package document")
        self.opf_path = _normalise(rootfile)
        opf_dir = posixpath.dirname(self.opf_path)
        try:
            package = ET.fromstring(self._zip.read(self.opf_path))
        except (KeyError, ET.ParseError) as error:
            raise EpubError("the package document cannot be read: {0}".format(error))

        children = list(package)
        spine = None
        self.spine_step = 6
        for position, child in enumerate(children):
            if _local(child.tag) == "spine":
                spine = child
                self.spine_step = 2 * (position + 1)
                break
        if spine is None:
            raise EpubError("the package document has no spine")

        manifest = {}
        for child in children:
            if _local(child.tag) == "manifest":
                for item in child:
                    if _local(item.tag) == "item" and item.get("id") and item.get("href"):
                        manifest[item.get("id")] = _normalise(
                            posixpath.join(opf_dir, unquote(item.get("href")))
                        )
        self.spine: List[SpineItem] = []
        for itemref in spine:
            if _local(itemref.tag) != "itemref":
                continue
            self.spine.append(
                SpineItem(manifest.get(itemref.get("idref"), ""), itemref.get("id"))
            )
        self._documents = {}

    # -- chapters ---------------------------------------------------------------------------

    def spine_index(self, source):
        """Which spine item the eReader means by ``source``, or ``None``."""
        wanted = _normalise(source)
        if not wanted:
            return None
        for index, item in enumerate(self.spine):
            if item.path == wanted:
                return index
        # The eReader may name the file relative to the package, or with a prefix of its own.
        matches = [
            index
            for index, item in enumerate(self.spine)
            if item.path
            and (item.path.endswith("/" + wanted) or wanted.endswith("/" + item.path))
        ]
        if len(matches) == 1:
            return matches[0]
        base = posixpath.basename(wanted)
        matches = [
            index
            for index, item in enumerate(self.spine)
            if posixpath.basename(item.path) == base
        ]
        return matches[0] if len(matches) == 1 else None

    def document(self, index) -> Optional[Document]:
        if index is None or not 0 <= index < len(self.spine):
            return None
        if index not in self._documents:
            path = self.spine[index].path
            try:
                raw = self._zip.read(path)
            except KeyError:
                self._documents[index] = None
            else:
                self._documents[index] = Document(path, raw.decode("utf-8", "replace"))
        return self._documents[index]

    def locate_fraction(self, fraction):
        """The chapter and element ``fraction`` of the way through the whole book."""
        lengths = []
        for index in range(len(self.spine)):
            document = self.document(index)
            lengths.append(document.length if document else 0)
        total = sum(lengths)
        if not total:
            return None, None
        target = min(max(fraction, 0.0), 1.0) * total
        for index, length in enumerate(lengths):
            if length and target < length:
                document = self.document(index)
                return index, document.node_at(target)
            target -= length
        last = max(index for index, length in enumerate(lengths) if length)
        document = self.document(last)
        return last, document.node_at(max(document.length - 1, 0))

    # -- CFI --------------------------------------------------------------------------------

    def cfi(self, index, node):
        """An EPUB CFI for the start of ``node`` in spine item ``index``."""
        item = self.spine[index]
        spine_part = "/{0}/{1}".format(self.spine_step, 2 * (index + 1))
        if item.itemref_id:
            spine_part += "[{0}]".format(_escape_assertion(item.itemref_id))
        steps = node.path() if node is not None else []
        content = "".join(
            "/{0}[{1}]".format(step, _escape_assertion(element_id))
            if element_id
            else "/{0}".format(step)
            for step, element_id in steps
        )
        return "epubcfi({0}!{1}/1:0)".format(spine_part, content)

    def resolve_cfi(self, cfi):
        """Turn a CFI back into ``(spine index, node)``, or ``(None, None)``.

        A range CFI (``parent,start,end``) is read as its start. When the element steps walk
        off the edge of the markup, the deepest element id the CFI names is used instead,
        which is also what Audiobookshelf's own reader falls back to.
        """
        match = _CFI.match(str(cfi or ""))
        if not match:
            return None, None
        inner = match.group(1)
        if "," in inner:
            parts = inner.split(",")
            inner = parts[0] + (parts[1] if len(parts) > 1 else "")
        package_part, _, content_part = inner.partition("!")
        package_steps = _STEP.findall(package_part)
        if len(package_steps) < 2:
            return None, None
        index = int(package_steps[1][0]) // 2 - 1
        document = self.document(index)
        if document is None:
            return None, None

        content = re.split(r"[:~@]", content_part, maxsplit=1)[0]
        steps = [(int(number), _unescape_assertion(assertion)) for number, assertion in _STEP.findall(content)]
        node = document.root
        walked = True
        for number, _assertion in steps:
            if number % 2:
                break
            position = number // 2 - 1
            if 0 <= position < len(node.children):
                node = node.children[position]
            else:
                walked = False
                break
        if not walked:
            for _number, assertion in reversed(steps):
                if assertion and assertion in document.by_id:
                    node = document.by_id[assertion]
                    break
        return index, node


# ---------------------------------------------------------------------------
# Translations
# ---------------------------------------------------------------------------


def _percent(value):
    try:
        return min(100.0, max(0.0, float(value)))
    except (TypeError, ValueError):
        return None


def bookmark_to_cfi(epub, bookmark):
    """The CFI for where an eReader bookmark points, or ``None`` if it cannot be placed."""
    bookmark = bookmark or {}
    location = bookmark.get("Location") or {}
    value = str(location.get("Value") or "")
    kind = str(location.get("Type") or "").lower()
    if value.startswith("epubcfi("):
        return value
    if kind == "cfi" and value.startswith("/"):
        return "epubcfi({0})".format(value)

    index = epub.spine_index(location.get("Source"))
    if index is not None:
        document = epub.document(index)
        if document is not None:
            node = document.by_id.get(value) if value else None
            if node is None:
                within = _percent(bookmark.get("ContentSourceProgressPercent"))
                node = (
                    document.node_at(within / 100.0 * document.length)
                    if within is not None
                    else document.body()
                )
            return epub.cfi(index, node)

    overall = _percent(bookmark.get("ProgressPercent"))
    if overall is None:
        return None
    index, node = epub.locate_fraction(overall / 100.0)
    if index is None:
        return None
    return epub.cfi(index, node)


def cfi_to_bookmark(epub, cfi, is_kepub):
    """The parts of an eReader bookmark a CFI can fill in, or ``{}``.

    A kepub position is named by its kobo span, which is how the eReader finds its place in
    a kepub. For a plain EPUB only the chapter and how far through it are given.
    """
    index, node = epub.resolve_cfi(cfi)
    if index is None or node is None:
        return {}
    document = epub.document(index)
    found = {
        "ContentSourceProgressPercent": int(round(document.fraction_of(node) * 100)),
    }
    location = {"Source": document.path}
    if is_kepub:
        span = document.kobo_span_from(node)
        if span is not None:
            location["Value"] = span.element_id
            location["Type"] = "KoboSpan"
    found["Location"] = location
    return found

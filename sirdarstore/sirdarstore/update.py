"""SPARQL Update, the forms the service takes, turned into steps that yield
quads to remove and quads to add.

The service applies every write as a set of removed and added quads: that is
what the journal records and what the inference reads. So an update is not
handed to the store as text. Each operation becomes a `Step`:

    INSERT DATA { ... }                          quads from the text
    DELETE DATA { ... }                          quads from the text
    DELETE WHERE { ... }                         one CONSTRUCT per graph block
    [WITH <g>] DELETE {..} INSERT {..} [USING ..] WHERE {..}
                                                 one CONSTRUCT per template graph block
    CLEAR | DROP [SILENT] GRAPH <g> | DEFAULT    every quad of the graph

LOAD, CREATE, COPY, MOVE, ADD, CLEAR ALL/NAMED and a variable as a template's
graph are refused with `UpdateRefused`.
"""

from __future__ import annotations

import functools
import re
import secrets
import string
import urllib.parse
from dataclasses import dataclass, field
from typing import Optional

import pyoxigraph as ox


class UpdateRefused(ValueError):
    """The update is a form the service does not take, or cannot be read."""


_TOKEN = re.compile(
    r'''(?P<comment>\#[^\n\r]*)
      |(?P<string>"""(?:[^"\\]|\\.|"(?!""))*"""|\'\'\'(?:[^'\\]|\\.|'(?!''))*\'\'\'
                 |"(?:[^"\\\n\r]|\\.)*"|'(?:[^'\\\n\r]|\\.)*')
      |(?P<iri><(?:[^<>"{}|^`\\\x00-\x20]|\\u[0-9A-Fa-f]{4}|\\U[0-9A-Fa-f]{8})*>)
      |(?P<brace>[{}])
      |(?P<semi>;)
      |(?P<word>[A-Za-z_?$][\w\-]*(?::(?:[\w\-.%]|\\.)*)?|:(?:[\w\-.%]|\\.)*)
      |(?P<space>\s+)
      |(?P<other>.)''',
    re.VERBOSE | re.DOTALL,
)


@dataclass
class Token:
    kind: str
    text: str
    start: int
    end: int


_SERVICE = re.compile("service", re.IGNORECASE)
REMEMBERED = 20_000  # the longest query, in characters, that the answer is kept for


def uses_service(query: str) -> bool:
    """Whether a query may call another server with SERVICE. Oxigraph's own parser is asked: the word
    is replaced by a random one wherever it stands. In a name, a string or a comment that changes
    nothing for the parser; in the place of the keyword the query can no longer be read. A query that
    holds the word and cannot be read in the first place is taken for one that uses it."""
    if not _SERVICE.search(query):
        return False
    return _asked(query) if len(query) <= REMEMBERED else _ask(query)


def _ask(query: str) -> bool:
    words: dict[str, str] = {}

    def other(match: re.Match) -> str:  # one word for each spelling: ?service and ?Service are two variables
        return words.setdefault(match.group(), "".join(secrets.choice(string.ascii_lowercase) for _ in range(8)))

    probe = _SERVICE.sub(other, query)
    try:
        ox.Store().query(probe)
    except SyntaxError:
        return True
    except (RuntimeError, ValueError, OSError):  # it was read, and holds no call
        return False
    return False


# The parser can take as long as the query itself, so the answers for the last queries are kept.
_asked = functools.lru_cache(maxsize=256)(_ask)


def names_dataset(text: str) -> bool:
    """Whether a query names its own dataset with FROM."""
    return any(tok.kind == "word" and tok.text.upper() == "FROM" for tok in tokens(text))


def _closed(text: str) -> str:
    """Triples text that ends with its dot, also when it ends in a comment."""
    toks = tokens(text)
    if not toks:
        return ""
    return text + ("\n" if toks[-1].text.endswith(".") else "\n.")


class FreshBlankNodes:
    """Gives the blank node labels of one request nodes of their own: `_:b` in two requests is two nodes."""

    def __init__(self) -> None:
        self._nodes: dict = {}

    def __call__(self, term):
        if isinstance(term, ox.BlankNode):
            return self._nodes.setdefault(term, ox.BlankNode())
        return term

    def triple(self, t: ox.Triple) -> ox.Triple:
        return ox.Triple(self(t.subject), t.predicate, self(t.object))


_ABSOLUTE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:")


def tokens(text: str) -> list[Token]:
    """The significant tokens of `text` (no comments, no white space)."""
    out = []
    for m in _TOKEN.finditer(text):
        kind = m.lastgroup
        if kind not in ("comment", "space"):
            out.append(Token(kind, m.group(), m.start(), m.end()))
    return out


@dataclass
class Segment:
    """Triples text of one graph inside a quad block; `graph` None is the default graph."""
    graph: Optional[str]
    text: str


@dataclass
class Step:
    kind: str  # "data" | "modify" | "clear"
    prologue: str = ""
    delete: list[Segment] = field(default_factory=list)
    insert: list[Segment] = field(default_factory=list)
    where: str = ""  # the group graph pattern, braces included
    with_graph: Optional[str] = None
    using: list[str] = field(default_factory=list)
    using_named: list[str] = field(default_factory=list)
    clear_graph: Optional[str] = None  # for "clear"; None is the default graph


# Functions that give a new value each time the WHERE is run.
_NEW_EACH_TIME = {"UUID", "STRUUID", "RAND", "NOW", "BNODE"}


def _check_new_values(step: Step) -> None:
    """The WHERE is run once for each graph block of the templates. Refuses what would then give the
    blocks different values without a word: a new IRI, say, that one graph links to and no graph holds."""
    called = _NEW_EACH_TIME & {tok.text.upper() for tok in tokens(step.where) if tok.kind == "word"}
    if len(step.insert) < 2 and not (len(step.delete) + len(step.insert) > 1 and "RAND" in called):
        return
    if called:
        raise UpdateRefused(f"{' and '.join(sorted(called))} would not give the same value in every part of this "
                            "update. Put the value itself in the update, or write one graph at a time.")


class _Cursor:
    def __init__(self, text: str):
        self.text = text
        self.toks = tokens(text)
        self.i = 0

    def peek(self) -> Optional[Token]:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def word(self) -> str:
        tok = self.peek()
        return tok.text.upper() if tok and tok.kind == "word" else ""

    def take(self) -> Token:
        tok = self.peek()
        if tok is None:
            raise UpdateRefused("The update ends where more was expected.")
        self.i += 1
        return tok

    def take_word(self, *expected: str) -> str:
        word = self.word()
        if word not in expected:
            found = self.peek().text if self.peek() else "the end"
            raise UpdateRefused(f"Expected {' or '.join(expected)}, found {found}.")
        self.i += 1
        return word

    def group(self) -> tuple[str, int, int]:
        """The inner text of the brace group that starts here, and its token span."""
        tok = self.take()
        if tok.text != "{":
            raise UpdateRefused(f"Expected {{, found {tok.text}.")
        depth, first = 1, self.i
        while depth:
            inner = self.take()
            if inner.kind == "brace":
                depth += 1 if inner.text == "{" else -1
        return self.text[tok.end:self.toks[self.i - 1].start], first, self.i - 1


class _Prologue:
    def __init__(self) -> None:
        self.text = ""
        self.prefixes: dict[str, str] = {}
        self.base: Optional[str] = None

    def read(self, cur: _Cursor) -> None:
        while cur.word() in ("PREFIX", "BASE"):
            if cur.take_word("PREFIX", "BASE") == "PREFIX":
                name, iri = cur.take(), cur.take()
                if iri.kind != "iri" or not name.text.endswith(":"):
                    raise UpdateRefused("A PREFIX declaration could not be read.")
                self.prefixes[name.text[:-1]] = iri.text[1:-1]
                self.text += f"PREFIX {name.text} {iri.text}\n"
            else:
                iri = cur.take()
                if iri.kind != "iri":
                    raise UpdateRefused("A BASE declaration could not be read.")
                self.base = iri.text[1:-1]
                self.text += f"BASE {iri.text}\n"

    def resolve(self, tok: Token) -> str:
        """The IRI a graph name token stands for."""
        if tok.kind == "iri":
            iri = tok.text[1:-1]
        elif tok.kind == "word" and ":" in tok.text:
            prefix, local = tok.text.rstrip(".").split(":", 1)
            if prefix not in self.prefixes:
                raise UpdateRefused(f"The prefix {prefix}: is not declared.")
            iri = self.prefixes[prefix] + local
        else:
            raise UpdateRefused(f"A graph must be named with an IRI, found {tok.text}.")
        if not _ABSOLUTE.match(iri) and self.base is not None:
            iri = urllib.parse.urljoin(self.base, iri)
        try:
            return ox.NamedNode(iri).value
        except ValueError:
            raise UpdateRefused(f"The graph name {tok.text} is not an IRI.") from None


def _segments(inner: str, prologue: _Prologue) -> list[Segment]:
    """Splits the inside of a quad block into its default-graph triples and its GRAPH blocks."""
    cur = _Cursor(inner)
    out: list[Segment] = []
    plain_start = 0
    plain: list[str] = []
    while cur.peek() is not None:
        tok = cur.peek()
        if tok.kind == "word" and tok.text.upper() == "GRAPH":
            plain.append(inner[plain_start:tok.start])
            cur.take()
            name = cur.take()
            if name.kind == "word" and name.text[0] in "?$":
                raise UpdateRefused("A variable as the graph of a template is not supported.")
            graph = prologue.resolve(name)
            body, _, _ = cur.group()
            out.append(Segment(graph, body))
            plain_start = cur.toks[cur.i - 1].end
        elif tok.kind == "brace":
            raise UpdateRefused("A nested group in a template or in data is not supported.")
        else:
            cur.take()
    plain.append(inner[plain_start:])
    # Each part ends with its dot and a new line, so that neither a comment nor a missing dot
    # before a GRAPH block reaches into the next part.
    text = "".join(_closed(part) for part in plain)
    if any(tok.text != "." for tok in tokens(text)):
        out.insert(0, Segment(None, text))
    return out


def parse(text: str) -> list[Step]:
    """The steps of an update request, in order."""
    cur = _Cursor(text)
    prologue = _Prologue()
    steps: list[Step] = []
    while True:
        prologue.read(cur)
        if cur.peek() is None:
            break
        word = cur.word()
        if word in ("INSERT", "DELETE") and cur.i + 1 < len(cur.toks) and cur.toks[cur.i + 1].text.upper() == "DATA":
            cur.take(), cur.take()
            inner, _, _ = cur.group()
            segs = _segments(inner, prologue)
            steps.append(Step("data", prologue.text, delete=segs if word == "DELETE" else [],
                              insert=segs if word == "INSERT" else []))
        elif word == "DELETE" and cur.i + 1 < len(cur.toks) and cur.toks[cur.i + 1].text.upper() == "WHERE":
            cur.take(), cur.take()
            inner, _, _ = cur.group()
            steps.append(Step("modify", prologue.text, delete=_segments(inner, prologue), where="{" + inner + "\n}"))
        elif word in ("WITH", "DELETE", "INSERT"):
            step = Step("modify", prologue.text)
            if word == "WITH":
                cur.take()
                step.with_graph = prologue.resolve(cur.take())
            if cur.word() == "DELETE":
                cur.take()
                step.delete = _segments(cur.group()[0], prologue)
            if cur.word() == "INSERT":
                cur.take()
                step.insert = _segments(cur.group()[0], prologue)
            if not step.delete and not step.insert and cur.word() != "WHERE":
                raise UpdateRefused("Expected DELETE or INSERT.")
            while cur.word() == "USING":
                cur.take()
                if cur.word() == "NAMED":
                    cur.take()
                    step.using_named.append(prologue.resolve(cur.take()))
                else:
                    step.using.append(prologue.resolve(cur.take()))
            cur.take_word("WHERE")
            step.where = "{" + cur.group()[0] + "\n}"
            _check_new_values(step)
            steps.append(step)
        elif word in ("CLEAR", "DROP"):
            cur.take()
            if cur.word() == "SILENT":
                cur.take()
            target = cur.take_word("GRAPH", "DEFAULT", "ALL", "NAMED")
            if target in ("ALL", "NAMED"):
                raise UpdateRefused(f"{word} {target} is not supported; name the graph.")
            steps.append(Step("clear", clear_graph=prologue.resolve(cur.take()) if target == "GRAPH" else None))
        else:
            found = cur.peek().text
            raise UpdateRefused(f"The update form that starts with {found} is not supported.")
        if cur.peek() is None:
            break
        if cur.take().kind != "semi":
            raise UpdateRefused("Operations must be separated by a semicolon.")
    if not steps:
        raise UpdateRefused("The update holds no operation.")
    return steps


def _graph_name(graph: Optional[str]):
    return ox.NamedNode(graph) if graph is not None else ox.DefaultGraph()


def data_quads(prologue: str, segments: list[Segment], fresh: Optional[FreshBlankNodes] = None) -> list[ox.Quad]:
    """The quads a DATA block states."""
    fresh = fresh or FreshBlankNodes()
    out: list[ox.Quad] = []
    for seg in segments:
        body = _closed(seg.text)
        if not body:
            continue
        try:
            triples = list(ox.parse(prologue + body, format=ox.RdfFormat.TURTLE))
        except SyntaxError as exc:
            raise UpdateRefused(f"The data could not be read: {exc}") from None
        graph = _graph_name(seg.graph)
        out.extend(ox.Quad(fresh(t.subject), t.predicate, fresh(t.object), graph) for t in triples)
    return out


def _template_query(step: Step, seg: Segment) -> str:
    return f"{step.prologue}CONSTRUCT {{ {seg.text}\n}} WHERE {step.where}"


def calls_service(step: Step) -> bool:
    """Whether a query that the step is run as may call another server. Data is not run as one."""
    return step.kind == "modify" and any(uses_service(_template_query(step, seg)) for seg in step.delete + step.insert)


def template_quads(store: ox.Store, step: Step, segments: list[Segment]) -> list[ox.Quad]:
    """The quads a template gives for the solutions of the step's WHERE, on the store as it is."""
    out: list[ox.Quad] = []
    options: dict = {}
    if step.using or step.with_graph is not None:
        options["default_graph"] = [ox.NamedNode(g) for g in (step.using or [step.with_graph])]
    if step.using or step.using_named:  # with USING and no USING NAMED there are no named graphs
        options["named_graphs"] = [ox.NamedNode(g) for g in step.using_named]
    for seg in segments:
        graph = _graph_name(seg.graph if seg.graph is not None else step.with_graph)
        try:
            triples = list(store.query(_template_query(step, seg), **options))
        except SyntaxError as exc:
            raise UpdateRefused(f"The update could not be read: {exc}") from None
        except (RuntimeError, OSError) as exc:
            raise UpdateRefused(f"The update could not be run: {exc}") from None
        out.extend(ox.Quad(t.subject, t.predicate, t.object, graph) for t in triples)
    return out

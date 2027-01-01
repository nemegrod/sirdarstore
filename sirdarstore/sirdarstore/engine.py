"""The store behind the service: one in-memory pyoxigraph store, kept on disk
as a snapshot and a journal, with derived graphs kept up to date.

Writes. Every write is applied as quads removed and quads added, one write at
a time. The journal records exactly those quads, the derived ones included,
so a restart replays facts and derives nothing.

Inference. The schema graphs share one derived graph, which holds what the
rules of reasoner.py give from the schema alone. A data graph that the
configuration names gets a derived graph of its own (`<graph><suffix>`), which
holds what the rules give when the graph is read with the schema graphs and
the schema's derived graph, never with another data graph, and never a
statement that one of those graphs already holds. A write to a data graph
derives again only for the subjects it touches and those whose derivation
reads them; a write to a schema graph, a change of what the rules read from
the schema, a blank node in the change or too many subjects derive the whole
graph again.

Reads. A query reads the store as it was when it was started, and it is
started when no write is half applied (gate.py): a read sees a write whole,
its statements with what follows from them. The exception is a write that
makes a whole graph be derived again. That is built in a graph beside the
derived graph, which takes time, so reads go on meanwhile and see the written
statements before what follows from them; what differs is then written in one
step, so a reader sees the old derived graph or the new one and nothing in
between.

Age. Oxigraph's store in memory keeps what was removed from it, and walks past
it in every later read. When as many statements have gone as there are left,
the write that reached that point copies the live ones to a new store.
"""

from __future__ import annotations

import contextlib
import fcntl
import itertools
import json
import logging
import os
import threading
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

import pyoxigraph as ox

from . import update as upd
from . import reasoner
from .gate import Gate
from .reasoner import Links, Reasoning, Rule

logger = logging.getLogger("sirdarstore")

SNAPSHOT = "snapshot.nq"
META = "snapshot.json"
JOURNAL = "journal.jsonl"
LOCK = "LOCK"
SCHEMA = ""  # stands for the schema graphs where a data graph is named
NO_SERVICE = "SERVICE is switched off in this store, or the query, which holds the word, could not be read."
BUILDING = "/building"  # a derived graph is built in <derived graph>/building before it is swapped in
FEW, MANY = 5_000, 20_000  # the bounds of the limit that the store sets itself, see `Settings.focus_limit`
SLICE = 100  # the rows a search walks before the other one has its turn
WORN = 20_000  # fewer removed statements than this are never worth a new store, see `Engine._renew`
COPIED = 500  # the statements copied at a time: reads go on between two lots


class StoreError(RuntimeError):
    """The store cannot start or cannot save a write."""


class WriteRefused(ValueError):
    """The write is not allowed (a derived graph is written by the service only)."""


@dataclass
class Inference:
    graph_prefix: str
    derived_suffix: str = "/inferred"


@dataclass
class Settings:
    data_dir: Optional[Path] = None  # None: in memory only
    schema_graphs: list[str] = field(default_factory=list)
    schema_derived_graph: str = ""  # the derived graph of the schema; '': <first schema graph>/inferred
    inference: list[Inference] = field(default_factory=list)
    reasoning: Reasoning = field(default_factory=Reasoning)
    # A write that touches more nodes than this derives its whole graph again. None: a quarter of the
    # graph's subjects, about where that becomes the faster way, but at least FEW, since a read does not
    # see such a write whole, and at most MANY, since reads wait while fewer nodes are followed.
    focus_limit: Optional[int] = None
    checkpoint_bytes: int = 32 * 1024 * 1024
    allow_service: bool = False  # SPARQL SERVICE makes the store call other servers


@dataclass
class WriteResult:
    removed: int = 0
    added: int = 0
    derived_removed: int = 0
    derived_added: int = 0
    full_recompute: list[str] = field(default_factory=list)
    seq: int = 0


def _nquads(quads: Iterable[ox.Quad]) -> str:
    return ox.serialize(quads, format=ox.RdfFormat.N_QUADS).decode("utf-8")


def _parse_nquads(text: str) -> list[ox.Quad]:
    return list(ox.parse(text, format=ox.RdfFormat.N_QUADS)) if text else []


def _as_stored(quads: Iterable[ox.Quad]) -> list[ox.Quad]:
    """The quads with their values written as the store writes them."""
    quads = list(quads)
    if not any(isinstance(quad.object, ox.Literal) for quad in quads):
        return quads
    store = ox.Store()
    store.extend(quads)
    return list(store)


def _graph_iri(quad: ox.Quad) -> Optional[str]:
    return quad.graph_name.value if isinstance(quad.graph_name, ox.NamedNode) else None


class _Search:
    """Everything that can be reached from `start` over `steps`, walked a few rows at a time. Each step is
    a pattern over ?reader and ?read, followed from the variable `at` to the variable `to`."""

    def __init__(self, store: ox.Store, steps: list[tuple[str, list]], start: set, at: str, to: str):
        self.seen = set(start)
        self.links: dict = {}  # node -> the nodes it was reached from
        self.done = False  # everything was reached
        self.stuck = False  # a blank node was reached: it cannot be named in a query
        self._rows = self._run(store, steps, at, to)

    def _run(self, store, steps, at, to):
        frontier = self.seen
        while frontier:
            found = set()
            ordered = sorted(str(term) for term in frontier)  # a path may pass through a literal
            for pattern, dataset in steps:
                for i in range(0, len(ordered), 200):
                    query = f"SELECT DISTINCT ?{at} ?{to} WHERE {{ VALUES ?{at} {{ {' '.join(ordered[i:i + 200])} }} {pattern} }}"
                    for row in store.query(query, default_graph=dataset):
                        node = row[to]
                        if isinstance(node, ox.BlankNode):
                            self.stuck = True
                            return
                        self.links.setdefault(node, set()).add(row[at])
                        if node not in self.seen:
                            self.seen.add(node)
                            found.add(node)
                        yield
            frontier = found
        self.done = True

    def walk(self, rows: int) -> None:
        for _ in itertools.islice(self._rows, rows):
            pass

    def close(self) -> None:
        """Gives up a query that is half read. It must go in the thread that started it: left to the
        garbage collector it can end in another one, and pyoxigraph brings the process down for that."""
        self._rows.close()


class Engine:
    def __init__(self, settings: Settings):
        self.settings = settings
        for inf in settings.inference:
            if not inf.derived_suffix or inf.derived_suffix.endswith(BUILDING):
                raise StoreError(f"A derived suffix must not be empty or end with {BUILDING}.")
        if settings.schema_derived_graph in settings.schema_graphs or settings.schema_derived_graph.endswith(BUILDING):
            raise StoreError("The schema's derived graph must be a graph of its own.")
        self._compiled: dict[str, tuple[list[Rule], str]] = {}  # the rules of each data graph
        self.store = ox.Store()  # replaced by `_renew`: do not hold on to it
        self._gone = 0  # the statements removed from the store since it was new
        self._count_at = WORN  # as many gone as this, and `_renew` counts what is left
        self.seq = 0
        self._write_lock = threading.Lock()
        self._lock_fd: Optional[int] = None
        self._journal_fd: Optional[int] = None
        self._running: dict[int, float] = {}
        self._running_lock = threading.Lock()
        self._next_query = 0
        self.broken: Optional[str] = None
        self._dirty: set[str] = set()
        self._limits: dict[str, int] = {}  # data graph -> its limit, counted once in a write that needs it
        self._gate = Gate()  # closed while a write is half applied: no read is started then
        self._hold = False  # a write is being taken back: the gate stays closed until it is done
        self._building: Optional[ox.NamedNode] = None  # the graph a whole derivation is being built in

    # ---- graphs ---------------------------------------------------------

    def schema_derived_graph(self) -> Optional[str]:
        """The derived graph the schema graphs share, or None when there is none."""
        settings = self.settings
        if not settings.reasoning.active or not settings.schema_graphs:
            return None
        return settings.schema_derived_graph or settings.schema_graphs[0] + "/inferred"

    def derived_graph_of(self, graph: Optional[str]) -> Optional[str]:
        """The derived graph of a data graph, or None when the graph has none."""
        if graph is None or self.is_derived(graph) or graph in self.settings.schema_graphs \
                or not self.settings.reasoning.active:
            return None
        for inf in self.settings.inference:
            if graph.startswith(inf.graph_prefix):
                return graph + inf.derived_suffix
        return None

    def is_derived(self, graph: Optional[str]) -> bool:
        """Whether the graph is written by the store only: a derived graph, or one being built."""
        if graph is None:
            return False
        if graph.endswith(BUILDING):
            graph = graph[:-len(BUILDING)]
        return graph == self.schema_derived_graph() or any(
            graph.startswith(inf.graph_prefix) and graph.endswith(inf.derived_suffix) for inf in self.settings.inference)

    def _inferred_data_graphs(self) -> list[str]:
        return [g.value for g in self.store.named_graphs()
                if isinstance(g, ox.NamedNode) and self.derived_graph_of(g.value) is not None]

    # ---- start and stop -------------------------------------------------

    def open(self) -> None:
        directory = self.settings.data_dir
        if directory is None:
            return
        directory.mkdir(parents=True, exist_ok=True)
        self._lock_fd = os.open(directory / LOCK, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise StoreError(f"Another process holds the store in {directory}.") from None
        started = time.perf_counter()
        meta = {"seq": 0, "rules": None}
        if (directory / META).exists():
            meta = json.loads((directory / META).read_text())
            # Not Store.load: it gives blank nodes new labels, and the journal names them by the old ones.
            self.store.bulk_extend(ox.parse(path=str(directory / SNAPSHOT), format=ox.RdfFormat.N_QUADS))
        self.seq = meta["seq"]
        replayed = self._replay(directory / JOURNAL)
        self._journal_fd = os.open(directory / JOURNAL, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        logger.info("store loaded: %d quads, %d journal records, %d ms", len(self.store), replayed,
                    (time.perf_counter() - started) * 1000)
        if meta["rules"] != self._digest():
            # The rules, the schema graphs or the inferred graphs changed (or this is the first
            # start): what was derived no longer counts.
            with self._write_lock:
                self._rederive_everything([Inference(*pair) for pair in meta.get("inference", [])],
                                          meta.get("schema_derived"))
                self._checkpoint()
        else:
            for graph in self._inferred_data_graphs():
                self._compiled[graph] = reasoner.compile(self.store, self._dataset(graph), self.settings.reasoning)
            if replayed:
                with self._write_lock:
                    self._checkpoint()
        with self._write_lock:
            self._renew()

    def close(self) -> None:
        for fd in (self._journal_fd, self._lock_fd):
            if fd is not None:
                os.close(fd)
        self._journal_fd = self._lock_fd = None

    def _replay(self, path: Path) -> int:
        if not path.exists():
            return 0
        lines = path.read_bytes().split(b"\n")
        records = 0
        for number, line in enumerate(lines):
            if not line:
                continue
            last = number >= len(lines) - 2 and not any(lines[number + 1:])
            try:
                crc, _, body = line.partition(b" ")
                if int(crc) != zlib.crc32(body):
                    raise ValueError("checksum")
                record = json.loads(body)
            except ValueError:
                if last:  # a write that was cut off before it was acknowledged
                    logger.warning("journal: dropped an unfinished last record")
                    with open(path, "r+b") as handle:
                        handle.truncate(sum(len(part) + 1 for part in lines[:number]))
                    break
                raise StoreError(f"The journal {path} holds a bad record at line {number + 1}.") from None
            if record["seq"] <= self.seq:
                continue
            if record["seq"] != self.seq + 1:
                raise StoreError(f"The journal {path} has a gap before record {record['seq']}.")
            for quad in _parse_nquads(record["d"]):
                self.store.remove(quad)
                self._gone += 1
            self.store.extend(_parse_nquads(record["a"]))
            self.seq = record["seq"]
            records += 1
        return records

    def _append(self, removed: Iterable[ox.Quad], added: Iterable[ox.Quad]) -> None:
        self.seq += 1
        if self._journal_fd is None:
            return
        body = json.dumps({"seq": self.seq, "d": _nquads(removed), "a": _nquads(added)}).encode("utf-8")
        size = os.fstat(self._journal_fd).st_size
        try:
            left = memoryview(str(zlib.crc32(body)).encode() + b" " + body + b"\n")
            while left:
                left = left[os.write(self._journal_fd, left):]
            os.fsync(self._journal_fd)
        except OSError as exc:
            self.seq -= 1
            try:  # nothing of a record that was not saved may stay in the journal
                os.ftruncate(self._journal_fd, size)
                os.fsync(self._journal_fd)
            except OSError:
                self.broken = "The journal could not be written; restart the service."
            raise StoreError(f"The write could not be saved ({type(exc).__name__}).") from None

    def _checkpoint(self) -> None:
        directory = self.settings.data_dir
        if directory is None:
            return
        tmp = directory / (SNAPSHOT + ".tmp")
        self.store.dump(str(tmp), format=ox.RdfFormat.N_QUADS)
        with open(tmp, "rb") as handle:
            os.fsync(handle.fileno())
        os.replace(tmp, directory / SNAPSHOT)
        meta_tmp = directory / (META + ".tmp")
        with open(meta_tmp, "w") as handle:
            json.dump({"seq": self.seq, "rules": self._digest(),
                       "inference": [[i.graph_prefix, i.derived_suffix] for i in self.settings.inference],
                       "schema_derived": self.schema_derived_graph()}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(meta_tmp, directory / META)
        # Records up to seq are in the snapshot now; replay skips them, so a crash here loses nothing.
        if self._journal_fd is not None:
            os.ftruncate(self._journal_fd, 0)
            os.fsync(self._journal_fd)
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def checkpoint(self) -> None:
        with self._write_lock:
            self._checkpoint()

    def _renew(self) -> None:
        """Copies the statements to a new store when as many have gone as there are left. Reads go on in
        the old one meanwhile, and one that was started there ends there; writes wait."""
        if self._gone < self._count_at:
            return
        left = len(self.store)  # walks the whole store, so not in every write
        if self._gone < left:
            # A removal brings the two numbers closer by two at most: before this they cannot meet.
            self._count_at = self._gone + max(WORN // 20, (left - self._gone) // 2)
            return
        gone, self._gone, self._count_at = self._gone, 0, WORN
        started = time.perf_counter()
        new, rows = ox.Store(), iter(self.store)  # not a dump and a load: that gives blank nodes new names
        try:
            while part := list(itertools.islice(rows, COPIED)):
                new.extend(part)
            for name in self.store.named_graphs():  # the empty ones too
                new.add_graph(name)
        except Exception:  # the write is saved and the old store is whole: try again when as many more have gone
            logger.exception("the store could not be copied to a new one")
            return
        finally:
            del rows  # in this thread, see `_Search.close`
        old = self.store
        self._gate.close()
        self.store = new
        self._gate.open()
        del old  # takes its time, so not while the gate is closed
        logger.info("store copied to a new one: %d quads, %d had gone, %d ms", len(new), gone,
                    (time.perf_counter() - started) * 1000)

    # ---- reads ----------------------------------------------------------

    def query(self, text: str, default_graphs: list[str], named_graphs: list[str], formats: dict) -> tuple[str, bytes]:
        """Runs a query and returns (content type, body). `formats` maps 'solutions'
        and 'triples' to (content type, pyoxigraph format)."""
        if not self.settings.allow_service:
            with self._timed():
                if upd.uses_service(text):
                    raise upd.UpdateRefused(NO_SERVICE)
        own_dataset = bool(default_graphs or named_graphs) or upd.names_dataset(text)

        def start():
            options: dict = {}
            if default_graphs:
                options["default_graph"] = [ox.NamedNode(g) for g in default_graphs]
            if named_graphs:
                options["named_graphs"] = [ox.NamedNode(g) for g in named_graphs]
            building = self._building
            if building is not None and not own_dataset:
                # A query over every graph is not shown the graph a derivation is being built in.
                options["named_graphs"] = [g for g in self.store.named_graphs() if g != building]
            with self._timed():
                return self.store.query(text, **options)

        result = self._gate.read(start)  # the query reads the store as it was at this moment
        with self._timed():
            kind = "triples" if isinstance(result, ox.QueryTriples) else "solutions"
            content_type, fmt = formats[kind]
            return content_type, result.serialize(format=fmt)

    @contextlib.contextmanager
    def _timed(self):
        """Lets the watchdog see how long the evaluation inside has run."""
        with self._running_lock:
            self._next_query += 1
            ticket = self._next_query
            self._running[ticket] = time.monotonic()
        try:
            yield
        finally:
            with self._running_lock:
                self._running.pop(ticket, None)

    def oldest_query_seconds(self) -> float:
        with self._running_lock:
            return time.monotonic() - min(self._running.values()) if self._running else 0.0

    def graph_quads(self, graph: Optional[str]) -> list[ox.Quad]:
        """The statements of a graph, for a reader."""
        return list(self._gate.read(lambda: self._quads(graph)))

    def _quads(self, graph: Optional[str]):
        name = ox.NamedNode(graph) if graph is not None else ox.DefaultGraph()
        return self.store.quads_for_pattern(None, None, None, name)

    # ---- writes ---------------------------------------------------------

    def update(self, text: str) -> WriteResult:
        steps = upd.parse(text)
        if not self.settings.allow_service:
            with self._timed():
                if any(upd.calls_service(step) for step in steps):
                    raise upd.UpdateRefused(NO_SERVICE)
        fresh = upd.FreshBlankNodes()

        def changes():
            for step in steps:
                if step.kind == "data":
                    yield upd.data_quads(step.prologue, step.delete, fresh), upd.data_quads(step.prologue, step.insert, fresh)
                elif step.kind == "clear":
                    yield list(self._quads(step.clear_graph)), []
                else:
                    with self._timed():
                        pair = upd.template_quads(self.store, step, step.delete), upd.template_quads(self.store, step, step.insert)
                    yield pair

        return self._write(changes())

    def replace_graph(self, graph: Optional[str], triples: Iterable[ox.Triple]) -> WriteResult:
        name = ox.NamedNode(graph) if graph is not None else ox.DefaultGraph()
        new = [ox.Quad(t.subject, t.predicate, t.object, name) for t in triples]
        return self._write(iter([(None, new)]), replace=graph if graph is not None else "")

    def add_to_graph(self, graph: Optional[str], triples: Iterable[ox.Triple]) -> WriteResult:
        name = ox.NamedNode(graph) if graph is not None else ox.DefaultGraph()
        return self._write(iter([([], [ox.Quad(t.subject, t.predicate, t.object, name) for t in triples])]))

    def delete_graph(self, graph: Optional[str]) -> WriteResult:
        return self._write(iter([(None, [])]), replace=graph if graph is not None else "")

    def _write(self, changes, replace: Optional[str] = None) -> WriteResult:
        """Applies the (removed, added) pairs in order. `replace` names a graph whose
        whole content is the removed side of a pair given as None ('' is the default graph)."""
        if self.broken:
            raise StoreError(self.broken)
        with self._write_lock:
            net_removed: dict[ox.Quad, None] = {}
            net_added: dict[ox.Quad, None] = {}
            try:
                for removed, added in changes:
                    if removed is None:
                        removed = list(self._quads(replace or None))
                    for quad in list(removed) + list(added):
                        if self.is_derived(_graph_iri(quad)):
                            raise WriteRefused(f"The graph {_graph_iri(quad)} holds derived statements and is not written to.")
                        if not isinstance(quad.object, (ox.NamedNode, ox.BlankNode, ox.Literal)):
                            raise WriteRefused("A triple term as the object of a statement is not supported.")
                    # As the store keeps them: it writes 19.90 as 19.9, and what an operation adds must be
                    # known again when a later one removes it.
                    removed, added = _as_stored(removed), _as_stored(added)
                    self._gate.close()  # from here to the end of the write no read is started
                    keep = set(added)
                    for quad in dict.fromkeys(removed):
                        if quad in keep or quad not in self.store:
                            continue
                        self.store.remove(quad)
                        self._gone += 1
                        if quad in net_added:
                            del net_added[quad]
                        else:
                            net_removed[quad] = None
                    fresh = [q for q in dict.fromkeys(added) if q not in self.store]
                    self.store.extend(fresh)
                    for quad in fresh:
                        if quad in net_removed:
                            del net_removed[quad]
                        else:
                            net_added[quad] = None
                result = WriteResult(removed=len(net_removed), added=len(net_added))
                derived_removed, derived_added = self._follow(list(net_removed), list(net_added), result)
                dirty, self._dirty = self._dirty, set()
                if net_removed or net_added or derived_removed or derived_added:
                    self._dirty = dirty
                    self._append(list(net_removed) + derived_removed, list(net_added) + derived_added)
                    self._dirty = set()
            except BaseException:
                self._hold = True
                self._gate.close()
                self._undo(net_removed, net_added)
                self._repair()
                raise
            finally:
                self._dirty = set()
                self._hold = False
                self._gate.open()
            if not (net_removed or net_added or derived_removed or derived_added):
                return result
            result.seq = self.seq
            result.derived_removed, result.derived_added = len(derived_removed), len(derived_added)
            self._gone += len(derived_removed)
            if self._journal_fd is not None and os.fstat(self._journal_fd).st_size > self.settings.checkpoint_bytes:
                self._checkpoint()
            self._renew()
            return result

    def _undo(self, removed, added) -> None:
        self._gone += len(added)
        try:
            for quad in added:
                self.store.remove(quad)
            self.store.extend(list(removed))
        except Exception:  # the store no longer matches the journal
            self.broken = "The store stopped accepting writes after a failed write; restart the service."
            logger.exception("undo failed")

    def _repair(self) -> None:
        """After a write that was taken back: derives again, in full, the graphs it had begun on."""
        dirty, self._dirty = self._dirty, set()
        if self.broken:
            return
        try:
            for graph in sorted(dirty):  # the schema first: the data graphs read its derived graph
                self._full(graph)
        except Exception:
            self.broken = "The store stopped accepting writes after a failed write; restart the service."
            logger.exception("repair failed")

    # ---- inference ------------------------------------------------------

    def _follow(self, gone: list[ox.Quad], came: list[ox.Quad], result: WriteResult) -> tuple[list[ox.Quad], list[ox.Quad]]:
        """Brings the derived graphs up to date with a change and returns what changed in them."""
        removed: list[ox.Quad] = []
        added: list[ox.Quad] = []
        if not self.settings.reasoning.active or not (gone or came):
            return removed, added
        self._limits.clear()
        by_graph: dict[Optional[str], tuple[list[ox.Quad], list[ox.Quad]]] = {}
        for side, quads in enumerate((gone, came)):
            for quad in quads:
                by_graph.setdefault(_graph_iri(quad), ([], []))[side].append(quad)
        if any(g in self.settings.schema_graphs for g in by_graph):
            # The schema's own derived graph first: every data graph reads it.
            self._dirty.add(SCHEMA)
            change = self._full(SCHEMA)
            removed.extend(change[0])
            added.extend(change[1])
            targets = {g: None for g in self._inferred_data_graphs()}
            # A data graph that this write emptied has nothing left to derive from.
            targets.update({g: None for g in by_graph if self.derived_graph_of(g) is not None})
        else:
            targets = {g: sides for g, sides in by_graph.items() if self.derived_graph_of(g) is not None}
        for graph, sides in targets.items():
            self._dirty.add(graph)
            change = None
            if sides is not None and graph in self._compiled:
                rules = self._compiled[graph][0]
                if any(reasoner.touches_schema(q) for q in sides[0] + sides[1]):
                    # An axiom in the data graph: followed only when the rules stay as they are and the
                    # write does not also take statements away.
                    compiled = reasoner.compile(self.store, self._dataset(graph), self.settings.reasoning)
                    rules = compiled[0] if compiled[1] == self._compiled[graph][1] and not (sides[0] and sides[1]) else None
                if rules is not None:
                    # A graph before this one may have been derived in full, which leaves the gate open.
                    self._gate.close()
                    change = self._focused(graph, rules, sides[0], sides[1])
            if change is None:
                result.full_recompute.append(graph)
                change = self._full(graph)
            removed.extend(change[0])
            added.extend(change[1])
        return removed, added

    def _target(self, graph: str) -> ox.NamedNode:
        return ox.NamedNode(self.derived_graph_of(graph) if graph else self.schema_derived_graph())

    def _known(self, graph: str) -> list[ox.NamedNode]:
        """The graphs a derivation of `graph` reads besides its own derived graph. A statement that
        one of them holds is not written into the derived graph."""
        graphs = [ox.NamedNode(g) for g in self.settings.schema_graphs]
        if graph:
            if self.schema_derived_graph():
                graphs.append(ox.NamedNode(self.schema_derived_graph()))
            graphs.append(ox.NamedNode(graph))
        return graphs

    def _dataset(self, graph: str) -> list[ox.NamedNode]:
        return self._known(graph) + [self._target(graph)]

    def _too_many(self, graph: str, nodes: int) -> bool:
        """Whether deriving the whole of `graph` again is the better way to follow a write that touches
        so many nodes."""
        limit = self.settings.focus_limit
        if limit is None:
            if nodes <= FEW:  # so few are never too many, and the subjects are not counted for them
                return False
            if graph not in self._limits:
                query = "SELECT (COUNT(DISTINCT ?s) AS ?n) WHERE { ?s ?p ?o }"
                row = next(iter(self.store.query(query, default_graph=[ox.NamedNode(graph)])))
                self._limits[graph] = min(max(int(row["n"].value) // 4, FEW), MANY)
            limit = self._limits[graph]
        return nodes > limit

    def _readers(self, graph: str, rules: list[Rule], quads: Iterable[ox.Quad], stated: bool) -> Optional[set[str]]:
        """The subjects whose derivation reads one of `quads`, or None when they cannot be named."""
        dataset = self._dataset(graph)
        quads = list(quads)
        foci: set[str] = set()
        if stated:
            concluded = [rule.gives for rule in rules]
            rules = [rule for rule in rules if not rule.types]  # see `_retyped`
            for quad in quads:
                # A rule reads the statement from its subject, or concludes it: what is stated is not derived too.
                predicate = quad.predicate.value
                if any(rule.reads_own(predicate) for rule in rules) or any(g is None or predicate in g for g in concluded):
                    if not isinstance(quad.subject, ox.NamedNode):
                        return None  # a blank node cannot be named in a query
                    foci.add(quad.subject.value)
        for rule in rules:
            seeds: set = set()  # the terms a focus may reach along the rule's path
            for quad in quads:
                predicate = quad.predicate.value
                if rule.needs is not None and predicate not in rule.needs:
                    continue
                if predicate in rule.inverse:
                    if isinstance(quad.object, ox.BlankNode):
                        return None
                    if isinstance(quad.object, ox.NamedNode):
                        foci.add(quad.object.value)
                    seeds.add(quad.object)  # a path may pass through a literal too
                if rule.reach and rule.reads_there(predicate):
                    if isinstance(quad.subject, ox.BlankNode):
                        return None
                    seeds.add(quad.subject)
            if not rule.reach:
                continue
            seed_list = sorted(str(term) for term in seeds)
            for start in range(0, len(seed_list), 200):
                values = " ".join(seed_list[start:start + 200])
                query = f"SELECT DISTINCT ?focus WHERE {{ VALUES ?changed {{ {values} }} ?focus {rule.reach} ?changed }}"
                for row in self.store.query(query, default_graph=dataset):
                    if not isinstance(row["focus"], ox.NamedNode):
                        return None
                    foci.add(row["focus"].value)
                if self._too_many(graph, len(foci)):
                    return None
        return foci

    def _settle(self, graph: str, links: Links, quads: Iterable[ox.Quad]) -> tuple[list[ox.Quad], list[ox.Quad]]:
        """Brings the links between the nodes of `quads`, stated facts that came or went, up to date.
        Returns (removed, added)."""
        derived, known = self._target(graph), self._known(graph)
        pairs = {frozenset((q.subject, q.object)): (q.subject, q.object) for q in quads if links.touched(q.predicate.value)}
        removed: list[ox.Quad] = []
        added: list[ox.Quad] = []
        for a, b in pairs.values():
            ways = [(a, b)] if a == b or isinstance(b, ox.Literal) else [(a, b), (b, a)]
            facts = {(s, q.predicate.value, o) for s, o in ways for g in known
                     for q in self.store.quads_for_pattern(s, None, o, g)}
            held = {(s, q.predicate.value, o) for s, o in ways for q in self.store.quads_for_pattern(s, None, o, derived)
                    if q.predicate.value in links.gives}
            due = set().union(*(links.conclude(*fact) for fact in facts)) - facts
            removed.extend(ox.Quad(s, ox.NamedNode(p), o, derived) for s, p, o in held - due)
            added.extend(ox.Quad(s, ox.NamedNode(p), o, derived) for s, p, o in due - held)
        for quad in removed:
            self.store.remove(quad)
        self.store.extend(added)
        return removed, added

    def _retyped(self, graph: str, rules: list[Rule], links: Links, gone: list[ox.Quad], came: list[ox.Quad]) -> Optional[set[str]]:
        """The nodes that may get or lose a type by the domain or range of a property in facts that came or
        went, or None when one cannot be named. A node that has the type already gets nothing from one
        more fact, and one that another fact gives the type keeps it: a node with many links is not
        derived again for each."""
        known, derived = self._known(graph), self._target(graph)
        foci: set[str] = set()
        for rule in rules:
            if not rule.types:
                continue
            classes: dict[str, list] = {}
            properties: dict = {}
            for predicate, cls in rule.types:
                classes.setdefault(predicate, []).append(cls)
                properties.setdefault(cls, []).append(ox.NamedNode(predicate))

            def given(node, cls) -> bool:  # by a fact that is still there: what is ruled may rest on the type itself
                return any(True for p in properties[cls] for g in (known + [derived] if p.value in links.gives else known)
                           for _ in (self.store.quads_for_pattern(None, p, node, g) if rule.inverse
                                     else self.store.quads_for_pattern(node, p, None, g)))

            def held(node, cls) -> bool:
                return any(ox.Quad(node, ox.NamedNode(reasoner.TYPE), cls, g) in self.store for g in known + [derived])

            for quads, stays in ((gone, given), (came, held)):
                asked = {(q.object if rule.inverse else q.subject, cls) for q in quads for cls in classes.get(q.predicate.value, ())}
                for node, cls in asked:
                    if isinstance(node, ox.Literal) or stays(node, cls):
                        continue
                    if isinstance(node, ox.BlankNode):
                        return None
                    foci.add(node.value)
        return foci

    def _ruled(self, graph: str, links: Links, foci: list[str]) -> set[ox.Quad]:
        """What is derived about `foci`, without the links."""
        derived = self._target(graph)
        if not links.gives:
            return {quad for iri in foci for quad in self.store.quads_for_pattern(ox.NamedNode(iri), None, None, derived)}
        others = f"FILTER(?p NOT IN ({', '.join(f'<{p}>' for p in sorted(links.gives))}))"
        found: set[ox.Quad] = set()
        for at in range(0, len(foci), 200):
            values = " ".join(f"<{iri}>" for iri in foci[at:at + 200])
            query = f"CONSTRUCT {{ ?s ?p ?o }} WHERE {{ VALUES ?s {{ {values} }} ?s ?p ?o {others} }}"
            found.update(ox.Quad(t.subject, t.predicate, t.object, derived)
                         for t in self.store.query(query, default_graph=[derived]))
        return found

    def _circle(self, graph: str, rules: list[Rule], links: Links, members: set[str]) -> Optional[set[str]]:
        """The nodes that read `members` and are read by them: after a removal they are derived together,
        so that none of them keeps a statement that only the others' old statements gave. None when
        they cannot be named or are too many.

        A node reads another along a rule's `reach`, or through one statement that points at it over
        an `inverse` predicate. That one statement can only hold up something old when it is itself
        derived, so those steps are followed in the derived graph only. A link never holds up anything old.

        Two searches take turns, one over what the members read and one over what reads them. The
        circle lies within both, so the one that ends first settles it: a node with many links is
        walked to all of them only when as much is found on the other side."""
        reach = sorted({f"({rule.reach})" for rule in rules if rule.reach})
        inverse = sorted({predicate for rule in rules for predicate in rule.inverse} - links.gives)
        if not members or not (reach or inverse):
            return set()
        steps = []
        if reach:
            steps.append((f"?reader ({'|'.join(reach)}) ?read", self._dataset(graph)))
        if inverse:
            steps.append((f"?read ?p ?reader . FILTER(?p IN ({', '.join(f'<{p}>' for p in inverse)}))",
                          [self._target(graph)]))
        start = {ox.NamedNode(iri) for iri in members}
        searches = [_Search(self.store, steps, start, at, to) for at, to in (("read", "reader"), ("reader", "read"))]
        try:
            while not any(search.done for search in searches):
                going = [s for s in searches if not s.stuck and not self._too_many(graph, len(s.seen))]
                if not going:
                    return None
                for search in going:
                    search.walk(SLICE)
        finally:
            for search in searches:
                search.close()
        links = next(search.links for search in searches if search.done)
        circle, todo = set(start), list(start)  # of what was found: what leads back to a member
        while todo:
            for node in links.get(todo.pop(), ()):
                if node not in circle:
                    circle.add(node)
                    todo.append(node)
        return {term.value for term in circle if isinstance(term, ox.NamedNode)}

    def _focused(self, graph: str, rules: list[Rule], gone: list[ox.Quad], came: list[ox.Quad]):
        """Derives again for the subjects a change touches. Returns (removed, added), or None when the
        whole graph has to be derived (nothing is changed then)."""
        if not (gone and came):
            change = self._focused_one(graph, rules, gone, came)
        else:
            # First the removals, with the additions not yet there: what an addition gives must not
            # hold up a statement that the removal takes away. Then the additions.
            for quad in came:
                self.store.remove(quad)
            try:
                first = self._focused_one(graph, rules, gone, [])
            finally:
                self.store.extend(came)
            if first is None:
                return None
            second = self._focused_one(graph, rules, [], came)
            if second is None:
                for quad in first[1]:
                    self.store.remove(quad)
                self.store.extend(first[0])
                return None
            removed, added = dict.fromkeys(first[0]), dict.fromkeys(first[1])
            for quad in second[0]:
                if quad in added:
                    del added[quad]
                else:
                    removed[quad] = None
            for quad in second[1]:
                if quad in removed:
                    del removed[quad]
                else:
                    added[quad] = None
            change = list(removed), list(added)
        if change is not None and any(reasoner.touches_schema(q) for q in change[0] + change[1]):
            # What was derived is itself an axiom: the rules are read again, and if they changed
            # the whole graph is derived.
            if reasoner.compile(self.store, self._dataset(graph), self.settings.reasoning)[1] != self._compiled[graph][1]:
                for quad in change[1]:
                    self.store.remove(quad)
                self.store.extend(change[0])
                return None
        return change

    def _focused_one(self, graph: str, rules: list[Rule], gone: list[ox.Quad], came: list[ox.Quad]):
        """The links first, from the stated facts alone. What changed there is then a fact like the others
        for the rules, which leave the links out."""
        rules, links = reasoner.split(rules)
        cut, tied = self._settle(graph, links, gone + came) if links.gives else ([], [])
        change = self._ruled_one(graph, rules, links, gone + cut, came + tied)
        if change is None:
            for quad in tied:
                self.store.remove(quad)
            self.store.extend(cut)
            return None
        return cut + change[0], tied + change[1]

    def _ruled_one(self, graph: str, rules: list[Rule], links: Links, gone: list[ox.Quad], came: list[ox.Quad]):
        def look(fn):
            # The statements just removed are put back while we look for who read them.
            self.store.extend(gone)
            try:
                return fn()
            finally:
                for quad in gone:
                    self.store.remove(quad)

        foci: set[str] = set()
        before: set[ox.Quad] = set()  # what the foci had derived when the write came
        now: set[ox.Quad] = set()  # what they have derived at this point
        fresh = self._retyped(graph, rules, links, gone, came)
        if fresh is not None:
            readers = look(lambda: self._readers(graph, rules, gone + came, stated=True))
            fresh = None if readers is None else fresh | readers
        while True:
            if fresh is not None and gone:
                circle = look(lambda: self._circle(graph, rules, links, fresh))
                fresh = None if circle is None else fresh | circle
            if fresh is None or self._too_many(graph, len(foci | fresh)):
                for quad in now:
                    self.store.remove(quad)
                self.store.extend(before)
                return None
            before |= self._ruled(graph, links, sorted(fresh - foci))
            foci |= fresh
            for quad in before | now:
                self.store.remove(quad)
            now = self._fixpoint(graph, rules, sorted(foci))
            fresh = look(lambda: self._readers(graph, rules, before ^ now, stated=False))
            if fresh is not None:
                fresh -= foci
                if not fresh:
                    return list(before - now), list(now - before)

    def _aside(self, graph: str) -> tuple[set[ox.Quad], set[ox.Quad]]:
        """Derives the whole of `graph` (a data graph, or SCHEMA) in a graph beside its derived graph,
        with its rules read again from the schema. Returns (what the derived graph holds, what it
        should hold); the derived graph itself is not touched."""
        target = self._target(graph)
        building = ox.NamedNode(target.value + BUILDING)
        known = self._known(graph)
        compiled = reasoner.compile(self.store, known, self.settings.reasoning)
        # Building takes time and changes nothing a reader names, so reads go on meanwhile. They see
        # the statements of this write before what follows from them.
        self._gate.close()
        self._building = building
        if not self._hold:
            self._gate.open()
        try:
            for _ in range(20):
                self.store.remove_graph(building)
                built = self._fixpoint(graph, compiled[0], None, into=building)
                self._gone += len(built)
                # What was derived may itself hold axioms: the rules are read again with it, until they stay.
                again = reasoner.compile(self.store, known + [building], self.settings.reasoning)
                if again[1] == compiled[1]:
                    break
                compiled = again
        finally:
            self.store.remove_graph(building)
            self._building = None
        self._compiled[graph] = compiled
        old = set(self.store.quads_for_pattern(None, None, None, target))
        return old, {ox.Quad(q.subject, q.predicate, q.object, target) for q in built}

    def _full(self, graph: str) -> tuple[list[ox.Quad], list[ox.Quad]]:
        """Derives the whole graph again and writes what differs. Returns (removed, added)."""
        old, new = self._aside(graph)
        gone, came = list(old - new), list(new - old)
        self._swap(gone, came)
        return gone, came

    def _swap(self, gone: list[ox.Quad], came: list[ox.Quad]) -> None:
        """Takes `gone` out and puts `came` in. No reader sees it half done: it is one step for the
        store, and the gate is closed where it is not (a blank node)."""
        was_closed = self._gate.closed
        self._gate.close()
        try:
            if not gone:
                self.store.extend(came)
            elif any(isinstance(term, ox.BlankNode) for quad in gone + came for term in (quad.subject, quad.object)):
                for quad in gone:  # a blank node cannot be named in an update: one by one
                    self.store.remove(quad)
                self.store.extend(came)
            else:
                graph = gone[0].graph_name

                def data(quads: list[ox.Quad]) -> str:
                    triples = ox.serialize((ox.Triple(q.subject, q.predicate, q.object) for q in quads),
                                           format=ox.RdfFormat.N_TRIPLES)
                    return f"{{ GRAPH {graph} {{ {triples.decode('utf-8')} }} }}"

                self.store.update(f"DELETE DATA {data(gone)}" + (f" ; INSERT DATA {data(came)}" if came else ""))
        finally:
            if not was_closed:
                self._gate.open()

    def _fixpoint(self, graph: str, rules: list[Rule], foci: Optional[list[str]],
                  into: Optional[ox.NamedNode] = None) -> set[ox.Quad]:
        """Runs the rules for `foci` (None: every subject) until nothing new comes, and writes into
        the derived graph, or into `into` in its place. The derived statements of those subjects
        must be gone from there when it starts. Returns what it wrote."""
        derived = into or self._target(graph)
        known = self._known(graph)
        dataset = known + [derived]
        chunks: list[Optional[list[str]]] = [None] if foci is None else [foci[i:i + 200] for i in range(0, len(foci), 200)]

        def keep(t: ox.Triple) -> bool:
            # A statement that a graph read with this one already holds is not written a second
            # time: a query that reads the graphs together would count it twice.
            return not isinstance(t.subject, ox.Literal) and not any(
                ox.Quad(t.subject, t.predicate, t.object, g) in self.store for g in known)

        new: set[ox.Quad] = set()
        tick = 0
        axiom = 0  # the tick at which an axiom was last written
        written: dict[str, int] = {}  # predicate -> the tick at which a statement with it was last written
        ran: dict[str, int] = {}
        while True:
            idle = True
            for rule in rules:
                last = ran.get(rule.name)
                # After a derived axiom every rule is run again: a rule may read the axioms in its own query.
                if last is not None and axiom <= last:
                    if rule.needs is None:
                        if not any(at > last for at in written.values()):
                            continue
                    elif not any(written.get(p, 0) > last for p in rule.needs):
                        continue
                idle = False
                tick += 1
                ran[rule.name] = tick
                for chunk in chunks:
                    quads = {ox.Quad(t.subject, t.predicate, t.object, derived)
                             for t in self.store.query(rule.query(chunk), default_graph=dataset) if keep(t)}
                    quads -= new
                    if quads:
                        self.store.extend(quads)
                        new |= quads
                        for predicate in {q.predicate.value for q in quads}:
                            written[predicate] = tick + 1
                        if any(reasoner.touches_schema(q) for q in quads):
                            axiom = tick + 1
                if any(at == tick + 1 for at in written.values()):
                    tick += 1
            if idle:
                return new

    def _digest(self) -> str:
        """Changes when what is derived may change: the rules, the schema graphs, the inferred graphs."""
        settings = self.settings
        return json.dumps([settings.reasoning.digest(), sorted(settings.schema_graphs), self.schema_derived_graph(),
                           [[i.graph_prefix, i.derived_suffix] for i in settings.inference], "3"])

    def _rederive_everything(self, earlier: Iterable[Inference] = (), earlier_schema: Optional[str] = None) -> None:
        # Derived graphs of data graphs that are gone, or written under other rules or under the
        # earlier configuration, go too.
        every = list(self.settings.inference) + list(earlier)
        for name in list(self.store.named_graphs()):
            if isinstance(name, ox.NamedNode) and (name.value in (earlier_schema, self.schema_derived_graph()) or any(
                    name.value.startswith(i.graph_prefix) and name.value.endswith(i.derived_suffix) for i in every)):
                held = sum(1 for _ in self.store.quads_for_pattern(None, None, None, name))
                logger.warning("the graph %s is a derived graph under this configuration: its %d statements are replaced",
                               name.value, held)
                self._gone += held
                self.store.remove_graph(name)
        if self.schema_derived_graph():
            self._full(SCHEMA)
        for graph in self._inferred_data_graphs():
            self._full(graph)

    def verify(self) -> dict:
        """Derives every graph from nothing and compares: {graph: [missing, surplus]}, where the
        graph is a data graph, or the schema's derived graph for the schema. Nothing is changed."""
        with self._write_lock:
            report = {}
            for graph in ([SCHEMA] if self.schema_derived_graph() else []) + self._inferred_data_graphs():
                rules = self._compiled.get(graph)
                try:
                    old, new = self._aside(graph)
                finally:
                    if rules is not None:
                        self._compiled[graph] = rules
                report[graph or self.schema_derived_graph()] = [len(new - old), len(old - new)]
            return report

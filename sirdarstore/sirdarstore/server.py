"""The HTTP face of the store: SPARQL 1.1 Protocol and Graph Store Protocol.

    GET|POST /query     query, default-graph-uri*, named-graph-uri*, timeout
    POST     /update    application/sparql-update, or the form field `update`
    GET|PUT|POST|DELETE /data?graph=<iri>   (or ?default)
    GET      /health
    POST     /admin/verify      derives everything again and compares
    POST     /admin/checkpoint  writes a snapshot and empties the journal

Every read names the graphs it reads and every write the graph it writes;
who may read or write which graph is decided by the program in front of the
service. With a service key configured, every request but /health must carry
`Authorization: Bearer <key>`. A body is sent with Content-Length.

A query that passes its time limit is answered 503 at once. The query itself
cannot be stopped inside the process; it runs on until it ends, or until the
watchdog ends the process when it passes the hard limit (see __main__.py).
"""

from __future__ import annotations

import hmac
import json
import socket
import logging
import os
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

import pyoxigraph as ox

from .engine import Engine, StoreError, WriteRefused
from .update import FreshBlankNodes, UpdateRefused

logger = logging.getLogger("sirdarstore")

SOLUTIONS = {
    "application/sparql-results+json": ox.QueryResultsFormat.JSON,
    "application/sparql-results+xml": ox.QueryResultsFormat.XML,
    "text/csv": ox.QueryResultsFormat.CSV,
    "text/tab-separated-values": ox.QueryResultsFormat.TSV,
}
TRIPLES = {
    "application/n-triples": ox.RdfFormat.N_TRIPLES,
    "text/turtle": ox.RdfFormat.TURTLE,
    "application/rdf+xml": ox.RdfFormat.RDF_XML,
}
EXIT_WATCHDOG = 75


def _pick(accept: str, table: dict):
    for part in (accept or "").split(","):
        name = part.split(";")[0].strip().lower()
        if name in table:
            return name, table[name]
    name = next(iter(table))
    return name, table[name]


class Service:
    """What the handlers share: the engine, the limits and the query workers."""

    def __init__(self, engine: Engine, *, query_timeout_s: float = 30, hard_timeout_s: float = 120,
                 service_key: Optional[str] = None, max_body: int = 64 * 1024 * 1024):
        self.engine = engine
        self.query_timeout_s = query_timeout_s
        self.hard_timeout_s = hard_timeout_s
        self.service_key = service_key
        self.max_body = max_body
        self.abandoned = 0

    def run_query(self, limit: float, *args):
        """Runs a query on a thread of its own and waits `limit` seconds for it. Returns
        (outcome, error); both None when the limit passed. The thread is a daemon: a query
        that was given up on never keeps the process from ending."""
        box: list = [None, None]
        done = threading.Event()

        def work() -> None:
            try:
                box[0] = self.engine.query(*args)
            except BaseException as exc:  # handed to the waiting request
                box[1] = exc
            finally:
                done.set()

        threading.Thread(target=work, name="query", daemon=True).start()
        if not done.wait(limit):
            self.abandoned += 1
            return None, None
        return box[0], box[1]

    def start_watchdog(self) -> None:
        """Ends the process when a query has run past the hard limit; the supervisor starts it again."""
        def watch() -> None:
            while True:
                time.sleep(0.5)
                age = self.engine.oldest_query_seconds()
                if age > self.hard_timeout_s:
                    logger.error("a query ran for %.0f s, past the hard limit of %.0f s: restarting", age, self.hard_timeout_s)
                    logging.shutdown()
                    os._exit(EXIT_WATCHDOG)
        threading.Thread(target=watch, name="watchdog", daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60  # seconds a connection may stay silent while a request is read
    service: Service  # set on the class by make_server
    _payload: bytes = b""

    def log_message(self, fmt: str, *args) -> None:  # the access log goes to the logger, at debug
        logger.debug("%s " + fmt, self.address_string(), *args)

    # ---- plumbing -------------------------------------------------------

    def _send(self, status: int, body: bytes = b"", content_type: str = "text/plain; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"error": message})

    def _read_body(self) -> bool:
        """Reads the body before anything is answered, so that nothing of it is left on the
        connection to be taken for the next request. False when the request was answered."""
        self._payload = b""
        refuse = None
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding"):
            refuse = (411, "Send the body with Content-Length; chunked bodies are not read.")
        elif len(lengths) > 1:
            refuse = (400, "The request has more than one Content-Length.")
        else:
            try:
                length = int(lengths[0]) if lengths and lengths[0].strip().isdigit() else (-1 if lengths else 0)
            except ValueError:
                length = -1
            if length < 0:
                refuse = (400, "The Content-Length could not be read.")
            elif length > self.service.max_body:
                refuse = (413, "The request body is too large.")
        if refuse:
            self.close_connection = True
            self._error(*refuse)
            return False
        self._payload = self.rfile.read(length) if length else b""
        if len(self._payload) != length:  # the caller stopped sending: nothing of it is acted on
            self.close_connection = True
            self._error(400, "The request body is shorter than its Content-Length.")
            return False
        return True

    def _body(self) -> bytes:
        return self._payload

    def _authorised(self) -> bool:
        key = self.service.service_key
        if not key:
            return True
        given = self.headers.get("Authorization", "")
        # The header arrives decoded as Latin-1; its bytes are compared with the key's.
        if given.startswith("Bearer ") and hmac.compare_digest(given[7:].encode("latin-1", "replace"), key.encode("utf-8")):
            return True
        self.close_connection = True  # the body was not read: nothing more is taken from this connection
        self._error(401, "A service key is required.")
        return False

    def _route(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        path = parsed.path.rstrip("/") or "/"
        # The key is asked for before the body is read: a caller without it sends nothing that is kept.
        if not (path == "/health" and self.command == "GET") and not self._authorised():
            return None
        if not self._read_body():
            return None
        try:
            if path == "/health" and self.command == "GET":
                engine = self.service.engine
                return self._json(200 if not engine.broken else 503, {
                    "status": "broken" if engine.broken else "ok", "seq": engine.seq, "quads": len(engine.store),
                    "abandoned_queries": self.service.abandoned,
                    "oldest_query_s": round(engine.oldest_query_seconds(), 1)})
            if path == "/query" and self.command in ("GET", "POST"):
                return self._query(params)
            if path == "/update" and self.command == "POST":
                return self._update()
            if path == "/data":
                return self._data(params)
            if path == "/admin/verify" and self.command == "POST":
                return self._json(200, {"differences": self.service.engine.verify()})
            if path == "/admin/checkpoint" and self.command == "POST":
                self.service.engine.checkpoint()
                return self._json(200, {"seq": self.service.engine.seq})
            return self._error(404 if path not in ("/query", "/update", "/data") else 405, "No such operation.")
        except (UpdateRefused, WriteRefused) as exc:
            return self._error(400, str(exc))
        except SyntaxError as exc:
            return self._error(400, f"The request could not be read: {exc}")
        except UnicodeDecodeError:
            return self._error(400, "The request body is not UTF-8.")
        except StoreError as exc:
            return self._error(503, str(exc))
        except Exception:
            logger.exception("request failed")
            return self._error(500, "The request failed.")

    do_GET = do_POST = do_PUT = do_DELETE = _route

    # ---- operations -----------------------------------------------------

    def _query(self, params: dict) -> None:
        if self.command == "POST":
            body = self._body()
            kind = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if kind == "application/sparql-query":
                params = {**params, "query": [body.decode("utf-8")]}
            else:
                form = urllib.parse.parse_qs(body.decode("utf-8"), keep_blank_values=True)
                params = {**params, **form}
        if "query" not in params:
            return self._error(400, "The parameter query is missing.")
        limit = self.service.query_timeout_s
        if "timeout" in params:
            try:
                limit = min(limit, max(0.001, float(params["timeout"][0])))
            except ValueError:
                return self._error(400, "The parameter timeout must be a number of seconds.")
        accept = self.headers.get("Accept", "")
        formats = {"solutions": _pick(accept, SOLUTIONS), "triples": _pick(accept, TRIPLES)}
        outcome, error = self.service.run_query(limit, params["query"][0], params.get("default-graph-uri", []),
                                                params.get("named-graph-uri", []), formats)
        if isinstance(error, SyntaxError):
            return self._error(400, f"The query could not be read: {error}")
        if isinstance(error, (RuntimeError, ValueError, OSError)):
            return self._error(400, f"The query could not be run: {error}")
        if error is not None:
            raise error
        if outcome is None:
            return self._error(503, f"The query passed its time limit of {limit:g} s.")
        content_type, body = outcome
        return self._send(200, body, content_type)

    def _update(self) -> None:
        body = self._body()
        kind = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if kind == "application/sparql-update":
            text = body.decode("utf-8")
        else:
            form = urllib.parse.parse_qs(body.decode("utf-8"), keep_blank_values=True)
            if "update" not in form:
                return self._error(400, "The parameter update is missing.")
            text = form["update"][0]
        self._written(self.service.engine.update(text))

    def _written(self, result) -> None:
        self._json(200, {"removed": result.removed, "added": result.added, "derived_removed": result.derived_removed,
                         "derived_added": result.derived_added, "full_recompute": result.full_recompute, "seq": result.seq})

    def _data(self, params: dict) -> None:
        if "graph" in params:
            graph: Optional[str] = params["graph"][0]
        elif "default" in params:
            graph = None
        else:
            return self._error(400, "Name the graph with ?graph=<iri> or ?default.")
        if graph is not None:
            try:
                ox.NamedNode(graph)
            except ValueError:
                return self._error(400, "The graph name is not an IRI.")
        engine = self.service.engine
        if self.command == "GET":
            content_type, fmt = _pick(self.headers.get("Accept", ""), TRIPLES)
            quads = engine.graph_quads(graph)
            if not quads and graph is not None:
                return self._error(404, "The graph does not exist.")
            body = ox.serialize((ox.Triple(q.subject, q.predicate, q.object) for q in quads), format=fmt)
            return self._send(200, body, content_type)
        if self.command == "DELETE":
            return self._written(engine.delete_graph(graph))
        if self.command not in ("PUT", "POST"):
            return self._error(405, "No such operation.")
        body = self._body()
        kind = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if kind not in TRIPLES:
            return self._error(415, "Send the graph as N-Triples, Turtle or RDF/XML.")
        fresh = FreshBlankNodes()  # the labels of a document are its own
        triples = [fresh.triple(ox.Triple(q.subject, q.predicate, q.object)) for q in ox.parse(body, format=TRIPLES[kind])]
        if self.command == "PUT":
            return self._written(engine.replace_graph(graph, triples))
        return self._written(engine.add_to_graph(graph, triples))


def make_server(service: Service, host: str, port: int) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"service": service})
    host = host.strip("[]")
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    server = type("Server", (ThreadingHTTPServer,), {"address_family": family})((host, port), handler)
    server.daemon_threads = True
    return server

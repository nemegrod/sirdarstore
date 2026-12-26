"""The service over HTTP: the protocol, the time limit and the restart."""

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from sirdarstore import Engine, Inference, Reasoning, Settings
from sirdarstore.server import Service, make_server

HERE = Path(__file__).resolve().parent
PRE = "PREFIX ex: <http://example.org/>\n"
SHOP = "urn:t:shop:north"
RUNAWAY = "SELECT (COUNT(*) AS ?n) WHERE { ?a ?b ?c . ?d ?e ?f . ?g ?h ?i . ?j ?k ?l }"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def call(base, method, path, body=None, headers=None, timeout=30):
    request = urllib.request.Request(base + path, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def select(base, query, graphs, **extra):
    params = [("query", query)] + [("default-graph-uri", g) for g in graphs] + list(extra.items())
    return call(base, "POST", "/query", urllib.parse.urlencode(params).encode(),
                {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/sparql-results+json"})


def filler(n: int) -> bytes:
    return "".join(f"<http://example.org/s{i}> <http://example.org/p{i % 7}> <http://example.org/o{i % 13}> .\n" for i in range(n)).encode()


@pytest.fixture
def service():
    engine = Engine(Settings(inference=[Inference("urn:t:shop:")], reasoning=Reasoning(rdfs=True, owl_rl=True)))
    engine.open()
    svc = Service(engine, query_timeout_s=10, hard_timeout_s=600, service_key="secret")
    server = make_server(svc, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", {"Authorization": "Bearer secret"}
    server.shutdown()
    server.server_close()


def test_write_then_read_with_the_derived_graph(service):
    base, auth = service
    status, body = call(base, "POST", "/update", (PRE + f"""INSERT DATA {{ GRAPH <{SHOP}> {{
        ex:Apples <http://www.w3.org/2000/01/rdf-schema#subClassOf> ex:Fruit . ex:o1 a ex:Apples }} }}""").encode(),
        {**auth, "Content-Type": "application/sparql-update"})
    assert status == 200 and json.loads(body)["derived_added"] == 1
    request = urllib.request.Request(base + "/query?" + urllib.parse.urlencode(
        [("query", PRE + "ASK { ex:o1 a ex:Fruit }"), ("default-graph-uri", SHOP), ("default-graph-uri", SHOP + "/inferred")]),
        headers={**auth, "Accept": "application/sparql-results+json"})
    assert json.loads(urllib.request.urlopen(request).read())["boolean"] is True
    # without the derived graph the conclusion is not there: inference is the reader's choice
    request = urllib.request.Request(base + "/query?" + urllib.parse.urlencode(
        [("query", PRE + "ASK { ex:o1 a ex:Fruit }"), ("default-graph-uri", SHOP)]), headers={**auth, "Accept": "application/sparql-results+json"})
    assert json.loads(urllib.request.urlopen(request).read())["boolean"] is False


def test_graph_store_protocol(service):
    base, auth = service
    graph = "/data?graph=" + urllib.parse.quote("urn:t:other", safe="")
    assert call(base, "PUT", graph, filler(5), {**auth, "Content-Type": "application/n-triples"})[0] == 200
    assert call(base, "POST", graph, b"<urn:a> <urn:p> <urn:b> .", {**auth, "Content-Type": "text/turtle"})[0] == 200
    status, body = call(base, "GET", graph, headers={**auth, "Accept": "application/n-triples"})
    assert status == 200 and body.count(b"\n") == 6
    assert call(base, "DELETE", graph, headers=auth)[0] == 200
    assert call(base, "GET", graph, headers=auth)[0] == 404


def test_what_is_refused(service):
    base, auth = service
    assert call(base, "POST", "/update", b"INSERT DATA { <urn:a> <urn:p> <urn:b> }", {"Content-Type": "application/sparql-update"})[0] == 401
    assert call(base, "GET", "/health")[0] == 200
    assert call(base, "POST", "/update", b"LOAD <http://example.org/x>", {**auth, "Content-Type": "application/sparql-update"})[0] == 400
    assert select(base, "SELECT WHERE {", [], )[0] == 401
    status, _ = call(base, "POST", "/query", urllib.parse.urlencode({"query": "SELECT WHERE {"}).encode(),
                     {**auth, "Content-Type": "application/x-www-form-urlencoded"})
    assert status == 400
    derived = "/data?graph=" + urllib.parse.quote(SHOP + "/inferred", safe="")
    assert call(base, "POST", derived, b"<urn:a> <urn:p> <urn:b> .", {**auth, "Content-Type": "text/turtle"})[0] == 400


def test_a_query_past_its_limit_is_answered_and_others_go_on(service):
    base, auth = service
    call(base, "PUT", "/data?default", filler(3000), {**auth, "Content-Type": "application/n-triples"})
    started = time.monotonic()
    status, body = call(base, "POST", "/query", urllib.parse.urlencode({"query": RUNAWAY, "timeout": "0.5"}).encode(),
                        {**auth, "Content-Type": "application/x-www-form-urlencoded"})
    assert status == 503 and time.monotonic() - started < 3
    started = time.monotonic()
    status, _ = call(base, "POST", "/query", urllib.parse.urlencode({"query": "ASK { <http://example.org/s1> ?p ?o }"}).encode(),
                     {**auth, "Content-Type": "application/x-www-form-urlencoded"})
    assert status == 200 and time.monotonic() - started < 2
    assert json.loads(call(base, "GET", "/health")[1])["abandoned_queries"] == 1


def test_the_watchdog_restarts_the_worker_and_the_data_is_back(tmp_path):
    port = free_port()
    config = tmp_path / "sirdarstore.toml"
    config.write_text(f'bind = "127.0.0.1:{port}"\ndata_dir = "data"\nquery_timeout_s = 1\nhard_timeout_s = 2\n')
    env = {**os.environ, "PYTHONPATH": str(HERE.parent)}
    env.pop("SIRDARSTORE_KEY", None)
    process = subprocess.Popen([sys.executable, "-m", "sirdarstore", "serve", "--config", str(config)], env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"

    def wait_healthy(seconds: float) -> dict:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                status, body = call(base, "GET", "/health", timeout=1)
                if status == 200:
                    return json.loads(body)
            except OSError:
                pass
            time.sleep(0.1)
        raise AssertionError("the service did not answer")

    try:
        wait_healthy(15)
        assert call(base, "PUT", "/data?default", filler(3000), {"Content-Type": "application/n-triples"})[0] == 200
        quads = wait_healthy(5)["quads"]
        assert quads == 3000
        status, _ = call(base, "POST", "/query", urllib.parse.urlencode({"query": RUNAWAY}).encode(),
                         {"Content-Type": "application/x-www-form-urlencoded"})
        assert status == 503
        time.sleep(3.5)  # past the hard limit: the worker has ended and is starting again
        health = wait_healthy(15)
        assert health["quads"] == quads and health["oldest_query_s"] == 0
    finally:
        process.terminate()
        process.wait(timeout=10)


def raw(base: str, request: bytes, half_close: bool = False) -> bytes:
    host, port = base.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(request)
        if half_close:  # the caller stops sending before the body is whole
            sock.shutdown(socket.SHUT_WR)
        sock.settimeout(2)
        got = b""
        try:
            while chunk := sock.recv(65536):
                got += chunk
        except TimeoutError:
            pass
        return got


def test_a_body_is_never_taken_for_a_request_and_a_chunked_put_empties_nothing(service):
    base, auth = service
    graph = "/data?graph=" + urllib.parse.quote("urn:t:kept", safe="")
    assert call(base, "PUT", graph, b"<urn:a> <urn:p> <urn:b> .", {**auth, "Content-Type": "text/turtle"})[0] == 200
    chunk = b"<urn:c> <urn:p> <urn:d> .\n"
    answer = raw(base, b"PUT " + graph.encode() + b" HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer secret\r\n"
                 b"Content-Type: application/n-triples\r\nTransfer-Encoding: chunked\r\n\r\n"
                 + f"{len(chunk):x}".encode() + b"\r\n" + chunk + b"\r\n0\r\n\r\n")
    assert answer.startswith(b"HTTP/1.1 411") and answer.count(b"HTTP/1.1 ") == 1
    assert call(base, "GET", graph, headers={**auth, "Accept": "application/n-triples"})[1].count(b"\n") == 1
    # without a key: one answer, and the request hidden in the body is not run
    hidden = b"POST /admin/checkpoint HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer secret\r\nContent-Length: 0\r\n\r\n"
    answer = raw(base, b"POST /update HTTP/1.1\r\nHost: x\r\nConnection: close\r\nContent-Length: "
                 + str(len(hidden)).encode() + b"\r\n\r\n" + hidden)
    assert answer.startswith(b"HTTP/1.1 401") and answer.count(b"HTTP/1.1 ") == 1
    keyed = b"POST /update HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer secret\r\nContent-Type: application/sparql-update\r\n"
    assert raw(base, keyed + b"Content-Length: -1\r\n\r\n").startswith(b"HTTP/1.1 400")
    # two lengths, and a body that ends before its length: answered 400, and nothing is written
    two = raw(base, keyed + b"Content-Length: 0\r\nContent-Length: 44\r\n\r\nPOST /admin/checkpoint HTTP/1.1\r\nHost: x\r\n\r\n")
    assert two.startswith(b"HTTP/1.1 400") and two.count(b"HTTP/1.1 ") == 1
    cut = b"DELETE WHERE { GRAPH <urn:t:kept> { ?s ?p ?o } }"
    answer = raw(base, keyed + b"Content-Length: " + str(len(cut) + 60).encode() + b"\r\n\r\n" + cut, half_close=True)
    assert answer.startswith(b"HTTP/1.1 400")
    assert call(base, "GET", graph, headers={**auth, "Accept": "application/n-triples"})[1].count(b"\n") == 1
    # SERVICE hidden behind what one reading takes for a comment or for no IRI at all
    for hidden_call in ("SELECT * WHERE { #x\r SERVICE <http://127.0.0.1:9/s> { ?s ?p ?o } }",
                        "SELECT * WHERE { ?s <http://x/\u00a0#> ?o . SERVICE <http://127.0.0.1:9/s> { ?s ?p ?o } }",
                        "SELECT * WHERE { ?s <http://x/\\u0041#> ?o . SERVICE <http://127.0.0.1:9/s> { ?s ?p ?o } }"):
        body = urllib.parse.urlencode({"query": hidden_call}).encode()
        assert call(base, "POST", "/query", body, {**auth, "Content-Type": "application/x-www-form-urlencoded"})[0] == 400
    assert call(base, "PUT", "/data?graph=not%20an%20iri", b"", {**auth, "Content-Type": "text/turtle"})[0] == 400
    assert call(base, "POST", "/update", b"\xff\xfe", {**auth, "Content-Type": "application/sparql-update"})[0] == 400
    service_query = urllib.parse.urlencode({"query": "SELECT * WHERE { SERVICE <http://127.0.0.1:9/s> { ?s ?p ?o } }"}).encode()
    assert call(base, "POST", "/query", service_query, {**auth, "Content-Type": "application/x-www-form-urlencoded"})[0] == 400

"""Measures Sirdarstore on invented data: python bench/run.py [--orders 15000] [--runs 9]

`plain` is pyoxigraph in process with the stated data only and queries that
walk the hierarchy themselves. `sirdarstore` is the service over HTTP with the
RDFS and OWL 2 RL rules switched on and queries that read what was derived.
Both hold the same stated data and must give the same rows.

Starts the service on 127.0.0.1 with its store under out/, and stops it.
Writes out/results.json.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path

import pyoxigraph as ox

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import model  # noqa: E402
from queries import QUESTIONS  # noqa: E402

PORT = 17979
BASE = f"http://127.0.0.1:{PORT}"
NORTH, SOUTH = model.GRAPH_PREFIX + "north", model.GRAPH_PREFIX + "south"
NUMERIC = {"http://www.w3.org/2001/XMLSchema#" + t for t in ("decimal", "integer", "double", "float")}


def http(method, path, body=None, headers=None, timeout=600):
    request = urllib.request.Request(BASE + path, data=body, method=method, headers=headers or {})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, response.read()


def put(graph: str, body: bytes, content_type: str = "application/n-triples") -> tuple[float, dict]:
    start = time.perf_counter()
    _, body = http("PUT", "/data?graph=" + urllib.parse.quote(graph, safe=""), body, {"Content-Type": content_type})
    return time.perf_counter() - start, json.loads(body)


def select(query: str, graphs: list[str], timeout_s=None) -> list[dict]:
    params = [("query", query)] + [("default-graph-uri", g) for g in graphs]
    if timeout_s is not None:
        params.append(("timeout", str(timeout_s)))
    _, raw = http("POST", "/query", urllib.parse.urlencode(params).encode(),
                  {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/sparql-results+json"})
    return json.loads(raw)["results"]["bindings"]


def update(text: str) -> tuple[float, dict]:
    start = time.perf_counter()
    _, body = http("POST", "/update", text.encode(), {"Content-Type": "application/sparql-update"})
    return (time.perf_counter() - start) * 1000, json.loads(body)


def norm(value: str, datatype) -> str:
    return str(Decimal(value).quantize(Decimal("0.01"))) if datatype in NUMERIC else value


def rows(bindings) -> list[tuple]:
    return sorted(tuple(sorted((k, norm(b["value"], b.get("datatype"))) for k, b in row.items())) for row in bindings)


def timed(fn, runs: int):
    result = fn()
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        fn()
        times.append(time.perf_counter() - start)
    return statistics.median(times) * 1000, result


def wait_healthy(seconds: float) -> dict:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            return json.loads(http("GET", "/health", timeout=2)[1])
        except (urllib.error.URLError, OSError):
            time.sleep(0.1)
    raise RuntimeError("the service did not answer")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--orders", type=int, default=15000)
    ap.add_argument("--runs", type=int, default=9)
    args = ap.parse_args()
    out = HERE.parent / "out"
    shutil.rmtree(out / "store", ignore_errors=True)
    out.mkdir(exist_ok=True)
    config = out / "bench.toml"
    config.write_text(f'''bind = "127.0.0.1:{PORT}"
data_dir = "store"
schema_graphs = ["{model.ONTOLOGY_GRAPH}"]
query_timeout_s = 60
hard_timeout_s = 300

[[inference]]
graph_prefix = "{model.GRAPH_PREFIX}"

[reasoning]
rdfs = true
owl_rl = true
''')
    ontology, data = model.ontology_turtle(), model.generate("north", args.orders)
    results: dict = {"orders": args.orders, "runs": args.runs}

    env = {**os.environ, "PYTHONPATH": str(HERE.parent)}
    env.pop("SIRDARSTORE_KEY", None)

    def start():
        return subprocess.Popen([sys.executable, "-m", "sirdarstore", "serve", "--config", str(config)], env=env,
                                stdout=open(out / "service.log", "a"), stderr=subprocess.STDOUT)

    service = start()
    try:
        wait_healthy(20)
        t_schema, _ = put(model.ONTOLOGY_GRAPH, ontology, "text/turtle")
        t_data, written = put(NORTH, data)
        results["load"] = {"schema_s": round(t_schema, 2), "data_with_derivation_s": round(t_data, 2),
                           "stated": written["added"], "derived": written["derived_added"]}
        print("load", results["load"])

        plain = ox.Store()
        plain.load(ontology, format=ox.RdfFormat.TURTLE, to_graph=ox.NamedNode(model.ONTOLOGY_GRAPH))
        plain.load(data, format=ox.RdfFormat.N_TRIPLES, to_graph=ox.NamedNode(NORTH))
        plain_graphs = [ox.NamedNode(model.ONTOLOGY_GRAPH), ox.NamedNode(NORTH)]
        view = [model.ONTOLOGY_GRAPH, model.ONTOLOGY_GRAPH + "/inferred", NORTH, NORTH + "/inferred"]

        def ask_plain(text: str) -> list[dict]:
            raw = plain.query(model.PREFIXES + text, default_graph=plain_graphs).serialize(format=ox.QueryResultsFormat.JSON)
            return json.loads(raw)["results"]["bindings"]

        questions = []
        for q in QUESTIONS:
            ms_plain, rows_plain = timed(lambda: ask_plain(q["plain"]), args.runs)
            ms_derived, rows_derived = timed(lambda: select(model.PREFIXES + q["derived"], view), args.runs)
            entry = {"id": q["id"], "about": q["about"], "rows": len(rows_plain), "plain": round(ms_plain, 1),
                     "sirdarstore": round(ms_derived, 1), "same_rows": rows(rows_plain) == rows(rows_derived)}
            questions.append(entry)
            print(entry)
        results["questions"] = questions

        count_q = model.PREFIXES + "SELECT (COUNT(?o) AS ?n) WHERE { ?o a shop:Garden }"
        n = lambda: int(select(count_q, view)[0]["n"]["value"])  # noqa: E731
        order, day = f"<{model.ID}north/order/new-1>", f"<{model.ID}day/2026-11-10>"
        g = f"GRAPH <{NORTH}>"
        w: dict = {"before": n()}
        w["insert_one_ms"], _ = update(model.PREFIXES + f"INSERT DATA {{ {g} {{ {order} a shop:Purchase , shop:Garden1 ; shop:amount 99.00 ; shop:placedOn {day} }} }}")
        w["after_insert"] = n()
        w["move_to_other_line_ms"], _ = update(model.PREFIXES + f"DELETE DATA {{ {g} {{ {order} a shop:Garden1 }} }} ; INSERT DATA {{ {g} {{ {order} a shop:Kitchen1 }} }}")
        w["after_move"] = n()
        w["own_class_ms"], _ = update(model.PREFIXES + f"INSERT DATA {{ {g} {{ shop:Beekeeping a owl:Class ; rdfs:subClassOf shop:Garden . {order} a shop:Beekeeping }} }}")
        w["after_own_class"] = n()
        w["use_offer_ms"], _ = update(model.PREFIXES + f"INSERT DATA {{ {g} {{ {order} shop:usedOffer <{model.ID}north/offer/3-2-1> }} }}")
        w["credited_to_nodes"] = int(select(model.PREFIXES + f"SELECT (COUNT(?n) AS ?n) WHERE {{ {order} shop:creditedTo ?n }}", view)[0]["n"]["value"])
        w["delete_one_ms"], _ = update(f"DELETE WHERE {{ {g} {{ {order} ?p ?o }} }}")
        w["after_delete"] = n()
        batch = "\n".join(f"<{model.ID}north/order/b{k}> a shop:Purchase , shop:Garden1 ; shop:amount 1.00 ; shop:placedOn {day} ." for k in range(500))
        w["insert_500_ms"], _ = update(model.PREFIXES + f"INSERT DATA {{ {g} {{ {batch} }} }}")
        w["after_500"] = n()
        w = {k: (round(v, 1) if isinstance(v, float) else v) for k, v in w.items()}
        results["writes"] = w
        print("writes", w)

        start_t = time.perf_counter()
        _, body = http("POST", "/admin/verify", b"")
        results["verify"] = {"seconds": round(time.perf_counter() - start_t, 1), "differences": json.loads(body)["differences"]}
        print("verify", results["verify"])

        # two data graphs in one store: each has a derived graph of its own
        put(SOUTH, model.generate("south", 400))
        orders_of = model.PREFIXES + "SELECT (COUNT(DISTINCT ?o) AS ?n) WHERE { ?o a shop:Order . FILTER(STRSTARTS(STR(?o), '%s')) }"
        south_view = [model.ONTOLOGY_GRAPH, model.ONTOLOGY_GRAPH + "/inferred", SOUTH, SOUTH + "/inferred"]
        results["two_graphs"] = {
            "south_has": 400,
            "south_sees_of_its_own": int(select(orders_of % (model.ID + "south/"), south_view)[0]["n"]["value"]),
            "south_sees_of_north": int(select(orders_of % (model.ID + "north/"), south_view)[0]["n"]["value"]),
        }
        print("two graphs", results["two_graphs"])

        # a runaway query is answered at its limit and the service goes on
        start_t = time.perf_counter()
        try:
            select("SELECT (COUNT(*) AS ?n) WHERE { ?a ?b ?c . ?d ?e ?f . ?g ?h ?i }", [NORTH], timeout_s=2)
            outcome = "answered"
        except urllib.error.HTTPError as exc:
            outcome = f"HTTP {exc.code}"
        cut = time.perf_counter() - start_t
        start_t = time.perf_counter()
        select(count_q, view)
        results["timeout"] = {"asked_s": 2, "outcome": outcome, "returned_after_s": round(cut, 2),
                              "next_query_ms": round(1000 * (time.perf_counter() - start_t), 1)}
        print("timeout", results["timeout"])

        # restart: the store comes back from disk, derived graphs included
        before = wait_healthy(5)
        service.terminate()
        service.wait(timeout=20)
        start_t = time.perf_counter()
        service = start()
        after = wait_healthy(60)
        results["restart"] = {"seconds": round(time.perf_counter() - start_t, 2), "quads_before": before["quads"],
                              "quads_after": after["quads"], "count_after": n()}
        print("restart", results["restart"])
    finally:
        service.terminate()
        service.wait(timeout=20)
    (out / "results.json").write_text(json.dumps(results, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

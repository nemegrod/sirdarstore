"""python -m sirdarstore serve --config sirdarstore.toml

`serve` is the supervisor: it starts the worker (the process that holds the
store and answers requests) and starts it again when it ends, which is what
the watchdog does to a query that passes the hard limit. The store comes back
from its snapshot and journal. `worker` runs the worker alone.

The configuration (TOML), every key optional:

    bind = "127.0.0.1:7979"
    data_dir = "data"              # left out: in memory only, nothing survives a restart
    schema_graphs = ["urn:example:ontology"]
    schema_derived_graph = "urn:example:ontology/inferred"   # what follows from the schema alone; this is the default
    query_timeout_s = 30           # a query is answered 503 after this; a request may ask for less
    hard_timeout_s = 120           # a query still running after this ends the worker
    focus_limit = 5000             # a write that touches more nodes derives its whole graph again;
                                   # left out: a quarter of the graph's subjects, from 5,000 to 20,000
    checkpoint_mb = 32             # the journal size at which a snapshot is written
    max_body_mb = 64               # the largest request body
    allow_service = false          # true: queries may use SPARQL SERVICE (the store then calls other servers)
    allow_open = false             # true: may listen beyond this machine without a key
    service_key_env = "SIRDARSTORE_KEY"   # the environment variable that holds the key

    [[inference]]                  # the data graphs that get a derived graph
    graph_prefix = "urn:example:data:"
    derived_suffix = "/inferred"

    [reasoning]                    # the rule sets, each on or off by itself (see reasoner.py)
    rdfs = true
    owl_rl = true
    equality = false               # the owl:sameAs rules of OWL 2 RL
    off = ["rdfs3"]                # single rules switched off, by name

Paths are read from the directory of the configuration file.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path

from .engine import Engine, Inference, Settings, StoreError
from .reasoner import Reasoning, ReasoningError
from .server import EXIT_WATCHDOG, Service, make_server


def load_config(path: Path) -> dict:
    doc = tomllib.loads(path.read_text(encoding="utf-8"))
    base = path.resolve().parent
    bind, reasoning = doc.get("bind", "127.0.0.1:7979"), doc.get("reasoning", {})
    if not isinstance(bind, str) or not isinstance(reasoning, dict) or not isinstance(doc.get("inference", []), list):
        raise ValueError("bind is text, reasoning a table and inference a list of tables")
    host, _, port = bind.rpartition(":")
    return {
        "host": host or "127.0.0.1",
        "port": int(port),
        "settings": Settings(
            data_dir=(base / doc["data_dir"]) if "data_dir" in doc else None,
            schema_graphs=list(doc.get("schema_graphs", [])),
            schema_derived_graph=str(doc.get("schema_derived_graph", "")),
            inference=[Inference(i["graph_prefix"], i.get("derived_suffix", "/inferred")) for i in doc.get("inference", [])],
            focus_limit=int(doc["focus_limit"]) if "focus_limit" in doc else None,
            checkpoint_bytes=int(float(doc.get("checkpoint_mb", 32)) * 1024 * 1024),
            allow_service=bool(doc.get("allow_service", False)),
            reasoning=Reasoning(rdfs=bool(reasoning.get("rdfs", False)), owl_rl=bool(reasoning.get("owl_rl", False)),
                                equality=bool(reasoning.get("equality", False)), off=tuple(reasoning.get("off", []))),
        ),
        "query_timeout_s": float(doc.get("query_timeout_s", 30)),
        "hard_timeout_s": float(doc.get("hard_timeout_s", 120)),
        "max_body": int(float(doc.get("max_body_mb", 64)) * 1024 * 1024),
        "allow_open": bool(doc.get("allow_open", False)),
        "service_key": os.environ.get(doc.get("service_key_env", "SIRDARSTORE_KEY")) or None,
    }


class ConfigError(ValueError):
    """The configuration cannot be used."""


def _local(host: str) -> bool:
    return host in ("localhost", "::1", "[::1]") or host.startswith("127.")


def worker(config_path: Path) -> int:
    log = logging.getLogger("sirdarstore")
    try:
        try:
            config = load_config(config_path)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:  # not TOML, a key missing, a value of the wrong kind
            raise ConfigError(f"the configuration {config_path} could not be read ({type(exc).__name__}: {exc})") from None
        if not config["service_key"]:
            if not _local(config["host"]) and not config["allow_open"]:
                raise ConfigError(f"no service key is set and {config['host']} is not this machine only; "
                                  "set the key, bind to 127.0.0.1, or set allow_open = true")
            log.warning("no service key is set: every caller that reaches %s:%d may read and write",
                        config["host"], config["port"])
        engine = Engine(config["settings"])
        engine.open()
        service = Service(engine, query_timeout_s=config["query_timeout_s"], hard_timeout_s=config["hard_timeout_s"],
                          service_key=config["service_key"], max_body=config["max_body"])
        try:
            server = make_server(service, config["host"], config["port"])
        except OSError as exc:  # the address is taken, or is not one of this machine's
            engine.close()
            raise ConfigError(f"cannot listen on {config['host']}:{config['port']} ({exc})") from None
    except (StoreError, ReasoningError, ConfigError, OSError) as exc:
        log.error("cannot start: %s", exc)
        return 2
    service.start_watchdog()

    def stop(*_) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    logging.getLogger("sirdarstore").info("listening on %s:%d", config["host"], config["port"])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        engine.close()
    return 0


def supervise(config_path: Path) -> int:
    log = logging.getLogger("sirdarstore.supervisor")
    child: subprocess.Popen | None = None
    stopping = False

    def stop(*_) -> None:
        nonlocal stopping
        stopping = True
        if child and child.poll() is None:
            child.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    quick_failures = 0
    while not stopping:
        started = time.monotonic()
        child = subprocess.Popen([sys.executable, "-m", "sirdarstore", "worker", "--config", str(config_path)])
        code = child.wait()
        if stopping:
            break
        if code == 2:  # the worker cannot start: starting it again will not help
            return 2
        quick_failures = quick_failures + 1 if time.monotonic() - started < 5 else 0
        if quick_failures >= 5:
            log.error("the worker ended five times in a row right after starting; giving up")
            return 1
        log.warning("the worker ended (%s); starting it again",
                    "a query passed the hard limit" if code == EXIT_WATCHDOG else f"exit code {code}")
        time.sleep(min(0.2 * 2 ** quick_failures, 5))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="sirdarstore")
    parser.add_argument("command", choices=["serve", "worker"])
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    return supervise(args.config) if args.command == "serve" else worker(args.config)


if __name__ == "__main__":
    sys.exit(main())

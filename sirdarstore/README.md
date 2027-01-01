# Sirdarstore

A graph store with a reasoner, built on [Oxigraph](https://github.com/oxigraph/oxigraph).

Sirdarstore is a Python package on top of `pyoxigraph`. It adds what Oxigraph leaves out on
purpose: RDFS and OWL 2 RL reasoning, kept in **a derived graph per data graph**, so that the
conclusions about one graph never mix with those of another. It runs embedded in a program or as
a SPARQL service of its own.

It is an early version (0.2), with tests and a benchmark. The section Known limits says what is
missing.

## What it is

- **Store.** One pyoxigraph store in memory, kept on disk as a snapshot (`snapshot.nq`) and a
  journal (`journal.jsonl`). A write is acknowledged after its journal record is on disk.
- **Protocol.** SPARQL 1.1 Protocol and Graph Store Protocol over HTTP, so the same client can talk
  to another store that speaks them.
- **Graphs per call.** A read names the graphs it reads (`default-graph-uri`, `named-graph-uri`); a
  write names the graph it writes (`WITH`, `GRAPH`, or `?graph=`). Who may read which graph is the
  caller's business.
- **Keeping graphs apart.** Send both `default-graph-uri` and `named-graph-uri`, with the same
  graphs, on every query: the query then reads those graphs and no others, whatever its text says.
  With only one of the two, or none, the text can reach further: with `GRAPH` when only
  `default-graph-uri` is sent, with `FROM` when only `named-graph-uri` is. An update has no such
  parameters. It reads and writes the graphs its text names, so let the program in front write the
  text of updates, and let it choose the graphs, never the user.
- **Reasoner.** RDFS and OWL 2 RL rules, read from the ontology: the schema graphs and the data
  graph itself, so classes and axioms stated in a data graph count. There is no rules file and no rule outside
  the standard sets. Three sets are switched on or off each by itself, and every rule by its name
  (`sirdarstore/reasoner.py` lists them and what is left out):
  - `rdfs`: six RDFS rules (domain, range, sub properties, sub classes), the same selection as
    Apache Jena's "simple" RDFS level. The RDFS axioms and the rules that only say things about
    classes and properties themselves are left out.
  - `owl_rl`: from the W3C OWL 2 RL rules: equivalent, inverse, symmetric and transitive
    properties, property chains, equivalent classes, `hasValue`, `someValuesFrom`,
    `allValuesFrom`, intersections, unions and `oneOf`. They follow the W3C rule tables
    ([OWL 2 Profiles, section 4.3](https://www.w3.org/TR/owl2-profiles/#Reasoning_in_OWL_2_RL_and_RDF_Graphs_using_Rules)).
  - `equality`: the `owl:sameAs` rules of OWL 2 RL, off unless asked for.
- **A derived graph per data graph.** The schema graphs share one derived graph
  (`<first schema graph>/inferred`), holding what follows from the schema alone: the closure of
  its classes and properties, and conclusions about individuals kept there, such as a code list.
  Every data graph that the configuration names gets a derived graph of its own,
  `<graph>/inferred`, holding only what its own statements add, and never a statement that the
  schema, the schema's derived graph or the data graph already holds. A derivation never reads
  another data graph. A reader gets the conclusions by naming four graphs: the schema, the
  schema's derived graph, the data graph and its derived graph. Leaving the derived graphs out
  gives the stated data alone.
- **Kept up to date.** A write derives again only for the nodes it touches and those whose
  derivation reads them. After a removal, nodes that read each other in a circle are derived
  together, so nothing stays that only old conclusions held up. A change of a schema graph, a
  change of what the rules read from the schema, or a blank node in the change derives the whole
  graph again. That is done beside the derived graph, and what differs is written in one step:
  a reader sees the old derived graph or the new one, never a half built one. Derived statements
  are journaled like stated ones, so a restart derives nothing; a changed configuration derives
  everything again at start.
- **Closed by default.** SPARQL `SERVICE` and `LOAD` are refused, so that the store calls no other
  server (`allow_service = true` opens `SERVICE`; see Known limits). Without a service key it only starts on a
  loopback address, unless `allow_open = true`.
- **Time limit.** A query past its limit is answered 503 at once. The query cannot be stopped
  inside the process, so a watchdog ends the worker when a query passes the hard limit, and the
  supervisor starts it again from disk.

## Use it

Embedded:

```python
from sirdarstore import Engine, Inference, Reasoning, Settings

engine = Engine(Settings(schema_graphs=["urn:example:ontology"], inference=[Inference("urn:example:data:")],
                         reasoning=Reasoning(rdfs=True, owl_rl=True, off=("rdfs3",))))
engine.open()
engine.update("INSERT DATA { GRAPH <urn:example:data:1> { ... } }")
```

As a service:

```bash
pip install .
SIRDARSTORE_KEY=... python -m sirdarstore serve --config sirdarstore.toml
```

`sirdarstore/__main__.py` lists the configuration keys. It needs Python 3.11 or later and
`pyoxigraph`, nothing else, and runs on Linux and macOS (it locks its data directory with
`fcntl`). Without a service key every caller that reaches the address may read and write.

| Request | Does |
|---|---|
| `GET` `POST /query` | A query. `default-graph-uri`, `named-graph-uri`, `timeout` (seconds, at most the configured limit). |
| `POST /update` | An update: `INSERT DATA`, `DELETE DATA`, `DELETE WHERE`, `[WITH] DELETE/INSERT ... WHERE`, `CLEAR`/`DROP GRAPH`. Others are refused with 400. |
| `GET` `PUT` `POST` `DELETE /data?graph=` | One graph as N-Triples, Turtle or RDF/XML. A body is sent with `Content-Length`. |
| `GET /health` | State, sequence number, quads, queries given up on. No key needed. |
| `POST /admin/verify` | Derives every graph from nothing and reports the differences. |
| `POST /admin/checkpoint` | Writes a snapshot and empties the journal. |

An update request is all or nothing: when one operation is refused, the earlier ones are taken back.

## Tests

```bash
pip install pytest
python -m pytest tests -q
```

Seventy tests: the update forms, and the ones that are refused, inference per graph from the
ontology's axioms, writes followed and equal to a full derivation, removals among nodes that hold
each other up, links to and removals beside a node that has many, a type that another fact still
gives, a write that removes and adds, random ontologies with random writes checked against a full
derivation, the rule sets switched by themselves, an axiom in a data graph of its own, an axiom
that is itself derived, values written another way than the store keeps them, service calls
however they are written, individuals in a schema graph, a reader during writes and during a full
derivation, the equality rules, the statements moved to a new store and a move that fails, the
store back from disk, blank nodes over a restart, a damaged journal, a journal record that could
not be written, a changed configuration, the HTTP protocol with malformed requests, the time
limit, and the watchdog restart with the data intact.

## Measured

`python bench/run.py` (2026-12-26, 8 cores). The data is an invented shop: 15,000 orders typed
with their product line and kind, a calendar and campaigns (`bench/model.py`). `plain` is
pyoxigraph in process with the stated data only and queries that walk the class hierarchy and the
calendar themselves, with property paths. `sirdarstore` is the service over HTTP with `rdfs` and
`owl_rl` on and queries that read what was derived (`bench/queries.py`). Median of 9 runs,
milliseconds. Same rows in every case.

| Question | plain | sirdarstore |
|---|---:|---:|
| Q1 Orders per main line in a year | 48 | 94 |
| Q2 Amount per month for one main line | 14 | 42 |
| Q3 Everything that is an order | 84 | 14 |
| Q4 Amount per campaign | 5 | 18 |
| Q5 Returns per main line in one month | 5 | 9 |
| Q6 A whole year, 4,918 orders with day, amount, kind and main line | 677 | 460 |
| Q7 Orders of one sub line (the same query both ways) | 3 | 7 |

Read this as it stands: at this size the gain is shorter queries, not speed. Queries that would
walk the whole hierarchy (Q3, Q6) are faster on derived statements; narrow ones are slower,
because a read goes over four graphs and HTTP (Q7 shows that cost by itself). Every graph read
together costs: with three graphs, leaving out the schema's derived graph, which these questions
do not need, Q1 took 76 ms and Q6 333 ms.

| Write, with the derived graph kept up to date | ms |
|---|---:|
| Add one order | 32 |
| Move it to another product line | 66 |
| State a class of one's own in the data graph and use it | 44 |
| Let it use an offer (credited to offer, promotion and campaign follows) | 44 |
| Delete it | 77 |
| Add 500 orders | 402 |

- Every write figure is one write, with the journal's fsync and HTTP; they vary by some tens of
  milliseconds from run to run.
- First load of 62,700 statements with 83,000 derived: 7.1 s. Restart from disk: 2.2 s.
- A full derivation of one graph (`verify`): 4.0 s. After all the writes it found no difference.
- A runaway query with a 2 s limit: 503 after 2.0 s; the next query took 6 ms.
- Two data graphs in one store: a view of the second held 400 of 400 of its own orders by type
  and 0 of the first's.

## Known limits

- Queries that join on a class variable (`?o a ?main`) are slow in Oxigraph when a node has many
  types (Q1 above).
- The rules that are left out are listed in `sirdarstore/reasoner.py`: among them every rule that
  only reports an inconsistency, and the statements about classes and properties themselves (the
  closure of the schema is used, not written, except for classes and properties of a data graph).
- The reasoner runs its rules as SPARQL queries. A full derivation takes seconds, not
  milliseconds, and the equality rules read widely: a write that touches many `owl:sameAs`
  neighbours falls back to a full derivation.
- A read sees a write whole, its statements together with what follows from them, with one
  exception: a write that makes a whole graph be derived again (a schema change, an axiom in a
  data graph that changes the rules, more nodes touched than `focus_limit`). Its statements are
  seen before what follows from them, and after a schema change the data graphs follow one at a
  time. Each derived graph still changes in one step.
- Oxigraph's store in memory keeps what was removed from it, which makes reads slower and takes
  memory. When as many statements have gone as there are left, and at least 20,000, the write that
  reached that point copies the live ones to a new store: 0.2 s at 63,000 statements, 1 s at
  205,000. Writes wait for it and it takes memory for a second store meanwhile. Reads go on, but
  for the moment the old store is let go (0.04 s and 0.16 s). A program that runs the engine in
  its own process must therefore not hold on to `engine.store`.
- `focus_limit` is a quarter of the graph's subjects, at least 5,000 and at most 20,000, unless it
  is set. Under it a write that touches many nodes is seen whole, and reads wait for it: seconds,
  for thousands of nodes. Set it lower if reads may not wait that long.
- A link to or from a node that has many costs no more than one of a node that has few, as long as
  the ontology says no more about its property than sub properties, equivalents, inverses,
  symmetry, a domain and a range. When a chain starts with the property or it is transitive, all
  that follows about the node is derived again, which takes tenths of a second at 10,000 links.
  With the equality rules on that goes for every property.
- A read that is started while a write is being applied waits for it, tens of milliseconds for
  an ordinary write. A read that had to be started again twice because writes kept coming makes
  the next write wait until it has been started.
- A graph named like a derived graph (a data graph's name with the derived suffix, or with
  `/building` after that) is the store's own. Statements written there while inference was off
  are replaced when inference is switched on; a warning is logged.
- A statement that a data graph states and that also follows from the schema alone is held by
  both the data graph and the schema's derived graph, so a query that reads them together gets
  it twice.
- A derived graph holds statements about the nodes its data graph mentions, also when another
  data graph describes the same node. Nothing is read from the other graph.
- The `WHERE` of an update runs inside the write and has no time limit of its own; the watchdog
  ends the worker when it passes the hard limit.
- pyoxigraph has no switch for `SERVICE`, so a query is checked before it is run: it is refused
  when it can no longer be read with the word replaced by another. This is a safety net and not a
  wall. Where a call to another server must not happen, stop outgoing traffic in the network too.
- Update details that differ from SPARQL 1.1: a blank node in a template that is used in two
  `GRAPH` blocks becomes two nodes, and `USING NAMED` without `USING` leaves the default graph
  as it is.
- The `WHERE` of an update is run once for each `GRAPH` block it writes. An update that would then
  give the blocks different values, with `UUID()`, `STRUUID()`, `RAND()`, `NOW()` or `BNODE()`, is
  refused. Names for new things are best made by the program that writes them.
- A query given up on keeps a core until it ends or the watchdog restarts the worker; the restart
  ends every other request in flight.
- What a write must derive again is worked out by the reasoner for each rule. `verify` is the check.
- Update forms outside the list above are refused, also a variable as the graph of a template.
- One worker process and one service key for everything. No replication, no backup command, no
  metrics, no Windows.
- No access control beyond one service key. Which caller may read which graph is decided by the
  program in front of it.

## Licence and credits

Sirdarstore is licensed like Oxigraph, under either of

- Apache License, Version 2.0 ([LICENSE-APACHE](LICENSE-APACHE))
- MIT license ([LICENSE-MIT](LICENSE-MIT))

at your option. Copyright 2026 Niklas Emegård.

The store, the SPARQL evaluation and the RDF parsers are [Oxigraph](https://github.com/oxigraph/oxigraph)'s,
used through `pyoxigraph`. The RDFS rule selection is that of Apache Jena's simple RDFS level;
the OWL rules follow the W3C OWL 2 RL/RDF rule tables.

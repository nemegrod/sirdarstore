"""Inference per graph, kept up to date, and the store on disk."""

import gc
import re
import sys
import threading

import pyoxigraph as ox
import pytest

from sirdarstore import (Engine, Inference, Reasoning, ReasoningError, Settings, StoreError, UpdateRefused,
                         WriteRefused)
from sirdarstore.update import REMEMBERED, uses_service

PRE = ("PREFIX ex: <http://example.org/>\nPREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>\n"
       "PREFIX owl: <http://www.w3.org/2002/07/owl#>\n")
SCHEMA = "urn:t:schema"
NORTH, SOUTH = "urn:t:shop:north", "urn:t:shop:south"
BOTH = Reasoning(rdfs=True, owl_rl=True)


def make(tmp_path=None, reasoning: Reasoning = BOTH) -> Engine:
    engine = Engine(Settings(data_dir=tmp_path, schema_graphs=[SCHEMA], inference=[Inference("urn:t:shop:")],
                             reasoning=reasoning))
    engine.open()
    return engine


def seed(engine: Engine) -> None:
    # The calendar and the campaigns come from the ontology: a transitive property, an inverse and two chains.
    engine.update(PRE + f"""INSERT DATA {{ GRAPH <{SCHEMA}> {{
        ex:Apples rdfs:subClassOf ex:Fruit . ex:Fruit rdfs:subClassOf ex:Order . ex:Nails rdfs:subClassOf ex:Hardware .
        ex:Hardware rdfs:subClassOf ex:Order .
        ex:inMonth rdfs:subPropertyOf ex:within . ex:within a owl:TransitiveProperty .
        ex:placedOn rdfs:subPropertyOf ex:inPeriod ; rdfs:range ex:Day .
        ex:inPeriod owl:propertyChainAxiom ( ex:placedOn ex:within ) .
        ex:hasPart a owl:TransitiveProperty . ex:partOf owl:inverseOf ex:hasPart .
        ex:usedOffer rdfs:subPropertyOf ex:creditedTo ; rdfs:domain ex:Discounted .
        ex:creditedTo owl:propertyChainAxiom ( ex:usedOffer ex:partOf ) }} }}""")
    for shop, graph in (("north", NORTH), ("south", SOUTH)):
        engine.update(PRE + f"""INSERT DATA {{ GRAPH <{graph}> {{
            ex:{shop}-d1 ex:inMonth ex:{shop}-m1 . ex:{shop}-m1 ex:inMonth ex:{shop}-y1 .
            ex:{shop}-campaign ex:hasPart ex:{shop}-promotion . ex:{shop}-promotion ex:hasPart ex:{shop}-offer .
            ex:{shop}-o1 a ex:Apples ; ex:placedOn ex:{shop}-d1 ; ex:usedOffer ex:{shop}-offer .
            ex:{shop}-o2 a ex:Nails ; ex:placedOn ex:{shop}-d1 }} }}""")


def count(engine: Engine, pattern: str, graphs: list[str]) -> int:
    import json
    import pyoxigraph as ox
    _, body = engine.query(PRE + f"SELECT (COUNT(*) AS ?n) WHERE {{ {pattern} }}", graphs, [],
                           {"solutions": ("json", ox.QueryResultsFormat.JSON), "triples": ("nt", ox.RdfFormat.N_TRIPLES)})
    return int(json.loads(body)["results"]["bindings"][0]["n"]["value"])


def north_view() -> list[str]:
    return [SCHEMA, NORTH, NORTH + "/inferred"]


def test_derived_statements_stay_with_their_graph():
    engine = make()
    seed(engine)
    assert count(engine, "?order a ex:Order", north_view()) == 2  # the two of the other graph are not seen
    assert count(engine, "?order a ex:Fruit", north_view()) == 1
    assert count(engine, "ex:north-o1 ex:inPeriod ?p", north_view()) == 3  # day, month, year
    assert count(engine, "ex:north-o1 ex:creditedTo ?n", north_view()) == 3  # offer, promotion, campaign
    assert count(engine, "ex:north-d1 a ex:Day", north_view()) == 1  # range
    # what is stated is not derived a second time: read together, it is there once
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ ex:north-o1 a ex:Fruit }} }}")
    assert count(engine, "ex:north-o1 a ex:Fruit", north_view()) == 1
    engine.update(PRE + f"DELETE DATA {{ GRAPH <{NORTH}> {{ ex:north-o1 a ex:Fruit }} }}")
    assert count(engine, "ex:north-o1 a ex:Fruit", north_view()) == 1
    assert count(engine, "ex:north-o1 a ex:Discounted", north_view()) == 1  # domain
    assert count(engine, "?s ?p ?o", [SOUTH + "/inferred"]) == count(engine, "?s ?p ?o", [NORTH + "/inferred"])


def test_writes_are_followed_and_match_a_full_derivation():
    engine = make()
    seed(engine)
    g = f"GRAPH <{NORTH}>"
    # move the order to another product line
    engine.update(PRE + f"DELETE DATA {{ {g} {{ ex:north-o1 a ex:Apples }} }} ; INSERT DATA {{ {g} {{ ex:north-o1 a ex:Nails }} }}")
    assert count(engine, "ex:north-o1 a ex:Fruit", north_view()) == 0
    assert count(engine, "ex:north-o1 a ex:Hardware", north_view()) == 1
    # a class stated in the data graph itself, while the store runs
    engine.update(PRE + f"INSERT DATA {{ {g} {{ ex:Pears rdfs:subClassOf ex:Fruit . ex:north-o2 a ex:Pears }} }}")
    assert count(engine, "ex:north-o2 a ex:Fruit", north_view()) == 1
    # the campaign is cut: the offer leaves its promotion, so the campaign is no longer credited
    result = engine.update(PRE + f"DELETE DATA {{ {g} {{ ex:north-promotion ex:hasPart ex:north-offer }} }}")
    assert not result.full_recompute
    assert count(engine, "ex:north-o1 ex:creditedTo ex:north-campaign", north_view()) == 0
    assert count(engine, "ex:north-o1 ex:creditedTo ex:north-offer", north_view()) == 1
    # the month moves to another year: every order of its days follows
    engine.update(PRE + f"WITH <{NORTH}> DELETE {{ ex:north-m1 ex:inMonth ?y }} INSERT {{ ex:north-m1 ex:inMonth ex:north-y2 }} WHERE {{ ex:north-m1 ex:inMonth ?y }}")
    assert count(engine, "?order ex:inPeriod ex:north-y2", north_view()) == 2
    assert count(engine, "?order ex:inPeriod ex:north-y1", north_view()) == 0
    engine.update(PRE + f"DELETE WHERE {{ {g} {{ ex:north-o2 ?p ?o }} }}")
    assert count(engine, "ex:north-o2 ?p ?o", north_view()) == 0
    assert all(diff == [0, 0] for diff in engine.verify().values())


def test_a_schema_change_derives_every_graph_again():
    engine = make()
    seed(engine)
    result = engine.update(PRE + f"INSERT DATA {{ GRAPH <{SCHEMA}> {{ ex:Order rdfs:subClassOf ex:Thing }} }}")
    assert sorted(result.full_recompute) == [NORTH, SOUTH]
    assert count(engine, "?order a ex:Thing", north_view()) == 2


def test_a_refused_write_changes_nothing():
    engine = make()
    seed(engine)
    before = len(engine.store)
    with pytest.raises(WriteRefused):
        engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ ex:north-o9 a ex:Nails }} }} ; "
                            f"INSERT DATA {{ GRAPH <{NORTH}/inferred> {{ ex:x a ex:Fruit }} }}")
    with pytest.raises(UpdateRefused):
        engine.update("LOAD <http://example.org/x>")
    assert len(engine.store) == before
    assert all(diff == [0, 0] for diff in engine.verify().values())


def test_the_store_comes_back_from_disk(tmp_path):
    engine = make(tmp_path)
    seed(engine)
    quads, seq = len(engine.store), engine.seq
    engine.close()
    again = make(tmp_path)
    assert (len(again.store), again.seq) == (quads, seq)
    assert count(again, "ex:north-o1 ex:creditedTo ?n", north_view()) == 3
    again.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ ex:north-o3 a ex:Nails }} }}")
    again.close()
    # a last record that was cut off is dropped; the rest stands
    journal = tmp_path / "journal.jsonl"
    journal.write_bytes(journal.read_bytes() + b'123 {"seq": 99, "d": "", "a": "<urn:a> <urn')
    third = make(tmp_path)
    assert count(third, "ex:north-o3 a ex:Hardware", north_view()) == 1
    third.close()


def test_a_damaged_journal_stops_the_start(tmp_path):
    engine = make(tmp_path)
    seed(engine)
    engine.close()
    journal = tmp_path / "journal.jsonl"
    lines = journal.read_bytes().split(b"\n")
    assert len(lines) > 2
    lines[0] = lines[0][:-5] + b"xxxxx"
    journal.write_bytes(b"\n".join(lines))
    with pytest.raises(StoreError):
        make(tmp_path)


def test_two_processes_cannot_hold_one_store(tmp_path):
    engine = make(tmp_path)
    with pytest.raises(StoreError):
        make(tmp_path)
    engine.close()


def test_a_removal_in_a_circle_leaves_nothing_behind():
    # Three nodes that reach each other through a transitive property: every pair is derived.
    # When one link goes, nothing may stay that only the old derived statements held up.
    engine = make()
    seed(engine)
    g = f"GRAPH <{NORTH}>"
    engine.update(PRE + f"INSERT DATA {{ {g} {{ ex:a ex:hasPart ex:b . ex:b ex:hasPart ex:c . ex:c ex:hasPart ex:a }} }}")
    assert count(engine, "ex:a ex:hasPart ex:a", north_view()) == 1
    result = engine.update(PRE + f"DELETE DATA {{ {g} {{ ex:c ex:hasPart ex:a }} }}")
    assert not result.full_recompute
    assert count(engine, "ex:a ex:hasPart ex:a", north_view()) == 0
    assert count(engine, "ex:a ex:hasPart ex:c", north_view()) == 1
    assert count(engine, "ex:c ex:partOf ex:a", north_view()) == 1
    assert all(diff == [0, 0] for diff in engine.verify().values())


def test_the_rule_sets_are_switched_by_themselves():
    rdfs_only = make(reasoning=Reasoning(rdfs=True))
    seed(rdfs_only)
    assert count(rdfs_only, "?order a ex:Order", north_view()) == 2
    assert count(rdfs_only, "ex:north-o1 ex:inPeriod ?p", north_view()) == 1  # the sub property only, no chain
    owl_without_range = make(reasoning=Reasoning(owl_rl=True, off=("rdfs3",)))
    seed(owl_without_range)
    assert count(owl_without_range, "ex:north-o1 ex:inPeriod ?p", north_view()) == 3
    assert count(owl_without_range, "ex:north-d1 a ex:Day", north_view()) == 0
    nothing = make(reasoning=Reasoning())
    seed(nothing)
    assert count(nothing, "?s ?p ?o", [NORTH + "/inferred"]) == 0
    with pytest.raises(ReasoningError):
        Reasoning(rdfs=True, off=("no-such-rule",))


def test_an_axiom_in_a_data_graph_is_read():
    engine = make()
    seed(engine)
    g = f"GRAPH <{NORTH}>"
    result = engine.update(PRE + f"INSERT DATA {{ {g} {{ ex:shippedWith a owl:SymmetricProperty . ex:north-o1 ex:shippedWith ex:north-o2 }} }}")
    assert result.full_recompute == [NORTH]  # the rules of this graph changed
    assert count(engine, "ex:north-o2 ex:shippedWith ex:north-o1", north_view()) == 1
    assert count(engine, "?s ex:shippedWith ?o", [SCHEMA, SOUTH, SOUTH + "/inferred"]) == 0
    assert all(diff == [0, 0] for diff in engine.verify().values())


def test_the_equality_rules_when_switched_on():
    engine = make(reasoning=Reasoning(rdfs=True, owl_rl=True, equality=True))
    seed(engine)
    g = f"GRAPH <{NORTH}>"
    engine.update(PRE + f"INSERT DATA {{ {g} {{ ex:north-o1 owl:sameAs ex:twin . ex:twin ex:note 'x' }} }}")
    assert count(engine, "ex:twin a ex:Fruit", north_view()) == 1  # the twin gets what the order has
    assert count(engine, "ex:north-o1 ex:note 'x'", north_view()) == 1  # and the other way round
    engine.update(PRE + f"DELETE DATA {{ {g} {{ ex:north-o1 owl:sameAs ex:twin }} }}")
    assert count(engine, "ex:twin a ex:Fruit", north_view()) == 0
    assert all(diff == [0, 0] for diff in engine.verify().values())


def test_a_removal_between_nodes_that_hold_each_other_up_through_an_inverse():
    # The campaign has its offer through the transitive property, the offer its campaign through the
    # inverse: each derived statement can give the other back. When the link goes, both must go.
    engine = make()
    seed(engine)
    g = f"GRAPH <{NORTH}>"
    engine.update(PRE + f"INSERT DATA {{ {g} {{ ex:north-campaign ex:name 'Spring' }} }}")
    result = engine.update(PRE + f"DELETE DATA {{ {g} {{ ex:north-campaign ex:hasPart ex:north-promotion }} }}")
    assert not result.full_recompute
    assert count(engine, "ex:north-campaign ex:hasPart ex:north-offer", north_view()) == 0
    assert count(engine, "ex:north-o1 ex:creditedTo ex:north-campaign", north_view()) == 0
    assert all(diff == [0, 0] for diff in engine.verify().values())
    # the same through a symmetric property that only a sub property gives
    engine.update(PRE + f"""INSERT DATA {{ {g} {{ ex:wifeOf rdfs:subPropertyOf ex:marriedTo . ex:marriedTo a owl:SymmetricProperty .
        ex:eve ex:wifeOf ex:adam ; ex:name 'Eve' . ex:adam ex:name 'Adam' }} }}""")
    assert count(engine, "ex:adam ex:marriedTo ex:eve", north_view()) == 1
    result = engine.update(PRE + f"DELETE DATA {{ {g} {{ ex:eve ex:wifeOf ex:adam }} }}")
    assert not result.full_recompute
    assert count(engine, "?a ex:marriedTo ?b", north_view()) == 0
    assert all(diff == [0, 0] for diff in engine.verify().values())


def test_a_removal_beside_a_node_with_many_links_follows_the_nodes_it_touches():
    # The campaign has far more offers than the limit. Each has its campaign through the inverse, so the
    # campaign reads them all, but only the offer that goes can have held up anything with it.
    engine = make()
    seed(engine)
    engine.settings.focus_limit = 50
    g = f"GRAPH <{NORTH}>"
    offers = " . ".join(f"ex:big ex:hasPart ex:part{n} . ex:part{n} ex:name 'part {n}'" for n in range(300))
    engine.update(PRE + f"INSERT DATA {{ {g} {{ {offers} . ex:north-o1 ex:usedOffer ex:part7 }} }}")
    assert count(engine, "ex:north-o1 ex:creditedTo ex:big", north_view()) == 1
    result = engine.update(PRE + f"DELETE DATA {{ {g} {{ ex:big ex:hasPart ex:part7 }} }}")
    assert not result.full_recompute
    assert count(engine, "ex:part7 ex:partOf ?c", north_view()) == 0
    assert count(engine, "ex:north-o1 ex:creditedTo ex:big", north_view()) == 0
    assert count(engine, "?o ex:partOf ex:big", north_view()) == 299
    assert all(diff == [0, 0] for diff in engine.verify().values())


def test_a_link_to_a_node_with_many_does_not_derive_that_node_again(monkeypatch):
    engine = make()
    engine.update(PRE + f"""INSERT DATA {{ GRAPH <{SCHEMA}> {{ ex:orderedBy owl:inverseOf ex:hasOrder ; rdfs:subPropertyOf ex:involves .
        ex:near a owl:SymmetricProperty . ex:Apples rdfs:subClassOf ex:Fruit }} }}""")
    g = f"GRAPH <{NORTH}>"
    engine.update(PRE + f"INSERT DATA {{ {g} {{ ex:shop a ex:Apples ; " + "; ".join(f"ex:hasOrder ex:o{n}" for n in range(50)) + " } }")
    derived, real = [], engine._fixpoint
    monkeypatch.setattr(engine, "_fixpoint", lambda graph, rules, foci, into=None:
                        derived.extend(foci or []) or real(graph, rules, foci, into))

    def write(text: str, links: int) -> None:
        derived.clear()
        assert not engine.update(PRE + text).full_recompute
        assert "http://example.org/shop" not in derived
        assert count(engine, "?o ex:involves ex:shop", north_view()) == links
        rows = list(engine.store.query(PRE + "SELECT ?o ?p ?x WHERE { ?o ?p ?x . FILTER(?p IN (ex:hasOrder, ex:orderedBy)) }",
                                       default_graph=[ox.NamedNode(NORTH), ox.NamedNode(NORTH + "/inferred")]))
        assert len(rows) == 2 * links  # both directions, and none of them both stated and derived
        assert all(diff == [0, 0] for diff in engine.verify().values())

    write(f"INSERT DATA {{ {g} {{ ex:new a ex:Apples . ex:shop ex:hasOrder ex:new }} }}", 51)
    assert derived == ["http://example.org/new"]
    write(f"INSERT DATA {{ {g} {{ ex:new ex:orderedBy ex:shop }} }}", 51)  # the other direction is stated too,
    write(f"DELETE DATA {{ {g} {{ ex:shop ex:hasOrder ex:new }} }}", 51)  # and holds the link alone,
    write(f"DELETE DATA {{ {g} {{ ex:new ex:orderedBy ex:shop }} }}", 50)  # until it goes as well
    write(f"INSERT DATA {{ {g} {{ ex:shop ex:hasOrder _:b }} }}", 51)  # a node without a name
    write(f"DELETE WHERE {{ {g} {{ ex:shop ex:hasOrder ?o }} }}", 0)
    write(f"INSERT DATA {{ {g} {{ ex:shop ex:near ex:shop , ex:o1 }} }} ; DELETE DATA {{ {g} {{ ex:shop ex:near ex:o1 }} }}", 0)
    assert count(engine, "?a ex:near ?b", north_view()) == 1


def test_a_node_keeps_the_type_that_another_fact_gives_it(monkeypatch):
    engine = make()
    engine.update(PRE + f"""INSERT DATA {{ GRAPH <{SCHEMA}> {{ ex:hasOrder rdfs:domain ex:Shop ; rdfs:range ex:Order .
        ex:Shop rdfs:subClassOf ex:Place . ex:Place owl:equivalentClass ex:Spot }} }}""")
    derived, real = [], engine._fixpoint
    monkeypatch.setattr(engine, "_fixpoint", lambda graph, rules, foci, into=None:
                        derived.extend(foci or []) or real(graph, rules, foci, into))
    g = f"GRAPH <{NORTH}>"
    engine.update(PRE + f"INSERT DATA {{ {g} {{ ex:shop ex:hasOrder ex:o1 , ex:o2 . ex:other ex:hasOrder ex:o2 }} }}")
    for text, again, types in (
            ("INSERT DATA { %s { ex:shop ex:hasOrder ex:o3 } }", ["o3"], 3),
            ("DELETE DATA { %s { ex:shop ex:hasOrder ex:o2 } }", [], 3),  # o2 is still an order of the other shop
            ("DELETE DATA { %s { ex:shop ex:hasOrder ex:o3 } }", ["o3"], 3),
            ("DELETE DATA { %s { ex:shop ex:hasOrder ex:o1 } }", ["o1", "shop"], 0)):
        derived.clear()
        assert not engine.update(PRE + text % g).full_recompute
        assert sorted({iri.rsplit("/", 1)[1] for iri in derived}) == again
        assert count(engine, "ex:shop a ?type", north_view()) == types
        assert all(diff == [0, 0] for diff in engine.verify().values())


def test_a_search_that_is_given_up_ends_in_its_own_thread(monkeypatch):
    # A query of pyoxigraph that is let go in another thread than its own can end the process.
    lost = []
    monkeypatch.setattr(sys, "unraisablehook", lambda args: lost.append(str(args.exc_value)))
    monkeypatch.setattr("sirdarstore.engine.SLICE", 3)
    engine = make()
    seed(engine)
    parts = " . ".join(f"ex:big ex:hasPart ex:part{n}" for n in range(300))
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ {parts} }} }}")

    def remove():
        for n in range(5):
            engine.update(PRE + f"DELETE DATA {{ GRAPH <{NORTH}> {{ ex:big ex:hasPart ex:part{n} }} }}")

    gc.disable()  # what the writer leaves behind is collected here, in this thread
    try:
        writer = threading.Thread(target=remove)
        writer.start()
        writer.join()
        gc.collect()
    finally:
        gc.enable()
    assert lost == []
    assert count(engine, "?o ex:partOf ex:big", north_view()) == 295


def test_a_circle_with_more_nodes_than_the_limit_is_derived_in_full():
    engine = make()
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{SCHEMA}> {{ ex:near a owl:SymmetricProperty , owl:TransitiveProperty }} }}")
    chain = " . ".join(f"ex:n{n} ex:near ex:n{n + 1}" for n in range(20))
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ {chain} }} }}")
    engine.settings.focus_limit = 10
    result = engine.update(PRE + f"DELETE DATA {{ GRAPH <{NORTH}> {{ ex:n9 ex:near ex:n10 }} }}")
    assert result.full_recompute == [NORTH]
    assert count(engine, "ex:n0 ex:near ex:n20", north_view()) == 0
    assert all(diff == [0, 0] for diff in engine.verify().values())


def test_the_limit_grows_with_the_graph_between_its_bounds(monkeypatch):
    monkeypatch.setattr("sirdarstore.engine.FEW", 10)
    monkeypatch.setattr("sirdarstore.engine.MANY", 60)
    engine = make()
    seed(engine)
    made = iter(range(10_000))

    def write(nodes: int) -> bool:
        """Adds a statement about so many new nodes; whether the whole graph was derived for it."""
        data = " . ".join(f"ex:new{next(made)} a ex:Apples" for _ in range(nodes))
        return bool(engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ {data} }} }}").full_recompute)

    assert not write(10) and write(11)  # a small graph: the lower bound
    write(75)  # 102 subjects: a quarter, the new ones counted, is between the bounds
    assert not write(24) and write(45)  # of 126 and of 171
    write(300)  # and here it is above the upper one
    assert not write(60) and write(61)
    engine.settings.focus_limit = 5  # a limit that is set is taken as it is
    assert not write(5) and write(6)
    assert all(diff == [0, 0] for diff in engine.verify().values())


def test_a_journal_record_that_could_not_be_written_leaves_no_trace(tmp_path, monkeypatch):
    import os
    engine = make(tmp_path)
    seed(engine)
    real, calls = os.write, []

    def half(fd, data):  # the disk takes half a record, then fails
        if fd == engine._journal_fd and not calls:
            calls.append(1)
            real(fd, bytes(data)[: len(data) // 2])
            raise OSError(28, "No space left on device")
        return real(fd, data)

    monkeypatch.setattr(os, "write", half)
    with pytest.raises(StoreError):
        engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ ex:north-o7 a ex:Nails }} }}")
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ ex:north-o8 a ex:Nails }} }}")
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ ex:north-o9 a ex:Nails }} }}")
    engine.close()
    again = make(tmp_path)
    assert count(again, "ex:north-o7 a ex:Nails", north_view()) == 0
    assert count(again, "?order a ex:Nails", north_view()) == 3  # o2, o8, o9
    again.close()


def test_a_changed_configuration_derives_everything_again(tmp_path):
    engine = make(tmp_path)
    seed(engine)
    engine.update(PRE + "INSERT DATA { GRAPH <urn:t:more> { ex:Apples rdfs:subClassOf ex:Green } }")
    engine.close()
    wider = Engine(Settings(data_dir=tmp_path, schema_graphs=[SCHEMA, "urn:t:more"],
                            inference=[Inference("urn:t:shop:", "/derived")], reasoning=BOTH))
    wider.open()
    view = [SCHEMA, "urn:t:more", NORTH, NORTH + "/derived"]
    assert count(wider, "ex:north-o1 a ex:Green", view) == 1  # the new schema graph is read
    assert count(wider, "?s ?p ?o", [NORTH + "/inferred"]) == 0  # the graph under the old suffix is gone
    assert all(diff == [0, 0] for diff in wider.verify().values())
    wider.close()


def test_service_is_off_and_blank_nodes_belong_to_their_request():
    engine = make()
    with pytest.raises(UpdateRefused):
        count(engine, "SERVICE <http://127.0.0.1:9/sparql> { ?s ?p ?o }", [NORTH])
    with pytest.raises(UpdateRefused):
        engine.update("INSERT { <urn:a> <urn:p> ?o } WHERE { SERVICE <http://127.0.0.1:9/sparql> { ?s ?p ?o } }")
    with pytest.raises(UpdateRefused):  # an escaped # in a name does not start a comment that hides the keyword
        count(engine, "?s ex:p ex:a\\#b . SERVICE <http://127.0.0.1:9/sparql> { ?s ?p ?o }", [NORTH])
    for value in ("one", "two"):
        engine.update(f"INSERT DATA {{ GRAPH <urn:t:plain> {{ _:b <urn:name> '{value}' }} }}")
    assert count(engine, "SELECT DISTINCT ?s WHERE { ?s <urn:name> ?v }", ["urn:t:plain"]) == 2


def test_individuals_in_a_schema_graph_are_reasoned_over_once_for_all():
    # A shared code list lives in the schema graph. What follows from it alone is in the schema's
    # own derived graph; a data graph's derived graph holds only what its own statements add.
    engine = make()
    engine.update(PRE + f"""INSERT DATA {{ GRAPH <{SCHEMA}> {{
        ex:broader a owl:TransitiveProperty . ex:inAny owl:propertyChainAxiom ( ex:in ex:broader ) .
        ex:Apples ex:broader ex:Fruit . ex:Fruit ex:broader ex:Food .
        ex:EUR a ex:Currency . ex:Currency rdfs:subClassOf ex:Unit .
        ex:Priced owl:onProperty ex:unit ; owl:someValuesFrom ex:Unit }} }}""")
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ ex:t1 ex:in ex:Apples ; ex:unit ex:EUR }} }}")
    shared = SCHEMA + "/inferred"
    assert count(engine, "ex:Apples ex:broader ex:Food", [shared]) == 1
    assert count(engine, "ex:EUR a ex:Unit", [shared]) == 1
    view = [SCHEMA, shared, NORTH, NORTH + "/inferred"]
    assert count(engine, "ex:t1 ex:inAny ?x", view) == 2  # Fruit and Food
    assert count(engine, "ex:t1 a ex:Priced", view) == 1
    assert count(engine, "ex:EUR ?p ?o", [NORTH + "/inferred"]) == 0  # nothing of the schema's is repeated
    with pytest.raises(WriteRefused):
        engine.update(PRE + f"INSERT DATA {{ GRAPH <{shared}> {{ ex:EUR a ex:Coin }} }}")
    # the code list changes: every graph follows
    engine.update(PRE + f"DELETE DATA {{ GRAPH <{SCHEMA}> {{ ex:Fruit ex:broader ex:Food }} }}")
    assert count(engine, "ex:t1 ex:inAny ?x", view) == 1
    assert all(diff == [0, 0] for diff in engine.verify().values())


def test_a_reader_never_sees_a_derived_graph_half_built():
    import threading
    engine = make()
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{SCHEMA}> {{ ex:Apples rdfs:subClassOf ex:Fruit }} }}")
    orders = " . ".join(f"ex:o{n} a ex:Apples" for n in range(3000))
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ {orders} }} }}")
    seen, stop = set(), threading.Event()

    def read() -> None:
        while not stop.is_set():
            seen.add(count(engine, "?order a ex:Fruit", [NORTH + "/inferred"]))

    reader = threading.Thread(target=read)
    reader.start()
    try:
        for n in range(3):  # each derives the whole graph again; nothing derived changes
            result = engine.update(PRE + f"INSERT DATA {{ GRAPH <{SCHEMA}> {{ ex:Pears{n} rdfs:subClassOf ex:Fruit }} }}")
            assert result.full_recompute == [NORTH]
            engine.verify()
    finally:
        stop.set()
        reader.join()
    assert seen == {3000}


def test_a_write_that_removes_and_adds_follows_the_removal_first():
    # The added statement closes a circle through what it gives: the removal must not be held up by it.
    engine = make()
    engine.update(PRE + f"""INSERT DATA {{ GRAPH <{SCHEMA}> {{
        ex:p owl:propertyChainAxiom ( ex:q ex:r ) . ex:r owl:propertyChainAxiom ( ex:u ex:p ) .
        ex:q0 rdfs:subPropertyOf ex:q }} }}""")
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ ex:F ex:q ex:N0 . ex:N0 ex:r ex:O . ex:X ex:u ex:F }} }}")
    assert count(engine, "ex:F ex:p ex:O", [NORTH + "/inferred"]) == 1
    result = engine.update(PRE + f"""DELETE DATA {{ GRAPH <{NORTH}> {{ ex:N0 ex:r ex:O }} }} ;
        INSERT DATA {{ GRAPH <{NORTH}> {{ ex:F ex:q0 ex:X }} }}""")
    assert result.full_recompute == []
    assert count(engine, "?s ?p ex:O", [NORTH + "/inferred"]) == 0
    assert all(diff == [0, 0] for diff in engine.verify().values())


def test_an_axiom_that_is_itself_derived_is_followed():
    engine = make()
    engine.update(PRE + f"""INSERT DATA {{ GRAPH <{SCHEMA}> {{
        ex:Mutual rdfs:subClassOf owl:SymmetricProperty . ex:knows a ex:Mutual . ex:near a owl:SymmetricProperty }} }}""")
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ ex:x ex:other ex:y }} }}")
    result = engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ ex:a ex:knows ex:b }} }}")
    assert result.full_recompute == []
    assert count(engine, "ex:b ex:knows ex:a", [NORTH + "/inferred"]) == 1
    assert all(diff == [0, 0] for diff in engine.verify().values())


def test_blank_nodes_keep_their_names_over_a_restart(tmp_path):
    engine = make(tmp_path)
    engine.update(f"INSERT DATA {{ GRAPH <{NORTH}> {{ <urn:s> <urn:p> [ <urn:name> 'first' ] , [ <urn:name> 'second' ] }} }}")
    engine.checkpoint()
    engine.update(f"DELETE {{ GRAPH <{NORTH}> {{ <urn:s> <urn:p> ?n . ?n <urn:name> 'first' }} }} "
                  f"WHERE {{ GRAPH <{NORTH}> {{ ?n <urn:name> 'first' }} }}")
    before = sorted(str(q) for q in engine.graph_quads(NORTH))
    engine.close()
    again = make(tmp_path)  # the snapshot holds both nodes, the journal takes one of them away by its name
    assert sorted(str(q) for q in again.graph_quads(NORTH)) == before and len(before) == 2
    again.close()


def test_a_reader_never_sees_a_write_half_applied():
    import threading
    engine = make()
    # A rule reads the notes, so that a write of them derives its orders again, and nothing follows from them.
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{SCHEMA}> {{ ex:Apples rdfs:subClassOf ex:Fruit . ex:text owl:propertyChainAxiom ( ex:note ex:in ) }} }}")
    orders = " . ".join(f"ex:o{n} a ex:Apples" for n in range(1500))
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ {orders} }} }}")
    notes = " . ".join(f"ex:o{n} ex:note 'n'" for n in range(1200))
    seen, graphs, stop = set(), set(), threading.Event()

    def read() -> None:
        import json
        import pyoxigraph as ox
        formats = {"solutions": ("json", ox.QueryResultsFormat.JSON), "triples": ("nt", ox.RdfFormat.N_TRIPLES)}
        while not stop.is_set():
            # the derived types, which these writes do not change, and the notes: all of them or none
            seen.add((count(engine, "?order a ex:Fruit", [NORTH + "/inferred"]), count(engine, "?order ex:note ?n", [NORTH])))
            _, body = engine.query("SELECT DISTINCT ?g WHERE { GRAPH ?g { ?s ?p ?o } }", [], [], formats)
            graphs.update(row["g"]["value"] for row in json.loads(body)["results"]["bindings"])

    reader = threading.Thread(target=read)
    reader.start()
    try:
        for _ in range(2):
            assert engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ {notes} }} }}").full_recompute == []
            assert engine.update(PRE + f"DELETE DATA {{ GRAPH <{NORTH}> {{ {notes} }} }}").full_recompute == []
        engine.update(PRE + f"INSERT DATA {{ GRAPH <{SCHEMA}> {{ ex:Pears rdfs:subClassOf ex:Fruit }} }}")  # a whole derivation
    finally:
        stop.set()
        reader.join()
    assert seen <= {(1500, 0), (1500, 1200)}
    assert not any(name.endswith("/building") for name in graphs)


def test_the_statements_move_to_a_new_store_when_as_many_have_gone(tmp_path, monkeypatch):
    monkeypatch.setattr("sirdarstore.engine.WORN", 100)
    engine = make(tmp_path)
    seed(engine)
    engine.update(PRE + f"""INSERT DATA {{ GRAPH <{NORTH}> {{ ex:north-o1 ex:note [ ex:says 'one' ] , [ ex:says 'two' ] }}
        GRAPH <urn:t:emptied> {{ ex:a ex:b ex:c }} }}""")
    engine.update(PRE + f"DELETE DATA {{ GRAPH <urn:t:emptied> {{ ex:a ex:b ex:c }} }}")
    before, graphs, first = set(engine.store), {g.value for g in engine.store.named_graphs()}, engine.store
    half_read = engine.store.quads_for_pattern(None, None, None, ox.NamedNode(NORTH))
    begun = [next(half_read)]
    stores = {id(first): first}  # held here, so that no two have the same id
    for n in range(60):
        order = f"ex:extra{n} a ex:Apples ; ex:placedOn ex:north-d1"
        engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ {order} }} }}")
        engine.update(PRE + f"DELETE DATA {{ GRAPH <{NORTH}> {{ {order} }} }}")
        stores[id(engine.store)] = engine.store
        assert engine._gone < max(100, len(engine.store)) + 20
    assert len(stores) > 2  # again and again
    assert set(engine.store) == before and {g.value for g in engine.store.named_graphs()} == graphs
    assert {*begun, *half_read} == {q for q in before if q.graph_name == ox.NamedNode(NORTH)}  # a read ends where it began
    assert all(diff == [0, 0] for diff in engine.verify().values())
    # the journal names the blank nodes as the new store does
    engine.update(PRE + f"DELETE WHERE {{ GRAPH <{NORTH}> {{ ?s ex:note ?n . ?n ex:says 'one' }} }}")
    left = set(engine.store)
    assert len(left) == len(before) - 2
    engine.close()
    again = make(tmp_path)
    assert set(again.store) == left
    again.close()


def test_a_write_does_not_count_the_statements_of_the_store(monkeypatch):
    # Counting walks the whole store, which would cost more than a small write does.
    monkeypatch.setattr("sirdarstore.engine.WORN", 20)
    engine = make()
    orders = " . ".join(f"ex:o{n} ex:note {n}" for n in range(5000))
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ {orders} }} }}")
    counted = []
    monkeypatch.setattr("sirdarstore.engine.len", lambda of: counted.append(1) or len(of) if isinstance(of, ox.Store)
                        else len(of), raising=False)
    for n in range(300):
        engine.update(PRE + f"DELETE DATA {{ GRAPH <{NORTH}> {{ ex:o{n} ex:note {n} }} }}")
    assert 1 <= len(counted) <= 5


def test_a_journal_of_many_removals_leaves_a_new_store(tmp_path, monkeypatch):
    engine = make(tmp_path)
    seed(engine)
    for n in range(30):
        engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ ex:extra{n} a ex:Apples }} }}")
        engine.update(PRE + f"DELETE DATA {{ GRAPH <{NORTH}> {{ ex:extra{n} a ex:Apples }} }}")
    held = set(engine.store)
    engine.close()
    monkeypatch.setattr("sirdarstore.engine.WORN", 50)
    again = make(tmp_path)
    assert again._gone == 0 and set(again.store) == held
    again.close()


def test_a_copy_that_fails_leaves_the_store_as_it_was(tmp_path, monkeypatch):
    monkeypatch.setattr("sirdarstore.engine.WORN", 1)
    engine = make(tmp_path)
    seed(engine)
    monkeypatch.setattr("sirdarstore.engine.COPIED", -1)  # no slice has that size: the copy raises
    store, size = engine.store, len(engine.store)
    for n in range(40):
        engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ ex:extra{n} a ex:Apples }} }}")
        assert engine.update(PRE + f"DELETE DATA {{ GRAPH <{NORTH}> {{ ex:extra{n} a ex:Apples }} }}").removed == 1
    assert engine.store is store and len(store) == size and engine.broken is None
    monkeypatch.undo()
    engine.close()


def test_a_reader_sees_the_same_while_the_statements_move(monkeypatch):
    monkeypatch.setattr("sirdarstore.engine.WORN", 1)
    monkeypatch.setattr("sirdarstore.engine.COPIED", 50)
    engine = make()
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{SCHEMA}> {{ ex:Apples rdfs:subClassOf ex:Fruit }} }}")
    orders = " . ".join(f"ex:o{n} a ex:Apples" for n in range(1500))
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ {orders} }} }}")
    extra = " . ".join(f"ex:extra{n} a ex:Apples" for n in range(600))
    seen, stores, stop = set(), {}, threading.Event()

    def read() -> None:
        while not stop.is_set():
            seen.add(count(engine, "?order a ex:Apples , ex:Fruit", north_view()))

    readers = [threading.Thread(target=read) for _ in range(3)]
    for reader in readers:
        reader.start()
    try:
        for _ in range(12):
            engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ {extra} }} }}")
            engine.update(PRE + f"DELETE DATA {{ GRAPH <{NORTH}> {{ {extra} }} }}")
            stores[id(engine.store)] = engine.store
    finally:
        stop.set()
        for reader in readers:
            reader.join()
    assert len(stores) > 2
    assert seen == {1500, 2100}


def test_a_reader_never_sees_a_write_to_two_graphs_half_applied():
    # One write to two graphs: the first is derived in full, the second only where the write touches it.
    import threading
    engine = make()
    # A rule reads the notes, so that a write of them derives its orders again, and nothing follows from them.
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{SCHEMA}> {{ ex:Apples rdfs:subClassOf ex:Fruit . ex:text owl:propertyChainAxiom ( ex:note ex:in ) }} }}")
    orders = " . ".join(f"ex:o{n} a ex:Apples" for n in range(1500))
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ {orders} }} }}")
    notes = " . ".join(f"ex:o{n} ex:note 'n'" for n in range(1200))
    seen, stop = set(), threading.Event()

    def read() -> None:
        while not stop.is_set():
            # the derived types, which these writes do not change, and the notes: all of them or none
            seen.add((count(engine, "?order a ex:Fruit", [NORTH + "/inferred"]), count(engine, "?order ex:note ?n", [NORTH])))

    reader = threading.Thread(target=read)
    reader.start()
    try:
        for n in range(2):
            other = f"urn:t:shop:other{n}"  # the first write to a graph derives the whole of it, and so does a blank node
            result = engine.update(PRE + f"INSERT DATA {{ GRAPH <{other}> {{ _:b ex:note 'n' }} GRAPH <{NORTH}> {{ {notes} }} }}")
            assert result.full_recompute == [other]
            result = engine.update(PRE + f"DELETE WHERE {{ GRAPH <{other}> {{ ?s ex:note ?o }} }} ; "
                                         f"DELETE DATA {{ GRAPH <{NORTH}> {{ {notes} }} }}")
            assert result.full_recompute == [other]
    finally:
        stop.set()
        reader.join()
    assert seen <= {(1500, 0), (1500, 1200)}


def objects(engine: Engine, graph: str, predicate: str) -> list[str]:
    import pyoxigraph as ox
    return sorted(q.object.value for q in engine.store.quads_for_pattern(
        None, ox.NamedNode("http://example.org/" + predicate), None, ox.NamedNode(graph)))


@pytest.mark.parametrize("graph", [NORTH, "urn:t:plain"])
@pytest.mark.parametrize("seeded", [True, False])
def test_a_value_written_another_way_than_the_store_keeps_it_stays_deleted(tmp_path, graph, seeded):
    # The store keeps 19.90 as 19.9. One request adds it and then moves it to another property.
    engine = make(tmp_path)
    if seeded:
        engine.update(PRE + f"INSERT DATA {{ GRAPH <{graph}> {{ ex:o0 ex:note 'n' }} }}")
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{graph}> {{ ex:o1 ex:amount 19.90 }} }} ; "
                        f"WITH <{graph}> DELETE {{ ?o ex:amount ?a }} INSERT {{ ?o ex:total ?a }} WHERE {{ ?o ex:amount ?a }}")
    assert (objects(engine, graph, "amount"), objects(engine, graph, "total")) == ([], ["19.9"])
    engine.close()
    engine = make(tmp_path)
    assert (objects(engine, graph, "amount"), objects(engine, graph, "total")) == ([], ["19.9"])
    engine.close()


def test_a_refused_write_leaves_no_value_written_another_way(monkeypatch):
    engine = make()
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ ex:o0 ex:note 'n' }} }}")
    before = set(engine.store)

    def fail(*args):
        raise StoreError("no room")
    monkeypatch.setattr(engine, "_append", fail)
    with pytest.raises(StoreError):
        engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ ex:o1 ex:amount 19.90 }} }} ; "
                            f"DELETE WHERE {{ GRAPH <{NORTH}> {{ ?o ex:amount ?a }} }} ; "
                            f"INSERT DATA {{ GRAPH <{NORTH}> {{ ex:o2 ex:note 'n' }} }}")
    assert set(engine.store) == before


@pytest.mark.parametrize("schema, data, conclusion", [
    ("ex:Mutual rdfs:subClassOf owl:SymmetricProperty", "ex:knows a ex:Mutual . ex:x ex:knows ex:y", "ex:y ex:knows ex:x"),
    ("ex:narrower rdfs:subPropertyOf rdfs:subPropertyOf", "ex:knows ex:narrower ex:met . ex:x ex:knows ex:y", "ex:x ex:met ex:y"),
])
def test_a_rule_that_rests_on_a_derived_axiom_runs_after_it(schema, data, conclusion):
    engine = make()
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{SCHEMA}> {{ {schema} }} }}")
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ {data} }} }}")
    assert count(engine, conclusion, north_view()) == 1
    # A later write that only touches the nodes does not take it away.
    engine.update(PRE + f"INSERT DATA {{ GRAPH <{NORTH}> {{ ex:knows rdfs:label 'k' . ex:x rdfs:label 'x' . ex:y rdfs:label 'y' }} }}")
    assert count(engine, conclusion, north_view()) == 1


def test_a_service_call_is_seen_however_it_is_written():
    engine = make()
    engine.update("INSERT DATA { GRAPH <urn:t:plain> { <urn:a> <urn:n> 1e5 ; <urn:n> true ; <urn:n> 'x' } }")
    call = "SERVICE <http://127.0.0.1:9/sparql> { ?s ?p ?o }"
    for where in (f"<urn:a> <urn:n> 1e5{call}", f"<urn:a> <urn:n> true{call}", f"<urn:a> <urn:n> 'x'{call}",
                  "BIND('a' AS ?a) FILTER(?a<'x>#') SERVICE #c\n<http://127.0.0.1:9/sparql> { ?s ?p ?o }",
                  f"BIND('a' AS ?a) FILTER(?a<'x>#').{call}", call.lower(), call.replace("<", "SILENT <", 1)):
        with pytest.raises(UpdateRefused):
            count(engine, where, ["urn:t:plain"])
        with pytest.raises(UpdateRefused):
            engine.update(f"INSERT {{ GRAPH <urn:t:plain> {{ <urn:a> <urn:q> ?o }} }} WHERE {{ {where} }}")


def test_a_name_or_a_text_that_holds_the_word_service_is_no_call():
    engine = make()
    engine.update(PRE + "INSERT DATA { GRAPH <urn:t:plain> { ex:a ex:myservice <http://example.org/service#b> ; "
                        "ex:note 'SERVICE <http://example.org/> { }' } }")
    assert count(engine, "?service ex:myservice ?Service", ["urn:t:plain"]) == 1
    assert count(engine, "?s ex:note 'SERVICE <http://example.org/> { }' # SERVICE <http://example.org/> {\n", ["urn:t:plain"]) == 1
    engine.update(PRE + "INSERT { GRAPH <urn:t:plain> { ?s ex:seen ?service } } "
                        "WHERE { GRAPH <urn:t:plain> { ?s ex:myservice ?service } }")
    assert objects(engine, "urn:t:plain", "seen") == ["http://example.org/service#b"]


def test_the_answer_about_a_service_call_is_remembered(monkeypatch):
    asked = []
    monkeypatch.setattr("sirdarstore.update._SERVICE", type("Counted", (), {
        "search": lambda _, text: "service" in text.lower(),
        "sub": lambda _, other, text: asked.append(text) or re.sub("service", other, text, flags=re.IGNORECASE)})())
    call = "SELECT * WHERE { SERVICE <http://127.0.0.1:9/remembered> { ?s ?p ?o } }"
    name = "SELECT * WHERE { ?s ?p 'remembered service' }"
    for _ in range(3):
        assert uses_service(call) and not uses_service(name) and not uses_service("SELECT * WHERE { ?s ?p ?o }")
    assert sorted(asked) == sorted([call, name])
    long = name + " #" + "x" * REMEMBERED  # a long query is asked about each time, and not kept
    assert not uses_service(long) and not uses_service(long)
    assert asked.count(long) == 2

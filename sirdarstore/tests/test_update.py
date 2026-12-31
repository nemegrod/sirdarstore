"""The update forms the service takes, and the ones it refuses."""

import pyoxigraph as ox
import pytest

from sirdarstore import update as upd

G = "http://example.org/g"
PRE = "PREFIX ex: <http://example.org/>\n"


def test_insert_data_reads_default_and_graph_blocks():
    steps = upd.parse(PRE + 'INSERT DATA { ex:a ex:p "x; } GRAPH" . GRAPH ex:g { ex:b ex:p 1 ; ex:q ex:c } }')
    quads = upd.data_quads(steps[0].prologue, steps[0].insert)
    assert len(quads) == 3
    assert {q.graph_name for q in quads} == {ox.DefaultGraph(), ox.NamedNode(G)}


def test_with_delete_insert_where_gives_both_sides():
    store = ox.Store()
    store.add(ox.Quad(ox.NamedNode("http://example.org/a"), ox.NamedNode("http://example.org/p"), ox.Literal("old"), ox.NamedNode(G)))
    steps = upd.parse(PRE + "WITH ex:g DELETE { ?s ex:p ?o } INSERT { ?s ex:p 'new' } WHERE { ?s ex:p ?o } ; CLEAR GRAPH <urn:x>")
    assert [s.kind for s in steps] == ["modify", "clear"]
    removed = upd.template_quads(store, steps[0], steps[0].delete)
    added = upd.template_quads(store, steps[0], steps[0].insert)
    assert [q.object.value for q in removed] == ["old"] and [q.object.value for q in added] == ["new"]
    assert added[0].graph_name == ox.NamedNode(G)


def test_delete_where_with_graph_block():
    store = ox.Store()
    store.add(ox.Quad(ox.NamedNode("http://example.org/a"), ox.NamedNode("http://example.org/p"), ox.Literal("v"), ox.NamedNode(G)))
    step = upd.parse(PRE + "DELETE WHERE { GRAPH ex:g { ex:a ?p ?o } }")[0]
    assert len(upd.template_quads(store, step, step.delete)) == 1


@pytest.mark.parametrize("text", [
    "LOAD <http://example.org/file>",
    "CLEAR ALL",
    "INSERT { GRAPH ?g { ?s ?p ?o } } WHERE { ?s ?p ?o }",
    "INSERT DATA { <urn:a> <urn:p> <urn:b> } garbage",
    "",
])
def test_refused(text):
    with pytest.raises(upd.UpdateRefused):
        upd.parse(text)


def quads(text):
    return [q for step in upd.parse(PRE + text) for q in upd.data_quads(step.prologue, step.insert)]


def test_comments_and_missing_dots_around_a_graph_block_lose_nothing():
    assert len(quads("INSERT DATA { ex:a ex:p 1 .  # first\n GRAPH ex:g { ex:b ex:p 2 } \n ex:c ex:p 3 . }")) == 3
    assert len(quads("INSERT DATA { ex:a ex:p 1 # no dot, and a comment last\n}")) == 1
    assert len(quads("INSERT DATA { ex:a ex:p 1 GRAPH ex:g { ex:b ex:p 2 } ex:c ex:p 3 }")) == 3
    assert quads("INSERT DATA { GRAPH ex:g { } }") == []


def test_a_graph_name_is_resolved_against_base_or_refused():
    step = upd.parse("BASE <http://example.org/> INSERT DATA { GRAPH <g1> { <a> <p> <b> } }")[0]
    assert step.insert[0].graph == "http://example.org/g1"
    with pytest.raises(upd.UpdateRefused):
        upd.parse("INSERT DATA { GRAPH <g1> { <urn:a> <urn:p> <urn:b> } }")


def test_using_without_using_named_leaves_no_named_graphs():
    store = ox.Store()
    for graph in ("http://example.org/g1", "http://example.org/g2"):
        store.add(ox.Quad(ox.NamedNode("http://example.org/a"), ox.NamedNode("http://example.org/p"), ox.Literal("v"), ox.NamedNode(graph)))
    step = upd.parse(PRE + "INSERT { GRAPH ex:out { ?s ex:q ?o } } USING ex:g1 WHERE { GRAPH ex:g2 { ?s ex:p ?o } }")[0]
    assert upd.template_quads(store, step, step.insert) == []


@pytest.mark.parametrize("function", ["UUID()", "STRUUID()", "RAND()", "NOW()", "BNODE()", "uuid ( )"])
def test_a_function_with_a_new_value_each_time_is_refused_for_several_graph_blocks(function):
    where = f"WHERE {{ BIND({function} AS ?new) }}"
    with pytest.raises(upd.UpdateRefused):  # the WHERE is run once for each block: the two would not agree
        upd.parse(PRE + f"INSERT {{ GRAPH ex:g {{ ex:a ex:p ?new }} GRAPH ex:h {{ ex:b ex:p ?new }} }} {where}")
    upd.parse(PRE + f"INSERT {{ GRAPH ex:g {{ ex:a ex:p ?new ; ex:q ?new }} }} {where}")


def test_a_new_value_in_the_place_of_an_old_one_is_taken():
    upd.parse(PRE + "WITH ex:g DELETE { ?s ex:at ?old } INSERT { ?s ex:at ?new } WHERE { ?s ex:at ?old BIND(NOW() AS ?new) }")
    upd.parse(PRE + "INSERT { GRAPH ex:g { ?s ex:p ?now } GRAPH ex:h { ?s ex:p ex:uuid } } WHERE { ?s ex:now ?now ; ex:q 'RAND()' }")
    with pytest.raises(upd.UpdateRefused):  # the two sides would not be about the same statements
        upd.parse(PRE + "WITH ex:g DELETE { ?s ex:p ?o } INSERT { ?s ex:q ?o } WHERE { ?s ex:p ?o FILTER(RAND() < 0.5) }")

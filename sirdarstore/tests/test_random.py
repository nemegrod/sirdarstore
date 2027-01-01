"""Random ontologies and random writes: after every write the derived graph must equal a full derivation."""

import random

import pytest

from sirdarstore import Engine, Inference, Reasoning, Settings

PRE = ("PREFIX ex: <http://example.org/>\nPREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>\n"
       "PREFIX owl: <http://www.w3.org/2002/07/owl#>\n")
SCHEMA, GRAPH = "urn:t:schema", "urn:t:data:g"
C = [f"ex:C{n}" for n in range(5)]
P = [f"ex:p{n}" for n in range(5)]
I = [f"ex:i{n}" for n in range(6)]

AXIOMS = {
    "sc": lambda r: f"{r.choice(C)} rdfs:subClassOf {r.choice(C)}",
    "sp": lambda r: f"{r.choice(P)} rdfs:subPropertyOf {r.choice(P)}",
    "dom": lambda r: f"{r.choice(P)} rdfs:domain {r.choice(C)}",
    "rng": lambda r: f"{r.choice(P)} rdfs:range {r.choice(C)}",
    "inv": lambda r: f"{r.choice(P)} owl:inverseOf {r.choice(P)}",
    "sym": lambda r: f"{r.choice(P)} a owl:SymmetricProperty",
    "trans": lambda r: f"{r.choice(P)} a owl:TransitiveProperty",
    "chain": lambda r: f"{r.choice(P)} owl:propertyChainAxiom ( " + " ".join(
        r.choice(P) if r.random() < 0.8 else f"[ owl:inverseOf {r.choice(P)} ]" for _ in range(r.randint(2, 3))) + " )",
    "eqc": lambda r: f"{r.choice(C)} owl:equivalentClass {r.choice(C)}",
    "eqp": lambda r: f"{r.choice(P)} owl:equivalentProperty {r.choice(P)}",
    "hv": lambda r: f"{r.choice(C)} owl:onProperty {r.choice(P)} ; owl:hasValue {r.choice(I + ['1'])}",
    "svf": lambda r: f"{r.choice(C)} owl:onProperty {r.choice(P)} ; owl:someValuesFrom {r.choice(C + ['owl:Thing'])}",
    "avf": lambda r: f"{r.choice(C)} owl:onProperty {r.choice(P)} ; owl:allValuesFrom {r.choice(C)}",
    "int": lambda r: f"{r.choice(C)} owl:intersectionOf ( {' '.join(r.sample(C, r.randint(1, 3)))} )",
    "uni": lambda r: f"{r.choice(C)} owl:unionOf ( {' '.join(r.sample(C, r.randint(1, 3)))} )",
    "oo": lambda r: f"{r.choice(C)} owl:oneOf ( {' '.join(r.sample(I, r.randint(1, 3)))} )",
    "fp": lambda r: f"{r.choice(P)} a owl:FunctionalProperty",
    "ifp": lambda r: f"{r.choice(P)} a owl:InverseFunctionalProperty",
}
EQUALITY = ["fp", "ifp", "sp", "inv", "sym", "trans", "sc"]
LINKS = ["inv", "inv", "sym", "sp", "sp", "eqp", "dom", "chain"]  # what follows between two nodes, and a little beside it


def statement(r: random.Random, equality: bool) -> str:
    kind = r.random()
    if kind < 0.5:
        return f"{r.choice(I)} {r.choice(P)} {r.choice(I)}"
    if kind < 0.7:
        return f"{r.choice(I)} a {r.choice(C)}"
    if kind < 0.8:
        return f"{r.choice(I)} {r.choice(P)} {r.randint(1, 2)}"
    if kind < 0.9:
        return f"{r.choice(C)} rdfs:subClassOf {r.choice(C)}"  # an axiom in the data graph itself
    return f"{r.choice(I)} owl:sameAs {r.choice(I)}" if equality else f"{r.choice(I)} {r.choice(P)} {r.choice(I)}"


@pytest.mark.parametrize("kinds", [[k for k in AXIOMS if k not in ("fp", "ifp")], EQUALITY, LINKS], ids=["all", "equality", "links"])
def test_every_write_leaves_what_a_full_derivation_gives(kinds, monkeypatch):
    equality = kinds is EQUALITY
    for seed in range(40):
        r = random.Random(seed)
        # In every third one the statements are copied to a new store over and over.
        monkeypatch.setattr("sirdarstore.engine.WORN", 1 if seed % 3 == 0 else 20_000)
        engine = Engine(Settings(schema_graphs=[SCHEMA], inference=[Inference("urn:t:data:")],
                                 reasoning=Reasoning(rdfs=True, owl_rl=True, equality=equality)))
        engine.open()
        axioms = " . ".join(AXIOMS[r.choice(kinds)](r) for _ in range(r.randint(2, 6)))
        if seed % 2:  # individuals described in the schema graph, as a shared code list would be
            axioms += " . " + " . ".join(statement(r, equality) for _ in range(r.randint(1, 4)))
        engine.update(PRE + f"INSERT DATA {{ GRAPH <{SCHEMA}> {{ {axioms} }} }}")
        stated: list[str] = []
        for _ in range(12):
            if stated and r.random() < 0.45:
                chosen = r.sample(stated, min(len(stated), r.randint(1, 2)))
                stated = [s for s in stated if s not in chosen]
                write = f"DELETE DATA {{ GRAPH <{GRAPH}> {{ {' . '.join(chosen)} }} }}"
            else:
                chosen = [statement(r, equality) for _ in range(r.randint(1, 3))]
                stated.extend(s for s in chosen if s not in stated)
                write = f"INSERT DATA {{ GRAPH <{GRAPH}> {{ {' . '.join(chosen)} }} }}"
            engine.update(PRE + write)
            assert all(diff == [0, 0] for diff in engine.verify().values()), (seed, axioms, write)

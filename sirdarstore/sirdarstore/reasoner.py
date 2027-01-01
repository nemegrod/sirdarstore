"""The reasoner: RDFS and OWL 2 RL rules, made ready for one graph from its schema.

Three sets, each switched on or off by itself, and every rule by its name:

`rdfs`       six RDFS rules (W3C names): rdfs2 (domain), rdfs3 (range), rdfs5
             and rdfs7 (sub properties), rdfs9 and rdfs11 (sub classes). They
             are the rules of Apache Jena's "simple" RDFS level; Jena's
             default level adds the RDFS axioms and rdfs6, 8, 10, 12 and 13,
             which say things about classes and properties themselves. OWL 2
             RL holds the same six (prp-dom, prp-rng, scm-spo, prp-spo1,
             cax-sco, scm-sco), so they also run when only `owl_rl` is on.
`owl_rl`     from the W3C OWL 2 RL/RDF rules: prp-eqp1/2, prp-symp, prp-inv1/2,
             prp-trp, prp-spo2 (property chains), cax-eqc1/2, cls-hv1, cls-hv2,
             cls-svf1, cls-svf2, cls-avf, cls-int1, cls-int2, cls-uni, cls-oo.
`equality`   the owl:sameAs part of OWL 2 RL: eq-sym, eq-trans, eq-rep-s,
             eq-rep-o, prp-fp, prp-ifp.

Left out: the axiomatic triples, reflexive rdfs:subClassOf and
rdfs:subPropertyOf, rdfs:Resource and owl:Thing typing, container membership,
datatype rules (dt-*), eq-ref, eq-rep-p, prp-ap, prp-key, cls-maxc2,
cls-maxqc3/4, every rule that only reports an inconsistency (it derives
nothing), and the schema rules (scm-*) other than the two above: the
statements about the classes and properties themselves are not written. For
instances what they give follows from the rules that are here, with one
exception: a restriction is not read as a sub class of another restriction on
a wider class or property (scm-svf1/2, scm-avf1/2), so a member of "some owns
Dog" is not concluded to be a member of "some owns Animal".

An axiom that is itself derived is acted on: `compile` is given the derived
graph too, and the engine reads the rules again when a derived statement is
an axiom.

A rule is a SPARQL CONSTRUCT whose template has `?focus` as its only subject.
`compile` reads the schema (the schema graphs, the data graph and what is derived) and gives
each rule what the engine needs to follow a write:

needs    the predicates the rule reads (None: any).
inverse  predicates it reads with the focus as object.
reach    a property path from a focus to the other nodes whose statements it
         reads; `reads` are the predicates it reads there (None: as `needs`).
own      the predicates it reads with the focus as subject (None: as `needs`).
gives    the predicates it concludes (None: any).
links    for a rule that concludes one statement from one, between the same two
         nodes: (premise, conclusion, whether the nodes change places).
types    for rdfs2 and rdfs3: (property, the class it gives its subject or its object).
sig      what it read from the schema, so that a change there is noticed.

Most of what such rules conclude depends on the stated facts between two nodes
and on nothing else. `split` takes that part out of the rules as `Links`, which the
engine settles by looking at the two nodes. A node with many links is then not
derived again for each of them.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, replace
from typing import Optional

import pyoxigraph as ox

VERSION = "1"

RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"
OWL = "http://www.w3.org/2002/07/owl#"

TYPE, FIRST, REST = RDF + "type", RDF + "first", RDF + "rest"
SUB_CLASS, SUB_PROPERTY, DOMAIN, RANGE = (RDFS + n for n in ("subClassOf", "subPropertyOf", "domain", "range"))
SAME = OWL + "sameAs"
T, SC, SP, FI, RE, SA = (f"<{i}>" for i in (TYPE, SUB_CLASS, SUB_PROPERTY, FIRST, REST, SAME))


def _owl(name: str) -> str:
    return f"<{OWL}{name}>"


# A write of one of these may change which rules a graph has, or what they read from the schema.
SCHEMA_PREDICATES = frozenset({SUB_PROPERTY, DOMAIN, RANGE, FIRST, REST})
SCHEMA_TYPES = frozenset(OWL + n for n in ("TransitiveProperty", "SymmetricProperty", "FunctionalProperty",
                                           "InverseFunctionalProperty"))

SETS = {
    "rdfs": ("rdfs5", "rdfs11", "rdfs7", "rdfs2", "rdfs3", "rdfs9"),
    "owl_rl": ("rdfs5", "rdfs11", "rdfs7", "rdfs2", "rdfs3", "rdfs9", "prp-eqp", "prp-inv", "prp-symp", "prp-trp",
               "prp-spo2", "cls-hv1", "cax-eqc", "cls-hv2", "cls-svf1", "cls-svf2", "cls-avf", "cls-int2", "cls-uni",
               "cls-int1", "cls-oo"),
    "equality": ("eq-sym", "eq-trans", "eq-rep-s", "eq-rep-o", "prp-fp", "prp-ifp"),
}
# Properties first, then classes: a rule sees what the rules before it gave in the same pass.
ORDER = ("rdfs5", "rdfs11", "prp-eqp", "rdfs7", "prp-inv", "prp-symp", "prp-trp", "prp-spo2", "eq-sym", "eq-trans",
         "eq-rep-s", "eq-rep-o", "prp-fp", "prp-ifp", "cls-hv1", "rdfs2", "rdfs3", "cax-eqc", "rdfs9", "cls-hv2",
         "cls-svf1", "cls-svf2", "cls-avf", "cls-int2", "cls-uni", "cls-int1", "cls-oo")
RULE_NAMES = frozenset(ORDER)


class ReasoningError(ValueError):
    """The reasoning settings cannot be used."""


@dataclass(frozen=True)
class Reasoning:
    rdfs: bool = False
    owl_rl: bool = False
    equality: bool = False
    off: tuple = ()

    def __post_init__(self):
        unknown = sorted(set(self.off) - RULE_NAMES)
        if unknown:
            raise ReasoningError(f"Unknown rule in 'off': {', '.join(unknown)}. The rules are: {', '.join(ORDER)}.")

    @property
    def active(self) -> bool:
        return bool(self.names())

    def names(self) -> list[str]:
        on = set()
        for name in ("rdfs", "owl_rl", "equality"):
            if getattr(self, name):
                on.update(SETS[name])
        return [n for n in ORDER if n in on and n not in self.off]

    def digest(self) -> str:
        return hashlib.sha256(repr((VERSION, self.names())).encode()).hexdigest() if self.active else "none"


@dataclass(frozen=True)
class Rule:
    name: str
    template: str
    body: str
    needs: Optional[frozenset] = None
    inverse: frozenset = frozenset()
    reach: str = ""
    reads: Optional[frozenset] = None
    sig: str = ""
    own: Optional[frozenset] = None
    gives: Optional[frozenset] = None
    links: tuple = ()
    types: tuple = ()

    def query(self, foci: Optional[list[str]] = None) -> str:
        values = "" if foci is None else "VALUES ?focus { " + " ".join(f"<{iri}>" for iri in foci) + " } "
        return f"CONSTRUCT {{ {self.template} }} WHERE {{ {values}{self.body} }}"

    def reads_there(self, predicate: str) -> bool:
        reads = self.needs if self.reads is None else self.reads
        return reads is None or predicate in reads

    def reads_own(self, predicate: str) -> bool:
        reads = self.needs if self.own is None else self.own
        return reads is None or predicate in reads


@dataclass(frozen=True)
class Links:
    """What follows from the facts between two nodes, for the predicates that nothing else concludes."""
    gives: frozenset = frozenset()  # the predicates that are concluded here and nowhere else
    follows: dict = field(default_factory=dict)  # premise -> ((conclusion, whether the nodes change places), ...)

    def touched(self, predicate: str) -> bool:
        return predicate in self.follows or predicate in self.gives

    def conclude(self, subject, predicate: str, object) -> set[tuple]:
        """The statements (subject, predicate, object) that follow from one fact."""
        out: set[tuple] = set()
        todo = [(subject, predicate, object)]
        while todo:
            s, p, o = todo.pop()
            for conclusion, swap in self.follows.get(p, ()):
                if swap and isinstance(o, ox.Literal):
                    continue
                statement = (o, conclusion, s) if swap else (s, conclusion, o)
                if statement not in out:
                    out.add(statement)
                    todo.append(statement)
        return out


class _Schema:
    def __init__(self, store: ox.Store, dataset: list[ox.NamedNode]):
        self.store, self.dataset = store, dataset

    def rows(self, variables: str, pattern: str) -> list[tuple]:
        names = variables.replace("?", "").split()
        found = self.store.query(f"SELECT DISTINCT {variables} WHERE {{ {pattern} }}", default_graph=self.dataset)
        return sorted((tuple(row[n] for n in names) for row in found), key=lambda r: tuple(str(t) for t in r))

    def objects(self, subject, predicate: str) -> list:
        out = []
        for graph in self.dataset:
            out.extend(q.object for q in self.store.quads_for_pattern(subject, ox.NamedNode(predicate), None, graph))
        return out

    def members(self, head) -> Optional[list]:
        """The members of an RDF list, or None when it is not a well-formed one."""
        out, seen = [], set()
        while head != ox.NamedNode(RDF + "nil"):
            first, rest = self.objects(head, FIRST), self.objects(head, REST)
            if len(first) != 1 or len(rest) != 1 or head in seen:
                return None
            seen.add(head)
            out.append(first[0])
            head = rest[0]
        return out


def _sig(rows) -> str:
    return repr([tuple(str(t) for t in row) for row in rows])


def _iris(rows, column: int = 0) -> frozenset:
    return frozenset(r[column].value for r in rows if isinstance(r[column], ox.NamedNode))


def _alt(paths) -> str:
    return "(" + "|".join(sorted(paths)) + ")"


def _generic(name, schema, variables, pattern, template, body, *, needs=None, extra=(), inverse=False, reach=None,
             reads=None, own=None, gives=frozenset({TYPE}), link=None,
             typed=False):
    """A rule that joins the schema in its own query; active when the schema has rows for it. `link` is
    for a rule from ?p to ?q (or ?p itself) between the same two nodes: whether they change places."""
    rows = schema.rows(variables, pattern)
    properties = _iris(rows)
    if not properties:
        return []
    return [Rule(name, template, body, needs=frozenset(needs) if needs is not None else properties | frozenset(extra),
                 inverse=properties if inverse else frozenset(), reach=reach(properties) if reach else "",
                 reads=reads, sig=_sig(rows), own=own, gives=gives if link is None else _iris(rows, -1),
                 links=() if link is None else tuple((r[0].value, r[-1].value, link) for r in rows
                                                     if all(isinstance(t, ox.NamedNode) for t in r)),
                 types=tuple((r[0].value, r[1]) for r in rows if isinstance(r[0], ox.NamedNode)) if typed else ())]


def _build(name: str, s: _Schema) -> list[Rule]:
    if name == "rdfs5":
        return [Rule(name, f"?focus {SP} ?r", f"?focus {SP}/{SP}+ ?r", needs=frozenset({SUB_PROPERTY}), reach=f"{SP}+",
                     gives=frozenset({SUB_PROPERTY}))]
    if name == "rdfs11":
        return [Rule(name, f"?focus {SC} ?e", f"?focus {SC}/{SC}+ ?e", needs=frozenset({SUB_CLASS}), reach=f"{SC}+",
                     gives=frozenset({SUB_CLASS}))]
    if name == "rdfs7":
        return _generic(name, s, "?p ?q", f"?p {SP}+ ?q . FILTER(?p != ?q)", "?focus ?q ?o",
                        f"?focus ?p ?o . ?p {SP}+ ?q . FILTER(?p != ?q)", link=False)
    if name == "rdfs2":
        return _generic(name, s, "?p ?c", f"?p <{DOMAIN}> ?c", f"?focus {T} ?c", f"?focus ?p ?o . ?p <{DOMAIN}> ?c",
                        typed=True)
    if name == "rdfs3":
        return _generic(name, s, "?p ?c", f"?p <{RANGE}> ?c", f"?focus {T} ?c",
                        f"?s ?p ?focus . ?p <{RANGE}> ?c . FILTER(!isLiteral(?focus))", inverse=True, own=frozenset(),
                        typed=True)
    if name == "rdfs9":
        return [Rule(name, f"?focus {T} ?d", f"?focus {T} ?c . ?c {SC}+ ?d", needs=frozenset({TYPE, SUB_CLASS}),
                     reach=f"{T}/{SC}*", gives=frozenset({TYPE}))]
    if name == "prp-eqp":
        eq = _owl("equivalentProperty")
        return _generic(name, s, "?p ?q", f"?p ({eq}|^{eq}) ?q", "?focus ?q ?o", f"?focus ?p ?o . ?p ({eq}|^{eq}) ?q",
                        link=False)
    if name == "prp-inv":
        inv = _owl("inverseOf")
        return _generic(name, s, "?p ?q", f"?p ({inv}|^{inv}) ?q . FILTER(isIRI(?p) && isIRI(?q))", "?focus ?q ?x",
                        f"?x ?p ?focus . ?p ({inv}|^{inv}) ?q . FILTER(!isLiteral(?focus))", inverse=True,
                        own=frozenset(), link=True)
    if name == "prp-symp":
        sym = _owl("SymmetricProperty")
        return _generic(name, s, "?p", f"?p {T} {sym}", "?focus ?p ?x",
                        f"?x ?p ?focus . ?p {T} {sym} . FILTER(!isLiteral(?focus))", inverse=True,
                        own=frozenset(), link=True)
    if name == "prp-trp":
        rules = []
        for (p,) in s.rows("?p", f"?p {T} {_owl('TransitiveProperty')} . FILTER(isIRI(?p))"):
            rules.append(Rule(f"{name} {p.value}", f"?focus <{p.value}> ?o", f"?focus <{p.value}>/<{p.value}>+ ?o",
                              needs=frozenset({p.value}), reach=f"<{p.value}>+", gives=frozenset({p.value})))
        return rules
    if name == "prp-spo2":
        rules = []
        for p, head in s.rows("?p ?l", f"?p {_owl('propertyChainAxiom')} ?l . FILTER(isIRI(?p))"):
            steps, needs, inverse = [], set(), set()
            for member in s.members(head) or []:
                if isinstance(member, ox.NamedNode):
                    steps.append(f"<{member.value}>")
                    needs.add(member.value)
                else:  # [ owl:inverseOf q ]
                    inverted = [o for o in s.objects(member, OWL + "inverseOf") if isinstance(o, ox.NamedNode)]
                    if len(inverted) != 1:
                        steps = []
                        break
                    steps.append(f"^<{inverted[0].value}>")
                    needs.add(inverted[0].value)
                    inverse.add(inverted[0].value)
            if len(steps) < 2:
                continue
            reach = None  # every proper prefix of the chain
            for step in reversed(steps[:-1]):
                reach = step if reach is None else f"{step}/({reach})?"
            rules.append(Rule(f"{name} {p.value} {' '.join(steps)}", f"?focus <{p.value}> ?o",
                              f"?focus {'/'.join(steps)} ?o", needs=frozenset(needs), inverse=frozenset(inverse),
                              reach=reach, gives=frozenset({p.value}),
                              own=frozenset() if steps[0].startswith("^") else frozenset({steps[0][1:-1]})))
        return rules
    if name == "cax-eqc":
        eq = _owl("equivalentClass")
        rows = s.rows("?c ?d", f"?c ({eq}|^{eq}) ?d")
        return [Rule(name, f"?focus {T} ?d", f"?focus {T} ?c . ?c ({eq}|^{eq}) ?d", needs=frozenset({TYPE}),
                     gives=frozenset({TYPE}), sig=_sig(rows))] if rows else []
    restriction = f"?c {_owl('onProperty')} ?p"
    if name == "cls-hv1":
        rows = s.rows("?c ?p ?v", f"?c {_owl('hasValue')} ?v . {restriction}")
        return [Rule(name, "?focus ?p ?v", f"?focus {T} ?c . ?c {_owl('hasValue')} ?v . {restriction}",
                     needs=frozenset({TYPE}), gives=_iris(rows, 1), sig=_sig(rows))] if rows else []
    if name == "cls-hv2":
        return _generic(name, s, "?p ?c ?v", f"?c {_owl('hasValue')} ?v . {restriction}", f"?focus {T} ?c",
                        f"?c {_owl('hasValue')} ?v . {restriction} . ?focus ?p ?v")
    some, thing = _owl("someValuesFrom"), _owl("Thing")
    if name == "cls-svf1":
        return _generic(name, s, "?p ?c ?d", f"?c {some} ?d . {restriction} . FILTER(?d != {thing})", f"?focus {T} ?c",
                        f"?c {some} ?d . {restriction} . FILTER(?d != {thing}) ?focus ?p ?y . ?y {T} ?d",
                        extra={TYPE}, reach=lambda ps: _alt(f"<{p}>" for p in ps), reads=frozenset({TYPE}))
    if name == "cls-svf2":
        return _generic(name, s, "?p ?c", f"?c {some} {thing} . {restriction}", f"?focus {T} ?c",
                        f"?c {some} {thing} . {restriction} . ?focus ?p ?y")
    if name == "cls-avf":
        every = _owl("allValuesFrom")
        return _generic(name, s, "?p ?c ?d", f"?c {every} ?d . {restriction}", f"?focus {T} ?d",
                        f"?c {every} ?d . {restriction} . ?x ?p ?focus ; {T} ?c . FILTER(!isLiteral(?focus))",
                        extra={TYPE}, inverse=True, reach=lambda ps: _alt(f"^<{p}>" for p in ps), own=frozenset())
    members = f"{RE}*/{FI}"
    if name == "cls-int1":
        both = _owl("intersectionOf")
        rows = s.rows("?c ?l ?m", f"?c {both} ?l . ?l {members} ?m")
        return [Rule(name, f"?focus {T} ?c",
                     f"?c {both} ?l . ?l {FI} ?m1 . ?focus {T} ?m1 . "
                     f"FILTER NOT EXISTS {{ ?l {members} ?m . FILTER NOT EXISTS {{ ?focus {T} ?m }} }}",
                     needs=frozenset({TYPE}), gives=frozenset({TYPE}), sig=_sig(rows))] if rows else []
    if name in ("cls-int2", "cls-uni"):
        of = _owl("intersectionOf" if name == "cls-int2" else "unionOf")
        rows = s.rows("?c ?m", f"?c {of}/{members} ?m")
        if not rows:
            return []
        if name == "cls-int2":
            return [Rule(name, f"?focus {T} ?m", f"?focus {T} ?c . ?c {of}/{members} ?m", needs=frozenset({TYPE}),
                         gives=frozenset({TYPE}), sig=_sig(rows))]
        return [Rule(name, f"?focus {T} ?c", f"?c {of}/{members} ?m . ?focus {T} ?m", needs=frozenset({TYPE}),
                     gives=frozenset({TYPE}), sig=_sig(rows))]
    if name == "cls-oo":
        rows = s.rows("?c ?m", f"?c {_owl('oneOf')}/{members} ?m")
        return [Rule(name, f"?focus {T} ?c", f"?c {_owl('oneOf')}/{members} ?focus", needs=frozenset(),
                     gives=frozenset({TYPE}), sig=_sig(rows))] if rows else []
    same = frozenset({SAME})
    if name == "eq-sym":
        return [Rule(name, f"?focus {SA} ?x", f"?x {SA} ?focus . FILTER(!isLiteral(?focus))", needs=same, inverse=same,
                     gives=same)]
    if name == "eq-trans":
        return [Rule(name, f"?focus {SA} ?z", f"?focus {SA}/{SA}+ ?z . FILTER(?z != ?focus)", needs=same,
                     reach=f"{SA}+", gives=same)]
    if name == "eq-rep-s":
        return [Rule(name, "?focus ?p ?o", f"?s {SA} ?focus . ?s ?p ?o . FILTER(!isLiteral(?focus))", inverse=same,
                     reach=f"^{SA}")]
    if name == "eq-rep-o":
        return [Rule(name, "?focus ?p ?o2", f"?focus ?p ?o . ?o {SA} ?o2", reach="!(<urn:sirdarstore:none>)",
                     reads=same)]
    if name == "prp-fp":
        kind = _owl("FunctionalProperty")
        return _generic(name, s, "?p", f"?p {T} {kind}", f"?focus {SA} ?y",
                        f"?p {T} {kind} . ?x ?p ?focus , ?y . FILTER(?y != ?focus && isIRI(?y) && isIRI(?focus))",
                        inverse=True, reach=lambda ps: _alt(f"^<{p}>" for p in ps), gives=same)
    if name == "prp-ifp":
        kind = _owl("InverseFunctionalProperty")
        return _generic(name, s, "?p", f"?p {T} {kind}", f"?focus {SA} ?y",
                        f"?p {T} {kind} . ?focus ?p ?o . ?y ?p ?o . FILTER(?y != ?focus)", inverse=True,
                        reach=lambda ps: _alt(f"<{p}>/(^<{p}>)?" for p in ps), gives=same)
    raise ReasoningError(f"Unknown rule {name}.")


def compile(store: ox.Store, dataset: list[ox.NamedNode], reasoning: Reasoning) -> tuple[list[Rule], str]:
    """The rules of one graph, read from its schema, and a digest that changes when they do."""
    schema = _Schema(store, dataset)
    rules = [rule for name in reasoning.names() for rule in _build(name, schema)]
    return rules, hashlib.sha256(repr(rules).encode()).hexdigest()


def split(rules: list[Rule]) -> tuple[list[Rule], Links]:
    """The links, and the rules without them. A predicate is a link's when only the rules from one
    statement to one conclude it, from predicates that are stated or a link's themselves. It is then
    never part of a circle. An axiom and rdf:type are left to the rules."""
    steps = [step for rule in rules for step in rule.links]
    others = [rule.gives for rule in rules if not rule.links]
    if not steps or None in others:
        return rules, Links()
    ruled = frozenset().union(*others)
    ruled |= {q for _, q, _ in steps if q == TYPE or q in SCHEMA_PREDICATES or q.startswith(OWL)}
    while more := {q for p, q, _ in steps if p in ruled and q not in ruled}:
        ruled |= more
    follows: dict[str, set] = {}
    for p, q, swap in steps:
        if q not in ruled:
            follows.setdefault(p, set()).add((q, swap))
    links = Links(frozenset(q for _, q, _ in steps if q not in ruled), {p: tuple(sorted(c)) for p, c in follows.items()})
    if not links.gives:
        return rules, links
    left = []
    for rule in rules:
        kept = tuple(step for step in rule.links if step[1] in ruled)
        if rule.links and kept != rule.links:
            if not kept:
                continue
            premises, conclusions = frozenset(p for p, _, _ in kept), frozenset(q for _, q, _ in kept)
            only = ", ".join(f"<{q}>" for q in sorted(conclusions))
            rule = replace(rule, body=f"{rule.body} FILTER({rule.template.split()[1]} IN ({only}))", links=kept, needs=premises,
                           inverse=premises if rule.inverse else rule.inverse, gives=conclusions)
        left.append(rule)
    return left, links


def touches_schema(quad: ox.Quad) -> bool:
    predicate = quad.predicate.value
    if predicate in SCHEMA_PREDICATES or (predicate.startswith(OWL) and predicate != SAME):
        return True
    return predicate == TYPE and isinstance(quad.object, ox.NamedNode) and quad.object.value in SCHEMA_TYPES

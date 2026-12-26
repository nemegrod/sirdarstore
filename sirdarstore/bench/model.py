"""An invented shop: the ontology and the data the benchmark runs on.

Orders are typed with their product line and their kind (rdf:type). The
ontology says what follows from that:

- a sub line is a subclass of its main line, a main line of shop:Order
- shop:within is transitive and holds shop:inMonth and shop:inYear
- shop:inPeriod is the chain shop:placedOn / shop:within
- shop:partOf is the inverse of the transitive shop:hasPart
- shop:creditedTo is the chain shop:usedOffer / shop:partOf

Nothing here comes from a real shop.
"""

from __future__ import annotations

import datetime as dt
import random

SHOP = "http://example.org/shop/"
ID = "http://example.org/shop/id/"
ONTOLOGY_GRAPH = "urn:bench:ontology"
GRAPH_PREFIX = "urn:bench:shop:"
XSD = "http://www.w3.org/2001/XMLSchema#"
RDF_TYPE = "<http://www.w3.org/1999/02/22-rdf-syntax-ns#type>"

PREFIXES = f"""PREFIX shop: <{SHOP}>
PREFIX id: <{ID}>
PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX owl: <http://www.w3.org/2002/07/owl#>
PREFIX xsd: <{XSD}>
"""

MAIN_LINES = ["Garden", "Kitchen", "Tools", "Books", "Toys", "Sports", "Music", "Office"]
SUB_PER_MAIN = 5
KINDS = ["Purchase", "Return"]
YEARS = (2024, 2025, 2026)


def lines() -> list[tuple[str, str]]:
    """(sub line, main line) local names."""
    return [(f"{main}{n}", main) for main in MAIN_LINES for n in range(1, SUB_PER_MAIN + 1)]


def ontology_turtle() -> bytes:
    out = [PREFIXES.replace("PREFIX ", "@prefix ").replace(">\n", "> .\n"), """
shop:Order a owl:Class .
shop:amount a owl:DatatypeProperty ; rdfs:domain shop:Order .

shop:within a owl:ObjectProperty , owl:TransitiveProperty .
shop:inMonth rdfs:subPropertyOf shop:within .
shop:inYear rdfs:subPropertyOf shop:within .
shop:placedOn a owl:ObjectProperty ; rdfs:range shop:Day ; rdfs:subPropertyOf shop:inPeriod .
shop:inPeriod a owl:ObjectProperty ; owl:propertyChainAxiom ( shop:placedOn shop:within ) .

shop:hasPart a owl:ObjectProperty , owl:TransitiveProperty .
shop:partOf a owl:ObjectProperty ; owl:inverseOf shop:hasPart .
shop:usedOffer a owl:ObjectProperty ; rdfs:subPropertyOf shop:creditedTo .
shop:creditedTo a owl:ObjectProperty ; owl:propertyChainAxiom ( shop:usedOffer shop:partOf ) .
"""]
    for kind in KINDS:
        out.append(f"shop:{kind} a owl:Class , shop:Kind ; rdfs:subClassOf shop:Order .\n")
    for main in MAIN_LINES:
        out.append(f"shop:{main} a owl:Class , shop:MainLine ; rdfs:subClassOf shop:Order .\n")
    for sub, main in lines():
        out.append(f"shop:{sub} a owl:Class , shop:SubLine ; rdfs:subClassOf shop:{main} .\n")
    return "".join(out).encode()


def s(name: str) -> str:
    return f"<{SHOP}{name}>"


def i(path: str) -> str:
    return f"<{ID}{path}>"


def generate(shop: str, n_orders: int, seed: int = 7) -> bytes:
    """One shop's graph as N-Triples: a calendar, campaigns and `n_orders` orders."""
    rnd = random.Random(f"{seed}-{shop}")
    out: list[str] = []

    def triple(subject: str, predicate: str, obj: str) -> None:
        out.append(f"{subject} {predicate} {obj} .")

    first, last = dt.date(YEARS[0], 1, 1), dt.date(YEARS[-1], 12, 31)
    days = [first + dt.timedelta(n) for n in range((last - first).days + 1)]
    months: set[str] = set()
    for d in days:
        month = i(f"month/{d.year}-{d.month:02d}")
        triple(i(f"day/{d.isoformat()}"), s("inMonth"), month)
        if month not in months:
            months.add(month)
            triple(month, RDF_TYPE, s("Month"))
            triple(month, s("inYear"), i(f"year/{d.year}"))
    for year in YEARS:
        triple(i(f"year/{year}"), RDF_TYPE, s("Year"))

    offers: list[str] = []
    for c in range(12):
        campaign = i(f"{shop}/campaign/{c}")
        triple(campaign, RDF_TYPE, s("Campaign"))
        for p in range(4):
            promotion = i(f"{shop}/promotion/{c}-{p}")
            triple(promotion, RDF_TYPE, s("Promotion"))
            triple(campaign, s("hasPart"), promotion)
            for o in range(4):
                offer = i(f"{shop}/offer/{c}-{p}-{o}")
                triple(offer, RDF_TYPE, s("Offer"))
                triple(promotion, s("hasPart"), offer)
                offers.append(offer)

    subs = [sub for sub, _main in lines()]
    for n in range(n_orders):
        order = i(f"{shop}/order/{n}")
        returned = rnd.random() < 0.06
        amount = rnd.randint(100, 300_000) / 100
        triple(order, RDF_TYPE, s("Return" if returned else "Purchase"))
        if rnd.random() >= 0.03:  # a few orders have no line yet
            triple(order, RDF_TYPE, s(rnd.choice(subs)))
        triple(order, s("amount"), f'"{-amount if returned else amount:.2f}"^^<{XSD}decimal>')
        triple(order, s("placedOn"), i(f"day/{rnd.choice(days).isoformat()}"))
        if rnd.random() < 0.10:
            triple(order, s("usedOffer"), rnd.choice(offers))
    return ("\n".join(out) + "\n").encode()

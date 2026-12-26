"""The questions, each written twice.

`plain` is what one writes for Oxigraph alone: the query walks the class
hierarchy and the calendar itself, with property paths. `derived` is the same
question when the reasoner has already written what follows: it reads types
and shop:inPeriod directly. Both must give the same rows.
"""

YEAR = "<http://example.org/shop/id/year/2025>"

QUESTIONS = [
    {"id": "Q1", "about": "orders per main line in a year",
     "plain": f"""SELECT ?main (COUNT(?o) AS ?n) WHERE {{
        ?o shop:placedOn/shop:inMonth/shop:inYear {YEAR} ; a/rdfs:subClassOf ?main . ?main a shop:MainLine }} GROUP BY ?main""",
     "derived": f"""SELECT ?main (COUNT(?o) AS ?n) WHERE {{
        ?o shop:inPeriod {YEAR} ; a ?main . ?main a shop:MainLine }} GROUP BY ?main"""},
    {"id": "Q2", "about": "amount per month for one main line",
     "plain": f"""SELECT ?m (SUM(?a) AS ?sum) WHERE {{
        ?o a/rdfs:subClassOf shop:Garden ; shop:amount ?a ; shop:placedOn/shop:inMonth ?m . ?m shop:inYear {YEAR} }} GROUP BY ?m""",
     "derived": f"""SELECT ?m (SUM(?a) AS ?sum) WHERE {{
        ?o a shop:Garden ; shop:amount ?a ; shop:inPeriod ?m . ?m shop:inYear {YEAR} }} GROUP BY ?m"""},
    {"id": "Q3", "about": "everything that is an order",
     "plain": "SELECT (COUNT(DISTINCT ?o) AS ?n) WHERE { ?o a/rdfs:subClassOf* shop:Order }",
     "derived": "SELECT (COUNT(?o) AS ?n) WHERE { ?o a shop:Order }"},
    {"id": "Q4", "about": "amount per campaign",
     "plain": """SELECT ?c (SUM(?a) AS ?sum) WHERE {
        ?o shop:usedOffer/^shop:hasPart+ ?c ; shop:amount ?a . ?c a shop:Campaign } GROUP BY ?c""",
     "derived": """SELECT ?c (SUM(?a) AS ?sum) WHERE {
        ?o shop:creditedTo ?c ; shop:amount ?a . ?c a shop:Campaign } GROUP BY ?c"""},
    {"id": "Q5", "about": "returns per main line in one month",
     "plain": """SELECT ?main (COUNT(?o) AS ?n) (SUM(?a) AS ?sum) WHERE {
        ?o a shop:Return ; shop:amount ?a ; shop:placedOn/shop:inMonth <http://example.org/shop/id/month/2025-03> ; a/rdfs:subClassOf ?main .
        ?main a shop:MainLine } GROUP BY ?main""",
     "derived": """SELECT ?main (COUNT(?o) AS ?n) (SUM(?a) AS ?sum) WHERE {
        ?o a shop:Return ; shop:amount ?a ; shop:inPeriod <http://example.org/shop/id/month/2025-03> ; a ?main .
        ?main a shop:MainLine } GROUP BY ?main"""},
    {"id": "Q6", "about": "a whole year: every order with day, amount, kind and main line",
     "plain": f"""SELECT ?o ?d ?a ?kind ?main WHERE {{
        ?o shop:placedOn ?d ; shop:amount ?a ; a ?kind . ?kind a shop:Kind . ?d shop:inMonth/shop:inYear {YEAR}
        OPTIONAL {{ ?o a/rdfs:subClassOf ?main . ?main a shop:MainLine }} }}""",
     "derived": f"""SELECT ?o ?d ?a ?kind ?main WHERE {{
        ?o shop:inPeriod {YEAR} ; shop:placedOn ?d ; shop:amount ?a ; a ?kind . ?kind a shop:Kind
        OPTIONAL {{ ?o a ?main . ?main a shop:MainLine }} }}"""},
    {"id": "Q7", "about": "orders of one sub line (the same query both ways)",
     "plain": "SELECT ?o ?a WHERE { ?o a shop:Garden1 ; shop:amount ?a }",
     "derived": "SELECT ?o ?a WHERE { ?o a shop:Garden1 ; shop:amount ?a }"},
]

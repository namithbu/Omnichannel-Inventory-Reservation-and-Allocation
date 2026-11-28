"""Level 3 "why this node": every verdict is checked against an independent brute-force search."""
import itertools

from hypothesis import given
from hypothesis import strategies as st

from inventory.allocator import Explanation, SearchLimits, StockLevel, Unfillable, explain
from tests.unit.allocation_oracle import sellable_map
from tests.unit.test_allocator_properties import SETTINGS, instances


def stock(*rows):
    return [StockLevel(r[0], r[1], r[2], r[3] if len(r) > 3 else 0) for r in rows]


PDF_STOCK = stock(("A", "W1", 10), ("B", "W1", 10), ("C", "S7", 10), ("A", "W2", 10), ("B", "W2", 10), ("C", "W2", 10))
PDF_KM = {"W1": 10, "S7": 5, "W2": 40}


def by_node(result: Explanation) -> dict:
    return {v.node_id: v for v in result.candidates}


def test_pdf_example_explains_why_w2_and_not_the_nearer_nodes():
    result = explain({"A": 1, "B": 1, "C": 1}, PDF_STOCK, PDF_KM)
    nodes = by_node(result)
    assert result.plan.node_ids == ("W2",)
    assert nodes["W2"].verdict == "chosen" and nodes["W2"].best_plan_with_node == (1, 40)
    assert nodes["W2"].reason.startswith("chosen: supplies 1 x A, 1 x B, 1 x C")
    # W1 is nearer but holds only A and B: any plan with W1 needs a second shipment (S7 for C).
    assert nodes["W1"].verdict == "not_chosen" and nodes["W1"].best_plan_with_node == (2, 15)
    assert "needs 2 shipments instead of 1" in nodes["W1"].reason
    assert nodes["S7"].best_plan_with_node == (2, 15) and nodes["S7"].supplies == (("C", 1),)


def test_farther_single_node_is_explained_by_distance():
    result = explain({"A": 1}, stock(("A", "NEAR", 5), ("A", "FAR", 5)), {"NEAR": 3, "FAR": 30})
    far = by_node(result)["FAR"]
    assert far.best_plan_with_node == (1, 30) and "27 km more" in far.reason


def test_safety_stock_is_not_offered_as_supply():
    result = explain({"A": 2}, stock(("A", "S7", 3, 2), ("A", "W1", 5)), {"S7": 5, "W1": 20})
    s7 = by_node(result)["S7"]
    assert s7.supplies == (("A", 1),)                 # 3 on hand, 2 safety -> 1 sellable
    assert s7.best_plan_with_node == (2, 25)          # S7 alone cannot fill 2 units
    assert result.plan.node_ids == ("W1",)


def test_tie_is_explained_as_a_tie_break():
    result = explain({"A": 1}, stock(("A", "B-node", 1), ("A", "A-node", 1)), {"B-node": 7, "A-node": 7})
    assert "tie-break" in by_node(result)["B-node"].reason


def test_unfillable_order_has_no_explanation():
    assert isinstance(explain({"A": 5}, stock(("A", "N1", 1)), {"N1": 1}), Unfillable)


def brute_best_with(node, lines, levels, km):
    sellable = sellable_map(levels)
    others = sorted(n for n in km if n != node)
    best = None
    for size in range(0, len(others) + 1):
        for combo in itertools.combinations(others, size):
            nodes = (node, *combo)
            if all(sum(sellable.get((n, s), 0) for n in nodes) >= q for s, q in lines.items()):
                cost = (len(nodes), sum(km[n] for n in nodes))
                best = cost if best is None or cost < best else best
    return best


@SETTINGS
@given(instances())
def test_every_verdict_matches_brute_force(instance):
    lines, levels, km = instance
    result = explain(lines, levels, km, SearchLimits(max_shipments=8), max_alternatives=10)
    if isinstance(result, Unfillable):
        return
    for v in result.candidates:
        assert v.best_plan_with_node == brute_best_with(v.node_id, lines, levels, km), v
        if v.verdict == "chosen":
            assert v.best_plan_with_node == (result.plan.shipment_count, result.plan.total_km)
        else:
            assert v.best_plan_with_node >= (result.plan.shipment_count, result.plan.total_km)

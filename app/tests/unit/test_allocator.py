"""Allocator: worked examples from the problem statement, edge cases, tie-breaks, limits, invalid input."""
import random

import pytest

from inventory.allocator import (
    InvalidAllocationInput, Plan, Quality, SearchLimits, StockLevel, Unfillable, allocate, allocate_greedy,
)
from tests.unit.allocation_oracle import assert_valid_plan, brute_force_optimum


def stock(*rows):
    """rows: (sku, node, available) or (sku, node, available, safety)."""
    return [StockLevel(r[0], r[1], r[2], r[3] if len(r) > 3 else 0) for r in rows]


def plan_of(lines, levels, distances, **limits) -> Plan:
    result = allocate(lines, levels, distances, SearchLimits(**limits))
    assert isinstance(result, Plan), result
    assert_valid_plan(result, lines, levels, distances)
    return result


# --- 1, 2. Worked example from the PDF: greedy splits, optimal ships once ---------------------------------

PDF_LINES = {"A": 1, "B": 1, "C": 1}
PDF_STOCK = stock(("A", "W1", 10), ("B", "W1", 10), ("C", "S7", 10),
                  ("A", "W2", 10), ("B", "W2", 10), ("C", "W2", 10))
PDF_KM = {"W1": 10, "S7": 5, "W2": 40}


def test_pdf_example_ships_everything_from_w2():
    plan = plan_of(PDF_LINES, PDF_STOCK, PDF_KM)
    assert plan.node_ids == ("W2",)
    assert plan.total_km == 40
    assert plan.quality is Quality.OPTIMAL


def test_pdf_example_greedy_uses_w1_and_s7():
    greedy = allocate_greedy(PDF_LINES, PDF_STOCK, PDF_KM)
    assert isinstance(greedy, Plan)
    assert set(greedy.node_ids) == {"W1", "S7"}
    assert greedy.shipment_count == 2 > plan_of(PDF_LINES, PDF_STOCK, PDF_KM).shipment_count


def test_greedy_splits_into_three_where_two_suffice():
    # Nearest node per line: A->N1, B->N2, C->N3 (3 shipments). Optimal: F1 has A+B, N3 has C (2).
    lines = {"A": 1, "B": 1, "C": 1}
    levels = stock(("A", "N1", 1), ("B", "N2", 1), ("C", "N3", 1), ("A", "F1", 1), ("B", "F1", 1))
    km = {"N1": 1, "N2": 2, "N3": 3, "F1": 50}
    greedy = allocate_greedy(lines, levels, km)
    assert greedy.shipment_count == 3
    plan = plan_of(lines, levels, km)
    assert plan.shipment_count == 2 and set(plan.node_ids) == {"F1", "N3"}


# --- 3, 4. Single node; multiple lines with different stock distributions -----------------------------------

def test_single_line_single_node_takes_the_nearest():
    plan = plan_of({"A": 2}, stock(("A", "FAR", 5), ("A", "NEAR", 5)), {"FAR": 30, "NEAR": 3})
    assert plan.node_ids == ("NEAR",)
    assert plan.shipments[0].lines == (("A", 2),)


def test_multiple_lines_spread_across_nodes():
    lines = {"A": 2, "B": 1, "C": 3}
    levels = stock(("A", "X", 2), ("B", "X", 1), ("C", "Y", 3), ("C", "X", 1), ("A", "Y", 1))
    km = {"X": 10, "Y": 20}
    plan = plan_of(lines, levels, km)
    assert plan.shipment_count == 2
    assert plan == plan_of(lines, levels, km)  # stable
    optimum = brute_force_optimum(lines, levels, km)
    assert (plan.shipment_count, plan.total_km, frozenset(plan.node_ids)) == optimum


def test_fewer_shipments_beats_shorter_distance():
    # Two near nodes (1 km each) vs one far node (100 km): one shipment wins.
    lines = {"A": 1, "B": 1}
    levels = stock(("A", "N1", 1), ("B", "N2", 1), ("A", "FAR", 1), ("B", "FAR", 1))
    plan = plan_of(lines, levels, {"N1": 1, "N2": 1, "FAR": 100})
    assert plan.node_ids == ("FAR",)


# --- 5. Safety stock ---------------------------------------------------------------------------------------

def test_pdf_safety_stock_example_uses_another_node():
    # S7 has 3 of A with safety stock 2 -> only 1 sellable. A request for 2 must go elsewhere.
    levels = stock(("A", "S7", 3, 2), ("A", "W1", 5))
    plan = plan_of({"A": 2}, levels, {"S7": 5, "W1": 20})
    assert plan.node_ids == ("W1",)


def test_one_unit_above_safety_is_usable():
    plan = plan_of({"A": 1}, stock(("A", "S7", 3, 2), ("A", "W1", 5)), {"S7": 5, "W1": 20})
    assert plan.node_ids == ("S7",)


def test_safety_stock_larger_than_available_means_nothing_sellable():
    result = allocate({"A": 1}, stock(("A", "S1", 2, 5)), {"S1": 1})
    assert result == Unfillable((("A", 1),))


# --- 6. Insufficient inventory -----------------------------------------------------------------------------

def test_unfillable_reports_every_short_line():
    levels = stock(("A", "N1", 2), ("A", "N2", 1), ("B", "N1", 5), ("C", "N2", 1, 1))
    result = allocate({"A": 5, "B": 5, "C": 1}, levels, {"N1": 1, "N2": 2})
    assert result == Unfillable((("A", 2), ("C", 1)))


def test_unknown_sku_is_unfillable():
    assert allocate({"Z": 1}, stock(("A", "N1", 5)), {"N1": 1}) == Unfillable((("Z", 1),))


def test_greedy_reports_the_same_shortfall():
    levels = stock(("A", "N1", 2))
    assert allocate_greedy({"A": 3}, levels, {"N1": 1}) == Unfillable((("A", 1),))


# --- 7. A line split across nodes --------------------------------------------------------------------------

def test_line_larger_than_any_node_is_split_optimally():
    # Need 5 A. Pairs: {N3,N1} = 2+3 units, 6 km (best); {N3,N2} 11 km; {N1,N2} 15 km.
    levels = stock(("A", "N1", 3), ("A", "N2", 3), ("A", "N3", 2))
    plan = plan_of({"A": 5}, levels, {"N1": 5, "N2": 10, "N3": 1})
    assert plan.node_ids == ("N3", "N1")
    assert [s.lines for s in plan.shipments] == [(("A", 2),), (("A", 3),)]  # nearest first


def test_quantity_split_across_two_nodes_with_safety_stock():
    # 4 units needed; S1 sells 1 (3 - safety 2), W1 sells 3.
    levels = stock(("A", "S1", 3, 2), ("A", "W1", 3))
    plan = plan_of({"A": 4}, levels, {"S1": 1, "W1": 9})
    assert plan.picks() == (("A", "S1", 1), ("A", "W1", 3))


# --- 8. Ties ------------------------------------------------------------------------------------------------

def test_equal_distance_single_nodes_pick_lower_node_id():
    levels = stock(("A", "B-node", 1), ("A", "A-node", 1))
    plan = plan_of({"A": 1}, levels, {"B-node": 7, "A-node": 7})
    assert plan.node_ids == ("A-node",)


def test_equal_total_distance_sets_use_lexicographic_km_node_key():
    # Order A=2, B=2. The only feasible pairs are {X(5), Y(15)} and {Z(10), W(10)}: both 20 km.
    # Sorted keys: [(5,X),(15,Y)] < [(10,W),(10,Z)], so {X, Y} wins.
    lines = {"A": 2, "B": 2}
    levels = stock(("A", "X", 2), ("B", "Y", 2), ("A", "Z", 1), ("B", "Z", 1), ("A", "W", 1), ("B", "W", 1))
    km = {"X": 5, "Y": 15, "Z": 10, "W": 10}
    plan = plan_of(lines, levels, km)
    assert set(plan.node_ids) == {"X", "Y"} and plan.total_km == 20
    assert brute_force_optimum(lines, levels, km)[2] == frozenset({"X", "Y"})


def test_equal_total_distance_and_equal_kms_fall_back_to_node_id():
    # A=2 from two 1-unit nodes: {X(5),W(10)} and {X(5),Z(10)} both 15 km -> W sorts before Z.
    levels = stock(("A", "X", 1), ("A", "Y", 1), ("A", "Z", 1), ("A", "W", 1))
    plan = plan_of({"A": 2}, levels, {"X": 5, "Y": 15, "Z": 10, "W": 10})
    assert plan.node_ids == ("X", "W")


# --- 9. Determinism -----------------------------------------------------------------------------------------

def test_same_input_gives_identical_plan_1000_times():
    rng = random.Random(7)
    nodes = [f"N{i:03d}" for i in range(60)]
    km = {n: rng.randint(1, 30) for n in nodes}  # many equal distances on purpose
    levels = stock(*[(sku, n, rng.randint(0, 2)) for n in nodes for sku in "ABCD" if rng.random() < 0.4])
    lines = {"A": 2, "B": 1, "C": 2, "D": 1}
    first = plan_of(lines, levels, km)
    for _ in range(1000):
        assert allocate(lines, levels, km) == first


def test_input_order_does_not_change_the_plan():
    rng = random.Random(11)
    nodes = [f"N{i}" for i in range(30)]
    km = {n: rng.randint(1, 5) for n in nodes}
    levels = stock(*[(sku, n, rng.randint(0, 3)) for n in nodes for sku in "ABC"])
    lines = {"A": 3, "B": 2, "C": 1}
    expected = allocate(lines, levels, km)
    for _ in range(20):
        shuffled = levels[:]
        rng.shuffle(shuffled)
        reordered_lines = dict(reversed(list(lines.items())))
        reordered_km = dict(reversed(list(km.items())))
        assert allocate(reordered_lines, shuffled, reordered_km) == expected


# --- 10. Boundaries and invalid input -------------------------------------------------------------------------

def test_zero_km_node_is_allowed():
    assert plan_of({"A": 1}, stock(("A", "LOCAL", 1)), {"LOCAL": 0}).total_km == 0


def test_irrelevant_nodes_need_no_distance():
    # Node X only holds an unrequested SKU, and Y holds zero sellable units: neither needs a distance.
    levels = stock(("Z", "X", 9), ("A", "Y", 1, 1), ("A", "W", 1))
    assert plan_of({"A": 1}, levels, {"W": 4}).node_ids == ("W",)


def test_stock_rows_for_other_skus_are_ignored():
    levels = stock(("A", "N1", 1), ("Z", "N1", 100), ("Z", "N2", 100))
    assert plan_of({"A": 1}, levels, {"N1": 1, "N2": 1}).picks() == (("A", "N1", 1),)


@pytest.mark.parametrize("lines, levels, km, message", [
    ({}, [], {}, "no lines"),
    ({"A": 0}, [], {}, "quantity"),
    ({"A": -1}, [], {}, "quantity"),
    ({"A": True}, [], {}, "quantity"),
    ({"A": 1.5}, [], {}, "quantity"),
    ({"": 1}, [], {}, "sku"),
    ({"A": 1}, stock(("A", "N1", -1)), {"N1": 1}, "available"),
    ({"A": 1}, stock(("A", "N1", 1, -1)), {"N1": 1}, "safety_stock"),
    ({"A": 1}, stock(("A", "N1", 1), ("A", "N1", 2)), {"N1": 1}, "duplicate"),
    ({"A": 1}, stock(("A", "N1", 1)), {}, "no distance"),
    ({"A": 1}, stock(("A", "N1", 1)), {"N1": -3}, "distance"),
])
def test_invalid_input_is_rejected(lines, levels, km, message):
    with pytest.raises(InvalidAllocationInput, match=message):
        allocate(lines, levels, km)


@pytest.mark.parametrize("kwargs", [{"max_shipments": 0}, {"budget": 0}, {"max_shipments": 2.0}])
def test_invalid_limits_are_rejected(kwargs):
    with pytest.raises(InvalidAllocationInput):
        SearchLimits(**kwargs)


# --- 11. Search limits: results are labelled honestly ---------------------------------------------------------

def five_separate_nodes():
    lines = {s: 1 for s in "ABCDE"}
    levels = stock(*[(s, f"N{s}", 1) for s in "ABCDE"])
    return lines, levels, {f"N{s}": i for i, s in enumerate("ABCDE", start=1)}


def test_order_needing_more_than_k_shipments_falls_back_and_says_so():
    lines, levels, km = five_separate_nodes()
    plan = plan_of(lines, levels, km, max_shipments=4)
    assert plan.quality is Quality.HEURISTIC
    assert plan.stats.strategy == "greedy_set_cover"
    assert plan.min_shipments_lower_bound == 5       # proven: no set of <= 4 nodes can fill it
    assert plan.shipment_count == 5


def test_raising_k_makes_the_same_order_exact():
    lines, levels, km = five_separate_nodes()
    plan = plan_of(lines, levels, km, max_shipments=5)
    assert plan.quality is Quality.OPTIMAL and plan.shipment_count == 5


def hard_instance(seed=3, nodes=120):
    """Many small nodes each holding a few SKUs: the best plan needs several nodes, so the search works."""
    rng = random.Random(seed)
    names = [f"N{i:03d}" for i in range(nodes)]
    km = {n: rng.randint(1, 100) for n in names}
    levels = stock(*[(sku, n, 1) for n in names for sku in "ABCDEF" if rng.random() < 0.3])
    return {sku: 1 for sku in "ABCDEF"}, levels, km


def test_tiny_budget_never_claims_optimality():
    lines, levels, km = hard_instance()
    plan = plan_of(lines, levels, km, budget=25)
    assert plan.stats.budget_exhausted
    assert plan.quality is not Quality.OPTIMAL
    assert plan.stats.search_steps == 25


def test_large_budget_on_the_same_instance_is_optimal_and_no_worse():
    lines, levels, km = hard_instance()
    exact = plan_of(lines, levels, km, budget=2_000_000, max_shipments=6)
    rough = plan_of(lines, levels, km, budget=25, max_shipments=6)
    assert exact.quality is Quality.OPTIMAL
    assert (exact.shipment_count, exact.total_km) <= (rough.shipment_count, rough.total_km)


def test_budget_exhausted_after_finding_a_k_set_reports_min_shipments():
    # Find a budget that runs out inside the level that holds the optimum: the label must be
    # MIN_SHIPMENTS (count proven) and never OPTIMAL.
    lines, levels, km = hard_instance()
    exact = plan_of(lines, levels, km, budget=2_000_000, max_shipments=6)
    seen = set()
    # Walk down from just below the full effort: the first budget that stops inside the final level,
    # after a feasible set was found, must be labelled MIN_SHIPMENTS.
    for budget in range(exact.stats.search_steps - 1, 0, -1):
        plan = plan_of(lines, levels, km, budget=budget, max_shipments=6)
        seen.add(plan.quality)
        if plan.quality is Quality.MIN_SHIPMENTS:
            assert plan.shipment_count == exact.shipment_count
            assert plan.total_km >= exact.total_km
            return
    pytest.fail(f"no budget produced MIN_SHIPMENTS (saw {seen})")


def test_pruning_reports_its_effect():
    # 50 identical nodes: with K = 4 only the 4 nearest can matter.
    levels = stock(*[("A", f"N{i:02d}", 1) for i in range(50)])
    plan = plan_of({"A": 1}, levels, {f"N{i:02d}": i for i in range(50)})
    assert plan.stats.candidate_nodes == 50 and plan.stats.pruned_nodes == 46
    assert plan.node_ids == ("N00",)

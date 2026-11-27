"""Property-based tests: the allocator against an independent brute-force oracle on random small instances.

Instances use small distance ranges on purpose, so ties between nodes and between sets are frequent.
"""
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from inventory.allocator import Plan, Quality, SearchLimits, StockLevel, Unfillable, allocate, allocate_greedy
from tests.unit.allocation_oracle import assert_valid_plan, brute_force_optimum

SETTINGS = settings(max_examples=600, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@st.composite
def instances(draw, max_nodes=7, max_skus=3):
    node_count = draw(st.integers(1, max_nodes))
    sku_count = draw(st.integers(1, max_skus))
    nodes = [f"N{i}" for i in range(node_count)]
    skus = [f"S{i}" for i in range(sku_count)]
    distances = {n: draw(st.integers(0, 12)) for n in nodes}
    levels = [
        StockLevel(sku, node, draw(st.integers(0, 5)), draw(st.integers(0, 3)))
        for node in nodes for sku in skus if draw(st.booleans())
    ]
    ordered = draw(st.lists(st.sampled_from(skus), min_size=1, unique=True))
    lines = {sku: draw(st.integers(1, 6)) for sku in ordered}
    return lines, levels, distances


@SETTINGS
@given(instances(), st.integers(1, 4))
def test_matches_brute_force_optimum(instance, k):
    """Feasibility, optimality and the exact tie-break, for every K from 1 to 4.

    Small K is where the dominance pruning is most aggressive, so it is the riskiest setting.
    """
    lines, levels, km = instance
    result = allocate(lines, levels, km, SearchLimits(max_shipments=k))
    optimum = brute_force_optimum(lines, levels, km)

    if optimum is None:
        assert isinstance(result, Unfillable)
        return
    assert isinstance(result, Plan)
    assert_valid_plan(result, lines, levels, km)

    shipments, total_km, node_set = optimum
    if shipments <= k:
        assert result.quality is Quality.OPTIMAL
        assert (result.shipment_count, result.total_km, frozenset(result.node_ids)) == optimum
    else:
        # Beyond K the allocator must say it is not proven, and its lower bound must be truthful.
        assert result.quality is Quality.HEURISTIC
        assert result.min_shipments_lower_bound == k + 1 <= shipments
        assert result.shipment_count >= shipments


@SETTINGS
@given(instances())
def test_never_worse_than_greedy(instance):
    lines, levels, km = instance
    best, greedy = allocate(lines, levels, km), allocate_greedy(lines, levels, km)
    if isinstance(best, Unfillable):
        assert greedy == best
        return
    assert_valid_plan(greedy, lines, levels, km)
    assert (best.shipment_count, best.total_km) <= (greedy.shipment_count, greedy.total_km)


@SETTINGS
@given(instances(), st.randoms(use_true_random=False))
def test_input_order_never_matters(instance, rnd):
    lines, levels, km = instance
    shuffled = levels[:]
    rnd.shuffle(shuffled)
    items = list(lines.items())
    rnd.shuffle(items)
    assert allocate(dict(items), shuffled, km) == allocate(lines, levels, km)


@SETTINGS
@given(instances(max_nodes=9), st.integers(1, 40))
def test_any_budget_gives_a_valid_honestly_labelled_plan(instance, budget):
    lines, levels, km = instance
    result = allocate(lines, levels, km, SearchLimits(max_shipments=9, budget=budget))
    optimum = brute_force_optimum(lines, levels, km)
    if optimum is None:
        assert isinstance(result, Unfillable)
        return
    assert_valid_plan(result, lines, levels, km)
    shipments, total_km, _ = optimum
    assert result.min_shipments_lower_bound <= shipments          # the bound is never a lie
    if result.quality is Quality.OPTIMAL:
        assert (result.shipment_count, result.total_km) == (shipments, total_km)
    if result.quality is Quality.MIN_SHIPMENTS:
        assert result.shipment_count == shipments and result.total_km >= total_km

"""Independent reference for allocator tests. Deliberately shares NO logic with inventory.allocator:
no capping, no pruning, no branch-and-bound, no nearest-first fill. It enumerates every subset of every
node and applies the objective literally.
"""
from __future__ import annotations

import itertools
from collections.abc import Iterable, Mapping

from inventory.allocator import Plan, StockLevel


def sellable_map(stock: Iterable[StockLevel]) -> dict[tuple[str, str], int]:
    """(node_id, sku) -> units sellable online, computed from first principles."""
    return {(s.node_id, s.sku): max(0, s.available - s.safety_stock) for s in stock}


def brute_force_optimum(lines: Mapping[str, int], stock: Iterable[StockLevel],
                        distances: Mapping[str, int]) -> tuple[int, int, frozenset[str]] | None:
    """Return (shipments, total_km, node set) of the best plan, or None if the order cannot be filled.

    Objective: fewest nodes, then least total km, then the sorted [(km, node_id)] list (lexicographic).
    """
    sellable = sellable_map(stock)
    nodes = sorted(distances)
    best_key, best_set = None, None
    for size in range(1, len(nodes) + 1):
        for combo in itertools.combinations(nodes, size):
            if all(sum(sellable.get((n, sku), 0) for n in combo) >= qty for sku, qty in lines.items()):
                key = (size, sum(distances[n] for n in combo), sorted((distances[n], n) for n in combo))
                if best_key is None or key < best_key:
                    best_key, best_set = key, frozenset(combo)
        if best_key is not None:
            break  # a smaller size always wins; no need to look at larger sets
    if best_key is None:
        return None
    return best_key[0], best_key[1], best_set


def assert_valid_plan(plan: Plan, lines: Mapping[str, int], stock: Iterable[StockLevel],
                      distances: Mapping[str, int]) -> None:
    """Feasibility, checked independently: exact quantities, never above sellable stock, no empty or
    duplicate shipments, distances reported correctly."""
    sellable = sellable_map(stock)
    nodes = [s.node_id for s in plan.shipments]
    assert len(nodes) == len(set(nodes)), f"duplicate node in plan: {nodes}"

    supplied: dict[str, int] = {}
    for shipment in plan.shipments:
        assert shipment.lines, f"empty shipment from {shipment.node_id}"
        assert shipment.km == distances[shipment.node_id]
        for sku, qty in shipment.lines:
            assert qty > 0
            assert qty <= sellable.get((shipment.node_id, sku), 0), \
                f"{shipment.node_id} ships {qty} x {sku} but only {sellable.get((shipment.node_id, sku), 0)} sellable"
            supplied[sku] = supplied.get(sku, 0) + qty

    assert supplied == dict(lines), f"supplied {supplied} != ordered {dict(lines)}"
    assert plan.total_km == sum(distances[n] for n in nodes)
    assert plan.shipment_count >= plan.min_shipments_lower_bound

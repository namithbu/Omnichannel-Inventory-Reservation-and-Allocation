"""Allocator benchmark: speed, search effort and allocation quality vs the greedy baseline.

Run from app/:  python -m benchmarks.allocator_bench
Deterministic (fixed seeds), so results are comparable between runs. Not part of the runtime image.

Network: 5 warehouses + 200 stores, 50 SKUs, 10 delivery zones (matches the problem statement's scale).
Scenarios:
  normal       - warehouses well stocked, stores sparse.
  flash_sale   - scarce stock (the problem's setting): warehouses hold little, so splits are forced.
  traps        - orders built so the nearest nodes each hold part of the cart and one farther node holds
                 all of it (the PDF's W1/S7/W2 pattern), mixed with random noise.
"""
from __future__ import annotations

import random
import statistics
import time

from inventory.allocator import Plan, Quality, SearchLimits, StockLevel, allocate, allocate_greedy

SKUS = [f"SKU{i:02d}" for i in range(50)]
WAREHOUSES = [f"W{i}" for i in range(1, 6)]
STORES = [f"S{i:03d}" for i in range(1, 201)]
NODES = WAREHOUSES + STORES
ZONES = [f"Z{i}" for i in range(10)]


def network(rng: random.Random, scarce: bool) -> tuple[list[StockLevel], dict[str, dict[str, int]]]:
    distances = {z: {n: rng.randint(30, 400) if n in WAREHOUSES else rng.randint(1, 150) for n in NODES}
                 for z in ZONES}
    levels = []
    for sku in SKUS:
        for w in WAREHOUSES:
            if rng.random() < (0.35 if scarce else 0.9):
                levels.append(StockLevel(sku, w, rng.randint(1, 4) if scarce else rng.randint(5, 40), 0))
        for s in STORES:
            if rng.random() < (0.10 if scarce else 0.15):
                levels.append(StockLevel(sku, s, rng.randint(1, 4), rng.randint(0, 2)))
    return levels, distances


def random_orders(rng: random.Random, count: int, line_count: int) -> list[dict[str, int]]:
    return [{sku: rng.choice((1, 1, 1, 2, 2, 3)) for sku in rng.sample(SKUS, line_count)} for _ in range(count)]


def trap_case(rng: random.Random, i: int) -> tuple[dict[str, int], list[StockLevel], dict[str, int]]:
    """Near nodes each hold one line; one far node holds the whole cart; plus random noise nodes."""
    line_count = rng.randint(2, 5)
    skus = rng.sample(SKUS, line_count)
    lines = {sku: 1 for sku in skus}
    levels, km = [], {}
    for j, sku in enumerate(skus):
        node = f"NEAR{i}_{j}"
        levels.append(StockLevel(sku, node, 3, 0))
        km[node] = rng.randint(1, 20)
    far = f"FAR{i}"
    levels += [StockLevel(sku, far, 3, 0) for sku in skus]
    km[far] = rng.randint(60, 200)
    for j in range(30):
        node = f"NOISE{i}_{j}"
        km[node] = rng.randint(1, 300)
        levels += [StockLevel(sku, node, 1, 0) for sku in rng.sample(skus, rng.randint(1, line_count))
                   if rng.random() < 0.5]
    return lines, levels, km


def summarise(name: str, cases) -> dict:
    times, steps, cands, pruned, opt_ship, grd_ship, opt_km, grd_km = [], [], [], [], [], [], [], []
    quality = {q: 0 for q in Quality}
    unfillable = 0
    for lines, levels, km in cases:
        start = time.perf_counter()
        plan = allocate(lines, levels, km, SearchLimits())
        times.append((time.perf_counter() - start) * 1000)
        greedy = allocate_greedy(lines, levels, km)
        if not isinstance(plan, Plan):
            unfillable += 1
            continue
        quality[plan.quality] += 1
        steps.append(plan.stats.search_steps)
        cands.append(plan.stats.candidate_nodes)
        pruned.append(plan.stats.pruned_nodes)
        opt_ship.append(plan.shipment_count)
        grd_ship.append(greedy.shipment_count)
        opt_km.append(plan.total_km)
        grd_km.append(greedy.total_km)
    filled = len(opt_ship)
    pct = lambda xs, p: sorted(xs)[min(len(xs) - 1, int(p * len(xs)))]  # noqa: E731
    return {
        "scenario": name, "orders": len(times), "filled": filled, "unfillable": unfillable,
        "lines": sorted({len(c[0]) for c in cases}),
        "cand_avg": statistics.mean(cands) if cands else 0,
        "pruned_avg": statistics.mean(pruned) if pruned else 0,
        "steps_avg": statistics.mean(steps) if steps else 0, "steps_max": max(steps, default=0),
        "ms_p50": statistics.median(times), "ms_p95": pct(times, 0.95), "ms_max": max(times),
        "quality": {q.value: n for q, n in quality.items()},
        "split_opt": sum(s > 1 for s in opt_ship) / filled if filled else 0,
        "split_greedy": sum(s > 1 for s in grd_ship) / filled if filled else 0,
        "ship_opt": statistics.mean(opt_ship) if opt_ship else 0,
        "ship_greedy": statistics.mean(grd_ship) if grd_ship else 0,
        "km_opt": statistics.mean(opt_km) if opt_km else 0,
        "km_greedy": statistics.mean(grd_km) if grd_km else 0,
    }


def main() -> None:
    results = []
    for scarce, label in ((False, "normal"), (True, "flash_sale")):
        rng = random.Random(42)
        levels, distances = network(rng, scarce)
        for line_count in (1, 3, 5, 8):
            orders = random_orders(rng, 300, line_count)
            cases = [(o, levels, distances[rng.choice(ZONES)]) for o in orders]
            results.append(summarise(f"{label} L={line_count}", cases))
    rng = random.Random(7)
    results.append(summarise("traps", [trap_case(rng, i) for i in range(300)]))

    print("| Scenario | Orders (filled) | Lines | Candidates avg | Pruned avg | Steps avg / max "
          "| ms p50 / p95 / max | Quality (opt / min_ship / heur) | Split rate opt vs greedy "
          "| Shipments opt vs greedy | km opt vs greedy |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    for r in results:
        q = r["quality"]
        print(f"| {r['scenario']} | {r['orders']} ({r['filled']}) | {r['lines']} | {r['cand_avg']:.0f} "
              f"| {r['pruned_avg']:.0f} | {r['steps_avg']:.0f} / {r['steps_max']} "
              f"| {r['ms_p50']:.2f} / {r['ms_p95']:.2f} / {r['ms_max']:.2f} "
              f"| {q['optimal']} / {q['min_shipments']} / {q['heuristic']} "
              f"| {r['split_opt']:.1%} vs {r['split_greedy']:.1%} "
              f"| {r['ship_opt']:.2f} vs {r['ship_greedy']:.2f} | {r['km_opt']:.0f} vs {r['km_greedy']:.0f} |")


if __name__ == "__main__":
    main()

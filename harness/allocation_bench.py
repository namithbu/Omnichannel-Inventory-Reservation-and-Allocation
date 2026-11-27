"""Allocation benchmark through the API: optimal vs the greedy baseline on the same, unchanging stock.

  python harness/allocation_bench.py                   # 500 orders on the seeded catalogue

For every order it asks POST /allocations/preview twice (strategy=optimal and strategy=greedy; read-only, holds
nothing) and then checks each answer INDEPENDENTLY against the database (own SQL, no application code):
  - feasibility: every line fully supplied; no node ships more than its sellable stock (available - safety);
    km equals the node's distance to the zone; shipments = distinct nodes;
  - optimality: a brute-force search over all node subsets (up to 4 nodes) of the nodes holding the requested
    SKUs finds the true minimum (shipments, km). Every plan the API labels "optimal" must match it.
Reports split-shipment rates; the Level 2 criterion is optimal strictly below greedy. Exit 1 if any check fails.

Order set: half random carts (1-3 SKUs, random zone), half "single-node-possible" carts (2-3 SKUs that one
warehouse holds together) — the pattern where nearest-node-per-line greedy splits needlessly.
"""
from __future__ import annotations

import argparse
import asyncio
import itertools
import random
import sys
from collections import defaultdict

import httpx

from common import BASE_URL, banner, connect, write_json

MAX_ORACLE_NODES = 4


def load_world() -> tuple[dict, dict, list[str]]:
    with connect() as conn:
        sellable = {(sku, node): q for sku, node, q in conn.execute(
            "SELECT sku, node_id, available - safety_stock FROM stock WHERE available > safety_stock")}
        km = {(zone, node): d for zone, node, d in conn.execute("SELECT zone_id, node_id, km FROM node_distances")}
        zones = [z for (z,) in conn.execute("SELECT DISTINCT zone_id FROM node_distances ORDER BY 1")]
    return sellable, km, zones


def build_orders(n: int, seed: int, sellable: dict, zones: list[str]) -> list[dict]:
    rng = random.Random(seed)
    skus = sorted({s for s, _ in sellable})
    by_warehouse = defaultdict(list)
    for (sku, node), q in sellable.items():
        if node.startswith("W"):
            by_warehouse[node].append(sku)
    warehouses = [w for w, s in sorted(by_warehouse.items()) if len(s) >= 2]
    orders = []
    for i in range(n):
        if i % 2 and warehouses:
            w = rng.choice(warehouses)
            chosen = rng.sample(sorted(by_warehouse[w]), rng.randint(2, min(3, len(by_warehouse[w]))))
            kind = "single_node_possible"
        else:
            chosen = rng.sample(skus, rng.randint(1, 3))
            kind = "random"
        orders.append({"kind": kind, "zone": rng.choice(zones), "lines": {s: 1 for s in chosen}})
    return orders


def validate(plan: dict, order: dict, sellable: dict, km: dict) -> list[str]:
    errors, supplied, nodes = [], defaultdict(int), []
    for shipment in plan["shipments"]:
        node = shipment["node_id"]
        nodes.append(node)
        if shipment["km"] != km.get((order["zone"], node)):
            errors.append(f"km for {node} is {shipment['km']}, database says {km.get((order['zone'], node))}")
        for line in shipment["lines"]:
            if line["qty"] > sellable.get((line["sku"], node), 0):
                errors.append(f"{node} ships {line['qty']} x {line['sku']}, sellable {sellable.get((line['sku'], node), 0)}")
            supplied[line["sku"]] += line["qty"]
    if dict(supplied) != order["lines"]:
        errors.append(f"supplied {dict(supplied)} != ordered {order['lines']}")
    if len(nodes) != len(set(nodes)) or plan["shipment_count"] != len(nodes):
        errors.append("shipment count does not match distinct nodes")
    if plan["total_km"] != sum(s["km"] for s in plan["shipments"]):
        errors.append("total_km is not the sum of shipment km")
    return errors


def oracle(order: dict, sellable: dict, km: dict) -> tuple[int, int] | None:
    """True minimum (shipments, km) by exhaustive search; None if no set of <= MAX_ORACLE_NODES nodes works."""
    lines, zone = order["lines"], order["zone"]
    candidates = sorted({n for (s, n) in sellable if s in lines and (zone, n) in km})
    for size in range(1, MAX_ORACLE_NODES + 1):
        best = None
        for combo in itertools.combinations(candidates, size):
            if all(sum(sellable.get((s, n), 0) for n in combo) >= q for s, q in lines.items()):
                cost = sum(km[(zone, n)] for n in combo)
                best = cost if best is None else min(best, cost)
        if best is not None:
            return size, best
    return None


async def preview_all(orders: list[dict], base_url: str, concurrency: int) -> list[tuple[dict, dict]]:
    sem = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(base_url=base_url, timeout=60) as client:
        async def one(order: dict, strategy: str) -> dict:
            body = {"zone": order["zone"], "strategy": strategy,
                    "lines": [{"sku": s, "qty": q} for s, q in order["lines"].items()]}
            async with sem:
                r = await client.post("/allocations/preview", json=body)
            r.raise_for_status()
            return r.json()
        optimal = await asyncio.gather(*[one(o, "optimal") for o in orders])
        greedy = await asyncio.gather(*[one(o, "greedy") for o in orders])
    return list(zip(optimal, greedy))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--orders", type=int, default=500)
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--concurrency", type=int, default=20)
    ap.add_argument("--base-url", default=BASE_URL)
    args = ap.parse_args()

    sellable, km, zones = load_world()
    if not sellable:
        print("No stock: run `python harness/seed.py --reset` first.", file=sys.stderr)
        return 2
    orders = build_orders(args.orders, args.seed, sellable, zones)
    answers = asyncio.run(preview_all(orders, args.base_url, args.concurrency))
    after, _, _ = load_world()
    stock_unchanged = after == sellable

    rows, problems = defaultdict(lambda: defaultdict(int)), []
    for order, (opt, grd) in zip(orders, answers):
        if not opt["fillable"]:
            rows[order["kind"]]["unfillable"] += 1
            if grd["fillable"]:
                problems.append({"order": order, "error": "optimal says unfillable, greedy filled it"})
            continue
        r = rows[order["kind"]]
        r["fillable"] += 1
        for name, ans in (("optimal", opt), ("greedy", grd)):
            for e in validate(ans["plan"], order, sellable, km):
                problems.append({"order": order, "strategy": name, "error": e})
            r[f"{name}_split"] += ans["plan"]["shipment_count"] > 1
            r[f"{name}_shipments"] += ans["plan"]["shipment_count"]
            r[f"{name}_km"] += ans["plan"]["total_km"]
        o, g = opt["plan"], grd["plan"]
        if (o["shipment_count"], o["total_km"]) > (g["shipment_count"], g["total_km"]):
            problems.append({"order": order, "error": f"optimal {o['shipment_count']}/{o['total_km']} worse than "
                                                      f"greedy {g['shipment_count']}/{g['total_km']}"})
        r["fewer_shipments_than_greedy"] += o["shipment_count"] < g["shipment_count"]
        r[f"quality_{o['quality']}"] += 1
        truth = oracle(order, sellable, km)
        if o["quality"] == "optimal":
            r["oracle_checked"] += 1
            if truth != (o["shipment_count"], o["total_km"]):
                problems.append({"order": order, "error": f"labelled optimal {o['shipment_count']}/{o['total_km']}, "
                                                          f"brute force says {truth}"})

    summary = {}
    for kind in ("random", "single_node_possible"):
        r = rows[kind]
        f = r["fillable"] or 1
        summary[kind] = {
            "orders": r["fillable"] + r["unfillable"], "fillable": r["fillable"], "unfillable": r["unfillable"],
            "split_rate_optimal": round(r["optimal_split"] / f, 4), "split_rate_greedy": round(r["greedy_split"] / f, 4),
            "avg_shipments_optimal": round(r["optimal_shipments"] / f, 3), "avg_shipments_greedy": round(r["greedy_shipments"] / f, 3),
            "avg_km_optimal": round(r["optimal_km"] / f, 1), "avg_km_greedy": round(r["greedy_km"] / f, 1),
            "orders_with_fewer_shipments_than_greedy": r["fewer_shipments_than_greedy"],
            "quality": {k.removeprefix("quality_"): v for k, v in r.items() if k.startswith("quality_")},
            "verified_optimal_by_brute_force": r["oracle_checked"],
        }
    total_f = sum(rows[k]["fillable"] for k in rows) or 1
    overall_opt = sum(rows[k]["optimal_split"] for k in rows) / total_f
    overall_grd = sum(rows[k]["greedy_split"] for k in rows) / total_f
    report = {"orders": len(orders), "by_kind": summary,
              "split_rate_optimal": round(overall_opt, 4), "split_rate_greedy": round(overall_grd, 4),
              "strictly_below_greedy": overall_opt < overall_grd, "stock_unchanged_by_preview": stock_unchanged,
              "problems": problems[:50], "problem_count": len(problems)}
    report["ok"] = report["strictly_below_greedy"] and not problems and stock_unchanged
    path = write_json("allocation_bench.json", report)

    banner("Allocation: optimal vs greedy " + ("PASS" if report["ok"] else "FAIL"))
    print(f"  {'':<34}{'random':>16}{'single-node-possible':>24}")
    for key in ("orders", "fillable", "split_rate_optimal", "split_rate_greedy", "avg_shipments_optimal",
                "avg_shipments_greedy", "avg_km_optimal", "avg_km_greedy", "orders_with_fewer_shipments_than_greedy",
                "verified_optimal_by_brute_force"):
        print(f"  {key:<34}{str(summary['random'][key]):>16}{str(summary['single_node_possible'][key]):>24}")
    print(f"  overall split rate: optimal {overall_opt:.1%} vs greedy {overall_grd:.1%} "
          f"(strictly below: {report['strictly_below_greedy']})")
    print(f"  independent plan checks / brute-force optimality: {len(problems)} problem(s); "
          f"stock unchanged by preview: {stock_unchanged}")
    for p in problems[:5]:
        print(f"  PROBLEM: {p}")
    print(f"  report: {path}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

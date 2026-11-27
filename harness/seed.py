"""Seed a reproducible assessment dataset.

  python harness/seed.py --reset            # wipe business data (app + payment ledger) and seed
  python harness/seed.py --reset --seed 7   # a different, still reproducible, dataset

Dataset (defaults follow the problem statement): 5 warehouses, 200 stores, 50 SKUs, exactly 1,200 SELLABLE
units, 10 delivery zones. Nodes and zones sit on a 1000 x 1000 km map; distance = rounded straight-line km,
so "nearest" is geographically consistent. Stock is concentrated: warehouses hold ~70% of sellable units
(several SKUs each, far from most zones), a few dozen stores hold the rest (one or two SKUs each, close to
their own zone) and every stocked store also keeps safety stock. This is what makes greedy split shipments:
the nearest node per line is a different store, while one farther warehouse often holds the whole cart.

Seeding writes directly to the database (DESIGN A15: there is deliberately no seed API). Everything is
written in ONE transaction: a failure leaves the previous data untouched. Without --reset the script refuses
to run on a non-empty database.
"""
from __future__ import annotations

import argparse
import math
import random
import sys

from common import DATABASE_URL, PAYMENTS_URL, banner, connect, write_json

APP_TABLES = ("idempotency_keys", "shipment_lines", "shipments", "order_events", "orders", "reservation_lines",
              "reservations", "stock", "node_distances", "nodes", "skus")


def build(seed: int, warehouses: int, stores: int, skus: int, zones: int, sellable_units: int) -> dict:
    rng = random.Random(seed)
    zone_xy = {f"Z{z}": (rng.uniform(0, 1000), rng.uniform(0, 1000)) for z in range(zones)}
    zone_ids = list(zone_xy)
    nodes: dict[str, tuple[str, float, float]] = {}
    for w in range(1, warehouses + 1):                       # warehouses spread out, often far from zones
        nodes[f"W{w}"] = ("WAREHOUSE", rng.uniform(0, 1000), rng.uniform(0, 1000))
    for s in range(1, stores + 1):                           # stores cluster around a home zone
        zx, zy = zone_xy[zone_ids[s % zones]]
        nodes[f"S{s:03d}"] = ("STORE", min(1000, max(0, zx + rng.gauss(0, 60))), min(1000, max(0, zy + rng.gauss(0, 60))))
    distances = [(z, n, round(math.dist(zone_xy[z], (x, y))))
                 for z in zone_ids for n, (_, x, y) in nodes.items()]

    sku_ids = [f"SKU{i:02d}" for i in range(skus)]
    prices = {s: rng.randrange(500, 5001, 50) for s in sku_ids}

    # Distribute exactly `sellable_units` sellable units: each SKU gets a share; ~70% of each share goes to
    # 2-3 warehouses, the rest to 1-3 stores (each store also gets 1-2 units of safety stock on top).
    shares = [sellable_units // skus] * skus
    for i in range(sellable_units - sum(shares)):
        shares[i] += 1
    warehouse_ids = [n for n, v in nodes.items() if v[0] == "WAREHOUSE"]
    store_ids = [n for n, v in nodes.items() if v[0] == "STORE"]
    stocked_stores = rng.sample(store_ids, 40)              # only a few dozen stores carry this sale's SKUs
    stock: dict[tuple[str, str], list[int]] = {}             # (sku, node) -> [sellable, safety]
    for sku, share in zip(sku_ids, shares):
        in_stores = round(share * 0.3)
        for node, units in _split(rng, share - in_stores, rng.sample(warehouse_ids, rng.randint(2, 3))):
            stock[(sku, node)] = [units, 0]
        for node, units in _split(rng, in_stores, rng.sample(stocked_stores, rng.randint(1, 3))):
            stock[(sku, node)] = [units, rng.randint(1, 2)]
    rows = [(sku, node, sell + safety, safety) for (sku, node), (sell, safety) in sorted(stock.items()) if sell + safety]
    return {"seed": seed, "zones": zone_ids, "nodes": nodes, "distances": distances, "prices": prices, "stock": rows}


def _split(rng: random.Random, total: int, nodes: list[str]) -> list[tuple[str, int]]:
    """Split `total` units over `nodes` at random (every node may get 0, sum is exact)."""
    cuts = sorted(rng.randint(0, total) for _ in range(len(nodes) - 1))
    parts = [b - a for a, b in zip([0, *cuts], [*cuts, total])]
    return list(zip(nodes, parts))


def stats(data: dict) -> dict:
    stock = data["stock"]
    sellable = sum(initial - safety for _, _, initial, safety in stock)
    per_sku: dict[str, int] = {}
    for sku, _, initial, safety in stock:
        per_sku[sku] = per_sku.get(sku, 0) + initial - safety
    nodes_with_stock = {node for _, node, _, _ in stock}
    return {
        "seed": data["seed"],
        "warehouses": sum(1 for v in data["nodes"].values() if v[0] == "WAREHOUSE"),
        "stores": sum(1 for v in data["nodes"].values() if v[0] == "STORE"),
        "skus": len(data["prices"]), "zones": len(data["zones"]), "distance_rows": len(data["distances"]),
        "stock_rows": len(stock), "nodes_with_stock": len(nodes_with_stock),
        "stores_with_stock": sum(1 for n in nodes_with_stock if n.startswith("S")),
        "sellable_units": sellable,
        "sellable_in_warehouses": sum(i - s for _, n, i, s in stock if n.startswith("W")),
        "safety_units": sum(s for *_, s in stock), "initial_units": sum(i for _, _, i, _ in stock),
        "sellable_per_sku_min_max": [min(per_sku.values()), max(per_sku.values())],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--reset", action="store_true", help="DESTRUCTIVE: delete all orders, reservations, stock, keys "
                                                         "and the payment ledger before seeding")
    ap.add_argument("--warehouses", type=int, default=5)
    ap.add_argument("--stores", type=int, default=200)
    ap.add_argument("--skus", type=int, default=50)
    ap.add_argument("--zones", type=int, default=10)
    ap.add_argument("--sellable-units", type=int, default=1200)
    args = ap.parse_args()

    data = build(args.seed, args.warehouses, args.stores, args.skus, args.zones, args.sellable_units)

    with connect() as conn:
        existing = conn.execute("SELECT (SELECT count(*) FROM stock) + (SELECT count(*) FROM orders) "
                                "+ (SELECT count(*) FROM reservations)").fetchone()[0]
        if existing and not args.reset:
            print(f"Refusing to seed: the database at {DATABASE_URL} already holds data ({existing} rows in "
                  "stock/orders/reservations). Re-run with --reset to wipe it.", file=sys.stderr)
            return 2
        with conn.transaction():
            if args.reset:
                conn.execute(f"TRUNCATE {', '.join(APP_TABLES)}")
            with conn.cursor() as cur:
                cur.executemany("INSERT INTO skus (sku, price_minor) VALUES (%s, %s)", list(data["prices"].items()))
                cur.executemany("INSERT INTO nodes (node_id, kind, name) VALUES (%s, %s, %s)",
                                [(n, kind, f"{kind.title()} {n}") for n, (kind, _, _) in data["nodes"].items()])
                cur.executemany("INSERT INTO node_distances (zone_id, node_id, km) VALUES (%s, %s, %s)", data["distances"])
                cur.executemany("INSERT INTO stock (sku, node_id, initial, available, safety_stock) "
                                "VALUES (%s, %s, %s, %s, %s)",
                                [(sku, node, initial, initial, safety) for sku, node, initial, safety in data["stock"]])
    if args.reset:
        with connect(PAYMENTS_URL) as pay:                        # a clean ledger for the money checks
            pay.execute("TRUNCATE payments")

    summary = stats(data)
    write_json("seed.json", summary)
    banner(f"Seeded (seed {args.seed}{', after reset' if args.reset else ''})")
    for key, value in summary.items():
        print(f"  {key:<26} {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Hot-SKU benchmark: many buyers of ONE SKU whose stock sits mostly in one row (one node).

  python harness/hot_sku_bench.py                    # 1,500 single-unit reservations, 200 concurrent
  python harness/hot_sku_bench.py --runs 3

Every request needs the same (sku, node) stock row, so the row lock is the bottleneck: requests queue behind it
one at a time. The figure that matters is HOLDS PER SECOND on that row (successful reservations / wall time),
plus how many requests gave up (409 STOCK_CONTENDED). Uses its own throwaway SKU, nodes and zone (prefix HOT-),
deleted afterwards; the seeded catalogue is not touched. Checks conservation on the hot rows after each run.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
import uuid
from collections import Counter
from concurrent.futures import ProcessPoolExecutor

import httpx

from common import BASE_URL, banner, connect, percentile, write_json


def setup(prefix: str, units: int) -> None:
    with connect() as conn, conn.transaction():
        conn.execute("INSERT INTO skus VALUES (%s, 1000)", (prefix + "SKU",))
        conn.execute("INSERT INTO nodes VALUES (%s, 'WAREHOUSE', 'hot near'), (%s, 'WAREHOUSE', 'hot far')",
                     (prefix + "NEAR", prefix + "FAR"))
        conn.execute("INSERT INTO node_distances VALUES (%s, %s, 5), (%s, %s, 50)",
                     (prefix + "Z", prefix + "NEAR", prefix + "Z", prefix + "FAR"))
        conn.execute("INSERT INTO stock (sku, node_id, initial, available) VALUES (%s, %s, %s, %s), (%s, %s, 100, 100)",
                     (prefix + "SKU", prefix + "NEAR", units, units, prefix + "SKU", prefix + "FAR"))


def teardown(prefix: str) -> None:
    with connect() as conn, conn.transaction():
        conn.execute("DELETE FROM idempotency_keys WHERE idem_key LIKE %s", (prefix + "%",))
        conn.execute("DELETE FROM reservation_lines WHERE sku = %s", (prefix + "SKU",))
        conn.execute("DELETE FROM reservations WHERE zone_id = %s", (prefix + "Z",))
        conn.execute("DELETE FROM stock WHERE sku = %s", (prefix + "SKU",))
        conn.execute("DELETE FROM node_distances WHERE zone_id = %s", (prefix + "Z",))
        conn.execute("DELETE FROM nodes WHERE node_id LIKE %s", (prefix + "%",))
        conn.execute("DELETE FROM skus WHERE sku = %s", (prefix + "SKU",))


async def fire(keys: list[str], body: dict, base_url: str, concurrency: int) -> list[tuple]:
    sem = asyncio.Semaphore(concurrency)
    out = []
    async with httpx.AsyncClient(base_url=base_url, timeout=60,
                                 limits=httpx.Limits(max_connections=concurrency)) as client:
        async def one(key):
            async with sem:
                t = time.perf_counter()
                try:
                    r = await client.post("/reservations", json=body, headers={"Idempotency-Key": key})
                    err = r.json().get("error") if r.status_code != 201 else None
                    out.append((r.status_code, err, time.perf_counter() - t))
                except httpx.HTTPError as exc:
                    out.append((None, type(exc).__name__, time.perf_counter() - t))
        await asyncio.gather(*[one(k) for k in keys])
    return out


def _slice(args):
    return asyncio.run(fire(*args))


def run_once(base_url: str, requests: int, concurrency: int, processes: int) -> dict:
    prefix = f"HOT-{uuid.uuid4().hex[:6]}-"
    setup(prefix, units=requests)          # enough on the near node for every request: no sell-out, pure contention
    body = {"zone": prefix + "Z", "lines": [{"sku": prefix + "SKU", "qty": 1}]}
    keys = [f"{prefix}{i}" for i in range(requests)]
    started = time.perf_counter()
    with ProcessPoolExecutor(processes) as pool:
        parts = pool.map(_slice, [(keys[i::processes], body, base_url, concurrency // processes) for i in range(processes)])
        results = [r for part in parts for r in part]
    wall = time.perf_counter() - started
    with connect() as conn:
        rows = conn.execute("SELECT node_id, initial, available, reserved, sold FROM stock WHERE sku = %s",
                            (prefix + "SKU",)).fetchall()
    teardown(prefix)
    codes = Counter(f"{s} {e or ''}".strip() for s, e, _ in results)
    ok_latency = [d * 1000 for s, _, d in results if s == 201]
    conserved = all(a + r + s == i for _, i, a, r, s in rows)
    held = sum(r for _, _, _, r, _ in rows)
    return {"requests": requests, "wall_s": round(wall, 2), "holds": codes.get("201", 0),
            "holds_per_s": round(codes.get("201", 0) / wall, 1), "responses": dict(codes),
            "p50_ms": round(statistics.median(ok_latency), 1) if ok_latency else None,
            "p95_ms": round(percentile(ok_latency, 0.95), 1) if ok_latency else None,
            "reserved_units_matches_holds": held == codes.get("201", 0), "conservation_ok": conserved}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--requests", type=int, default=1500)
    ap.add_argument("--concurrency", type=int, default=200)
    ap.add_argument("--processes", type=int, default=4)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--label", default="run")
    ap.add_argument("--base-url", default=BASE_URL)
    args = ap.parse_args()

    runs = [run_once(args.base_url, args.requests, args.concurrency, args.processes) for _ in range(args.runs)]
    summary = {"label": args.label, "runs": runs,
               "holds_per_s_median": statistics.median(r["holds_per_s"] for r in runs),
               "all_conserved": all(r["conservation_ok"] and r["reserved_units_matches_holds"] for r in runs)}
    write_json(f"hot_sku_{args.label}.json", summary)
    banner(f"Hot SKU ({args.label})")
    for r in runs:
        print(f"  {r['holds']}/{r['requests']} holds in {r['wall_s']} s = {r['holds_per_s']}/s; "
              f"p50 {r['p50_ms']} ms p95 {r['p95_ms']} ms; responses {r['responses']}; conserved {r['conservation_ok']}")
    print(f"  median holds/s: {summary['holds_per_s_median']}; invariants: {summary['all_conserved']}")
    return 0 if summary["all_conserved"] else 1


if __name__ == "__main__":
    sys.exit(main())

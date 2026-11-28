"""Checkout load: 5,000 inline checkouts through nginx at up to 200 concurrent requests.

  python harness/load.py                         # defaults: 5000 requests, concurrency 200, seed 1
  python harness/load.py --requests 500 --concurrency 50
  python harness/load.py --processes 1           # single client process (as in Phase 9; client-bound)

Each request: 1-3 random SKU lines (qty 1-2), a random delivery zone, card `tok_random` (the payment mock
then declines ~15%, times out ~5%, deterministically per order), and its own Idempotency-Key.
Every request is written to harness/out/results.jsonl with key, request, HTTP status, raw response body,
latency and, for transport failures, the error. Nothing is dropped.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
import uuid
from collections import Counter
from concurrent.futures import ProcessPoolExecutor

import httpx

from common import BASE_URL, banner, connect, median, out_path, percentile


def build_requests(n: int, seed: int, skus: list[str], zones: list[str], run_id: str) -> list[dict]:
    rng = random.Random(seed)
    requests = []
    for i in range(n):
        lines = [{"sku": sku, "qty": rng.choice((1, 1, 2))} for sku in rng.sample(skus, rng.randint(1, 3))]
        requests.append({"key": f"load-{run_id}-{i:05d}",
                         "body": {"zone": rng.choice(zones), "lines": lines, "card_token": "tok_random"}})
    return requests


def classify(status: int | None, body: str | None) -> str:
    if status is None:
        return "transport_error"
    try:
        error = json.loads(body).get("error") if body else None
    except ValueError:
        return f"http_{status}_malformed_body"
    return {201: "confirmed", 202: "payment_unknown"}.get(status) or f"http_{status}" + (f"_{error}" if error else "")


def run_in_processes(requests: list[dict], base_url: str, concurrency: int, timeout_s: float, processes: int,
                     results_path) -> list[dict]:
    """Split the workload over several client processes.

    Measured in Phase 10: one Python process driving 200 concurrent httpx requests saturates its own CPU at
    ~90-110 req/s, so most of the latency it reports is queueing inside the generator (nginx measured p50
    27 ms while the generator reported 1.2 s). Several processes, same total concurrency, measure the server."""
    slices = [requests[i::processes] for i in range(processes)]
    per_process = max(1, concurrency // processes)
    if processes == 1:
        records = asyncio.run(run(requests, base_url, concurrency, timeout_s))
    else:
        with ProcessPoolExecutor(max_workers=processes) as pool:
            parts = pool.map(_run_slice, [(s, base_url, per_process, timeout_s) for s in slices])
            records = [r for part in parts for r in part]
    with open(results_path, "w", encoding="utf-8") as f:
        for record in sorted(records, key=lambda r: r["key"]):
            f.write(json.dumps(record) + "\n")
    return records


def _run_slice(args: tuple) -> list[dict]:
    reqs, base_url, concurrency, timeout_s = args
    return asyncio.run(run(reqs, base_url, concurrency, timeout_s))


async def run(requests: list[dict], base_url: str, concurrency: int, timeout_s: float) -> list[dict]:
    sem = asyncio.Semaphore(concurrency)
    records: list[dict] = []
    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout_s, limits=limits) as client:
        async def one(req: dict) -> None:
            async with sem:
                started = time.perf_counter()
                record = {"key": req["key"], "request": req["body"], "status": None, "body": None,
                          "replica": None, "error": None}
                try:
                    r = await client.post("/checkout", json=req["body"], headers={"Idempotency-Key": req["key"]})
                    record.update(status=r.status_code, body=r.text, replica=r.headers.get("X-Replica-Id"))
                except httpx.HTTPError as exc:
                    record["error"] = f"{type(exc).__name__}: {exc}"
                record["latency_ms"] = round((time.perf_counter() - started) * 1000, 2)
                record["outcome"] = classify(record["status"], record["body"])
                records.append(record)
        await asyncio.gather(*[one(r) for r in requests])
    return records


def summarise(records: list[dict], wall_s: float) -> dict:
    outcomes = Counter(r["outcome"] for r in records)
    answered = [r["latency_ms"] for r in records if r["status"] is not None]
    return {
        "requests": len(records), "wall_seconds": round(wall_s, 1),
        "throughput_rps": round(len(records) / wall_s, 1) if wall_s else 0,
        "confirmed_201": outcomes["confirmed"],
        "declined_402": outcomes["http_402_PAYMENT_DECLINED"],
        "failed_402": outcomes["http_402_PAYMENT_FAILED"],
        "payment_unknown_202": outcomes["payment_unknown"],
        "out_of_stock_409": outcomes["http_409_OUT_OF_STOCK"],
        "stock_contended_409": outcomes["http_409_STOCK_CONTENDED"],
        "other_http": {k: v for k, v in outcomes.items() if k not in (
            "confirmed", "payment_unknown", "http_402_PAYMENT_DECLINED", "http_402_PAYMENT_FAILED",
            "http_409_OUT_OF_STOCK", "http_409_STOCK_CONTENDED", "transport_error")},
        "transport_errors": outcomes["transport_error"],
        "transport_error_kinds": dict(Counter(r["error"].split(":")[0] for r in records if r["error"])),
        "latency_ms_p50": round(median(answered), 1), "latency_ms_p95": round(percentile(answered, 0.95), 1),
        "latency_ms_max": round(max(answered), 1) if answered else 0,
        "served_by": dict(Counter(r["replica"] for r in records if r["replica"])),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--requests", type=int, default=5000)
    ap.add_argument("--concurrency", type=int, default=200)
    ap.add_argument("--seed", type=int, default=1, help="workload seed (cart contents and zones)")
    ap.add_argument("--timeout", type=float, default=60.0, help="client timeout per request, seconds")
    ap.add_argument("--base-url", default=BASE_URL)
    ap.add_argument("--results", default="results.jsonl")
    ap.add_argument("--processes", type=int, default=4,
                    help="client processes sharing the total concurrency (1 = the Phase 9 single-process client)")
    args = ap.parse_args()
    if not 1 <= args.concurrency <= 200:
        ap.error("--concurrency must be between 1 and 200")
    if not 1 <= args.processes <= args.concurrency:
        ap.error("--processes must be between 1 and --concurrency")

    with connect() as conn:
        skus = [r[0] for r in conn.execute("SELECT sku FROM skus ORDER BY sku")]
        zones = [r[0] for r in conn.execute("SELECT DISTINCT zone_id FROM node_distances ORDER BY 1")]
    if not skus or not zones:
        print("No catalogue found: run `python harness/seed.py --reset` first.", file=sys.stderr)
        return 2

    run_id = uuid.uuid4().hex[:8]
    requests = build_requests(args.requests, args.seed, skus, zones, run_id)
    results_path = out_path(args.results)
    print(f"Sending {len(requests)} checkouts to {args.base_url} (concurrency {args.concurrency} over "
          f"{args.processes} client process(es), run {run_id}) ...")
    started = time.perf_counter()
    records = run_in_processes(requests, args.base_url, args.concurrency, args.timeout, args.processes, results_path)
    summary = summarise(records, time.perf_counter() - started)

    out_path("load_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    banner("Load summary")
    for key, value in summary.items():
        print(f"  {key:<24} {value}")
    print(f"  {'results':<24} {results_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

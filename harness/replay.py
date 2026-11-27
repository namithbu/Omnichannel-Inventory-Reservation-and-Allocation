"""Idempotency replay: re-send 500 recorded checkouts with their original keys and compare.

  python harness/replay.py                     # 500 random records from harness/out/results.jsonl
  python harness/replay.py --sample 100 --seed 3

Expected behaviour (Phase 5 / Phase 7 contract):
  - a request that got a STORED answer (201 CONFIRMED, 402 DECLINED/FAILED, 202 PAYMENT_UNKNOWN,
    409 OUT_OF_STOCK, 422 ...) must replay the same status and the byte-identical body, flagged
    `Idempotent-Replayed: true`. A 202 stays 202 even after recovery settled the order: the first answer is
    permanent; the current state is at GET /orders/{id}.
  - a request whose first response was NOT an application answer (transport error, 5xx from nginx, or the
    unstored 409 STOCK_CONTENDED / REQUEST_IN_PROGRESS) is not a "completed record"; it is excluded from the
    sample and reported separately.
  - replaying must not create orders, reservations, charges or move stock. Measured from the databases before
    and after (the script first waits until in-flight sagas from the load have finished).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from collections import Counter

import httpx

from common import BASE_URL, PAYMENTS_URL, banner, connect, out_path, wait_until_quiet, write_json

UNSTORED = (b"STOCK_CONTENDED", b"REQUEST_IN_PROGRESS")


def is_completed(record: dict) -> bool:
    status, body = record["status"], (record["body"] or "").encode()
    if status is None or status >= 500:
        return False
    return not (status == 409 and any(marker in body for marker in UNSTORED))


def footprint() -> dict:
    with connect() as conn:
        app = conn.execute(
            "SELECT (SELECT count(*) FROM orders), (SELECT count(*) FROM reservations), "
            "(SELECT count(*) FROM idempotency_keys), (SELECT COALESCE(sum(sold),0) FROM stock), "
            "(SELECT COALESCE(sum(reserved),0) FROM stock), (SELECT COALESCE(sum(available),0) FROM stock)").fetchone()
    with connect(PAYMENTS_URL) as pay:
        charges = pay.execute("SELECT count(*), COALESCE(sum(amount_minor) FILTER (WHERE status = 'CHARGED'), 0) "
                              "FROM payments").fetchone()
    return dict(zip(("orders", "reservations", "idempotency_keys", "sold", "reserved", "available",
                     "provider_records", "provider_held_minor"), (*app, *charges)))


async def replay(records: list[dict], base_url: str, concurrency: int) -> list[dict]:
    sem = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(base_url=base_url, timeout=60) as client:
        async def one(rec: dict) -> dict:
            async with sem:
                r = await client.post("/checkout", json=rec["request"], headers={"Idempotency-Key": rec["key"]})
            same_status, same_body = r.status_code == rec["status"], r.text == rec["body"]
            return {"key": rec["key"], "original_status": rec["status"], "replay_status": r.status_code,
                    "same_status": same_status, "same_body": same_body,
                    "replayed_header": r.headers.get("Idempotent-Replayed") == "true",
                    "original_body": None if same_body else rec["body"], "replay_body": None if same_body else r.text}
        return await asyncio.gather(*[one(r) for r in records])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--results", default="results.jsonl")
    ap.add_argument("--sample", type=int, default=500)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--concurrency", type=int, default=50)
    ap.add_argument("--settle-timeout", type=float, default=120, help="wait for in-flight sagas before measuring")
    ap.add_argument("--base-url", default=BASE_URL)
    args = ap.parse_args()

    path = out_path(args.results)
    if not path.exists():
        print(f"{path} not found: run harness/load.py first.", file=sys.stderr)
        return 2
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    completed = [r for r in records if is_completed(r)]
    not_answers = Counter(f"{r['status']}" if r["status"] else "transport" for r in records if not is_completed(r))
    sample = random.Random(args.seed).sample(completed, min(args.sample, len(completed)))

    quiet, state = wait_until_quiet(args.settle_timeout)
    print(f"System settled before replay: {quiet} {state}")
    before = footprint()
    results = asyncio.run(replay(sample, args.base_url, args.concurrency))
    after = footprint()

    mismatches = [r for r in results if not (r["same_status"] and r["same_body"] and r["replayed_header"])]
    unchanged = before == after
    report = {
        "records_in_results": len(records), "completed_records": len(completed),
        "excluded_not_application_answers": dict(not_answers),
        "replayed": len(results), "original_status_mix": dict(Counter(r["original_status"] for r in results)),
        "identical_status_and_body": sum(1 for r in results if r["same_status"] and r["same_body"]),
        "flagged_idempotent_replayed": sum(1 for r in results if r["replayed_header"]),
        "mismatches": mismatches, "footprint_before": before, "footprint_after": after,
        "no_new_orders_charges_or_stock_movement": unchanged,
        "ok": not mismatches and unchanged,
    }
    report_path = write_json("replay.json", report)

    banner("Replay " + ("PASS" if report["ok"] else "FAIL"))
    for key in ("records_in_results", "completed_records", "excluded_not_application_answers", "replayed",
                "original_status_mix", "identical_status_and_body", "flagged_idempotent_replayed",
                "no_new_orders_charges_or_stock_movement"):
        print(f"  {key:<40} {report[key]}")
    print(f"  {'footprint before':<40} {before}")
    print(f"  {'footprint after':<40} {after}")
    for m in mismatches[:10]:
        print(f"  MISMATCH {m['key']}: {m['original_status']} -> {m['replay_status']}\n"
              f"    original: {m['original_body']}\n    replay:   {m['replay_body']}")
    print(f"  report: {report_path}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

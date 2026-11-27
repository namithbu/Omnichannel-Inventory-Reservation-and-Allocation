"""Chaos run: load + abandoned carts, SIGKILL one replica mid-run, then prove the system settles and is correct.

  python harness/chaos.py                        # kill app1 10 s into a 5,000-checkout run, wait up to 6 min
  python harness/chaos.py --requests 2000 --kill-after 5 --target app2

Steps
  1. Create `--abandoned` reservations through nginx that are never checked out (shoppers who leave): their
     stock must come back by itself when the 5-minute hold expires.
  2. Start the checkout load (harness/load.py) in the background.
  3. After `--kill-after` seconds: `docker compose kill -s SIGKILL <target>` (kill -9, no graceful shutdown).
  4. When the load finishes, wait up to `--settle` seconds (default 360 = the 6 minutes of the Definition of
     Done) for: reserved stock 0, no active holds, no order mid-saga.
  5. Run every invariant (harness/check_invariants.py, settled mode). Then restart the target (unless
     --keep-down) so the stack is whole again.
Exit 0 only if the system settled in time and every invariant holds. Report: harness/out/chaos.json.
"""
from __future__ import annotations

import argparse
import random
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx

import check_invariants
from common import BASE_URL, banner, connect, wait_until_quiet, write_json

HERE = Path(__file__).resolve().parent


def abandon_carts(n: int, base_url: str, seed: int) -> int:
    with connect() as conn:
        skus = [r[0] for r in conn.execute("SELECT sku FROM skus ORDER BY 1")]
        zones = [r[0] for r in conn.execute("SELECT DISTINCT zone_id FROM node_distances ORDER BY 1")]
    rng, held = random.Random(seed), 0
    with httpx.Client(base_url=base_url, timeout=30) as client:
        for _ in range(n):
            body = {"zone": rng.choice(zones), "lines": [{"sku": rng.choice(skus), "qty": 1}]}
            r = client.post("/reservations", json=body, headers={"Idempotency-Key": f"abandon-{uuid.uuid4().hex}"})
            held += r.status_code == 201
    return held


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--requests", type=int, default=5000)
    ap.add_argument("--concurrency", type=int, default=200)
    ap.add_argument("--abandoned", type=int, default=60)
    ap.add_argument("--kill-after", type=float, default=10.0)
    ap.add_argument("--target", default="app1", help="compose service to SIGKILL")
    ap.add_argument("--settle", type=float, default=360.0, help="seconds allowed to settle after the load ends")
    ap.add_argument("--keep-down", action="store_true", help="do not restart the killed replica afterwards")
    ap.add_argument("--base-url", default=BASE_URL)
    args = ap.parse_args()

    t0 = time.monotonic()
    held = abandon_carts(args.abandoned, args.base_url, seed=5)
    print(f"[{time.monotonic() - t0:6.1f}s] {held} abandoned carts holding stock (expire after the 5-minute TTL)")

    load = subprocess.Popen([sys.executable, str(HERE / "load.py"), "--requests", str(args.requests),
                             "--concurrency", str(args.concurrency), "--results", "chaos_results.jsonl",
                             "--seed", "2"], cwd=HERE)
    time.sleep(args.kill_after)
    kill = subprocess.run(["docker", "compose", "kill", "-s", "SIGKILL", args.target], capture_output=True, text=True)
    killed_at = time.monotonic() - t0
    print(f"[{killed_at:6.1f}s] SIGKILL {args.target}: {'ok' if kill.returncode == 0 else kill.stderr.strip()}")
    load_rc = load.wait()
    load_done = time.monotonic() - t0
    print(f"[{load_done:6.1f}s] load finished (exit {load_rc}); waiting up to {args.settle:.0f}s to settle ...")

    settled, state = wait_until_quiet(args.settle, poll_s=2)
    settled_at = time.monotonic() - t0
    print(f"[{settled_at:6.1f}s] settled: {settled}; last observed: {state}")

    report = check_invariants.run(settled=True)
    if not args.keep_down:
        subprocess.run(["docker", "compose", "start", args.target], capture_output=True)
    with connect() as conn:
        reserved_now = conn.execute("SELECT COALESCE(sum(reserved), 0) FROM stock").fetchone()[0]

    summary = {
        "target": args.target, "requests": args.requests, "abandoned_holds": held,
        "killed_at_s": round(killed_at, 1), "load_finished_at_s": round(load_done, 1),
        "settled": settled, "settled_at_s": round(settled_at, 1),
        "seconds_from_kill_to_settled": round(settled_at - killed_at, 1),
        "within_6_minutes_of_kill": settled and settled_at - killed_at <= 360,
        "reserved_units_at_end": reserved_now, "invariants_ok": report["ok"],
        "failed_checks": [c for c in report["checks"] if not c["ok"]],
        "orders_by_status": report["orders_by_status"], "stock_totals": report["stock_totals"],
    }
    summary["ok"] = summary["settled"] and summary["invariants_ok"] and reserved_now == 0
    path = write_json("chaos.json", summary)

    banner("Chaos " + ("PASS" if summary["ok"] else "FAIL"))
    for key, value in summary.items():
        print(f"  {key:<32} {value}")
    print(f"  report: {path}")
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

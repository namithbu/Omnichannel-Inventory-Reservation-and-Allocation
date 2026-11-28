# P1 — Omnichannel Inventory Reservation and Allocation

Aptos Intern Hiring 2027 coding assessment, problem P1.

> **Status:** Phase 10 (hardening) complete — reliable rebuilds, 2 workers per replica, structured logs, a single
> error contract, validated configuration. Phase 9: the application (allocation engine, idempotent reservations with zero oversell,
> expiry sweeper, checkout saga with crash recovery on both replicas, read endpoints) and the assessment harness
> (seed, load, replay, invariants, chaos, allocation benchmark). Every Definition of Done item passes — see
> `docs/TEST_RESULTS.md`. Design document (2 pages): `docs/DESIGN_BRIEF.md`; full reference: `docs/DESIGN.md`.
> Level 3: the allocation explanation API (`POST /allocations/explain`). Panel walkthrough, known limits and
> next steps are at the end of this file.

## Prerequisites

| Tool | Version used | Notes |
|---|---|---|
| Docker Desktop (or Docker Engine) | 28.x | Must be **running** before any command below |
| Docker Compose | v2.38 | Bundled with Docker Desktop |
| Python | 3.13 | Optional: only to run tests from the host instead of in a container |

Free host ports needed: **8080** (load balancer), and on `127.0.0.1` only: **8001**, **8002** (replicas),
**8090** (payment mock), **55432** (Postgres). Override them in a `.env` file if they clash (see
`.env.example`).

## Start and stop

```bash
docker compose up --build -d --wait   # build, start, and wait until every service is healthy
docker compose ps                     # all running services should show (healthy); migrate shows Exited (0)
docker compose logs -f app1 app2      # follow replica logs
docker compose down                   # stop; keeps the database volume
docker compose down -v                # stop and delete the database (fresh start next time)
```

`docker compose up --build` (without `-d`) also works and keeps logs in the foreground.

After changing code, the same `docker compose up --build -d --wait` rebuilds the images and recreates exactly the
containers whose image changed (`app1`, `app2`, `migrate` have explicit image tags, which makes this reliable on
Docker Desktop's containerd image store; see IMPLEMENTATION_NOTES Phase 10).

## Configuration

All settings are environment variables with safe defaults; override them in a `.env` file next to
`docker-compose.yml` (no code change). Invalid values or unsafe combinations stop the replica at startup with a
clear `ConfigError`.

| Variable | Default | Meaning |
|---|---|---|
| `WEB_CONCURRENCY` | 2 | uvicorn worker processes per replica |
| `DB_POOL_MIN` / `DB_POOL_MAX` | 2 / 10 | connections per worker process (2 replicas × 2 × 10 = 40 of Postgres's 100) |
| `DB_POOL_TIMEOUT_SECONDS` / `DB_CONNECT_TIMEOUT_SECONDS` | 5 / 5 | wait for a pooled connection (then 503) / connect timeout |
| `DB_STATEMENT_TIMEOUT_MS` | 10000 | per-statement limit |
| `RESERVATION_TTL_SECONDS` / `SWEEP_INTERVAL_SECONDS` | 300 / 1 | hold duration / expiry sweeper cadence |
| `PAYMENT_TIMEOUT_SECONDS` | 2 | charge timeout (an unanswered charge is UNKNOWN, never failed) |
| `SAGA_LEASE_SECONDS` | 10 | order ownership; must exceed `PAYMENT_TIMEOUT_SECONDS` |
| `UNKNOWN_DEADLINE_SECONDS` | 60 | how long an unreachable provider may hold stock before the order is voided |
| `IDEMPOTENCY_LEASE_SECONDS` / `IDEMPOTENCY_WAIT_SECONDS` | 30 / 10 | claim protection / how long a duplicate waits |
| `LOG_LEVEL` / `LOG_FORMAT` | INFO / json | `text` for human-readable local logs |
| `PAYMENT_DECLINE_RATE` / `PAYMENT_TIMEOUT_RATE` / `PAYMENT_TIMEOUT_DELAY_SECONDS` | 0.15 / 0.05 / 5 | payment mock behaviour |
| `FAULT_INJECTION` | off | test-only (lets `X-Fault` SIGKILL a process); never set in compose |

## Logs and tracing

Application logs are JSON, one object per line, e.g.
```json
{"ts":"2026-11-28T04:58:17.727+00:00","level":"INFO","replica":"app2","pid":9,"logger":"inventory.checkout",
 "event":"order.transition","order_id":"f4858749-…","from":"PAYMENT_UNKNOWN","to":"PAID","actor":"app2:9/recovery",
 "msg":"order PAYMENT_UNKNOWN -> PAID"}
```
- Follow one checkout across both replicas: `docker compose logs app1 app2 | grep <order_id>`.
- Follow one HTTP request from nginx into the app: every response carries `X-Request-Id` (nginx's `$request_id`),
  present in nginx's access line (`rid=`) and in the app's log lines.
- Events: `reservation.transition`, `reservation.expired`, `order.transition`, `order.allocated`,
  `payment.charge|query|void`, `recovery.outcome`, `idempotency.takeover|lost_ownership|deferred`,
  `db.integrity_violation` (ERROR: a constraint fired, i.e. a defect), `sweeper.failed` / `recovery.failed`.
  Transition events are written only after their transaction commits. Card tokens are never logged.
- `GET /healthz` (per worker process) includes connection-pool figures: size, idle, waiting, total wait, timeouts.

## Services

| Service | Port (host) | Role |
|---|---|---|
| `postgres` | 127.0.0.1:55432 | PostgreSQL 16: the single source of truth |
| `migrate` | — | One-shot: applies schema migrations, then exits 0. The replicas start only after it succeeds |
| `app1`, `app2` | 127.0.0.1:8001, 8002 | Two identical application replicas (FastAPI) |
| `nginx` | 8080 | Load balancer in front of `app1` and `app2` |
| `payment-mock` | 127.0.0.1:8090 | Mock payment provider (in `harness/`, not application code); persists to its own `payments` database |
| `tests` | — | Test runner; only started by `docker compose run --rm tests` |

Startup order is enforced by health conditions:
`postgres (healthy) → migrate (exit 0) → app1 + app2 (healthy) → nginx`.

## Verify it works

```bash
curl http://localhost:8001/healthz      # {"status":"ok","replica_id":"app1","db":"ok","schema_version":"001",...}
curl http://localhost:8002/healthz      # same, replica_id "app2"
curl -i http://localhost:8080/healthz   # through nginx; repeat it and the X-Replica-Id header alternates app1/app2
```

PowerShell equivalent of the last check:
```powershell
1..10 | % { (Invoke-WebRequest http://localhost:8080/healthz -UseBasicParsing).Headers["X-Replica-Id"] } | Group-Object
```

## Reserve stock

The database starts empty (the harness seeds it in a later phase). With some stock seeded:
```bash
curl -s -X POST http://localhost:8080/reservations -H "Content-Type: application/json" \
  -H "Idempotency-Key: cart-42-attempt-1" \
  -d '{"zone":"Z1","lines":[{"sku":"A","qty":1},{"sku":"B","qty":2}]}'
```

Every write needs an `Idempotency-Key` (1–255 printable ASCII characters). Sending the same request again
with the same key — even to the other replica — returns the original response byte for byte, with
`Idempotent-Replayed: true`, and never reserves twice. Line order, field order and splitting one SKU over
several lines do not make it a different request.

| Response | Meaning |
|---|---|
| `201` | Held for `RESERVATION_TTL_SECONDS` (default 300). Body: `reservation_id`, `expires_at`, and `allocation` (shipments per node, `total_km`, `quality`: `optimal` / `min_shipments` / `heuristic`) |
| `409 OUT_OF_STOCK` | Not enough sellable stock (safety stock excluded); `shortfalls` lists missing units per SKU. Stored: a replay returns it again |
| `409 STOCK_CONTENDED` | Stock exists but every attempt lost a race; retry, **with the same key** (`Retry-After: 1`) |
| `409 REQUEST_IN_PROGRESS` | The same key is still being processed (possibly on the other replica); retry with the same key |
| `400` | `IDEMPOTENCY_KEY_REQUIRED` or `INVALID_IDEMPOTENCY_KEY` |
| `422` | `VALIDATION_ERROR`, `UNKNOWN_SKU`, `UNKNOWN_ZONE`, or `IDEMPOTENCY_KEY_REUSED` (key first used with a different request) |
| `503` | Database unavailable; retry with the same key |

Expired holds are released automatically by a sweeper running in every replica (no API call needed).
Reservation settings (set in `.env`): `RESERVATION_TTL_SECONDS`, `SWEEP_INTERVAL_SECONDS`. Idempotency
defaults: a claim protects an unfinished request for 30 s (`IDEMPOTENCY_LEASE_SECONDS`), and a duplicate waits
up to 10 s for it (`IDEMPOTENCY_WAIT_SECONDS`).

## Check out

```bash
# check out an existing reservation
curl -s -X POST localhost:8080/checkout -H "Content-Type: application/json" -H "Idempotency-Key: pay-cart-42" \
  -d '{"reservation_id":"<id from POST /reservations>","card_token":"tok_ok"}'
# or reserve and check out in one request
curl -s -X POST localhost:8080/checkout -H "Content-Type: application/json" -H "Idempotency-Key: pay-cart-43" \
  -d '{"zone":"Z1","lines":[{"sku":"A","qty":1}],"card_token":"tok_ok"}'
```

| Response | Meaning |
|---|---|
| `201 CONFIRMED` | Paid and allocated: `order_id`, `amount_minor`, `shipments` per node |
| `202 PAYMENT_UNKNOWN` | The payment provider did not answer in time. Stock stays held; a recovery worker (in every replica) asks the provider and confirms or fails the order within seconds. A retry with the same key replays this 202 |
| `402 PAYMENT_DECLINED` / `PAYMENT_FAILED` | No order; stock released. `FAILED`: the charge could not be confirmed and was voided |
| `404 RESERVATION_NOT_FOUND`, `409 RESERVATION_NOT_ACTIVE` | Unknown reservation; or expired / already checked out / released |
| `409 OUT_OF_STOCK`, `STOCK_CONTENDED` | Inline mode only, as for reservations |
| `409 REQUEST_IN_PROGRESS` | The same key is still being processed or recovered; retry with the same key |

A replica can be killed at any point of a checkout: the other replica's recovery worker finishes the order
(confirms it if the card was charged, otherwise voids and releases the stock), and the client's retry with the
same key returns that final answer. Settings: `PAYMENT_TIMEOUT_SECONDS` (2), `SAGA_LEASE_SECONDS` (10),
`UNKNOWN_DEADLINE_SECONDS` (60).

## Read current state

Reads always show the current database state (a replayed POST shows what was answered then).

```bash
curl -s localhost:8080/stock/A                 # per node and total quantities
curl -s localhost:8080/reservations/<id>       # status, checkoutable, lines, per-node allocation, linked order
curl -s localhost:8080/orders/<id>             # status, final, payment state, shipments, transition history
curl -s -X POST localhost:8080/allocations/preview -H "Content-Type: application/json" \
  -d '{"zone":"Z1","lines":[{"sku":"A","qty":1}],"strategy":"optimal"}'   # or "greedy"; holds nothing
```

Example `GET /stock/A` (S7 has 2 available units, but both are safety stock, so none is sellable online):
```json
{"sku":"A","totals":{"initial":13,"available":9,"reserved":0,"sold":4,"safety_stock":2,"sellable":7,"on_hand":9},
 "nodes":[{"node_id":"S7","kind":"STORE","initial":3,"available":2,"reserved":0,"sold":1,"safety_stock":2,"sellable":0,"on_hand":2},
          {"node_id":"W1","kind":"WAREHOUSE","initial":10,"available":7,"reserved":0,"sold":3,"safety_stock":0,"sellable":7,"on_hand":7}]}
```

| Field | Meaning |
|---|---|
| `available` / `reserved` / `sold` | Not held or sold (includes safety stock) / held by active reservations / in confirmed shipments. Always sum to `initial` |
| `sellable` | `max(0, available − safety_stock)`: what a new online reservation can take |
| `on_hand` | `available + reserved`: physically present |
| reservation `checkoutable` | `false` for anything but an unexpired `HELD` hold (a lapsed hold stays `HELD` for ≤ 1 s until swept) |
| order `final` / `payment.state` | Whether the order is settled; `pending`, `unknown`, `charged`, `declined`, `voiding`, `voided` |
| order `history` | Every status change and which replica/component made it (e.g. `app2/recovery`) |

Errors: `404 SKU_NOT_FOUND / RESERVATION_NOT_FOUND / ORDER_NOT_FOUND`, `422` for a malformed id, `503` when the
database is down. Card tokens and internal lease/ownership fields are never returned.

## Payment mock

A stand-in for the card provider, used by checkout (Phase 7). Every operation is keyed by `payment_ref`.

```bash
curl -s -X POST localhost:8090/charges -H "Content-Type: application/json" \
  -d '{"payment_ref":"order-1","amount_minor":2500,"card_token":"tok_ok"}'   # CHARGED (repeat = replay)
curl -s localhost:8090/charges/order-1                                      # persisted state, or 404 NOT_FOUND
curl -s -X POST localhost:8090/charges/order-1/void                         # refund, or tombstone an unseen ref
curl -s "localhost:8090/charges?ref_prefix=order-"                          # ledger
```

| `card_token` | Outcome |
|---|---|
| `tok_ok` / `tok_decline` | Approved / declined |
| `tok_timeout_charged` | Charged and recorded, response delayed 5 s (the caller times out) |
| `tok_timeout_notcharged` | Nothing recorded, `504` after 5 s (request lost before processing) |
| anything else | 15% decline, 5% timeout; decided by a hash of `payment_ref`, so a retry never changes the outcome |

Settings: `PAYMENT_DECLINE_RATE`, `PAYMENT_TIMEOUT_RATE`, `PAYMENT_TIMEOUT_DELAY_SECONDS` (in `.env`).

## Assessment harness (`harness/`)

Independent of the application code: it drives the system through nginx and verifies results with its own SQL
against the application and payment databases. Python 3.13 on Windows or Linux, stack running.

```bash
# once: a virtualenv outside synced folders
py -3.13 -m venv %USERPROFILE%\.venvs\aptos-p1                  # Linux/macOS: python3.13 -m venv ~/.venvs/aptos-p1
%USERPROFILE%\.venvs\aptos-p1\Scripts\python -m pip install -r harness\requirements.txt
# then, from the repo root, with that python:
python harness/seed.py --reset               # DESTRUCTIVE: wipes orders/stock/ledger, seeds 1,200 sellable units
python harness/allocation_bench.py           # optimal vs greedy split rate via the API (+ brute-force check)
python harness/load.py                       # 5,000 checkouts, 200 concurrent over 4 client processes -> results.jsonl
python harness/check_invariants.py --settled 120   # wait for sagas, then every invariant (exit 1 on failure)
python harness/replay.py                     # 500 recorded keys replayed: identical answers, nothing moves
python harness/seed.py --reset && python harness/chaos.py   # kill -9 app1 mid-load; settle <= 6 min; invariants
python -m pytest harness/tests               # proves the invariant checker catches injected corruption
```

| Script | Pass criterion (exit code 0) |
|---|---|
| `seed.py` | Dataset written in one transaction (refuses a non-empty database without `--reset`) |
| `load.py` | Always 0; summary shows 201 / 402 / 202 / 409 / other HTTP / transport errors and p50 / p95 latency |
| `check_invariants.py` | Stock conservation and safety floor, holds = reserved, shipments = sold, one order per reservation and key, money = provider ledger; with `--settled`: nothing held or mid-saga |
| `replay.py` | 500 replays byte-identical and flagged `Idempotent-Replayed`; no change to orders, stock or the ledger |
| `chaos.py` | Settles within 6 minutes of the kill, reserved = 0, every invariant holds |
| `allocation_bench.py` | Optimal split rate strictly below greedy, every plan feasible, every "optimal" plan equal to brute force |

Reports (JSON) go to `harness/out/` (git-ignored). Override targets with `HARNESS_BASE_URL`,
`HARNESS_DATABASE_URL`, `HARNESS_PAYMENTS_URL`. Latest results: `docs/TEST_RESULTS.md`, Phase 9.

## Run the tests

In a container (no local Python needed; the stack must be running):
```bash
docker compose run --rm --build tests
```

From the host (Python 3.13). Keep the virtualenv **outside** any synced folder (OneDrive, Dropbox):
syncing its thousands of files saturated the CPU on the development machine.
```bash
py -3.13 -m venv %USERPROFILE%\.venvs\aptos-p1                 # Linux/macOS: python3.13 -m venv ~/.venvs/aptos-p1
%USERPROFILE%\.venvs\aptos-p1\Scripts\python -m pip install -r app\requirements-dev.txt
cd app
%USERPROFILE%\.venvs\aptos-p1\Scripts\python -m pytest         # all tests (integration needs the stack running)
%USERPROFILE%\.venvs\aptos-p1\Scripts\python -m pytest -m "not integration"   # unit tests only, no Docker
```

## Repository layout

| Path | Purpose |
|---|---|
| `app/inventory/` | Application package: config, database access, migrations, health, `allocator.py` (fewest shipments, then shortest distance), `reservations.py` + `reservations_api.py` (holds), `sweeper.py` (expiry) |
| `app/benchmarks/` | Allocator speed/quality benchmark: `cd app && python -m benchmarks.allocator_bench` |
| `app/inventory/migrations/` | Versioned SQL migrations (`NNN_name.sql`), applied by the `migrate` service |
| `app/tests/` | `unit/` (no Docker needed) and `integration/` (needs the running stack) |
| `harness/` | Payment mock, seed / load / replay / invariant checker / chaos / allocation benchmark, checker self-tests — kept separate from the app |
| `nginx/` | Load-balancer image and config |
| `docs/DESIGN_BRIEF.md` | **The 2-page design document:** assumptions, components, data model, consistency model, failure modes, what was left out |
| `docs/DESIGN.md` | Full design reference behind the brief (proofs, state machines, all failure scenarios) |
| `docs/IMPLEMENTATION_NOTES.md` | Implementation decisions, alternatives considered, deviations |
| `docs/TEST_RESULTS.md` | Tests and verifications actually run, with results |
| `docs/evidence/` | Captured harness outputs used as submission evidence |

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `ports are not available ... bind` | A host port is taken (often a local Postgres on 5432/5433). Set another port in `.env` |
| `error during connect ... dockerDesktopLinuxEngine` | Docker Desktop is not running. Start it and wait until it reports "running" |
| A replica stays `unhealthy` | `curl localhost:8001/healthz` shows the reason: `db: unreachable` or `schema_behind_code` (run `docker compose up migrate`) |
| `migrate` exits 1 with "modified after it was applied" | An applied migration file was edited. Revert it and put the change in a new numbered file |
| A replica killed with `docker kill` does not come back | Expected: Docker treats `docker kill` as a manual stop. Run `docker compose start app1` |
| A replica stays unhealthy with `schema_behind_code` | The schema is older than the code: run `docker compose up -d migrate` (fixed in Phase 10 for normal rebuilds; see above) |
| `docker compose run --rm tests` runs old tests | The `tests` image is behind a profile; rebuild it with `docker compose run --rm --build tests` |
| Containers flip to `unhealthy` while `/healthz` answers instantly | The host CPU is saturated (on the dev machine: OneDrive syncing a virtualenv inside the project). Keep virtualenvs out of synced folders |

## How to run the full system (panel walkthrough)

```bash
docker compose up --build -d --wait          # postgres, migrate (one-shot), app1, app2, nginx :8080, payment mock :8090
python harness/seed.py --reset               # 5 warehouses, 200 stores, 50 SKUs, 10 zones, 1,200 sellable units
python harness/allocation_bench.py           # prints the GREEDY baseline split rate next to ours
python harness/seed.py --reset
python harness/load.py                       # 5,000 concurrent checkouts across both replicas
python harness/check_invariants.py --settled 120   # sold + reserved + available = initial, safety floor, money
python harness/replay.py                     # 500 random keys replayed: identical responses, no new orders
python harness/seed.py --reset && python harness/chaos.py   # SIGKILLs app1 mid-load, waits for reserved = 0
```

To kill a replica by hand during any run: `docker compose kill -s SIGKILL app1` (bring it back with
`docker compose start app1`). The other replica's recovery worker takes over app1's sagas when their 10 s
leases expire, and the expiry sweeper on either replica returns abandoned holds after 5 minutes.

Two read-only endpoints show the allocator's reasoning (neither holds stock):
```bash
curl -s -X POST localhost:8080/allocations/preview -H "Content-Type: application/json" \
  -d '{"zone":"Z1","lines":[{"sku":"A","qty":1},{"sku":"B","qty":1}],"strategy":"greedy"}'
curl -s -X POST localhost:8080/allocations/explain -H "Content-Type: application/json" \
  -d '{"zone":"Z1","lines":[{"sku":"A","qty":1},{"sku":"B","qty":1}]}'
```
`/allocations/explain` ("why this node") returns the chosen plan and, for each chosen node and the nearest
alternatives, what it can supply, the best plan that uses it (shipments, total km) and a one-line reason, e.g.
`"not chosen: any plan using W1 needs 2 shipments instead of 1"`. Every verdict is checked against brute force
in `app/tests/unit/test_allocator_explain.py`.

## Known limits

| Limit | Effect | Why it is acceptable here |
|---|---|---|
| Hot SKU: one (SKU, node) row takes one lock at a time | Measured ~140 holds/s on a single hot row on the dev laptop (`python harness/hot_sku_bench.py`). Moving the stock update to the end of each transaction gave no gain beyond run-to-run noise (137 → 141/s), so I do **not** claim Level 3 hot-SKU handling | Correct under any load; the cap only matters for one SKU selling hundreds of units per second at one node |
| PostgreSQL is a single instance | If it is down, the API returns 503 and workers pause; nothing is half-applied | HA Postgres is an infrastructure concern beyond the scope of the exercise |
| Allocation is planned at reservation time | Checkout ships exactly the units held; it does not re-optimise if better stock appears within the 5-minute hold | Means allocation can never fail after the card is charged |
| Exact search up to 4 shipments and 100,000 steps | Larger or pathological carts get a `min_shipments` or `heuristic` plan, labelled as such in the response | Measured p50 0.2–3 ms for normal carts; 2 of 2,700 benchmark orders were not proven optimal, and both say so (`docs/TEST_RESULTS.md`, Phase 3) |
| Payment status is reconciled by polling | Unknown payments are queried every second until settled or voided after 60 s | The mock has no webhooks; polling is enough |
| No cancel-reservation endpoint, no restock, no auth, no idempotency-key cleanup job | Abandoned holds return after the TTL; `initial` is fixed; the keys table grows | Not required by the problem; see `docs/DESIGN.md` §11 |

## What I would do next with another week

1. **Hot-SKU throughput with a measured gain:** split a hot (SKU, node) row into N sub-counters (buckets) that
   are each conditionally decremented, with `available` reported as the sum. Benchmark it with
   `harness/hot_sku_bench.py` against today's ~140 holds/s, and extend the invariant checker to the buckets.
2. **Group commit for hot rows:** batch concurrent single-row holds inside one replica into one transaction, so
   that one lock acquisition and one WAL flush serve many requests.
3. **Postgres high availability:** a streaming replica with automatic failover, plus a chaos test that kills the
   primary.
4. **Operational hygiene:** an idempotency-key cleanup job (24 h retention), Prometheus metrics (holds/s,
   saga lag, unknown-payment age), and alerts on `VOIDING` orders older than a few minutes.
5. **Allocation:** re-plan at checkout when the hold's plan is worse than a plan on current stock, and add real
   coordinates or carrier cost instead of the zone distance table.

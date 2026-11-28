# P1 — Omnichannel Inventory Reservation and Allocation

Aptos Intern Hiring 2027 coding assessment, problem P1. This is an inventory engine that holds stock for shopping
carts, runs checkout as a crash-safe saga against an unreliable payment provider, and ships each order from the
fewest fulfilment nodes. It runs as two replicas behind a load balancer, and either replica can be killed at any
moment.

| Document | What it is for |
|---|---|
| **This README** | What the system does, and how to run, test and evaluate it |
| [`docs/DESIGN_BRIEF.md`](docs/DESIGN_BRIEF.md) | **The 2-page design document:** assumptions, components, data model, consistency model, failure modes, what was left out |
| [`docs/DESIGN.md`](docs/DESIGN.md) | The full design reference behind the brief: the hard core, proofs, state machines, all failure scenarios, the change log |
| [`docs/API.md`](docs/API.md) | Every endpoint: headers, bodies, status codes, idempotency, real example responses |
| [`docs/IMPLEMENTATION_NOTES.md`](docs/IMPLEMENTATION_NOTES.md) | How each part was built, the alternatives considered, the trade-offs, by phase |
| [`docs/TEST_RESULTS.md`](docs/TEST_RESULTS.md) | Every test and harness run actually executed, with results, plus what was not tested |
| [`docs/evidence/`](docs/evidence/) | Raw JSON outputs of the harness runs that the results cite |

---

## 1. The problem and the solution

A retailer sells scarce stock in flash sales from 205 nodes: 5 warehouses and 200 store backrooms. The brief names
three failures: **oversell** (two buyers given the same unit), **split shipments** (filling each line from its
nearest node turns one order into 3–4 parcels), and **stuck stock** (abandoned carts hold units for hours). On
top of that, the payment provider sometimes does not answer, servers die mid-checkout, and clients retry.

| Requirement | How this implementation meets it |
|---|---|
| Hold a cart for 5 minutes; release it **without any API call** | A reservation holds exact (SKU, node) units. An expiry sweeper in every replica process returns lapsed holds every second |
| **Zero oversell** across two replicas, **without a global lock** | One conditional `UPDATE … WHERE available - qty >= safety_stock` per (SKU, node) row under READ COMMITTED, with database `CHECK` constraints as a backstop. Only the rows a cart needs are locked |
| Checkout saga; every failure undoes exactly what was done | `PAYMENT_PENDING → PAID → CONFIRMED`. A decline releases the stock in the same transaction. Saga state and a lease are persisted on the order row |
| Payment timeout = **unknown**, not failure | `PAYMENT_UNKNOWN` keeps the stock held. A recovery worker queries the provider and then confirms, or voids (refund or tombstone) and releases |
| Survive `kill -9` of a replica mid-checkout | Every replica process runs a recovery worker that claims expired order leases with `FOR UPDATE SKIP LOCKED` and resumes from the persisted state |
| Fewest shipments, then shortest distance; never touch safety stock | Exact branch-and-bound set cover over k = 1…4 nodes with dominance pruning and a step budget. Every plan is labelled `optimal`, `min_shipments` or `heuristic` |
| Every write takes an `Idempotency-Key`; a replay returns the original result | The key is claimed first, and the response is stored in the same transaction as its effect. Replays are byte-identical, and a concurrent duplicate waits for the first call |

Assessment status (evidence in [`docs/TEST_RESULTS.md`](docs/TEST_RESULTS.md)):
- **Level 1:** all items met.
- **Level 2:** payment unknown, allocation beating greedy (13.2 % vs 75.8 % split rate) and recovery after
  `kill -9` are all met.
- **Level 3:** the allocation explanation API (`POST /allocations/explain`). Hot-SKU handling is **not**
  claimed (see [Known limitations](#13-known-limitations)).

## 2. Capabilities and workflows

- **Reserve:** `POST /reservations` plans the cart, holds the units for 5 minutes, and returns the plan.
- **Check out a reservation** (`POST /checkout {reservation_id, card_token}`), or **reserve and check out in one
  request** (`POST /checkout {zone, lines, card_token}`). Outcomes:
  - `201 CONFIRMED` with shipments per node;
  - `402 PAYMENT_DECLINED`;
  - `202 PAYMENT_UNKNOWN`, settled shortly afterwards by recovery.
- **Inspect current state:** `GET /stock/{sku}`, `GET /reservations/{id}`, `GET /orders/{id}` (including the
  transition history and which process made each step).
- **Explain allocation:**
  - `POST /allocations/preview` shows the optimal or greedy plan without holding anything;
  - `POST /allocations/explain` ("why this node") gives, for each candidate node, the best plan that uses it and
    a one-line reason.
- **Automatic background work:** hold expiry, and payment-unknown and crash recovery, on every replica process.
  No leader election.

## 3. Technology and system requirements

| Component | Version | Notes |
|---|---|---|
| Docker Engine / Docker Desktop | 28.x (developed on 28.3.2) | **Must be running.** Everything runs in containers |
| Docker Compose | v2 (developed on v2.38.2) | Bundled with Docker Desktop |
| Python (host, optional) | 3.13 | Only for the harness and for running tests from the host |
| Images | `postgres:16-alpine`, `python:3.13-slim`, `nginx:1.28-alpine` | Open-source images, pulled on first build |
| App libraries | FastAPI, uvicorn, psycopg 3 (async) + psycopg_pool, raw SQL, httpx | Pinned in `app/requirements*.txt` |

Free host ports (override in `.env` where marked):

| Port | Interface | Service | Override |
|---|---|---|---|
| 8080 | all | nginx load balancer | `LB_HOST_PORT` |
| 8001, 8002 | 127.0.0.1 | app1, app2 (direct access) | – |
| 8090 | 127.0.0.1 | payment mock | – |
| 55432 | 127.0.0.1 | PostgreSQL | `POSTGRES_HOST_PORT` |

Developed and verified on Windows 11 with Docker Desktop (WSL 2 backend). The containers are Linux; the harness
runs on Windows or Linux.

## 4. Architecture

```
            clients / harness
                   │ HTTP :8080
            ┌──────▼───────┐
            │    nginx     │  round-robin, no session affinity; never re-sends a POST that reached a replica
            └──┬────────┬──┘
     ┌─────────▼──┐  ┌──▼─────────┐
     │    app1    │  │    app2    │  identical images; each runs 2 uvicorn worker processes, and EACH process runs:
     │ API        │  │ API        │    · the HTTP API (reservations, checkout, reads)
     │ sweeper ⟳  │  │ sweeper ⟳  │    · the expiry sweeper (every 1 s)
     │ recovery ⟳ │  │ recovery ⟳ │    · the saga recovery worker (every 1 s)
     └──┬──────┬──┘  └──┬──────┬──┘
        │ SQL  │ HTTP   │ SQL  │ HTTP
  ┌─────▼──────┴────────▼──┐  ┌▼──────────────────────────────┐
  │ PostgreSQL 16          │  │ payment mock (harness/)       │
  │ `inventory` database:  │  │ charge / query / void by      │
  │ the only source of     │  │ payment_ref; own `payments`   │
  │ truth                  │  │ database on the same server   │
  └────────────────────────┘  └───────────────────────────────┘
  migrate: one-shot container; applies versioned SQL migrations, then exits 0 before either replica starts
```

The replicas share no memory and coordinate only through Postgres: row locks, compare-and-set state changes,
unique constraints and `SKIP LOCKED` work queues. There is no Redis and no message broker.

[`docs/DESIGN.md`](docs/DESIGN.md) §2–§7 explain why, and the 2-page summary is
[`docs/DESIGN_BRIEF.md`](docs/DESIGN_BRIEF.md).

## 5. Repository layout

| Path | Contents |
|---|---|
| `docker-compose.yml` | The whole stack (`postgres`, `migrate`, `app1`, `app2`, `nginx`, `payment-mock`, and the `tests` profile) |
| `.env.example` | Optional overrides; copy to `.env` (git-ignored) |
| `app/inventory/` | Application package: `main.py` (app factory, lifespan, shutdown), `config.py`, `db.py`, `logs.py`, `errors.py`, `health.py`, `migrate.py` |
| `app/inventory/allocator.py` | Allocation engine (pure functions): exact search, greedy baseline, `explain()` |
| `app/inventory/reservations.py`, `reservations_api.py` | Holds: snapshot → plan → conditional apply; `POST /reservations` |
| `app/inventory/idempotency.py` | Key claim, wait, takeover, stored responses |
| `app/inventory/checkout.py`, `checkout_api.py` | Checkout saga steps and `POST /checkout` |
| `app/inventory/payments.py` | Payment client (charge, query, void; outcomes normalised) |
| `app/inventory/saga_worker.py`, `sweeper.py` | Recovery worker and expiry sweeper |
| `app/inventory/read_api.py` | `GET` endpoints, preview, explain |
| `app/inventory/migrations/` | `001_initial_schema.sql`, `002_idempotency_response_text.sql`, `003_idempotency_order_index.sql` |
| `app/tests/` | `unit/` (115 tests, no Docker needed) and `integration/` (166 tests, need the running stack) |
| `app/benchmarks/allocator_bench.py` | In-process allocator speed and quality benchmark |
| `harness/` | **Separate from the application:** payment mock, data generator, load, replay, invariant checker, chaos, allocation benchmark, hot-SKU benchmark, graceful-shutdown scenarios, checker self-tests |
| `nginx/` | Load-balancer image and config |
| `docs/` | Design, API, implementation notes, test results, evidence |

## 6. Configuration

Configuration comes from environment variables. The replica validates them at startup and refuses to start, with
a `ConfigError` naming the variable, if a value is invalid or a combination is unsafe (for example
`SAGA_LEASE_SECONDS` ≤ `PAYMENT_TIMEOUT_SECONDS`).

**Settable through `.env`** (each one is mapped in `docker-compose.yml`, so editing `.env` and running
`docker compose up -d` applies it):

| Variable | Compose default | Meaning |
|---|---|---|
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | `inventory` / `inventory` / `inventory` | **Development-only** credentials for the local, throwaway database |
| `POSTGRES_HOST_PORT` / `LB_HOST_PORT` | 55432 / 8080 | Host ports |
| `LOG_LEVEL` / `LOG_FORMAT` | INFO / json | `text` for human-readable local logs |
| `WEB_CONCURRENCY` | 2 | uvicorn worker processes per replica |
| `DB_POOL_MIN` / `DB_POOL_MAX` | 2 / 10 | Connections **per worker process**: 2 replicas × 2 processes × 10 = 40 of Postgres's 100 |
| `DB_POOL_TIMEOUT_SECONDS` | 5 | Wait for a pooled connection, then `503 DATABASE_UNAVAILABLE` |
| `RESERVATION_TTL_SECONDS` / `SWEEP_INTERVAL_SECONDS` | 300 / 1 | Hold duration / sweeper cadence |
| `PAYMENT_TIMEOUT_SECONDS` | 2 | Charge timeout; an unanswered charge becomes `PAYMENT_UNKNOWN` |
| `SAGA_LEASE_SECONDS` | 10 | Order ownership lease; must exceed the payment timeout |
| `UNKNOWN_DEADLINE_SECONDS` | 60 | How long an unreachable provider may hold stock before the order is voided |
| `PAYMENT_DECLINE_RATE` / `PAYMENT_TIMEOUT_RATE` / `PAYMENT_TIMEOUT_DELAY_SECONDS` | 0.15 / 0.05 / 5 | Payment mock behaviour |

**Application settings with a code default only.** `config.py` reads these, but `docker-compose.yml` does not
pass them through, so setting them in `.env` has **no effect** on the containers. To change one, add it to the
`x-app-env` block of `docker-compose.yml`. The tests set them directly.

| Variable | Default | Meaning |
|---|---|---|
| `IDEMPOTENCY_LEASE_SECONDS` / `IDEMPOTENCY_WAIT_SECONDS` | 30 / 10 | How long a claim protects an unfinished request / how long a duplicate waits |
| `RESERVE_MAX_ATTEMPTS` | 5 | Re-plans on a stale snapshot before `409 STOCK_CONTENDED` |
| `ALLOC_MAX_SHIPMENTS` / `ALLOC_BUDGET` | 4 / 100000 | Exact search bound (K) / step budget |
| `SWEEP_BATCH_SIZE` / `SAGA_INTERVAL_SECONDS` / `SAGA_BATCH_SIZE` | 100 / 1 / 20 | Background worker batch sizes and cadence |
| `DB_CONNECT_TIMEOUT_SECONDS` / `DB_STATEMENT_TIMEOUT_MS` | 5 / 10000 | Connection and per-statement timeouts |
| `FAULT_INJECTION` | off | **Test-only:** lets an `X-Fault` header SIGKILL the process at a saga step. Never set in compose; logs a WARNING when on |

Fixed by compose: `REPLICA_ID` (`app1` / `app2`), `PAYMENT_URL` (`http://payment-mock:8000`), and
`DATABASE_URL`, which is built from the `POSTGRES_*` values. Outside compose, `DB_POOL_MAX` defaults to 20.

## 7. Setup and startup

```bash
git clone <repository> && cd <repository>       # or unzip the submission and cd into the project folder
cp .env.example .env                             # optional: only if a port or credential must change
docker compose up --build -d --wait              # build images, start everything, wait until healthy
docker compose ps                                # every service (healthy); migrate shows "Exited (0)"
```
The first build downloads the base images and Python packages, which takes a few minutes. Later builds use the
layer cache.

Startup order is enforced by health conditions:
`postgres (healthy) → migrate (exit 0) → app1 + app2 (healthy) → nginx`. The `payment-mock` service starts on
its own; the replicas do not depend on it (a provider outage is a handled condition).

Check that it works:
```bash
curl http://localhost:8001/healthz      # {"status":"ok","db":"ok","replica_id":"app1","schema_version":"003",...}
curl http://localhost:8002/healthz      # same, "replica_id":"app2"
curl -i http://localhost:8080/healthz   # through nginx; repeat it and X-Replica-Id alternates app1 / app2
```

| Command | Effect |
|---|---|
| `docker compose logs -f app1 app2` | Follow both replicas' JSON logs |
| `docker compose up --build -d --wait` | After a code change: rebuilds and recreates exactly the changed containers (explicit image tags make this reliable on Docker Desktop's containerd store) |
| `docker compose stop app1` / `start app1` | Graceful stop (SIGTERM; up to 20 s grace) and restart of one replica |
| `docker compose kill -s SIGKILL app1` | `kill -9` one replica (`docker compose start app1` brings it back; Docker treats a kill as a manual stop) |
| `docker compose down` | Stop everything; **keeps** the database volume |
| `docker compose down -v` | Stop and **delete** the database volume (fresh start next time) |

### Database initialisation and migrations
- The `migrate` service runs `python -m inventory.migrate` once per `up`. It applies
  `app/inventory/migrations/NNN_*.sql` in order, each in its own transaction, under a Postgres advisory lock.
  Each file's checksum is recorded in `schema_migrations`.
- A second run is a no-op. If an already-applied file has been edited, the run fails: put changes in a new
  numbered file instead.
- The replicas never change the schema. `/healthz` reports `503 schema_behind_code` until the schema reaches
  the version the code expects (currently `003`).
- The payment mock creates its own `payments` database and table on first start.
- **Stock data:** a fresh database has the schema but no catalogue. Seed it with the harness (section 10):
  `python harness/seed.py`. Seeding writes directly to the database; there is deliberately no seed API.

## 8. Using the API

Full reference: **[`docs/API.md`](docs/API.md)**. Interactive Swagger UI: **http://localhost:8080/docs**. Its
request schemas are accurate; its response schemas are generic, because responses are sent as stored raw JSON so
that replays are byte-identical.

After `python harness/seed.py --reset`, the catalogue is SKUs `SKU00`–`SKU49`, zones `Z0`–`Z9`, warehouses
`W1`–`W5` and stores `S001`–`S200`.

```bash
# 1. hold a cart (every write needs an Idempotency-Key; reuse the key to retry safely)
curl -s -X POST localhost:8080/reservations -H "Content-Type: application/json" -H "Idempotency-Key: cart-1" \
  -d '{"zone":"Z0","lines":[{"sku":"SKU00","qty":1},{"sku":"SKU01","qty":1}]}'
# 2. check it out (tok_ok approves; tok_decline declines; tok_timeout_charged / tok_timeout_notcharged time out)
curl -s -X POST localhost:8080/checkout -H "Content-Type: application/json" -H "Idempotency-Key: pay-1" \
  -d '{"reservation_id":"<reservation_id from step 1>","card_token":"tok_ok"}'
# 3. look at the result and at stock
curl -s localhost:8080/orders/<order_id>
curl -s localhost:8080/stock/SKU00
# 4. why did the allocator pick these nodes?
curl -s -X POST localhost:8080/allocations/explain -H "Content-Type: application/json" \
  -d '{"zone":"Z0","lines":[{"sku":"SKU00","qty":1},{"sku":"SKU01","qty":1}]}'
```
PowerShell users: `curl.exe` and `--data-binary "@body.json"` avoid quoting problems, or use
`Invoke-RestMethod -Method Post -ContentType application/json -Headers @{"Idempotency-Key"="cart-1"} -Body '<json>'`.

Repeat step 1 with the same key, even against the other replica (`localhost:8002`): the response is identical
and carries `Idempotent-Replayed: true`. Send a different body with the same key and you get
`422 IDEMPOTENCY_KEY_REUSED`.

## 9. Running the tests

**In a container** (recommended; the stack must be running):
```bash
docker compose run --rm --build tests                       # all 281 tests (115 unit + 166 integration)
docker compose run --rm --build tests pytest -m "not integration"   # unit tests only
```
Last full run: **281 passed** (2026-11-28, `docs/TEST_RESULTS.md`). The `tests` service sits behind a compose
profile, so `--build` is needed to pick up code changes.

**From the host** (Python 3.13). Keep the virtualenv **outside** synced folders such as OneDrive: syncing its
files saturated the CPU on the development machine.
```bash
py -3.13 -m venv %USERPROFILE%\.venvs\aptos-p1            # Linux/macOS: python3.13 -m venv ~/.venvs/aptos-p1
%USERPROFILE%\.venvs\aptos-p1\Scripts\python -m pip install -r app\requirements-dev.txt -r harness\requirements.txt
cd app
%USERPROFILE%\.venvs\aptos-p1\Scripts\python -m pytest -m "not integration"   # unit tests, no Docker
%USERPROFILE%\.venvs\aptos-p1\Scripts\python -m pytest                        # all (integration needs the stack)
```
On a Windows host the 3 tests in `tests/integration/test_checkout_crash.py` are **skipped by design**: they start
an extra application process and SIGKILL it, which needs Linux. They run in the test container.

What the suites cover:
- **Allocation:** brute-force oracles, property tests, the problem statement's examples.
- **Concurrency:** last-unit races across both replicas, and expiry racing checkout.
- **Idempotency:** 20 parallel duplicates, takeover, replay after expiry.
- **Checkout saga:** decline, both unknown branches, provider outage until the deadline.
- **Real SIGKILL crashes** at three saga steps.
- **Read consistency, the error contract, logging, configuration, migrations.**

`docs/TEST_RESULTS.md` lists the suites.

**Note:** the integration tests write their own prefixed data into the same databases, and they leave payment
records behind in the mock's ledger. Run `python harness/seed.py --reset` before running the invariant checker
after a pytest run (section 10).

## 10. The assessment harness (`harness/`)

The harness is independent of the application code. It acts only through HTTP (nginx or the replica ports), and
it checks results with its own SQL against both databases. It needs host Python 3.13 and the running stack.

```bash
# once: the virtualenv from section 9 (outside synced folders), with the harness requirements
%USERPROFILE%\.venvs\aptos-p1\Scripts\python -m pip install -r harness\requirements.txt
# then, from the repository root, with that interpreter as `python`:
python harness/seed.py --reset                 # DESTRUCTIVE: wipe orders, stock, keys, provider ledger; seed 1,200 sellable units
python harness/allocation_bench.py             # optimal vs greedy split rate on the same stock; PRINTS THE GREEDY BASELINE
python harness/seed.py --reset
python harness/load.py                         # 5,000 inline checkouts, 200 in flight, across both replicas
python harness/check_invariants.py --settled 120   # wait for sagas to settle, then every invariant (exit 1 on failure)
python harness/replay.py                       # replay 500 recorded keys: byte-identical answers, nothing moves
python harness/seed.py --reset && python harness/chaos.py   # SIGKILL app1 mid-load; must settle <= 6 min; invariants
python -m pytest harness/tests                 # proves the invariant checker catches injected corruption
```

| Script | Pass criterion (exit code 0) |
|---|---|
| `seed.py` | 5 warehouses, 200 stores, 50 SKUs, 10 zones, 1,370 units of which 1,200 sellable, written in one transaction. Refuses a non-empty database without `--reset` |
| `allocation_bench.py` | Optimal split rate strictly below greedy; every plan feasible; every `optimal` plan equal to an independent brute-force optimum; preview changed no stock |
| `load.py` | Always 0. Prints counts of 201 / 402 / 202 / 409 / other / transport errors, and latency |
| `check_invariants.py` | 18 checks: conservation and safety floor per (SKU, node), holds = reserved, shipments = sold, one order per reservation and key, money = provider ledger; with `--settled N`, nothing held or mid-saga |
| `replay.py` | 500 replays byte-identical and flagged `Idempotent-Replayed`; no change to orders, stock or the ledger |
| `chaos.py` | Settles within 6 minutes of the kill, reserved = 0, every invariant holds; restarts the killed replica afterwards |
| `harness/tests` | 9 tests: each kind of injected corruption is detected (scratch databases) |

Additional scripts (not Definition-of-Done items):

| Script | Purpose |
|---|---|
| `graceful_shutdown.py` | 7 scenarios: graceful stop of app1 during delayed payments, lease takeover while a handler is still running, a 30-request burst, and handover of a recovery lease. Each scenario checks for one decision per order and matching money. **Stops and restarts app1, app2 and the payment mock**; do not run it alongside other scripts |
| `hot_sku_bench.py` | Throughput of reservations on one hot (SKU, node) row; uses its own throwaway SKU |

Targets can be overridden with `HARNESS_BASE_URL`, `HARNESS_DATABASE_URL` and `HARNESS_PAYMENTS_URL`.

## 11. Results and evidence

- Each harness run writes a JSON report to `harness/out/`, which is git-ignored and overwritten on every run.
- Curated copies of the runs that `docs/TEST_RESULTS.md` cites are kept in `docs/evidence/`, for example
  `phase10_chaos.json`, `phase10_replay.json`, `phase10_allocation_bench.json` and
  `phase10_graceful_shutdown.json`.
- `docs/TEST_RESULTS.md` starts with a consolidated summary: what passed, what was measured, what was skipped
  and why, and what was **not** tested.

Headline results (2026-11-28, Windows 11 laptop, Docker Desktop):

| Definition of Done item | Result |
|---|---|
| 5,000 concurrent checkouts, 50 SKUs, ~1,200 units: conservation per SKU and node | **Pass**: sold 1,200, never more; 0 transport errors |
| No node below safety stock; no allocation without stock | **Pass** |
| 500 random idempotency replays | **Pass**: 500/500 byte-identical, no new orders, ledger unchanged |
| Replica killed mid-run; reserved = 0 within 6 minutes | **Pass**: settled 290 s after the kill (driven by the 5-minute TTL of abandoned carts) |
| Split-shipment rate vs the printed greedy baseline | **Pass**: 13.2 % vs 75.8 %; 500/500 plans brute-force verified |

## 12. Operational notes

- **Logs** are JSON, one object per line. Each line carries `replica`, `pid`, `event`, and the relevant
  `order_id` / `reservation_id`. To follow one order across replicas: `docker compose logs app1 app2 | grep <order_id>`.
  Every response's `X-Request-Id` also appears in nginx's access line (`rid=`) and in the app's log lines.
  State-transition events are written only after their transaction commits. Card tokens and owner tokens are
  never logged.
- **Health:** `GET /healthz` reports, per worker process, database reachability, schema version and
  connection-pool figures (size, idle, waiting, total wait, timeouts, connections lost).
- **Graceful stop** (`docker compose stop`, SIGTERM):
  1. uvicorn stops accepting connections and lets in-flight requests finish (up to 10 s).
  2. The process cancels its background workers.
  3. It releases the order leases it owns, so another replica resumes those orders at once.
  4. It closes its connections.

  Docker allows 20 s (`stop_grace_period`).
- **Crash** (`SIGKILL`): no lease is released. Another replica process takes over the crashed replica's orders
  when their 10 s lease expires, and abandoned holds return when their 5-minute TTL ends. Requests in flight
  on the killed replica get a 502 from nginx. Retrying with the same key is safe.
- **Payment provider down:** checkouts return `202 PAYMENT_UNKNOWN` and the stock stays held. After 60 s
  unresolved, orders are voided and their stock released; the void is retried until the provider returns.

## 13. Known limitations

| Limitation | Effect | Notes |
|---|---|---|
| **Hot SKU:** one (SKU, node) row is locked by one transaction at a time | About 140 holds/s on a single hot row on the dev laptop (`harness/hot_sku_bench.py`) | Moving stock updates to the end of each transaction measured 137 → 141 holds/s, which is within noise, so hot-SKU handling (Level 3) is **not** claimed |
| PostgreSQL is a single instance | If it is down, the API answers 503 and the workers back off; nothing is half-applied | HA is out of scope |
| Allocation is fixed at reservation time | Checkout ships exactly the held units and does not re-plan | This is what makes allocation unable to fail after payment |
| Exact search only up to 4 shipments and 100,000 steps | Harder carts get a `min_shipments` or `heuristic` plan, labelled as such | 2 of 2,700 benchmark orders were not proven optimal; both said so |
| Payment status is reconciled by polling | Unknown payments are queried every second; voided after 60 s | The mock has no webhooks |
| Graceful shutdown beyond uvicorn's 10 s timeout is **not tested live** | A request still running after 10 s is cancelled (not awaited) | Safety comes from status compare-and-set; the case could not be produced without fault injection |
| A stale recovery worker may repeat a provider **query or void** | One extra idempotent call | It never sends a charge |
| `SIGKILL` releases no lease | Recovery waits for the lease to expire (≤ 10 s) | Covered by `chaos.py` and the crash tests |
| pytest leaves payment-mock records behind | `check_invariants.py` reports "charge without order" until reseeded | Run `seed.py --reset` before checking invariants |
| Development-only defaults | DB credentials `inventory`/`inventory`; **no authentication** anywhere, payment mock included; `/docs` enabled | Not production-hardened; ports other than 8080 are bound to 127.0.0.1 |
| Some settings are not wired into compose | `IDEMPOTENCY_*`, `ALLOC_*`, `RESERVE_MAX_ATTEMPTS`, worker batch and cadence settings, DB timeouts use code defaults | See [Configuration](#6-configuration) |
| No cancel-reservation endpoint, no restock, no idempotency-key cleanup job | Holds return after the TTL; `initial` is fixed; the keys table grows | Not required by the problem |

## 14. What I would do next with another week

1. **Hot-SKU throughput with a measured gain:** split a hot (SKU, node) row into N bucket rows, each
   conditionally decremented, with `available` reported as their sum. Benchmark the change with
   `harness/hot_sku_bench.py` against today's ~140 holds/s, and extend the invariant checker to the buckets.
2. **Group commit for hot rows:** batch concurrent single-row holds in one replica into one transaction, so that
   one lock acquisition and one WAL flush serve many requests.
3. **PostgreSQL high availability:** a streaming replica with failover, and a chaos test that kills the
   primary.
4. **Operations:**
   - an idempotency-key cleanup job (24 h retention);
   - metrics (holds/s, saga lag, age of unknown payments) and alerts on old `VOIDING` orders;
   - wire every setting through compose;
   - authentication in front of the API.
5. **Allocation:** re-plan at checkout when current stock allows a better plan, and use real coordinates or
   carrier cost instead of the zone distance table.

## 15. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `ports are not available … bind` | A host port is taken (often a local Postgres). Set `POSTGRES_HOST_PORT` / `LB_HOST_PORT` in `.env` |
| `error during connect … dockerDesktopLinuxEngine` | Docker Desktop is not running. Start it and wait until it reports "running" |
| A replica stays `unhealthy` | `curl localhost:8001/healthz` shows the reason: `db: unreachable`, or `schema_behind_code` (run `docker compose up -d migrate`) |
| `migrate` exits 1, "modified after it was applied" | An applied migration file was edited. Revert it and put the change in a new numbered file |
| A replica killed with `docker kill` does not come back | Expected: Docker treats a kill as a manual stop. Run `docker compose start app1` |
| `docker compose run --rm tests` runs old tests | The `tests` image is behind a profile: use `docker compose run --rm --build tests` |
| `seed.py` refuses to run | The database already has data: add `--reset` (destructive) |
| `check_invariants.py` fails on "money: no charge without a matching order" after a pytest run | Leftover test payments in the mock's ledger: `python harness/seed.py --reset`, then rerun the harness |
| Containers flip to `unhealthy` while `/healthz` answers instantly | The host CPU is saturated (on the dev machine: OneDrive syncing a virtualenv inside the project). Keep virtualenvs out of synced folders |

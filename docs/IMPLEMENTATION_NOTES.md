# Implementation notes

A running log, written during the build. One entry per phase: what was built, what deviated from
`DESIGN.md` and why, and anything surprising. Design changes are made in `DESIGN.md` first (see its §13).

The phase entries are chronological. A later phase can supersede an earlier note, and where that happened the
earlier note says so ("Resolved in …"). The summary below describes the **final** implementation and points to
the phase that explains each part.

## Final implementation at a glance

| Topic | How it works in the final code | Where explained |
|---|---|---|
| **Allocation** | `allocator.py`, pure functions. Builds a capped coverage vector per node, applies K-dominance pruning (K = 4), then exact branch-and-bound by increasing shipment count with distance, per-line and total-coverage bounds, under a 100,000-step budget. Quality labels `optimal` / `min_shipments` / `heuristic`; deterministic tie-break on sorted `(km, node_id)`. `allocate_greedy` is the printed baseline; `explain()` gives "why this node". Runs in a worker thread | Phase 3; Final additions |
| **Inventory correctness** | One `stock` row per (SKU, node) with `CHECK` constraints: conservation, non-negative, safety floor. A hold is a conditional `UPDATE … WHERE available - q >= safety_stock` under READ COMMITTED, applied in `(sku, node_id)` order as the **last** statements of the transaction. Zero rows matched → the whole transaction rolls back → re-plan (≤ 5 attempts) | Phase 4; Final additions |
| **Reservation expiry** | `sweeper.py` in every process, every 1 s. Takes `FOR UPDATE SKIP LOCKED` batches of lapsed `HELD` rows, marks them `EXPIRED`, and returns stock summed per (SKU, node). Checkout's own guard (`expires_at > now()`) makes correctness independent of sweep timing | Phase 4 |
| **Idempotency** | `idempotency.py`. The key is claimed first (`owner_token` + lease); the response is stored in the effect's own transaction, verbatim (`text`); only decisive outcomes are stored; a takeover is allowed only while no order is linked; a duplicate waits up to 10 s, then gets `409 REQUEST_IN_PROGRESS` | Phase 5, Phase 7 |
| **Payment uncertainty** | `payments.py` maps every non-decisive answer (timeout, 5xx, 409, a `VOIDED` charge reply) to UNKNOWN. The order goes to `PAYMENT_UNKNOWN` with stock held. Recovery queries, then confirms, declines, or moves to `VOIDING` (stock released) → void (refund or tombstone) → `PAYMENT_FAILED`; after 60 s unresolved → `VOIDING` | Phase 6, Phase 7 |
| **Checkout saga and crash recovery** | `checkout.py` and `saga_worker.py`. Each step is one transaction and a status compare-and-set under the order row lock. Saga state and the lease live on the order row; every process's recovery worker claims expired leases with `SKIP LOCKED`; the worker never charges | Phase 7 |
| **Read endpoints** | `read_api.py`. One `REPEATABLE READ, READ ONLY` snapshot per response; current state, never a stored response; secrets never exposed. Also preview and explain (read-only) | Phase 8; Final additions |
| **Assessment harness** | `harness/`, independent of the app: HTTP for actions, its own SQL for checks. Seed, load, replay, 18-check invariant checker, chaos, allocation benchmark, hot-SKU benchmark, graceful-shutdown scenarios, checker self-tests | Phase 9; Final additions |
| **Database resource management** | psycopg async pool per worker process (2–10 connections, `check_connection` after a Postgres restart, 5 s acquisition timeout → 503). A statement timeout of 10 s. `run_tx` retries deadlocks and serialization failures with jitter. No transaction spans an HTTP call | Phase 2, Phase 10 |
| **Logging and errors** | `logs.py`: JSON lines with `replica`, `pid`, `event`, ids; `request_id` from nginx; transition events emitted only after commit. `errors.py`: one `{"error": CODE}` contract (`VALIDATION_ERROR`, `DATABASE_UNAVAILABLE` / `DATABASE_CONFLICT` 503, `INTEGRITY_VIOLATION` / `INTERNAL_ERROR` 500), and the same classification in background loops | Phase 10 |
| **Graceful shutdown and lease handover** | uvicorn drains requests (≤ 10 s), then the lifespan cancels the workers and calls `release_own_leases` for this process's own lease-owner names; Docker allows 20 s. Lease-owner names are unique per process lifetime. Stale processes are fenced by status compare-and-set, not by the lease | Phase 10; Final additions |
| **Performance and operational configuration** | 2 uvicorn workers per replica × pool 10 (measured). nginx keep-alive shorter than uvicorn's. Explicit image tags so `up --build` recreates changed containers. Validated configuration (unsafe combinations refuse to start). Per-process pool figures on `/healthz` | Phase 9, Phase 10 |

## Phase 0 — Setup (2026-11-27)
- Git repository initialised on `main`; `.gitattributes` forces LF so scripts work inside Linux containers.
- Problem-statement PDFs are git-ignored (the rules forbid sharing them).
- Project kept in its current folder; app code is copied into images at build time and Postgres data
  lives in a Docker-managed volume, so OneDrive syncing does not touch container data.

## Phase 1 — Design
- See `DESIGN.md`. Review corrections are listed in `DESIGN.md` §13.

## Phase 2 — Infrastructure skeleton (2026-11-27)

### What was built
- `docker-compose.yml`: postgres, migrate (one-shot), app1, app2, nginx, payment-mock, tests (profile).
- `app/inventory/`: `config.py` (validated settings), `db.py` (pool + `run_tx`), `migrate.py` (runner),
  `health.py` (`GET /healthz`), `main.py` (app factory).
- `app/inventory/migrations/001_initial_schema.sql`: every table, constraint and index from DESIGN §5.
- `harness/payment_mock/`: running service with `/healthz`; the provider contract arrives in Phase 6.
- `nginx/`: load balancer image.
- Tests: 14 unit, 16 integration (see `TEST_RESULTS.md`).

### Decisions and alternatives

| Decision | Alternatives considered | Why this one |
|---|---|---|
| **Migrations in a one-shot `migrate` service**; replicas depend on `service_completed_successfully` | (a) Postgres `docker-entrypoint-initdb.d`: runs only on an empty volume, so it cannot apply later changes. (b) Each replica migrates at startup under an advisory lock: works, but every replica gains schema-changing power, and a failed migration shows up as crash-looping replicas | One process changes the schema, no replica ever serves on a half-built schema, and a failure is visible as one failed container |
| **Versioned SQL files + `schema_migrations` with SHA-256 checksums + advisory lock** | Alembic; a single `CREATE TABLE IF NOT EXISTS` file | Alembic is a heavy dependency for raw-SQL code. `IF NOT EXISTS` silently ignores changed definitions. Checksums turn "someone edited an applied migration" into a loud error; the lock makes concurrent runs safe (tested with 4 threads) |
| **Raw SQL with psycopg 3, no ORM** | SQLAlchemy | The locking SQL (conditional updates, `SKIP LOCKED`) must be visible and defensible line by line |
| **Async pool, autocommit connections, transactions only via `run_tx`** | Sync driver with a thread pool; implicit transactions | One explicit place where transactions begin; nothing can leave a transaction open by accident; deadlock retry lives in one function |
| **Pool `check=check_connection`** | No check (the default) | Found during verification: after a Postgres restart, each replica returned 503 a few times while the pool discarded dead connections one at a time. With the check, the first request after a restart succeeds |
| **`application_name` = replica id** | — | `pg_stat_activity` proves both replicas are connected to the same database (asserted in a test) |
| **`statement_timeout` 10 s** | none | A stuck statement can never hold row locks indefinitely |
| **`/healthz` checks database + schema version, not the payment provider** | Liveness-only health; including the provider | A replica is only in rotation when it can really serve. A provider outage is a handled business state (DESIGN §4.3); failing health on it would take both replicas down together |
| **`X-Replica-Id` header on every response** | Only in the health body | Every future test can tell which replica served a request |
| **nginx config baked into an image (`nginx -t` at build)** | Bind mount | No dependence on host paths (Windows/OneDrive); config errors fail the build, not the deploy |
| **nginx `resolve` on upstream servers + Docker DNS resolver** | Static upstream | Verified: after `docker kill` + restart of a replica, nginx routes to it again without a reload |
| **`proxy_next_upstream error timeout`** | Also retry on 502/503 | nginx never re-sends a POST that reached a replica, so failover cannot duplicate a checkout; only undelivered requests fail over |
| **app1, app2, migrate build the same target without sharing an image tag** | One shared `image:` tag | Found during verification: parallel builds exporting the same tag fail ("already exists"). Separate names, shared layer cache |
| **Postgres published on 127.0.0.1:55432** | 5432 / 5433 | Found during verification: this machine already runs two local Postgres servers on 5432 and 5433 |
| **Ports other than nginx bound to 127.0.0.1** | All interfaces | Only the load balancer is meant to be reachable from outside the machine |
| **Development-only default credentials in compose, overridable via `.env`** | Requiring a `.env` | `docker compose up` works on a fresh clone with no setup step. The database is local, throwaway and bound to localhost; no real secret exists |
| **Containers run as a non-root user; uvicorn is PID 1 (exec form)** | — | Basic hygiene; SIGTERM reaches uvicorn directly for graceful shutdown |
| **Business configuration (TTL, timeouts) not added yet** | Add all DESIGN §10 settings now | No unused configuration; each phase adds the settings it uses |

### Observed behaviour worth knowing
- `docker kill` (SIGKILL) of a replica is treated by Docker as a manual stop: `restart: unless-stopped` does
  **not** restart it. Recovery in later phases must not rely on the killed replica coming back; the other
  replica's saga worker handles it (DESIGN H4). Restart manually with `docker compose start app1`.
- During a Postgres restart, `/healthz` returns 503 (`db: unreachable`) and the replicas stay up; they
  recover without being restarted.
- On Windows, `localhost` resolves to `::1` first and a refused connection costs ~2 s. Test defaults use
  `127.0.0.1` (the local suite went from 112 s to 13 s).
- Windows PowerShell 5.1 `Set-Content -Encoding utf8` writes a BOM; avoid it for source files.

## Phase 3 — Allocation engine (2026-11-27)

### What was built
- `app/inventory/allocator.py`: pure functions `allocate` (optimised) and `allocate_greedy` (baseline).
  Inputs: `{sku: qty}`, `StockLevel(sku, node_id, available, safety_stock)` rows, `{node_id: km}`, and
  `SearchLimits(max_shipments=4, budget=100_000)`. Output: `Plan` (shipments, total km, quality label,
  proven shipment lower bound, search stats) or `Unfillable` (per-SKU shortfall). Malformed input raises
  `InvalidAllocationInput`.
- `app/tests/unit/allocation_oracle.py`: independent brute-force optimum and plan validator.
- `app/tests/unit/test_allocator.py` (42 tests) and `test_allocator_properties.py` (4 Hypothesis
  properties, 600 examples each).
- `app/benchmarks/allocator_bench.py`: deterministic speed/quality benchmark (not in the runtime image).
- `hypothesis==6.122.3` added to `requirements-dev.txt`. No infrastructure changes, except that the test
  image sets `HYPOTHESIS_PROFILE=ci` (no on-disk example database in the read-only `/app`).

### How I validated the Phase 1 design before coding
I re-derived the K-dominance argument and found it could be made **stronger**: with the tie-break defined
as the sorted `(km, node_id)` list, swapping a pruned node for an earlier dominator gives a *strictly*
better key, so the optimum *including the tie-break* never contains a pruned node. The Phase 1 text had
claimed only "an optimal set survives" and listed "tie-breaks apply among survivors" as a limit; that limit
no longer exists. This is what lets the property test demand exact equality with brute force.

### Decisions and alternatives

| Decision | Alternatives considered | Why |
|---|---|---|
| **Exact search by increasing shipment count** | Greedy set cover (ln L approximation); ILP solver (PuLP/OR-Tools); DP over remaining demand | Shipments dominate the objective, so proving "no k−1 set works" then optimising km within k is the natural shape. ILP is exact but a heavy dependency with unbounded, hard-to-explain run time. DP's state space is ∏(q_i+1) per node and has no clean place for the distance tie-break |
| **K-dominance pruning before search** | Top-N nearest candidates per line (the guide's suggestion) | Top-N is a heuristic: a far node holding the whole cart (the PDF's W2) can be cut. Dominance pruning is provably safe and has a size bound |
| **Branch-and-bound inside each level** | Plain `itertools.combinations` | Measured: 8-line scarce carts needed it. Sorting candidates by km makes the distance bound a prefix-sum lookup |
| **Total-coverage bound added after measuring** | Per-line bound only | Per-line bound is weak when each node holds 1–2 of 8 lines. Adding the total bound cut flash-sale 8-line p50 from 49 ms to 13 ms and p95 from 293 ms to 96 ms; budget hits from 39 to 2 of 300 |
| **Step budget, not a time limit** | Wall-clock time limit | A time limit makes the answer depend on machine load, which breaks "same cart → same plan" |
| **Three quality labels + proven lower bound** | One `optimal: bool` | "Optimal shipment count, distance unproven" is a real, useful state; a boolean would either over- or under-claim |
| **Greedy set cover as fallback** | Reusing the nearest-node baseline | Set cover is much better at few shipments, which is the primary objective |
| **Allocator computes sellable from `available` and `safety_stock` itself** | Caller passes sellable numbers | Safety-stock behaviour is then unit-testable in one place |
| **`Unfillable` result instead of an exception** | `raise OutOfStock` | Out of stock is an expected business outcome (→ 409), not an error; malformed input still raises |
| **Nearest-first quantity fill** | Balanced split; fill from the largest stock | Any fill is equally good for the objective (shipments and km depend only on the node set); nearest-first is deterministic and easy to explain |

### Test methodology
- **Independent oracle:** enumerates every subset of every node, computes sellable from first principles,
  applies the objective literally. It shares no code with the allocator (no capping, pruning or B&B).
- **Properties:** (1) equals the brute-force optimum, including tie-break, for every K from 1 to 4, and is
  honestly labelled when the optimum needs more than K; (2) never worse than greedy; (3) input order never
  changes the plan; (4) any budget gives a valid plan whose label and lower bound are truthful.
- **Every plan in every test** goes through the independent validator: exact quantities, never above
  sellable stock, no empty or duplicate shipments, km reported correctly.
- **Mutation check** (one-off, script not committed): three deliberate bugs were injected — pruning with one
  dominator, a broken tie-break, and ignoring safety stock. The brute-force property caught all three.

### Notes for Phase 4
- Call `allocate` off the event loop (`asyncio.to_thread`): worst case is ~350 ms of CPU at the default
  budget.
- Lock and update stock rows in `Plan.picks()` order, which is already sorted by `(sku, node_id)`.
- The API must merge duplicate SKU lines before calling the allocator (the input is a mapping).

## Phase 4 — Reservations and expiry sweeper (2026-11-27)

### What was built
- `inventory/reservations.py`: `reserve()` (reference check → snapshot → allocate in a worker thread →
  apply in one transaction → re-plan on conflict), `apply_plan()`, `release_stock()` (shared with checkout
  compensation in Phase 7), outcome types `Reserved / OutOfStock / Contended`.
- `inventory/sweeper.py`: `sweep_expired()` (one batch, one transaction) and `run_sweeper()` (the loop each
  replica runs from its lifespan).
- `inventory/reservations_api.py`: `POST /reservations` and its request/response contract.
- `main.py`: router, sweeper task (started and cancelled with the app), uniform `VALIDATION_ERROR` body.
- `config.py`: `RESERVATION_TTL_SECONDS`, `RESERVE_MAX_ATTEMPTS`, `SWEEP_INTERVAL_SECONDS`,
  `SWEEP_BATCH_SIZE`, `ALLOC_MAX_SHIPMENTS`, `ALLOC_BUDGET` (defaults from DESIGN §10).
- No schema change: migration 001 already had everything (partial index for the sweeper included).

### Decisions and alternatives

| Decision | Alternatives considered | Why |
|---|---|---|
| **Optimistic: plan on an unlocked snapshot, then conditional decrements; re-plan on conflict** | Lock every row of the cart's SKUs (`SELECT … FOR UPDATE`) and plan under the lock | Locking all ~200 rows of a SKU while the allocator runs (up to hundreds of ms) would turn every SKU into a mutex. Optimistic holds row locks only for a few UPDATEs, and correctness comes from the WHERE clause, not from the snapshot |
| **Conditional `UPDATE … WHERE available - qty >= safety_stock` per pick, in `(sku, node_id)` order** | `SERIALIZABLE`; version columns | Fails only when stock really ran out, never on unrelated concurrent writes; sorted order means two reservations can never deadlock each other |
| **Allocator in `asyncio.to_thread`** | Call inline | It is CPU-bound (up to ~350 ms); inline would stall every other request on the replica |
| **Retry up to 5 times, then `409 STOCK_CONTENDED` (Retry-After: 1)** | Retry forever; report `OUT_OF_STOCK` | Bounded latency; and the client learns the truth: stock exists, try again. `OUT_OF_STOCK` is returned only when a fresh snapshot proves the cart cannot be filled |
| **Unknown SKU / zone → 422 before allocating** | Treat as out of stock | They are client errors; reporting "out of stock" for a typo would be misleading |
| **Nodes without a distance to the zone are not candidates** (snapshot joins `node_distances`) | Error on missing distance | A node that does not deliver to the zone simply cannot fill that order |
| **Sweeper: CTE `FOR UPDATE SKIP LOCKED` → `HELD → EXPIRED` → release, in one transaction** | Advisory-lock leader election; a dedicated worker container; lazy expiry on read | Every replica sweeps, no leader to lose; disjoint batches; a crash rolls back the whole batch; "released at most once" falls out of the status CAS |
| **Release sums quantities per row and locks rows in sorted order first** | Plain `UPDATE … FROM reservation_lines` | `UPDATE … FROM` applies only one joined row per target row (would lose units); sorted locking avoids deadlocks with reservations |
| **Sweeper drains full batches immediately, backs off exponentially (max 30 s) on errors** | Fixed interval | Expiry catches up quickly after a burst; a database outage cannot crash or spin the loop |
| **`expires_at` set by the database (`now() + ttl`)** | App clock | Replicas cannot disagree about expiry (A7) |
| **No `GET /reservations/{id}`** (added in Phase 8) | Add it now for convenience | Read endpoints are Phase 8; tests read the database directly |

### Infrastructure changes made in this phase (and why)
- **Dockerfile restructured into `deps → runtime` and `deps → test`.** The test stage used to build on the
  runtime stage, so every code change re-ran the dev-dependency `pip install`; two builds failed on PyPI
  network blips. Now code changes never trigger a pip install. `PIP_DEFAULT_TIMEOUT=60`, `PIP_RETRIES=10`.
- **Compose health-check timeout 3 s → 5 s.** Investigated "unhealthy" replicas that answered `/healthz`
  instantly: the host was at 100% CPU because **OneDrive was syncing the 3,279-file `app/.venv`**
  (84% of a core continuously), so Docker's health-check `exec` took 5–12 s. Fixed at the cause (the venv
  now lives outside OneDrive, in `%USERPROFILE%\.venvs\aptos-p1`) and made checks tolerant of brief host load.
- **Compose `x-app-env` anchor**: the replicas share one environment block (plus `REPLICA_ID`).

### Phase 5+ dependencies noted (not implemented in Phase 4; all delivered in Phases 5 and 7)
- `POST /reservations` does not yet take an `Idempotency-Key` (Phase 5 wraps it).
- `release_stock()` is ready for checkout compensation (Phase 7); checkout's `HELD → CHECKING_OUT` guard on
  `expires_at > now()` (Phase 7) is what makes the sweeper/checkout race safe; the sweeper already touches only
  `HELD` rows.

## Phase 5 — Idempotency (2026-11-27)

### What was built
- `inventory/idempotency.py`: `fingerprint`, `begin` (claim / replay / wait / take over), `complete_in_tx`,
  `complete`, `release`; exceptions `KeyReused`, `StillInProgress`, `LostOwnership`.
- `inventory/reservations_api.py`: `process_reservation()` (idempotent processing, independent of HTTP so
  tests drive the same code path) and the route, which now requires `Idempotency-Key`.
- `inventory/reservations.py`: `reserve(..., on_hold=)` hook that runs inside the reservation's transaction
  (used to store the response atomically with the hold). No other change to Phase 4 logic.
- Migration `002_idempotency_response_text.sql`; settings `IDEMPOTENCY_LEASE_SECONDS` (30),
  `IDEMPOTENCY_WAIT_SECONDS` (10).

### How it works (summary of DESIGN §6.3 / §7.3)

| Situation | Behaviour |
|---|---|
| New key | `INSERT … ON CONFLICT DO NOTHING` claims it (`IN_PROGRESS`, random `owner_token`, lease 30 s) |
| Success | Stock hold **and** `DONE` + response body commit in one transaction (guarded by `owner_token`) |
| `OUT_OF_STOCK`, `UNKNOWN_SKU/ZONE` | No side effect; response stored with a guarded single-statement update |
| `STOCK_CONTENDED`, DB error, exception | Claim **released** (deleted) so a retry runs again; nothing stored |
| Same key, `DONE` | Stored status + body returned byte for byte, `Idempotent-Replayed: true` |
| Same key, different fingerprint | `422 IDEMPOTENCY_KEY_REUSED` |
| Same key, `IN_PROGRESS`, lease valid | Poll every 50 ms up to 10 s, then `409 REQUEST_IN_PROGRESS` + `Retry-After: 1` |
| Same key, `IN_PROGRESS`, lease expired | Take over by CAS on (observed `owner_token`, expired lease); exactly one caller wins |
| Owner outlives its lease and is taken over | Its guarded write matches 0 rows → `LostOwnership` → its hold rolls back → it returns the new owner's stored result |
| Invalid request (422 VALIDATION_ERROR) or missing/malformed key (400) | Rejected before any claim; the key stays unused |

Why a stale `IN_PROGRESS` key is safe to take over: the effect and the `DONE` marker commit together, so
`IN_PROGRESS` proves nothing was committed. The same reasoning does **not** hold for checkout (an order is
created before the payment call); Phase 7 links `order_id` to the key and `begin()` already refuses to take
over a key with a linked order.

### Decisions and alternatives

| Decision | Alternatives considered | Why |
|---|---|---|
| **Claim row first, own transaction; effect + response in one later transaction** | (a) Insert the key inside the business transaction and let the unique index block duplicates; (b) Redis `SET NX` lock; (c) unique constraint on a client key column in `reservations` | (a) fails for non-success outcomes (no row survives a rollback, so a duplicate re-executes and may get a *different* answer) and cannot work for checkout, whose work spans an HTTP call. (b) adds a second store that can disagree with Postgres. (c) only dedupes successes and cannot replay a stored response |
| **Fingerprint = SHA-256 of validated, normalised request** | Hash raw body bytes | Raw bytes make `{"a":1,"b":2}` and `{"b":2,"a":1}` (or a split line) "different requests" though the API treats them identically, so legitimate retries from a different client library would be rejected |
| **Store only decisive outcomes; release on transient ones** | Store everything (first response is permanent) | Storing `STOCK_CONTENDED` / 503 would make "retry" the permanent answer for that key |
| **Store `OUT_OF_STOCK`** | Release it too, so a later retry might succeed | It is a definitive answer about that request; a client that wants a new attempt uses a new key. Keeps "same key → same answer" |
| **Lost owner defers to the new owner** | Return its own (unstored) result | Two callers with one key could otherwise see different answers |
| **`response_body` as text (migration 002)** | Keep `jsonb`, compare semantically | `jsonb` reorders object keys; the requirement is that a replay returns the original result. Measured: replays are byte-identical across replicas |
| **Lease 30 s, wait 10 s** | Shorter lease | The lease must exceed the longest legitimate request (allocator up to ~0.35 s × 5 attempts + DB); a shorter lease risks taking over a live owner (still safe — guarded writes — but wasteful) |
| **No key retention job** | Delete `DONE` keys after 24 h in the sweeper | Not needed for the assessment's scale; noted as a limit (DESIGN §11) |

### Test-suite changes (and why)
- Phase 4 API tests now send an `Idempotency-Key` (required since this phase).
- **Time-based tests wait on database time, not a fixed sleep.** One Phase 4 expiry test failed once in the
  full suite (passed 5/5 in isolation): it slept 1.2 s against a 1 s TTL, but the sweeper decides by the
  database's wall clock, which under heavy host load can lag the test's monotonic clock. Product behaviour
  was correct; the test margin was not. `World.wait_until_all_due()` now polls the database.
- **Reservation-service and idempotency tests use the shared database** (prefixed data) instead of a fresh
  database per test. Measured `CREATE DATABASE` at 1–3 s on Docker Desktop (fsync), with a 35 s outlier under
  load; only the sweeper tests need a private database (exact sweep counts).

## Phase 6 — Payment mock: charge, query, void (2026-11-27)

### What was built (all in `harness/payment_mock/`, outside the application)
- `outcomes.py`: pure decision function for a new charge (forced test tokens, or deterministic by ref).
- `app.py`: the provider API, its persistence, startup (creates its own database), error handling.
- Compose: the mock gets `PAYMENT_DATABASE_URL` and rate/delay settings and waits for Postgres; the tests
  service gets `PAYMENT_URL` and `TEST_PAYMENTS_DATABASE_URL`.
- No application code or migration changed. The app is not wired to the mock yet (Phase 7).

### API contract

| Request | Response |
|---|---|
| `POST /charges {payment_ref (1–128), amount_minor (int > 0), card_token (1–64)}` | `200` record + `replayed` (true if the ref already existed). New outcome `CHARGED` or `DECLINED`. `409 PAYMENT_REF_CONFLICT` if the ref exists with a different amount or card. `504` after the delay for a request "lost before processing". `422 VALIDATION_ERROR`. `503 PAYMENT_STORE_UNAVAILABLE` (outcome unknown → query) |
| `GET /charges/{ref}` | `200` persisted record, or `404 {"status":"NOT_FOUND"}` |
| `POST /charges/{ref}/void` | `200` final record: `VOIDED` (refunded, or tombstone with `captured:false`), or `DECLINED` unchanged. Idempotent |
| `GET /charges?ref_prefix=` | `{count, held_minor, payments[]}`, ledger for the invariant checker |
| `GET /healthz` | `200` / `503` (checks its database) |

Record fields: `payment_ref, status, amount_minor, captured, refunded, created_at, updated_at`.

Test tokens: `tok_ok` (approve), `tok_decline`, `tok_timeout_charged` (recorded as charged, response delayed),
`tok_timeout_notcharged` (nothing recorded, delayed 504). Any other token: 15% decline, 5% timeout (split
evenly between the two timeout kinds), decided by a hash of the `payment_ref`.

### State model

```
(no row) --charge: approve--> CHARGED (captured) --void--> VOIDED (captured, refunded)
(no row) --charge: decline--> DECLINED                     void: no-op
(no row) --void-------------> VOIDED tombstone (never captured, no amount)
VOIDED   --charge-----------> VOIDED (refused: replay, no money moves)
```
CHECK constraints make incoherent money states unstorable: `CHARGED` ⇒ captured ∧ ¬refunded; `DECLINED` ⇒
¬captured; `VOIDED` ⇒ captured = refunded; amount is NULL exactly for tombstones.

### Decisions and alternatives

| Decision | Alternatives considered | Why |
|---|---|---|
| **Persist in a separate `payments` database on the existing Postgres** | In-memory dict; SQLite file on a volume; a second Postgres container; tables inside the app's database | In-memory loses state on restart (forbidden). SQLite would serialise writes and make DB-outage behaviour hard to demonstrate. A second Postgres adds a container for no benefit. Sharing the app's database would blur the boundary between "our system" and "the provider" |
| **Charge = `INSERT … ON CONFLICT DO NOTHING`, then read the winner** | Check-then-insert; advisory lock per ref | One atomic statement decides the single winner, so 30 concurrent duplicates produce one payment (tested) |
| **Void = one atomic upsert covering "no row", `CHARGED`, `DECLINED`, `VOIDED`** | Read the state then branch | Read-then-write would let a charge slip in between and survive a void. With the upsert, a charge/void race ends with no money held in either order (40 races tested) |
| **Outcome is a deterministic function of the ref** (SHA-256 buckets) | `random.random()` per request | A retry or concurrent duplicate can never "roll again"; harness runs are reproducible; a "lost" request stays lost on retry, so only a void (tombstone) resolves it — exactly what the saga must handle |
| **Commit, then delay** (timeout-charged) | Delay inside the transaction | The provider-charged-but-response-lost case must be visible to a query immediately (tested at 0.5 s into a 5 s delay) and must not hold a row lock while sleeping |
| **Lost-before-processing records nothing** | Record a `PENDING` row | Models a request that never reached the provider: a query must say `NOT_FOUND`, and only a void makes "not charged" final (DESIGN H2) |
| **Same ref, different amount/card → 409, never a second charge** | Treat as a new charge; silently replay | A ref is one payment; reusing it for different money is a client bug that must be visible |
| **Void of `DECLINED` = no-op** | Move it to `VOIDED` | No money moved; keeping `DECLINED` preserves what actually happened for the ledger |
| **Mock creates its own database at startup** (with retry) | Use the app's migration runner | The mock is a separate system with one table; coupling it to the app's migrations would mix the two |

### Notes for Phase 7 (not implemented)
- The app has no payment client yet; it will call `http://payment-mock:8000` (reachability from `app1` verified)
  with a 2 s timeout, so `tok_timeout_*` (5 s delay) always produces an "unknown" for the saga.
- A charge response is a snapshot: the saga must resolve "unknown" with `GET /charges/{ref}`, and must treat a
  `503` from the mock like a timeout.
- `404 NOT_FOUND` after a timeout is not "not charged"; the saga must void (tombstone) before releasing stock.

## Phase 7 — Checkout saga and crash recovery (2026-11-27)

### What was built
- `inventory/payments.py`: async client for the mock; maps HTTP to `ChargeResult` (CHARGED / DECLINED /
  UNKNOWN), `QueryResult` (CHARGED / DECLINED / VOIDED / NOT_FOUND / UNREACHABLE), `VoidResult`. A timeout,
  connection error, 5xx, 504 or an unexpected status on **charge** is always UNKNOWN.
- `inventory/checkout.py`: the saga steps (`start_checkout`, `mark_paid`, `confirm`, `decline`, `mark_unknown`,
  `mark_unknown_after_crash`, `begin_voiding`, `finish_void`) and the handler flow `process_checkout`.
- `inventory/saga_worker.py`: `claim_due` (lease + `SKIP LOCKED`), `recover` (one order), `recover_once`,
  `run_saga_worker` (loop in every replica).
- `inventory/checkout_api.py`: `POST /checkout` (existing reservation or inline zone+lines).
- `inventory/idempotency.py`: `link_order` (owner-guarded) and `complete_for_order` (worker; only if no answer
  stored yet). No change to existing behaviour.
- Migration `003_idempotency_order_index.sql`; `httpx` moved to runtime requirements; settings `PAYMENT_URL`,
  `PAYMENT_TIMEOUT_SECONDS`, `SAGA_LEASE_SECONDS`, `UNKNOWN_DEADLINE_SECONDS`, `SAGA_INTERVAL_SECONDS`,
  `SAGA_BATCH_SIZE`, `FAULT_INJECTION` (test-only).

### Lifecycle (DESIGN §6.2) and who moves what

| Step | Transaction | Actor |
|---|---|---|
| reservation `HELD → CHECKING_OUT` (only if `expires_at > now()`) + order `PAYMENT_PENDING` (payment_ref = order_id, lease 10 s) + key linked to order | one | handler (inline: inside the reservation's own transaction) |
| charge | none (HTTP, 2 s timeout) | handler only — the worker never charges |
| CHARGED → `PAID`; then `PAID → CONFIRMED` + reservation `CONSUMED` + reserved→sold + shipments + response | two | handler, or worker after a crash |
| DECLINED → `PAYMENT_DECLINED` + reservation `RELEASED` + stock released + response | one | handler, or worker (query said DECLINED) |
| unknown → `PAYMENT_UNKNOWN` (lease handed to the worker) + 202 | one | handler |
| `PAYMENT_PENDING` with expired lease → `PAYMENT_UNKNOWN` | one | worker (handler died; charge may or may not have been sent) |
| query NOT_FOUND / VOIDED, or unreachable past 60 s → `VOIDING` + stock released + 402 stored | one | worker |
| void acknowledged → `PAYMENT_FAILED` | one | worker |

Every step locks the order row and checks its status first (`_transition`), then touches the reservation, then
stock rows in `(sku, node_id)` order — the global lock order. A step whose expected status no longer holds raises
`Superseded` and changes nothing.

### Decisions and alternatives

| Decision | Alternatives considered | Why |
|---|---|---|
| **Orchestrated saga with persisted state on the order row + leases + one recovery worker per replica** | Choreography over a message broker; a separate workflow engine (Temporal); outbox + consumer | All state already lives in one Postgres; a broker or engine adds infrastructure and a second source of truth. `SKIP LOCKED` + leases give exactly-one-active-owner per order without a leader |
| **The worker never sends a charge; it only queries, voids and confirms** | Worker re-sends the charge (provider deduplicates) | Keeps recovery one-directional and the money flow auditable: only a live request can take money. A handler that died before charging leads to a safe failure (void + release), not a surprise charge minutes later |
| **NOT_FOUND → void first, then fail** | Treat NOT_FOUND as "not charged" | The charge may still be in flight. The tombstone makes a late charge a no-op (tested: a delayed charge after the void is refused) |
| **Stock released at `VOIDING`, before the void is acknowledged** | Hold stock until the void succeeds | A provider outage would otherwise lock flash-sale stock indefinitely (the original complaint). If a charge did land, the void refunds it; money is eventually exact |
| **PAID as its own step before CONFIRMED** | Record payment and confirm in one transaction | Makes "charged but allocation not done" an explicit, recoverable state (the problem's crash example) and keeps the confirm step pure roll-forward |
| **First response a client received is permanent (incl. 202); worker stores the final answer only if none was stored** | Worker overwrites with the final outcome | "A replay returns the original result" — the DoD compares replays with original responses. Current state is for the read endpoint (Phase 8) |
| **Duplicate of a key whose order is still active → `409 REQUEST_IN_PROGRESS`, nothing stored** | Store a 202 (Phase 1 plan) | A client that never received any answer would otherwise be stuck with "unknown" forever |
| **Fault injection via `X-Fault`, only when `FAULT_INJECTION=1`** | Kill containers from tests; mock-only crash tests | Lets tests SIGKILL a real process at an exact saga step; the header is ignored in every compose service |

### Known issue found (not fixed in this phase; **resolved in Phase 10**, issue #1)
- **`docker compose up --build` did not recreate the exited `migrate` container after its image changed**, so
  migration 003 was not applied on the first `up` (Compose kept the old one-shot container). The Phase 2 health
  gate caught it: both replicas reported `schema_behind_code` and stayed unhealthy; a second `up` recreated
  `migrate` and applied 003. A fresh clone is unaffected (no old container). Hardening (Phase 10) should make
  this deterministic, e.g. `docker compose up --build --force-recreate migrate` in the run instructions or a
  migration step that does not rely on container recreation.

## Phase 8 — Read endpoints (2026-11-27)

### What was built
- `inventory/read_api.py`: `GET /stock/{sku}`, `GET /reservations/{id}`, `GET /orders/{id}`,
  `POST /allocations/preview`; query functions `fetch_stock`, `fetch_reservation`, `fetch_order` (usable
  in-process by tests).
- `inventory/db.py`: `read_snapshot()` — one `REPEATABLE READ, READ ONLY` transaction per response.
- No migration: every lookup is served by an existing primary key or index (`stock` PK leads with `sku`;
  `reservation_lines` PK leads with `reservation_id`; `orders.reservation_id` UNIQUE; `shipments` UNIQUE
  `(order_id, node_id)`; `order_events (order_id, event_id)`). Each endpoint is 2–3 indexed queries.

### Scope decision
DESIGN §10 lists exactly these four. No list/search endpoints: nothing in the problem statement needs them,
and the harness checks invariants in SQL. The preview is included because it is the documented read-only way
to compare optimal and greedy plans on the same stock (§8.6) and to answer "why this node".

### Field meanings
- **Stock**: `initial` (baseline), `available` (not held, not sold — includes safety stock), `reserved` (held by
  HELD/CHECKING_OUT reservations), `sold` (in confirmed shipments), `safety_stock`, `sellable =
  max(0, available − safety_stock)` (what a new online reservation can take), `on_hand = available + reserved`
  (physically present). Always `available + reserved + sold = initial`.
- **Reservation**: `status` is the persisted lifecycle; `checkoutable = status = HELD AND expires_at > now()`.
  `HELD` with `checkoutable: false` means the hold has lapsed and the sweeper will release it within ~1 s.
  `lines` = requested quantities; `allocation` = which node holds each unit (with km); `order` = linked order
  and its current status, or null.
- **Order**: `status`; `final` (CONFIRMED / PAYMENT_DECLINED / PAYMENT_FAILED); `payment.state` derived from the
  status (`pending`, `unknown`, `charged`, `declined`, `voiding`, `voided`); `shipments` (only for CONFIRMED);
  `history` = every transition with the replica/component that made it (shows recovery-completed orders).

### Decisions and alternatives

| Decision | Alternatives considered | Why |
|---|---|---|
| **One `REPEATABLE READ, READ ONLY` transaction per response** | Separate autocommit queries; one big SQL statement building JSON | Separate queries can tear (reservation CONSUMED but order still PAID — they change in one transaction; tested: never torn). One giant JSON-building statement is consistent too but hard to read and maintain. READ ONLY makes accidental writes a database error (tested) |
| **No caching** | Cache stock per SKU | Stock changes on every reservation; any cache would need invalidation across two replicas and would break "current state". Each read is a few indexed lookups |
| **Current state from tables, never from stored responses** | Return the idempotency record's body | The stored body is the *original* answer by design (a replayed reservation says HELD even after expiry; a checkout says 202 even after recovery confirmed it) |
| **Report lapsed-but-unswept holds as `HELD` + `checkoutable: false`** | Pretend they are `EXPIRED` | Truthful to the persisted state; the flag tells the client what matters (checkout will refuse it) |
| **`payment.state` from the order status, not by calling the provider** | Query the mock on every read | A read must not depend on, or load, an external system; the recovery worker keeps the two in agreement (money-consistency checks in Phase 7) |
| **Never expose** card tokens, owner tokens, lease owner/expiry, attempt counters | — | Not needed by a client; tested by scanning 80 responses |
| **`history.by` shows the actor (`app1/checkout`, `app2/recovery`)** | Hide it | Lets an operator see that recovery finished an order (requested: "orders completed by a recovery worker") |

### Infrastructure issue (extends the Phase 7 note; **resolved in Phase 10**, issue #1)
`docker compose up --build -d --wait` built new images but **did not recreate any container** (replicas
included) on the first run of this phase; the new routes returned 404 until a second `docker compose up -d`
recreated everything. Reliable sequence used from here on: `docker compose build` then `docker compose up -d
--wait`. To be addressed in Phase 10.

## Phase 9 — Assessment harness (2026-11-27)

### What was built (`harness/`, separate from the application; Python 3.13; Windows and Linux)
| File | Role |
|---|---|
| `common.py` | URLs from env (`HARNESS_BASE_URL`, `HARNESS_DATABASE_URL`, `HARNESS_PAYMENTS_URL`), output dir, quiet-wait |
| `seed.py` | Reproducible dataset; `--reset` (explicit, destructive) truncates business tables and the payment ledger; all inserts in one transaction |
| `load.py` | 5,000 inline checkouts, ≤ 200 concurrent, through nginx, `tok_random`; `results.jsonl` + summary |
| `replay.py` | 500 random recorded requests with their keys; byte comparison; DB footprint before/after |
| `check_invariants.py` | 14 SQL checks + 4 money checks against the provider ledger, in one read-only snapshot; `--settled N` |
| `chaos.py` | Abandoned carts + load + `docker compose kill -s SIGKILL <replica>` + settle (≤ 6 min) + invariants |
| `allocation_bench.py` | Optimal vs greedy via `POST /allocations/preview`; independent feasibility check and brute-force optimum |
| `tests/test_check_invariants.py` | Proves the checker catches each kind of corruption (scratch databases) |

### Decisions

| Decision | Alternatives | Why |
|---|---|---|
| **Independent of the app code**: HTTP through nginx for actions, own SQL for verification | Import `inventory.*` helpers | A checker that reuses the code under test can share its bugs. The allocation oracle and plan validation are written from scratch over the raw stock table |
| **Seed straight into the database, one transaction, `--reset` required on non-empty data** | Seed API | DESIGN A15 (no seed API, so "every write takes an Idempotency-Key" stays literally true); one transaction leaves no half-seeded state |
| **Dataset on a 2-D map; ~70 % of sellable units in warehouses, the rest on 36 stores with safety stock** | Uniform random stock | Makes stock scarce and allocation meaningful: the nearest node per line is often a different store while one farther warehouse holds the whole cart |
| **Inline checkouts in the load** (`{zone, lines, card_token}`) | Reserve then check out | One request per shopper, exactly the "5,000 concurrent checkouts" of the DoD; the reservation path is still exercised (inline checkout reserves first) and by `chaos.py`'s abandoned carts |
| **Replay samples only requests that received a stored answer** | Replay any record | Transport errors, 5xx from nginx and the unstored 409s (`STOCK_CONTENDED`, `REQUEST_IN_PROGRESS`) are not answers the app promised to repeat; they are reported separately |
| **Replay waits for quiet, then compares a DB footprint** (orders, reservations, keys, sold/reserved/available, provider records and money) | Count orders only | Proves the replay moved nothing anywhere, including money |
| **Checker in one `REPEATABLE READ, READ ONLY` snapshot** | Independent queries | Cross-table checks must not see a saga step half-way |
| **Chaos kills with `docker compose kill -s SIGKILL`** | `kill -9` inside the container | SIGKILL to PID 1 from inside its own namespace is ignored; compose finds the container by service name |
| **Allocation set: half random carts, half carts one warehouse can fill alone** | Random only | The second half is the PDF's trap; random alone understates how often greedy splits |

### Application changes made in this phase
- **uvicorn `--timeout-keep-alive 75` (app Dockerfile) and `keepalive_timeout 60s` in the nginx upstream.** Found
  by the first load run: one 502 caused by nginx reusing an idle upstream connection that uvicorn (default 5 s
  keep-alive) was closing. The proxy must close idle connections before the server does. No other change.

### Notes
- The phase brief arrived truncated after "6. Independent invariant checker"; the remaining scope (checker,
  chaos, allocation comparison, docs) follows the build guide's Phase 9.
- Performance (p95 ≈ 8–10 s at 200 in flight) is analysed in TEST_RESULTS Phase 9 and left for Phase 10.

## Phase 10 — Engineering hardening (2026-11-28)

Every change below was driven by a reproduced failure or a measurement; numbers are in TEST_RESULTS Phase 10.

### Issues, root causes, changes

| # | Issue | Root cause (evidence) | Change |
|---|---|---|---|
| 1 | `docker compose up --build -d --wait` built new images but kept old containers (Phases 7–9) | Reproduced twice from a consistent state: new image `3716…` tagged, container kept `0ae8…`, no "Recreate". Engine uses the containerd image store; for services with `build:` and no `image:`, Compose v2.38 compared the container against the image it resolved *before* building | Explicit, distinct `image:` tags for `app1`, `app2`, `migrate` (`p1-inventory-<svc>:local`). Verified: two consecutive code-change + `up --build` cycles recreated every container with the newly built image; fresh `down -v` + `up --build` applies 001–003 |
| 2 | p50 ≈ 2 s / p95 ≈ 8–10 s under 200 concurrent (Phase 9) | Two bottlenecks, measured separately: (a) **the load generator**: one Python process with 200 httpx connections; nginx measured p50 27 ms while the client reported 1.2 s; (b) **one uvicorn process per replica**: with a capable client the event loop was CPU-saturated and 10,883 of 10,950 connection checkouts queued (avg 261 ms each) | `WEB_CONCURRENCY=2` per replica, pool 10 per process; harness `load.py --processes 4` (same 5,000 requests, same 200 total concurrency) |
| 3 | `CheckViolation` and other DB errors surfaced as FastAPI's plain-text 500 | No handler for `IntegrityError` / unexpected exceptions; deadlocks after retries also became 500 | `errors.py`: one JSON contract with request id; integrity violations logged at ERROR with SQLSTATE, constraint, table; workers classify their failures the same way |
| 4 | Logs were free text; no correlation id; uvicorn access log duplicated nginx's | — | `logs.py`: JSON lines; `request_id` from nginx's `X-Request-Id` (echoed back); `order_id` on every order event; transition events emitted only after commit (`run_tx` buffers); `--no-access-log` |
| 5 | Hard-coded pool/connect timeouts; nothing stopped unsafe timing combinations | — | `DB_POOL_TIMEOUT_SECONDS`, `DB_CONNECT_TIMEOUT_SECONDS`, `LOG_FORMAT`; cross-field validation (saga lease and idempotency lease must exceed the payment timeout) |
| 6 | A stopping replica's in-flight orders waited out their 10 s lease | — | On graceful shutdown each process releases the leases it owns (`release_own_leases`) |
| 7 | With several processes per container, all shared one lease-owner name | Actor was `app1/recovery` for every process | Actor is now per process: `app1:<pid>/recovery` (extended later the same day to `app1:<pid>-<random>/recovery`, see Final additions) |
| 8 | No visibility into connection-pool pressure | — | `/healthz` includes per-process pool figures (size, idle, waiting now, total wait, timeouts, connections lost) |

### Decisions and alternatives

| Decision | Alternatives | Why |
|---|---|---|
| **2 workers × pool 10 per replica** (default) | 1 × 20 (Phase 9); 2 × 20; 4 × 10 | Measured (in-network, 4 generators): 1×20 app p50 1,035 ms / p95 2,524 ms; 2×10 57 / 1,667; 2×20 59 / 2,282 (bigger pool did not help); 4×10 47 / 1,446. 2→4 adds little; 2 keeps the connection budget (40) far below `max_connections` and is safe on a reviewer's smaller machine. `WEB_CONCURRENCY=4` stays a documented override |
| **Explicit `image:` tags** | Document a two-step `build` + `up`; `--force-recreate` | Fixes the cause instead of asking every reviewer to remember a workaround; `--force-recreate` would also restart Postgres on every deploy |
| **Keep the pool's `check_connection`** | Drop it (one round trip less per checkout) | It is what makes the first request after a Postgres restart succeed (re-verified: 3 dead connections replaced, 0 timeouts, next checkout 201). Not the bottleneck once workers > 1 |
| **Keep nginx from re-sending POSTs** (`proxy_next_upstream error timeout`, no `non_idempotent`) | Add `non_idempotent` (safe in principle, every write has an Idempotency-Key) | Brief: never retry a POST blindly. A 502 tells the client to retry with the same key, which is the documented contract; verified for all 94 interrupted requests of the chaos run |
| **Transition logs only after commit** | Log inside the transaction | A deadlock retry or a superseded step would otherwise appear in the logs as if it had happened |
| **No metrics stack (Prometheus etc.)** | Add one | Out of scope for the assessment; structured logs + `/healthz` pool figures answer the operational questions asked |

### Security review (no change needed unless stated)
- Card tokens: stored in `orders` (needed to charge), never returned by any endpoint (Phase 8), never logged (verified: 0 of 167 log lines; integration test renders every record and scans it).
- Owner tokens, lease fields, credentials: never logged or returned. Error bodies carry a code and a request id only; tracebacks stay in the log (tested).
- Ports: only nginx (8080) listens on all interfaces; Postgres, replicas and the payment mock are bound to 127.0.0.1.
- Development-only by design: default database credentials in compose (overridable via `.env`); the payment mock has no authentication; `/docs` (OpenAPI) is enabled; `FAULT_INJECTION` is never set in compose and logs a WARNING when enabled.
- Containers run as a non-root user; dependencies pinned.

### Remaining limitations
- uvicorn's supervisor process prints two plain-text startup lines before the JSON-configured workers start.
- A `SIGKILL`ed replica drops the requests in flight on it (92 in the Phase 10 chaos run, up from 1 in Phase 9 because the faster server now has ~100 requests genuinely in flight per replica instead of queued in the client). Clients get a 502 and must retry with the same key; verified safe.
- On Windows/Docker Desktop, client-observed latency at 160 req/s is still ~8× nginx's own figure (port forwarding from host into the VM). Measured in-network, server-side p50 is 47–107 ms.
## Final additions after the Phase 10 report (2026-11-28)

Requested by the final audit and reviews. Each change was verified (TEST_RESULTS, "Final consolidated
results" and Phase 10).

### Level 3: allocation explanation API ("why this node")
- `allocator.explain()` returns `NodeVerdict`s for the chosen nodes and up to 8 of the nearest other candidates:
  what the node can supply (safety stock excluded), the best plan that uses it (`1 + rest.shipments`,
  `km + rest.km`, where `rest` is the optimal plan for the remaining demand without that node), and a reason.
- `POST /allocations/explain` in `read_api.py`. It is read-only, takes no idempotency key, and validates like
  preview.
- Tests: `unit/test_allocator_explain.py` (6 tests, including a Hypothesis property test that checks every
  verdict against an independent brute-force search) and 2 API tests in `integration/test_read_api.py`.
- Alternative considered: report only the search statistics (the Phase 1 fallback in DESIGN §12.3). Rejected
  because statistics do not answer "why not W1". A verdict backed by a real optimal alternative does.

### Hot-SKU attempt: stock rows updated last ("lock last")
- `reservations.reserve()` now inserts the reservation, stores the idempotency response, and runs the
  conditional decrements **last** (`insert_reservation` + `take_stock`).
- `checkout.confirm / decline / begin_voiding` likewise move the stock update after the shipments and the
  stored response.
- `release_stock` locks with `FOR NO KEY UPDATE`, which does not conflict with the `FOR KEY SHARE` that the
  reservation-line foreign key takes.
- The lock order is unchanged: orders → reservations → stock.
- Measured with the new `harness/hot_sku_bench.py` (1,500 single-unit holds of one SKU whose stock is on one
  row, 200 in flight):
  - before: median **137.2** holds/s (132.1 / 137.2 / 137.7);
  - after: **141.2** (141.2 / 142.8 / 132.8).

  The difference is inside the run-to-run spread, so **no gain is claimed**. The probe showed the remaining
  cost is commit and WAL flush time while the row lock is held, which only sharding or batching would remove
  (README, "another week").
- The change was kept: it is correct, does no harm, and 281 tests plus the full harness pass with it. One test
  was adjusted, because it patched the old `apply_plan` call site.

### Graceful shutdown and lease handover: verification and two fixes
Verified with the new `harness/graceful_shutdown.py`: 7 live scenarios, all passing (TEST_RESULTS Phase 10).
- **Fix: lease-owner names unique per process lifetime.** `process_actor()` returns
  `<replica>:<pid>-<6 hex>/<component>`. A restarted container reuses PIDs (always 8 and 9 here), so the PID
  alone let a new process carry the same owner name as the dead one it replaced. The random part is created
  once per PID, so the checkout and recovery actors of one process share it.
- **Fix: `stop_grace_period: 20s`** for `app1` / `app2`. Docker's default 10 s equalled uvicorn's
  `--timeout-graceful-shutdown 10`. A request using its full 10 s would therefore have been SIGKILLed before
  the lifespan shutdown released the process's leases. That would not break correctness, but the hand-off
  would be lost.
- **Confirmed by reading the code (no change):**
  - Stale processes are fenced by the status compare-and-set in `_transition` (row lock plus expected status),
    not by the lease.
  - Idempotency writes are fenced by `owner_token`.
  - `release_own_leases` can only expire the calling process's own leases.
  - uvicorn 0.32.1 drains requests **before** the lifespan shutdown. After its timeout it cancels the
    remaining requests but does not await them.

### Remaining limitations (added to Phase 10's list)
- Graceful shutdown of a request that runs longer than uvicorn's 10 s timeout is **not tested live**. With a 2 s
  payment timeout no handler runs that long without fault injection. If one did, it would be cancelled without
  being awaited, and the status compare-and-set keeps the overlap safe.
- A stale recovery worker may repeat a provider **query or void**. Both are idempotent, and the worker never
  sends a charge.
- A `SIGKILL` releases no lease; recovery waits for the 10 s lease to expire.
- The integration tests leave payment records in the mock's ledger. `check_invariants.py` then reports "charge
  without a matching order" until `seed.py --reset` (the documented harness flow reseeds first).
- `docker-compose.yml` passes only part of the configuration through (README section 6 lists which). The rest
  uses code defaults unless the compose file is edited.

## Phase 11 — Documentation and submission preparation (2026-11-28)
- **README rewritten for a reviewer who has never seen the project:** problem and solution, capabilities,
  requirements, architecture, layout, configuration (split into what `.env` can change and what it cannot),
  setup, migrations, API tour, tests, harness, evidence, operations, limitations, next steps,
  troubleshooting.
- **`docs/API.md` (new):** every endpoint, checked against the route code, with example responses captured
  from the running stack.
- **`DESIGN.md`:** status line changed to "final, as built". The passages that still described the Phase 1
  plan (void/release order, worker transitions, reserve step order, key retention, allocator thread) were
  corrected. Added a checkout sequence diagram, the graceful-stop failure mode and scenarios #21–#23, and
  replaced §10 with a pointer to `API.md`. Every change is logged in DESIGN §13.
- **`TEST_RESULTS.md`:** a consolidated summary of what passed, what was skipped and why, what was measured,
  and what was not tested.
- **One harness fix, no application change:** `harness/graceful_shutdown.py` had no argument parser, so
  `--help` ran the scenarios, which stop and restart containers. Found while verifying the documented commands.
  It now parses its arguments (no options), so `--help` only prints usage.
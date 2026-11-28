# Test and harness results

Every entry below was actually executed. Raw outputs of harness runs are stored in `docs/evidence/`:
`final_*` files are from the final code (2026-11-28), and `phase9_*` / `phase10_*` files are from those phases.

The consolidated summary comes first. After it, each phase records its own tests, verifications and the
issues they found, in order. Test counts in a phase section are those of that phase (30 → 281).

## Final consolidated results (2026-11-28)

The state of the final code: everything after the Phase 10 fixes, the explanation API, the lock-last change and
the graceful-shutdown fixes. Environment: Windows 11 laptop, Docker Desktop 28.3.2 (WSL 2), Compose v2.38.2,
`postgres:16-alpine`, `python:3.13-slim`, `nginx:1.28-alpine`. Host Python 3.13 for the harness.

### A. Automated tests (pytest)
| Run | Result | Notes |
|---|---|---|
| `docker compose run --rm --build tests` (Linux test container, against the live stack) | **281 passed**, 0 skipped, 0 failed (150 s) | 115 unit + 166 integration. Last run after the final code change (lease-owner names) |
| Harness checker self-tests: `python -m pytest harness/tests` | **9 passed** | Each kind of injected corruption is detected, on scratch databases |
| **Skipped intentionally on Windows hosts** | 3 tests in `integration/test_checkout_crash.py` | `skipif(sys.platform == "win32")`: they start an extra app process and SIGKILL it at a saga step, which needs Linux. They **ran and passed** in the container run above |

Suites and what they target (test counts per file):

| Area | Files (tests) |
|---|---|
| Allocation | `unit/test_allocator.py` (42), `test_allocator_properties.py` (4, Hypothesis vs brute force), `test_allocator_explain.py` (6) |
| Request identity, configuration, errors, logs, migrations, retries | `unit/test_request_identity.py` (14), `test_checkout_request.py` (12), `test_config.py` (15), `test_errors.py` (9), `test_logs.py` (5), `test_migration_files.py` (4), `test_run_tx.py` (4) |
| Reservations and concurrency (last-unit races across replicas, stale plans, contention) | `integration/test_reservation_service.py` (14), `test_reservation_api.py` (20) |
| Expiry (sweeper, expiry racing checkout, aggregation trap) | `integration/test_expiry.py` (8) |
| Idempotency (parallel duplicates, takeover, lost ownership, replay after expiry) | `integration/test_idempotency.py` (15), `test_idempotency_api.py` (7) |
| Payment mock contract | `integration/test_payment_mock.py` (34) |
| Checkout saga (decline, unknown → charged / not charged, deadline, stale workers, a racing slow handler) | `integration/test_checkout_saga.py` (18), `test_checkout_api.py` (7) |
| Real SIGKILL crashes at `after_order_created`, `after_charge`, `after_paid` | `integration/test_checkout_crash.py` (3) |
| Reads, preview, explain, snapshot consistency, no secrets in responses | `integration/test_read_api.py` (15), `test_read_state.py` (7) |
| Infrastructure, migrations, operations (logging, shutdown lease release) | `integration/test_infrastructure.py` (5), `test_migrations.py` (11), `test_operations.py` (2) |

### B. Definition of Done: live harness runs against the Docker stack
Run on 2026-11-28 after the lock-last change. Each `seed.py --reset` is a fresh seed: 1,370 units, of which
1,200 are sellable and 170 are safety stock.

| DoD item | Command | Result | Evidence |
|---|---|---|---|
| 5,000 concurrent checkouts, 50 SKUs, ~1,200 units | `seed.py --reset`, `load.py`, `check_invariants.py --settled 120` | **PASS**: 0 transport errors, 0 other HTTP errors, served app1 2,500 / app2 2,500; client p50 662 ms, p95 1,873 ms. Afterwards: sold **1,200** (every sellable unit, never more), reserved 0, orders CONFIRMED 493 / DECLINED 84 / FAILED 12; all 18 invariant checks pass | Printed output (this run's `invariants.json` was later overwritten); same result in Phase 10: `phase10_invariants_after_chaos_and_retries.json` |
| `sold + reserved + available = initial` per SKU and node; no node below safety stock; no allocation without stock | `check_invariants.py` | **PASS** (above, and after chaos below) | as above |
| 500 random idempotency replays | `replay.py` | **PASS**: 500/500 byte-identical status and body (409 × 433, 201 × 48, 402 × 11, 202 × 8), all flagged `Idempotent-Replayed`; orders, reservations, keys, stock and provider ledger unchanged | `final_replay.json` |
| Kill a replica mid-run; reserved = 0 within 6 minutes; invariants hold | `seed.py --reset`, `chaos.py` | **PASS**: app1 SIGKILLed at 13.9 s; settled **290.0 s** after the kill (driven by the 5-minute TTL of the 60 abandoned carts); reserved 0; every invariant holds. The 91 requests in flight on app1 got nginx 502s plus 1 transport error; safe to retry with the same key (verified in Phase 10) | `final_chaos.json`, `final_load_summary_chaos_run.json` |
| Split-shipment rate at or below (Level 2: strictly below) the **printed** greedy baseline | `seed.py --reset`, `allocation_bench.py` | **PASS**: optimal **13.2 %** vs greedy **75.8 %** (500 orders via the API on the same stock); 500/500 optimal plans equal to an independent brute-force optimum; preview changed no stock | `final_allocation_bench.json` |

The same five items also passed in Phase 9 and Phase 10; see those sections and the `phase9_*` / `phase10_*`
evidence files.

### C. Other live-stack verifications
| Verification | Result | Evidence |
|---|---|---|
| Graceful shutdown and lease handover: 7 scenarios (`harness/graceful_shutdown.py`) | **PASS**, all 7. A stop during a delayed charged / lost payment; a lease taken over while the handler still runs (charged / lost); takeover and stop together; a 30-request burst (13 leases released, 0 connection errors); a recovery lease handed to app2 1.1 s after the stop with 9.1 s of lease left. On a fresh seed afterwards, `check_invariants.py --settled` passed. Three complete passing runs (the third during Phase 11 verification, see the note in section F) | `phase10_graceful_shutdown.json`, `final_graceful_shutdown.json`; Phase 10 section |
| Explanation API on the live stack | **PASS**: 2 integration tests (the problem statement's W1/S7/W2 example, safety stock, errors) | part of the 281 |
| API reference examples | Every example in `docs/API.md` captured from the running stack on 2026-11-28 | `docs/API.md` |
| Operations: Postgres restart, payment mock down, config validation, no secrets in 167 log lines | **PASS** | Phase 10 section |

### D. Performance measurements (not pass/fail; one laptop, Docker Desktop)
| Measurement | Result | Where |
|---|---|---|
| Allocator in-process: normal-stock carts (1–8 lines) and the problem statement's trap pattern | p50 0.2–3.0 ms, p95 ≤ 5.4 ms | Phase 3 |
| Allocator in-process: hardest scenario (flash sale, 8 lines) | p50 13 ms / p95 96 ms / max 348 ms; 2 of 2,700 orders not proven optimal, and labelled as such | Phase 3 |
| Load of 5,000 checkouts at 200 in flight, through nginx from the host | ~160–213 req/s; client p50 0.66–0.81 s / p95 1.6–1.9 s. Server-side in-network p50 47–107 ms; the gap is Docker Desktop port forwarding | Phase 10, and B above |
| Worker sizing (in-network) | 1 × 20 pool: p50 1,035 ms / p95 2,524 ms; 2 × 10: 57 / 1,667 (chosen); 4 × 10: 47 / 1,446 | Phase 10 |
| Hot SKU: 1,500 single-unit holds on one (SKU, node) row, 200 in flight | Baseline median **137.2** holds/s; after lock-last **141.2**: within run-to-run spread (132.8–142.8), so **no gain claimed** | `final_hot_sku_baseline.json`, `final_hot_sku_lock_last.json` |

### E. Not tested (and why)
| Scenario | Why not | Mitigation |
|---|---|---|
| Graceful shutdown when a request outlives uvicorn's 10 s drain timeout | No handler runs that long with a 2 s payment timeout; producing it needs fault injection | Status compare-and-set makes the overlap safe; Docker grace (20 s) exceeds the drain |
| PostgreSQL crash **during** the load, or Postgres failover | A single Postgres instance by design (HA out of scope) | A Postgres restart while idle was tested (Phase 10) |
| Both replicas killed at once during load | Not in the DoD; covered by reasoning (DESIGN §9 #15) | Recovery depends only on Postgres state |
| A fresh clone on a different machine, or Linux/macOS hosts | Only the development machine was available | `docker compose down -v` + `up --build` from an empty volume was verified (Phase 10); the containers are Linux |
| Multi-hour soak, memory growth, idempotency-key table growth | Out of scope for the assessment window | Known limitation (no key clean-up job) |
| Security testing (authentication, fuzzing) | No authentication by design; assessment system | Ports bound to 127.0.0.1 except nginx |

### F. Known caveat when combining pytest and the harness
The integration tests write their own prefixed data and leave payment records in the mock's ledger. Checked on
2026-11-28: right after a pytest run, `check_invariants.py` failed "money: no charge without a matching order"
(1,325 leftover test charges). After `seed.py --reset`, running the scenarios and then checking: all checks
pass. Always reseed before a harness run; the documented flow does.

During Phase 11 verification, `graceful_shutdown.py --help` **ran the scenarios**, because the script had no
argument parser. All 7 passed (`final_graceful_shutdown.json`) and no data was left behind (0 `GS-` rows). The
script now parses its arguments, so `--help` only prints usage (verified: exit 0, no container restarted).
Harness self-tests afterwards: 9 passed.
## Phase 2 — Infrastructure (2026-11-27)

Environment: Windows 11, Docker 28.3.2, Compose v2.38.2, images `postgres:16-alpine` (16.16),
`python:3.13-slim` (3.13.18 in container), `nginx:1.28-alpine`. Host Python 3.13 for local runs.

### Automated tests — 30 passed

| Command | Result |
|---|---|
| `docker compose run --rm tests` | **30 passed** in 6.7 s, no warnings |
| `cd app && .venv\Scripts\python -m pytest` (host, Python 3.13) | **30 passed** in 13.2 s |

| Suite | Tests | What they prove |
|---|---|---|
| `unit/test_config.py` | 6 | Defaults; missing/invalid variables fail fast with the variable's name |
| `unit/test_run_tx.py` | 4 | Deadlock and serialization failures are retried; gives up after N attempts; other errors (e.g. CHECK violation) are never retried |
| `unit/test_migration_files.py` | 4 | Migration numbering has no gaps; bad names, duplicate versions rejected; checksum tracks content |
| `integration/test_migrations.py` | 11 | Fresh DB gets all 12 tables; second run is a no-op; **4 concurrent runs apply each migration exactly once**; editing an applied migration is refused; DB rejects broken conservation (insert and update), safety-stock consumption, negative reserved, two orders for one reservation, and a finished idempotency key without a response |
| `integration/test_infrastructure.py` | 5 | Each replica healthy and identifies itself; both on the same database and schema; nginx reaches both; `pg_stat_activity` shows connections from both `app1` and `app2` |

### Manual verifications

| # | Verification | Command(s) | Observed result |
|---|---|---|---|
| 1 | All containers start | `docker compose up -d --wait` | Exit 0; postgres, app1, app2, nginx, payment-mock `healthy`; migrate `Exited (0)` |
| 2 | Postgres healthy before dependants | compose `depends_on` conditions + migrate log | migrate ran only after postgres healthy; replicas created after migrate exited 0 |
| 3 | Same database for both replicas | `/healthz` on 8001 and 8002 | Both: `database: inventory`, `schema_version: 001` |
| 4–5 | nginx reaches both replicas | 10 × `GET :8080/healthz`, group by `X-Replica-Id` | app1 5, app2 5 |
| 6 | Initialisation is repeatable | `docker compose down` then `up -d --wait` | migrate log: `applied this run: none`; all healthy |
| 7a | Postgres restart | `docker compose restart postgres` | During restart replicas answer 503 (`db: unreachable`), stay up. After the pool-check fix: first 3 health checks per replica after restart all 200, no warnings logged |
| 7b | Replica SIGKILL | `docker kill --signal=KILL p1-inventory-app1-1`, then 10 × `GET :8080/healthz` | 10/10 answered 200 by app2, no errors. app1 `exited (137)`, not auto-restarted (Docker treats kill as manual stop) |
| 7c | Replica returns | `docker compose start app1`, then 20 × `GET :8080/healthz` | app1 healthy in ~6 s; nginx split app1 9 / app2 11 with no reload |
| 8 | Documented commands work | README commands above | As listed in this table |
| 9 | No secrets committed | regex scan for `password/secret/token/api_key` assignments over staged files | Only the documented dev-only default (`inventory`) in `docker-compose.yml` and `.env.example`; `.env` is git-ignored |
| 10 | Logs are diagnosable | `docker compose logs app2` | One line per event, tagged `[app2]`; database outage logged as `health check: database unreachable (OperationalError)` |

### Issues found and fixed during Phase 2
1. Parallel builds sharing one image tag failed (`image ... already exists`) → separate image names per service.
2. Host port 5433 already used by a local Postgres → Postgres published on 55432.
3. After a Postgres restart, first requests failed while dead pooled connections were discarded → pool `check`.
4. pytest cache warning (read-only `/app` in the test image) → cache disabled in the container.
5. Local test run took 112 s (`localhost` → `::1` first on Windows) → defaults use `127.0.0.1`; 13 s.

### Outstanding
- None for Phase 2.

## Phase 3 — Allocation engine (2026-11-27)

### Automated tests — 76 passed (46 new)

| Command | Result |
|---|---|
| `docker compose run --rm --build tests` | **76 passed** in 14.2 s, no warnings |
| `cd app && .venv\Scripts\python -m pytest` (host, Python 3.13) | **76 passed** in 19.5 s |

| Suite | Tests | What they prove |
|---|---|---|
| `unit/test_allocator.py` | 42 | PDF example (W2 alone; greedy uses W1+S7); greedy 3 shipments vs optimal 2; single node; multi-line distributions; fewer shipments beats shorter distance; PDF safety-stock example and boundaries; unfillable with per-SKU shortfalls; line split across nodes with nearest-first fill; equal-km tie-breaks (lexicographic km, then node ID); 1,000 identical runs; input-order independence; zero km; irrelevant nodes need no distance; 11 invalid-input cases; invalid limits; > K shipments labelled `heuristic` with lower bound K+1; tiny budget never claims `optimal`; budget exhausted inside the answer's level gives `min_shipments` with the proven count; pruning statistics |
| `unit/test_allocator_properties.py` | 4 × 600 examples | Equal to an independent brute-force optimum (count, km and node set, i.e. including the tie-break) for K = 1..4, with honest labels beyond K; never worse than greedy; input order irrelevant; any budget gives a valid plan with truthful label and lower bound |

Every plan produced in these tests also passes an independent validator: exact quantities, never above
sellable stock (available − safety), no empty or duplicate shipments, correct km.

### Mutation check (do the tests catch real bugs?)
Three deliberate bugs injected one at a time; the brute-force property test was run against each.

| Injected bug | Caught? | Failure reported |
|---|---|---|
| Prune with 1 dominator instead of K | Yes | Plan differs from brute-force optimum |
| Tie-break broken (later equal-km set overwrites) | Yes | Node set differs from brute-force optimum |
| Safety stock ignored | Yes | "N2 ships 1 x S0 but only 0 sellable" |

### Performance (`cd app && .venv\Scripts\python -m benchmarks.allocator_bench`)
Host: Windows 11 laptop, CPython 3.13, single thread. Network: 5 warehouses + 200 stores, 50 SKUs, 10 zones;
300 orders per row; fixed seeds. Default limits (K = 4, budget 100,000 steps).

| Scenario | Lines | Candidates avg | Pruned avg | Steps avg / max | ms p50 / p95 / max | Quality (opt / min_ship / heur) | Split rate opt vs greedy | Shipments opt vs greedy | km opt vs greedy |
|---|---|---|---|---|---|---|---|---|---|
| normal | 1 | 27 | 22 | 1 / 6 | 0.81 / 1.18 / 1.85 | 300 / 0 / 0 | 0.0% vs 0.0% | 1.00 vs 1.00 | 12 vs 12 |
| normal | 3 | 65 | 43 | 17 / 30 | 1.17 / 1.85 / 2.66 | 300 / 0 / 0 | 0.0% vs 99.7% | 1.00 vs 2.87 | 117 vs 33 |
| normal | 5 | 94 | 56 | 32 / 335 | 1.92 / 3.63 / 10.34 | 300 / 0 / 0 | 0.7% vs 100.0% | 1.01 vs 4.59 | 151 vs 55 |
| normal | 8 | 127 | 64 | 114 / 2345 | 2.98 / 5.44 / 10.64 | 300 / 0 / 0 | 6.7% vs 100.0% | 1.07 vs 6.93 | 176 vs 85 |
| flash_sale | 1 | 16 | 11 | 1 / 6 | 0.53 / 0.88 / 1.39 | 300 / 0 / 0 | 0.0% vs 0.0% | 1.00 vs 1.00 | 16 vs 16 |
| flash_sale | 3 | 45 | 28 | 47 / 201 | 0.83 / 1.16 / 1.85 | 300 / 0 / 0 | 80.7% vs 100.0% | 1.84 vs 2.94 | 107 vs 51 |
| flash_sale | 5 | 68 | 38 | 501 / 5617 | 2.21 / 7.48 / 19.87 | 300 / 0 / 0 | 100.0% vs 100.0% | 2.51 vs 4.78 | 204 vs 88 |
| flash_sale | 8 | 97 | 47 | 6787 / 100000 | 13.19 / 95.78 / 348.29 | 298 / 1 / 1 | 100.0% vs 100.0% | 3.23 vs 7.33 | 294 vs 132 |
| traps (PDF pattern) | 2–5 | 26 | 11 | 10 / 25 | 0.24 / 0.37 / 0.58 | 300 / 0 / 0 | 0.0% vs 98.7% | 1.00 vs 3.27 | 98 vs 29 |

Reading the table:
- Shipments per order are always lower than greedy's; the split-*rate* only cannot drop where scarce stock
  makes a single shipment impossible for every order (flash sale, 5 and 8 lines).
- km is higher than greedy by design: the objective puts fewer shipments first.
- Before the total-coverage bound was added, flash_sale 8 lines measured p50 49.0 ms, p95 293.2 ms, max
  463.4 ms, with 39 of 300 orders hitting the budget (261 / 33 / 6). After: 13.2 / 95.8 / 348.3 ms, 2 of 300.
- 2 of 2,700 orders were not proven optimal; both are labelled as such (1 `min_shipments`, 1 `heuristic`).

### Outstanding
- Allocation vs greedy through the API on the harness set: Phase 9.

## Phase 4 — Reservations and expiry sweeper (2026-11-27)

### Automated tests — 120 passed (44 new)

| Command | Result |
|---|---|
| `docker compose run --rm tests` | **118 passed** in 39.9 s (before the 2 config tests were added) |
| Same three Phase 4 files, repeated 3× in the container (flakiness check) | 42 passed, 42 passed, 42 passed |
| `cd app && %USERPROFILE%\.venvs\aptos-p1\Scripts\python -m pytest` (Windows host) | **118 passed**; then `tests/unit/test_config.py` 8 passed after adding 2 tests → 120 total |
| Final full run: see the end of this section | |

| Suite | Tests | What they prove (real Postgres, no mocks unless stated) |
|---|---|---|
| `integration/test_reservation_service.py` | 14 | Multi-SKU hold lands on exactly the planned rows; expiry = DB time + TTL; line split across nodes; heuristic plans are still reserved (Phase 3 contract); out-of-stock changes nothing; safety stock never reserved (stops exactly at the floor); node not serving the zone unused; unknown SKU/zone rejected; **a conflict on the 2nd pick rolls back the 1st**; stale snapshot is re-planned on fresh data (monkeypatched snapshot); **retry exhaustion → `Contended`, every attempt's writes rolled back** (monkeypatched apply); **40-way last-unit race: exactly 1 winner**; 100 concurrent multi-SKU buyers over 3 nodes never oversell; unreachable DB raises |
| `integration/test_expiry.py` | 8 | Expired hold marked `EXPIRED` and stock returned (PDF: 7/3 → 10/0); unexpired untouched; **60 holds on one row released in one batch** (aggregation trap); batches bounded and drain (10, 10, 5, 0); **8 concurrent sweepers over 200 due holds: counts sum to exactly 200, stock exactly initial**; reservations and sweeps interleaved on the same rows keep every invariant; **sweeper survives a DB outage and resumes**; holds survive an application restart |
| `integration/test_reservation_api.py` | 20 | PDF example via nginx → W2, full response contract, `expires_at` ≈ +5 min; duplicate lines merged; 409 with shortfalls (safety stock respected); 13 invalid requests → 422 with the right code and no state change; malformed JSON → 422; **50-way last-unit race split across app1/app2: exactly one 201, 49 × 409 OUT_OF_STOCK, both replicas served**; 120 requests on 40 units over 4 nodes never oversell; **replica sweepers release an expired hold with no API call** |
| `unit/test_config.py` | +2 | New settings default to DESIGN §10 values and are validated |

The service and expiry tests run on a **fresh, migrated database per test**, so the replicas' background
sweepers cannot interfere with exact counts. The API tests use the shared database with uniquely prefixed data.
`World.assert_invariants()` checks I1–I4, including *reserved = sum of lines of active reservations*.

### Manual verifications on the running stack

| # | Verification | Observed |
|---|---|---|
| 1 | PDF example via `POST :8080/reservations` | 201 from app2; whole cart held at W2 (40 km, `optimal`); stock rows W2 9/1 each, W1/S7 untouched |
| 2 | Expiry with no API call (`expires_at` moved into the past in SQL) | Within ~1 s app2 logged `expired 1 reservation(s)`; W2 back to 10/0 |
| 3 | **`kill -9` of app1 during a 400-request burst** through nginx | 134 × 201, 266 × 409, **0 transport errors** (app2 served 380); invariants held (233 reserved = active lines); after forced expiry the surviving replica alone released all 134 → stock 260/260 |
| 4 | **Postgres restart** while both sweepers run | app2 logged `expiry sweep failed (PoolTimeout …); retrying in 2.0s`; after restart, a past-due hold inserted in SQL was expired by app1 and stock returned (10/0) |
| 5 | Replica restart | `docker compose start app1` → healthy; its sweeper participated immediately (item 4) |

### Issue found and fixed
- **Replicas reported unhealthy after the integration run, while `/healthz` answered instantly.** Cause: host
  CPU at 100%, OneDrive continuously syncing the in-project virtualenv; Docker's health-check `exec` took
  5–12 s against a 3 s timeout. Fix: virtualenv moved outside OneDrive; health-check timeout 5 s. After the
  fix, the full suite plus 3 repeats ran with all services staying healthy.
- Dev-dependency `pip install` re-ran on every code change and twice failed on PyPI blips → Dockerfile split
  into `deps → runtime` / `deps → test`.

### Outstanding
- Idempotency keys on `POST /reservations`: done in Phase 5.

## Phase 5 — Idempotency (2026-11-27)

### Automated tests — 156 passed (36 new)

| Command | Result |
|---|---|
| `docker compose run --rm --build tests pytest -q --durations=5` | **156 passed** in 53.3 s (slowest test 3.6 s) |
| Phase 4 + 5 integration files repeated 2× (`test_idempotency*`, `test_expiry`, `test_reservation_*`) | 64 passed (33.3 s), 64 passed (31.0 s) |
| Earlier run, before the test-suite changes below | 155 passed, **1 failed** (`test_expired_reservation_is_marked_and_its_stock_returned`) — see "Issues" |

| Suite | Tests | What they prove |
|---|---|---|
| `unit/test_request_identity.py` | 14 | Line order and split lines do not change identity; any difference in zone, SKU or quantity does; key format (1–255 printable ASCII) |
| `integration/test_idempotency.py` (real Postgres, in-process, same code path as the route) | 15 | First call then replay: byte-identical body, `Idempotent-Replayed`, one reservation, stock deducted once (also the "client timed out, server finished" case); equivalent request replays, different one → `KeyReused`; different keys independent; `OUT_OF_STOCK` stored and replayed even after restock; `UNKNOWN_SKU` stored; **`STOCK_CONTENDED` not stored, retry with same key succeeds**; **30 simultaneous same-key calls → 1 execution, 29 replays, 1 reservation**; caller arriving mid-flight waits and gets the result; wait budget exceeded → `StillInProgress`; **crashed owner blocks until its lease expires, then a retry takes over**; **stale owner finishing after takeover is rolled back and returns the new owner's result (one reservation, stock deducted once)**; DB error releases the claim; DB error + failed release recovers after the lease; unfinished request survives a restart; replay after expiry returns the original and holds nothing |
| `integration/test_idempotency_api.py` (HTTP, both replicas) | 7 | Missing key → 400, oversized key → 400, nothing reserved; invalid body does not consume the key; replay on the other replica byte-identical; key reuse with a different payload → 422; **40 same-key requests split across app1/app2 → 40 × 201, one body, one execution, one reservation**; 20 different keys at once → 20 reservations; replay after the replicas' sweeper expired the hold returns the original |
| Phase 4 API tests | 20 (updated) | Now send `Idempotency-Key`; all pass unchanged otherwise |

### Manual verifications on the running stack

| # | Verification | Observed |
|---|---|---|
| 1 | Smoke via curl-equivalent: first on app1, replay on app2, different qty, no key, equivalent body (split lines, reordered fields) | 201; 201 replayed (same `reservation_id`); 422; 400; 201 replayed. DB: one reservation, stock 8/2 |
| 2 | Migration 002 on the running stack | `applied migration 002_idempotency_response_text.sql`; replicas report schema 002 |
| 3 | **200 keyed requests sent directly to app1, `kill -9` at 0.3 s, then every key retried via nginx until settled** | Phase 1: 50 in-flight requests cut off, 150 refused. Phase 2: orphaned claims answered `REQUEST_IN_PROGRESS` until their 30 s lease expired, then app2 took over 49 of them (49 "taking over" log lines). Final: **200 × 201, exactly 200 reservations, exactly 200 stored 201 responses, same reservation IDs**, invariants hold |

### Issues found and fixed
1. **Flaky expiry test (Phase 4).** Failed once in a full run, passed 5/5 alone. Cause: test slept 1.2 s on the
   container's monotonic clock against a 1 s TTL that the sweeper evaluates on the database's wall clock;
   under host load the VM clock lagged. Fix: tests wait until reservations are due *by database time*.
   No product change.
2. **Slow and erratic suite (33 s → 95 s → 183 s across repeats).** Cause: `CREATE/DROP DATABASE` per test
   (measured 1–3 s each on Docker Desktop, one 35 s outlier). Fix: only the sweeper tests use a private
   database; the rest use the shared one with prefixed data. Repeats now 31–33 s.

### Outstanding
- Idempotency for `POST /checkout`: Phase 7 (the key layer is ready; it already refuses to take over a key with a
  linked order).

## Phase 6 — Payment mock: charge, query, void (2026-11-27)

### Automated tests — 190 passed (34 new)

| Command | Result |
|---|---|
| `docker compose run --rm --build tests pytest tests/integration/test_payment_mock.py -q` | **34 passed** in 20.5 s |
| `docker compose run --rm tests` (complete suite) | **190 passed** in 62.2 s |

`integration/test_payment_mock.py` — black-box HTTP against the running mock, cross-checked in its `payments`
database:

| Area | Tests | What they prove |
|---|---|---|
| Charge | 14 | Approve → `CHARGED` (captured) in DB; decline → `DECLINED`, no money; 8 invalid payloads → 422, nothing recorded; duplicate → stored record replayed, one row; different amount or card → 409, original untouched; **30 concurrent same-ref charges → 1 payment, 29 replays, identical record** |
| Uncertain outcomes | 5 | **Charge recorded before the delayed response** (client timed out at 0.5 s; DB and query already show `CHARGED`); retry after timeout is an immediate replay (< 2 s), still one row; a patient caller gets the late success (≥ 4.5 s); **lost-before-processing: NOT_FOUND → void tombstones → late charge refused, no money**; void landing while a charge response is still in flight refunds it (the late response is a stale snapshot; a query shows `VOIDED`) |
| Query | 2 | Charged/declined queries return the persisted record, 10 repeats byte-identical; unknown ref → 404 `NOT_FOUND` |
| Void | 5 | Void refunds; 3 repeats return the identical record (no new `updated_at`); void of unknown ref = tombstone, later charges (incl. a timeout token) refused without delay; void of declined is a no-op; **40 concurrent charge/void races → all `VOIDED` with captured = refunded (no money held either way)**; 20 concurrent voids agree |
| Persistence guards, ledger, determinism | 8 | Database rejects 5 incoherent money states (CHECK); ledger counts and `held_minor` correct; **1,500 random-token charges: decline and lost-request rates within tolerance of 15% / 2.5%; re-charging a lost ref stays lost (deterministic, no re-roll)**; health OK |

### Manual verifications on the running stack

| # | Verification | Observed |
|---|---|---|
| 1 | Charge, duplicate, conflicting amount, query, void, charge-after-void, timed-out charge + immediate query, unknown query, tombstone + late charge | 200 CHARGED; 200 replayed; 409; 200 CHARGED; 200 VOIDED refunded; 200 VOIDED replayed; client timeout then query 200 CHARGED; 404; 200 VOIDED (no amount); 200 VOIDED replayed |
| 2 | **Mock restart** (`docker compose restart payment-mock`) | Charge and tombstone recorded before the restart are returned unchanged after it; the tombstone still refuses a late charge |
| 3 | **Database outage** (`docker compose stop postgres`, charge, `start`) | During: charge → `503 PAYMENT_STORE_UNAVAILABLE`, health 503, warning logged. After: query → 404 (nothing half-recorded), retried charge → 200 `CHARGED`, health 200 |
| 4 | App replica → mock connectivity (Phase 7 path) | `app1` reached `http://payment-mock:8000/healthz` → `{"status":"ok"}` |

### Outstanding
- The saga that uses the mock (charge → unknown → query/void): done in Phase 7.

## Phase 7 — Checkout saga and crash recovery (2026-11-27)

### Automated tests — 230 passed (40 new)

| Command | Result |
|---|---|
| `docker compose run --rm --build tests pytest tests/integration/test_checkout_saga.py tests/unit/test_checkout_request.py -q -x` | **30 passed** in 29.2 s |
| `docker compose run --rm --build tests pytest tests/integration/test_checkout_api.py tests/integration/test_checkout_crash.py -q` | **10 passed** in 44.7 s |
| `docker compose run --rm tests` (complete suite) | **230 passed** in 137.9 s |

| Suite | Tests | What they prove |
|---|---|---|
| `unit/test_checkout_request.py` | 12 | Both request modes; 9 invalid shapes rejected; request identity ignores line order, depends on card and target |
| `integration/test_checkout_saga.py` (fresh DB per test, **real payment mock**, in-process) | 18 | **Success**: CONFIRMED, stock 10→8/0/2, reservation CONSUMED, provider CHARGED 3000, events PENDING→PAID→CONFIRMED, key DONE 201. **Decline**: stock back to prior level, reservation RELEASED, no shipments. Unknown / expired / already-consumed reservations refused without an order or charge. Same-key replay = same order. Inline success / out-of-stock / unknown SKU. **Charge succeeded, response lost** → 202, stock held → recovery CONFIRMED, key keeps 202. **Charge lost before processing** → 202 → recovery VOIDING (stock released) → tombstone → PAYMENT_FAILED; a late charge is refused. **Provider down**: stock held before the deadline, released after it (VOIDING), void pending until the provider returns → FAILED. **Handler died** before charge / after charge (CHARGED) / after charge (DECLINED) / after PAID → recovery reaches FAILED / CONFIRMED / DECLINED / CONFIRMED, stores the final answer, the client's retry replays it. **4 concurrent recovery workers** over 15 crashed orders: each order reaches its end state exactly once, no duplicate shipments. **Stale worker** (lease lost, another worker finished) → `superseded`, no second CONFIRMED. **Recovery racing a slow handler**: recovery voids first, the handler's late charge moves no money, the handler returns the stored 402. 20 keys on one reservation → 1 order; 20 copies of one key → 1 order, 1 answer. **Expiry racing checkout** (20 reservations at their TTL): each reservation either has an order or none, never both |
| `integration/test_checkout_api.py` (HTTP, both replicas) | 7 | Checkout on app1, byte-identical replay on app2; missing key 400 / both modes 422; **same key ×30 across replicas → 1 order**; **30 keys on one reservation across replicas → 1 × 201, 29 × 409 RESERVATION_NOT_ACTIVE**; **PDF last-unit race: 40 inline checkouts for 1 unit across replicas → 1 × 201, 39 × 409 OUT_OF_STOCK, sold = 1**; unknown payment resolved by a replica's worker (replay = original 202); lost charge failed by a replica's worker, stock returned |
| `integration/test_checkout_crash.py` (**real SIGKILL**) | 3 | A third app process with `FAULT_INJECTION=1` SIGKILLs itself (exit −9) at `after_order_created` / `after_charge` / `after_paid`; app1/app2 recover the order (FAILED / CONFIRMED / CONFIRMED); the client's retry through nginx returns the stored answer with the same `order_id`; no second order |

Every saga and API test ends with `assert_invariants()` (conservation, safety floor, reserved = active lines,
**sold = shipped units**) and `assert_money_consistent()` (CONFIRMED ⇔ provider holds exactly the order amount;
declined/failed orders hold no money).

### Manual chaos runs on the live stack (300 inline checkouts via nginx, random-outcome card, 2 units each)

| Run | Chaos | First responses | Settled | Result |
|---|---|---|---|---|
| A | `kill -9` app1 at 1 s, `restart payment-mock` at ~2.5 s | 201: 165, 402: 33, 202: 69, 409: 14, **502: 19** (app1 died mid-request) | all orders settled 22 s after start; 0 active | CONFIRMED 173 / DECLINED 36 / FAILED 64; stock 360 = 14 available + 346 sold (= 2 × 173), reserved 0; invariants and money consistent; **275 first answers replayed, 0 differ** |
| B | `restart postgres` at 1 s | 201: 176, 402: 39, 202: 15, 409: 67, **503: 3** | 14 s | CONFIRMED 179 / DECLINED 40 / FAILED 12; stock 358 sold (= 2 × 179), reserved 0; invariants and money consistent; **297 replayed, 0 differ** |

(A first version of run A's script counted the 19 nginx 502s as "answers" and reported 19 mismatches; those
clients never received an application answer, and their retries correctly returned the final stored outcome.
The script was corrected to compare only application answers; the run was repeated from scratch.)

### Issue found
- First `docker compose up --build` of this phase did not recreate the exited `migrate` container, so migration 003
  was not applied; both replicas reported `schema_behind_code` and stayed unhealthy (the health gate worked). A
  second `up` applied it. Recorded for Phase 10 (IMPLEMENTATION_NOTES).

### Not verified (Phase 7)
- A replica killed while *its own recovery worker* is mid-recovery is covered by the stale-worker and
  concurrent-worker tests (in-process) and by run A (app1 was running recovery when killed), not by a dedicated
  deterministic real-process test.

## Phase 8 — Read endpoints (2026-11-27)

### Automated tests — 250 passed (20 new, 3 extended)

| Command | Result |
|---|---|
| `docker compose run --rm tests pytest tests/integration/test_read_state.py tests/integration/test_read_api.py tests/integration/test_checkout_crash.py -q` | **23 passed** in 54.5 s |
| `docker compose run --rm tests` (complete suite) | **250 passed** in 162.0 s |
| Earlier run | 1 failed (`test_reservation_states_as_the_lifecycle_moves`): a test-ordering mistake — it waited for *all* HELD reservations of its zone to expire while also holding a 5-minute one. Reordered; not a product issue |

| Suite | Tests | What they prove |
|---|---|---|
| `integration/test_read_state.py` (fresh DB, in-process; every state produced deterministically) | 7 | Every order status maps to a payment state; **a read snapshot cannot write** (`ReadOnlySqlTransaction`); stock quantities through hold → sale → expired hold `(initial, available, reserved, sold, safety, sellable, on_hand)` = (10,10,0,0,2,8,10) → (10,7,3,0,2,5,10) → (10,7,0,3,2,5,7) → unchanged after release; unknown SKU vs known SKU without stock; reservation states HELD (checkoutable) / HELD lapsed (not checkoutable) / EXPIRED / CHECKING_OUT (order PAYMENT_PENDING) / CONSUMED (order CONFIRMED) / RELEASED (order DECLINED) with multi-node allocation; order states PAYMENT_PENDING / PAID / PAYMENT_UNKNOWN / VOIDING and their settled states after recovery (FAILED / CONFIRMED / CONFIRMED / FAILED), history showing the recovery actor; **reads during 15 concurrent checkouts are never torn** (CONSUMED ⇒ CONFIRMED order; CONFIRMED ⇔ shipments) |
| `integration/test_read_api.py` (HTTP, both replicas) | 13 | Stock through reserve / checkout / expiry with conservation and `sellable` on every read; SKU 404; reservation 404 / 422; **replayed POST shows the original HELD while GET shows EXPIRED**; two-node reservation and its CONFIRMED order; confirmed order with two shipments equals the checkout response and the provider ledger; order 404; **202 answer vs current state after recovery** (PAYMENT_FAILED, history VOIDING → FAILED by `*/recovery`, reservation RELEASED); declined order; **preview: W2 optimal vs W1+S7 greedy on the PDF example with no state change**; preview unfillable / unknown SKU / bad strategy; **80 reads change nothing and leak no card token, owner token, lease or attempts**; reads concurrent with 20 checkouts, 20 reservations and expiry always conserve stock; final orders and stock agree |
| `integration/test_checkout_crash.py` (extended) | 3 | While a SIGKILLed checkout waits for recovery, `GET /orders` shows it in flight (`final: false`); afterwards it shows the final status and that recovery finished it |

### Manual verifications on the running stack

| # | Verification | Observed |
|---|---|---|
| 1 | Every endpoint via HTTP (checkout of 2 SKUs on 2 nodes, then GET order / reservation / stock, preview both strategies, unknown SKU / order, bad UUID) | 200 with the documented bodies; order history `app2/checkout` PENDING → PAID → CONFIRMED; reservation CONSUMED linked to the CONFIRMED order; 404 / 404 / 422 |
| 2 | `GET /stock/DEMO-A` vs `SELECT … FROM stock` | Identical per node (S7: 3/2/0/1, safety 2 → sellable 0; W1: 10/7/0/3 → sellable 7) |
| 3 | **No writes**: `pg_stat_user_tables` insert+update+delete counters of the 8 business tables before/after 300 GETs | 61,823 → 61,823 |
| 4 | Postgres stopped / started | GET → 503 during the outage, 200 after, no restart of the replicas |

### Issue found
- `docker compose up --build -d --wait` built the new images but recreated no containers; the new routes 404'd
  until a second `up`. Workaround used: `docker compose build` then `docker compose up -d --wait`. Recorded for
  Phase 10.
## Phase 9 — Assessment harness (2026-11-27)

All runs: Windows host, harness in `%USERPROFILE%\.venvs\aptos-p1` (Python 3.13), against `docker compose` on
localhost, traffic through nginx `:8080`. Raw JSON reports are in `harness/out/` (git-ignored); the numbers
below are copied from them.

### Harness self-tests
| Command | Result |
|---|---|
| `python -m pytest harness/tests` | **9 passed**: a healthy world passes; each injected corruption is caught by exactly the expected check(s): reserved without a hold; sold without a shipment; shipment on a failed order; CONFIRMED without a charge; wrong charge amount; orphan charge; declined order holding money; unsettled hold (settled mode only) |

### 1. Seed — `python harness/seed.py --reset`
5 warehouses, 200 stores, 50 SKUs, 10 zones, 2,050 distance rows; 216 stock rows on 41 nodes (36 stores);
**1,200 sellable units** (24 per SKU; 850 in warehouses), 170 safety units, 1,370 initial. Without `--reset` on a
non-empty database: refused (exit 2). Two `--reset` runs: identical stock (same MD5 over every stock row).

### 2. Allocation — `python harness/allocation_bench.py` (fresh seed, before any load)
| | random carts | single-node-possible carts |
|---|---|---|
| orders (all fillable) | 250 | 250 |
| split rate optimal / greedy | 26.4 % / 64.8 % | **0.0 % / 86.8 %** |
| avg shipments optimal / greedy | 1.26 / 1.85 | 1.00 / 2.18 |
| avg km optimal / greedy | 468 / 493 | 473 / 572 |
| "optimal" plans verified by brute force | 250 / 250 | 250 / 250 |

Overall **13.2 % vs 75.8 %**; 0 feasibility problems (quantities ≤ sellable, km from the database, exact
lines); stock unchanged by the 1,000 preview calls.

### 3. Load — `python harness/load.py` (5,000 checkouts, concurrency 200)
| Run | confirmed | declined | unknown (202) | out of stock | other HTTP | transport errors | p50 / p95 / max ms | served by |
|---|---|---|---|---|---|---|---|---|
| First run | 484 | 89 | 30 | 4,396 | **1 × 502** | 0 | 1,692 / 7,811 / 23,341 | app1 2,669, app2 2,330 |
| After the keep-alive fix | 465 | 90 | 30 | 4,415 | 0 | 0 | 2,363 / 10,082 / 27,209 | app1 2,500, app2 2,500 |

`check_invariants.py --settled 120` after each run: **all 18 checks PASS**; sold 1,200, reserved 0, available 170
(= safety stock); orders CONFIRMED 480 / DECLINED 90 / FAILED 15 (second run), money consistent with the
provider ledger (total held = sum of confirmed orders).

### 4. Replay — `python harness/replay.py` (second run's results)
5,000 records, 5,000 application answers (none excluded); 500 replayed: **500 identical status and body**, 500
flagged `Idempotent-Replayed`; status mix 409 × 446, 201 × 46, 402 × 7, 202 × 1 (the 202 still replays as 202
after recovery settled that order — first answer is permanent). Footprint before = after: orders 585,
reservations 585, keys 5,000, sold 1,200, reserved 0, provider records 585, provider held 3,403,200.

### 5. Chaos — `python harness/chaos.py` (fresh seed)
60 abandoned carts (never checked out) + 5,000 checkouts; **app1 SIGKILLed at 12.7 s**; load finished at
74.6 s; settled at 302.7 s = **290 s after the kill** (the abandoned holds' 5-minute TTL is the long pole);
reserved 0; all invariants PASS (orders CONFIRMED 481 / DECLINED 96 / FAILED 6). Responses: 473 × 201,
96 × 402, 14 × 202, 4,416 × 409, **1 × 502** = the request in flight on app1 when it died (nginx cannot re-send a
POST that reached the dead replica; the client's retry with the same key gets the recovered outcome).
app2 served 4,838 requests, app1 161 before the kill. app1 restarted afterwards.

### Issue found by the harness and fixed
- **One 502 in the first load run with no replica failure.** nginx error log: `recv() failed (104: Connection
  reset by peer) while reading response header from upstream`; the request's idempotency key was never
  claimed (the request never reached the app). Cause: uvicorn's default keep-alive (5 s) is shorter than
  nginx's upstream keep-alive (60 s), so nginx occasionally reused a connection uvicorn was closing. Fix:
  `uvicorn --timeout-keep-alive 75` and an explicit `keepalive_timeout 60s` in the nginx upstream. The rerun had
  0 non-application responses and an exact 2,500 / 2,500 replica split.

### Performance observation (not a Definition of Done item; recorded for Phase 10)
p50 ≈ 2 s / p95 ≈ 8–10 s at 200 in flight, ~55–80 req/s overall. Sampled during a 2,000-request run: each
replica's single event loop at 25–70 % of a core, Postgres 25–50 %, **no lock waits**, 2 of 41 connections
active, host CPU 54–70 % (it also runs the load generator, VS Code and OneDrive). Little's law fits (200 / ~58
req/s ≈ 3.4 s mean): latency is queueing on two single-process replicas (~15–25 ms of Python CPU per request),
not contention. Candidates: more uvicorn workers per replica, fewer round trips per request (e.g. drop the
per-checkout pool health check), and measuring on a Linux host.
## Phase 10 — Engineering hardening (2026-11-28)

### Automated tests
| Command | Result |
|---|---|
| `docker compose run --rm tests` | **272 passed** (22 new) in 135.9 s; 1 warning (Starlette TestClient deprecation, third-party) |
| `cd app && <venv>\python -m pytest` (Windows host) | **269 passed, 3 skipped** (the SIGKILL crash tests need Linux) |
| `python -m pytest harness/tests` | **9 passed** |
| Earlier runs during the phase | 2 failures, both fixed: (1) my new config rule "reservation TTL must exceed the payment timeout" rejected the existing valid test configuration — the rule was wrong (checkout leaves HELD before charging) and was removed, the existing test unchanged; (2) my new log test ran recovery with the handler's actor — test bug, fixed |

New tests: `unit/test_logs.py` (JSON shape; events written only after commit; rolled-back and failed attempts log nothing), `unit/test_errors.py` (7 failure classes → status/code/level; integrity violations carry SQLSTATE/constraint/table; no internals in the body), `unit/test_config.py` (+6: unsafe combinations rejected, new settings, per-process actor), `integration/test_operations.py` (a checkout and a recovery-completed checkout produce exactly the expected committed transition chain with actors; **no record contains the card token**; shutdown releases only this process's leases and another process resumes the order). `integration/test_expiry.py::test_sweeper_survives_database_outage` now asserts the structured `sweeper.failed` WARNING event instead of the old message text (same behaviour asserted).

### Compose rebuild issue — reproduced, fixed, verified
| Step | Observed |
|---|---|
| Reproduce (old compose, code change + `up --build -d --wait`), twice | New image built and tagged (`0ae8…` → `3716…`), **container not recreated**, no "Recreate" printed, exit 0 |
| Fix: explicit `image:` per built service; then two code-change + `up --build` cycles | Both cycles: `app1` recreated with the newly built image |
| Final check from a running stack | `app1`, `app2`, `migrate` all recreated; running image IDs == freshly built image IDs |
| Fresh environment (`down -v`, `up --build -d --wait`) | All healthy; migrate applied 001, 002, 003 |

### Performance investigation
Server-side figures come from nginx's own log (`rt` = at nginx, `urt` = in the application).

Where the Phase 9 latency came from (same 5,000-checkout workload, fresh seed each run):

| Run (Phase 9 server: 1 worker, pool 20) | Client p50 / p95 | nginx rt p50 / p95 | App urt p50 / p95 | req/s |
|---|---|---|---|---|
| 1 client process on the Windows host | 1,221 / 5,372 ms | 27 / 1,197 ms | 14 / 1,181 ms | 112 |
| 1 client process inside the Docker network | 1,563 / 6,952 ms | 29 / 371 ms | 10 / 121 ms | 87 |
| 4 client processes inside the Docker network | 954 / 1,946 ms | 940 / 1,776 ms | 942 / 1,770 ms | 214 |

→ With one client process the server answers in tens of ms; the client itself is the bottleneck. With four, the
server saturates: replicas at ~100 % of a core, Postgres 92 %.

Server configurations (4 in-network client processes, 200 total concurrency):

| Workers × pool | App urt p50 / p95 | Stock-taking checkouts p50 / p95 | 409 p95 | Connection checkouts that waited | App CPU avg | Postgres CPU avg / max |
|---|---|---|---|---|---|---|
| 1 × 20 (Phase 9) | 1,035 / 2,524 ms | 2,341 / 3,782 ms | 1,683 ms | **10,883 of 10,950, 2,864 s total** | 99 % | 90 / 203 % |
| 2 × 10 (**new default**) | 57 / 1,667 ms | 1,567 / 2,952 ms | 783 ms | 1,450 of 7,351 and 1,316 of 3,636 | 131 % | 108 / 274 % |
| 2 × 20 | 59 / 2,282 ms | 1,964 / 3,895 ms | 766 ms | 1,513 of 7,557 | 134 % | 142 / 403 % |
| 4 × 10 | 47 / 1,446 ms | 1,296 / 2,807 ms | 281 ms | 346–561 per process | 136 % | 130 / 422 % |

No lock waits were observed. The remaining stock-taking tail is buyers queueing for the same few hundred stock
rows — the per-row locking that guarantees no oversell — and is not reduced at the cost of correctness.

Before / after on the reviewer's path (host → nginx :8080, `python harness/load.py`):

| | Client p50 / p95 / max | req/s | nginx rt p50 / p95 | App urt p50 / p95 | Transport errors |
|---|---|---|---|---|---|
| Phase 9 (1 worker × pool 20, 1 client process) | 1,692–2,363 / 7,811–10,082 / 27,209 ms | 58–78 | (not recorded) | — | 0 |
| Phase 10, 1 client process | 1,837 / 8,410 / 26,946 ms | 71 | 52 / 192 ms | 27 / 105 ms | 0 |
| **Phase 10, 4 client processes (default)** | **842 / 2,907 / 8,126 ms** | **160** | 107 / 1,971 ms | 84 / 2,024 ms | 0 |

### Harness after hardening
| Run | Result |
|---|---|
| `load.py` (4 processes) + `check_invariants.py --settled 120` | **18/18 PASS**; sold 1,200, reserved 0; CONFIRMED 496 / DECLINED 94 / FAILED 14 |
| `replay.py` | **500/500 identical**, all flagged, footprint unchanged (status mix 409 × 431, 201 × 60, 402 × 5, 202 × 4) |
| `allocation_bench.py` | **PASS**: 13.2 % vs 75.8 %; 500/500 "optimal" plans equal to brute force |
| `chaos.py` | **PASS**: app1 SIGKILLed at 13.8 s; settled 290.6 s after the kill; reserved 0; all invariants. 92 × 502 + 2 transport errors (requests in flight on app1). All 94 retried with their keys: 24 × 201, 65 × 409 OUT_OF_STOCK, 4 × 402, 1 × 202; max one order per key; invariants still PASS |

### Infrastructure and operations, verified on the live stack
| Check | Observed |
|---|---|
| Postgres restart | Each replica's pool reported `connections_lost: 3`, 0 timeouts; next checkout 201 |
| Graceful stop of app1 | Each worker logged `app.leases_released` then `app.stopped`; 20/20 requests served by app2; after `start`, 10/10 split |
| Payment mock stopped | Checkout → 202 PAYMENT_UNKNOWN; replicas stayed healthy; after restart recovery reached PAYMENT_FAILED ("provider reported NOT_FOUND": the charge never reached the mock), stock released |
| One checkout across replicas | app1 `PENDING → UNKNOWN` (charge UNKNOWN); 0.5 s later app2 recovery: query CHARGED → `PAID → CONFIRMED`, allocated — 8 events joined by `order_id`; request id joins nginx's access line |
| Sensitive data | 167 app log lines: 0 contain `tok_`, `card_token` or `owner_token` |
| Config without code change | `RESERVATION_TTL_SECONDS=120` → `app.started` shows 120; restored to 300 |
| Unsafe config | `SAGA_LEASE_SECONDS=1` → startup fails with `ConfigError … must exceed PAYMENT_TIMEOUT_SECONDS` |
| Pool under load | `/healthz` per-process figures used for the table above; no pool timeouts in any run |
### Graceful shutdown and lease handover — focused verification (2026-11-28)

`python harness/graceful_shutdown.py` (live stack; checkouts sent directly to app1 :8001; evidence
`docs/evidence/phase10_graceful_shutdown.json`). Every scenario checks: final status agrees with the provider's money,
one final transition, an unbroken transition chain, one order per key, held stock fully sold or returned, and a
replay through app2 byte-identical to the client's first answer.

| Scenario | Client answer → final | Who decided after the handover |
|---|---|---|
| `docker compose stop app1` while a charged payment is delayed | 202 → CONFIRMED (sold 1) | app2 recovery: query CHARGED → PAID → CONFIRMED |
| Same, payment never reached the provider | 202 → PAYMENT_FAILED (stock back) | app2 recovery: NOT_FOUND → VOIDING (tombstone) → PAYMENT_FAILED |
| Lease expired while app1's handler still waits on a charged payment | 201 → CONFIRMED | recovery confirmed it; the live handler's `mark_unknown` was `Superseded` and it returned the stored 201 |
| Same, lost payment | 402 → PAYMENT_FAILED | recovery voided; the live handler returned the stored 402 |
| Lease expired **and** graceful stop together | 201 → CONFIRMED | as above; stop took 2.4 s |
| 30 mixed checkouts in flight, then stop | 18 CONFIRMED, 6 DECLINED, 6 FAILED; 0 connection errors | app1 released 13 leases at shutdown; all settled, stock conserved |
| app1's recovery holds a back-off lease (provider down), then graceful stop | 202 → PAYMENT_FAILED | owning process logged `released 1 order lease(s)`; app2 finished 1.1 s after the stop with 9.1 s of lease left |

Fixes made: (1) lease-owner names were `replica:pid`, and a restarted container reuses pids (always 8 and 9), so a
new process got the same owner name as the dead one; now `replica:pid-<random>` per process
(`config.process_actor`, test `test_a_restarted_process_with_a_reused_pid_gets_a_new_lease_owner_name`).
(2) Docker's default 10 s stop grace equalled uvicorn's 10 s graceful wait, so a request using its full 10 s
would be SIGKILLed before the lease hand-off; `stop_grace_period: 20s` on both replicas. Full suite afterwards:
281 passed; harness self-tests 9 passed; `check_invariants.py --settled` after the scenarios on a fresh seed: pass.

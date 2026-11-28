# P1 — Omnichannel Inventory Reservation and Allocation: Design

> **Status: final, as built (2026-11-28).** Written in Phase 1, before any code, and kept in step with the
> implementation since: every deviation found while building was applied here and recorded in the change log
> (§13). Where a passage records the original plan, it says so. §12 is the historical delivery plan.
>
> Section numbers cited in code comments point here. The API contract is §10; test and harness results are in
> [`TEST_RESULTS.md`](TEST_RESULTS.md).

---

## 0. Summary (one page)

**What we build.** One service, run as two identical replicas behind a load balancer, that (1) holds a cart's
stock for 5 minutes, (2) runs checkout as a saga (*confirm reservation → charge → allocate → confirm*), and
(3) picks fulfilment nodes so an order ships in the fewest shipments, then the shortest total distance.

**Key decisions.**

| # | Decision | Why |
|---|---|---|
| D1 | **PostgreSQL is the only source of truth.** No Redis, no message broker. | Every guarantee we need (row locks, transactions, unique constraints, `SKIP LOCKED` work queues) exists in one store. A second store adds dual-write problems that we would then have to solve. |
| D2 | **Stock is held per (SKU, node) at reservation time.** The allocator runs when the cart is reserved; the checkout "allocate" step converts those exact held units into shipments. | Once money is taken, allocation **cannot fail**: the units are already held. "Charged but cannot ship" is designed out instead of compensated. It also makes the required invariant (`sold + reserved + available = initial` per SKU *and node*) directly true per row. |
| D3 | **Zero oversell through conditional row updates** (`… WHERE available - q >= safety_stock`) under READ COMMITTED, with `CHECK` constraints as a last line of defence. | Only the rows that are actually touched are locked; there is no global or table lock. Even a code bug cannot oversell, because the database rejects the row. |
| D4 | **Every state change is a compare-and-set** (`UPDATE … WHERE status = <expected>`). | When the HTTP handler, the expiry sweeper and the recovery worker race, exactly one wins and the others do nothing. |
| D5 | **Payment "unknown" is a persisted state** that is resolved by querying the provider. "Not charged" is made final by a *void with tombstone* before stock is released. | A charge that is "not found" can still be in flight. Only a void makes "not charged" permanent. |
| D6 | **Saga state lives on the order row, with a lease.** Both replicas run the same recovery worker and claim expired leases with `FOR UPDATE SKIP LOCKED`. | No leader election and no single point of recovery. A replica killed with `kill -9` is recovered by the other one, or by itself after restart. |
| D7 | **Allocation is an exact search that tries 1, 2, 3, 4 shipments in turn, over a set of candidate nodes reduced by dominance.** The search has a deterministic effort budget and a greedy fallback. | It is provably optimal (for up to 4 shipments) whenever the budget is not exhausted, it is fast on real carts, and it gives the same answer every time. |
| D8 | **Idempotency key claimed first; the response is stored in the same transaction as the business effect.** | A replay returns the original result, a concurrent duplicate waits for it, and a crash never leaves "effect done, response lost". |

**What we deliberately leave out:** hot-SKU sharded counters (Level 3), re-optimising the allocation at
checkout, restock and in-store sales, authentication, real geography, high availability for Postgres, and payment
webhooks. See §11.

---

## 1. Understanding the problem

### 1.1 In my own words
A retailer sells scarce stock during short flash sales. Stock is spread across 205 places (5 warehouses and
200 store backrooms). Three things went wrong:

1. **Oversell.** Two buyers were given the same unit.
2. **Split shipments.** Orders were filled line by line from the nearest node, so one order became 3–4 parcels.
3. **Stuck stock.** Abandoned carts held stock for hours.

On top of that, the payment provider sometimes does not answer, servers can be killed at any moment, and
clients retry. The engine has to stay **exactly correct** about stock and money under all of these conditions,
while running on two servers at once.

### 1.2 Functional requirements (from the problem statement)
| ID | Requirement |
|---|---|
| F1 | `POST /reservations` holds a cart's lines for 5 minutes. |
| F2 | Expired holds return to available stock **without any API call**. |
| F3 | `POST /checkout` runs *confirm reservation → charge → allocate → confirm order*. |
| F4 | Every failure undoes exactly what was done before it. |
| F5 | Payment mock: 15% decline, 5% timeout with an unknown result. |
| F6 | Allocation: fewest shipments first, then shortest total distance. |
| F7 | Each node keeps safety stock that online orders cannot use. |
| F8 | Every write takes an `Idempotency-Key`. A replay returns the original result, even while the first call is still running. |
| F9 | Runs as two replicas; either can be killed with `kill -9` during checkout. |

### 1.3 Non-functional requirements
| ID | Requirement | Source |
|---|---|---|
| N1 | Zero oversell across replicas, **without one global lock** on the inventory table. | Hard core |
| N2 | Stock conservation per SKU and node: `sold + reserved + available = initial`. | Definition of done |
| N3 | No node below safety stock; no allocation to a node without stock. | Definition of done |
| N4 | After a replica is killed mid-run, reserved stock reaches 0 within 6 minutes. | Definition of done |
| N5 | 5,000 concurrent checkouts across 50 SKUs and about 1,200 units must not break any invariant. | Definition of done |
| N6 | Allocation produces a split-shipment rate strictly below greedy (Level 2). | Definition of done |
| N7 | Allocation is deterministic and has a stated cost bound. | Hard core |
| N8 | Money is never taken without an order, and an order is never confirmed without money. | Rubric ("money that does not add up") |

### 1.4 What the evaluator will most likely examine
1. The **live harness run**: any oversell or broken conservation is an *automatic fail*.
2. The **last-unit race** on two replicas: exactly one 201 and one 409.
3. The **payment-unknown** path: stock is not released early, and there is no double charge.
4. **`kill -9` mid-saga**: who resumes, and from what persisted state.
5. **Idempotent replay** of 500 keys: identical responses and no new orders.
6. **Allocation quality** against the printed greedy baseline, and the cost of the search.
7. Whether this document **matches the code** and names the hard core up front.

---

## 2. The hard core

### H1 — Zero oversell across replicas without a global lock
- **Challenge.** Two replicas decrement the same stock at the same moment. A "read, check, write" sequence
  lets both read `available = 1`, both pass the check, and both write.
- **Why it is hard.** Correctness must hold across processes, so in-memory locks are useless. A global lock
  is explicitly forbidden and would also destroy throughput.
- **Approach.** One row per (SKU, node). Reserve with a single **conditional decrement**:
  `UPDATE stock SET available = available - q, reserved = reserved + q WHERE sku = ? AND node_id = ? AND available - q >= safety_stock`.
  Under READ COMMITTED, if the row is locked by another transaction, Postgres waits and then
  **re-evaluates the WHERE clause on the newly committed row version**. So the second buyer sees
  `available = 0` and gets 0 rows updated. Multi-row reservations lock rows in sorted `(sku, node_id)` order
  so they can never deadlock with each other. `CHECK` constraints on `stock` reject any row that would break
  conservation or safety stock, even if application code is wrong.
- **Alternatives rejected.**

| Alternative | Why not |
|---|---|
| `SERIALIZABLE` isolation | Correct, but on hot SKUs most transactions abort and retry. Retry storms during a flash sale. |
| `SELECT … FOR UPDATE` then `UPDATE` | Same safety, one more round trip, and the lock is held longer. |
| Lock all of a SKU's rows, then plan the allocation | No retries, but every SKU becomes a mutex. This is the hot-SKU bottleneck the problem warns about. |
| Optimistic version column | Works, but aborts even when stock is still sufficient. A conditional decrement only fails when stock truly ran out. |
| Redis counters (Lua) | Fast, but becomes a second source of truth that must agree with Postgres. Losing Redis on a restart would oversell. |

### H2 — Payment timeout means "unknown", not success and not failure
- **Challenge.** After a timeout the card may or may not have been charged. Releasing stock risks charging a
  customer for nothing. Confirming risks shipping goods that were not paid for. Retrying the charge blindly
  risks charging twice.
- **Why it is hard.** "Not found at the provider" is **not** proof of "not charged": the original request may
  still be in flight and arrive later.
- **Approach.**
  1. Every charge uses `payment_ref = order_id`. The provider (our mock) deduplicates by `payment_ref`, so
     retrying a charge or querying it is always safe.
  2. On timeout, the order moves to `PAYMENT_UNKNOWN`. Stock stays held, and the client gets `202` with the
     order ID.
  3. The recovery worker queries `GET /charges/{ref}`:
     - `CHARGED` → continue to allocation.
     - `DECLINED` → fail and release.
     - `NOT_FOUND` → move to `VOIDING` (releasing the stock in the same transaction), then **void**
       (`POST /charges/{ref}/void` writes a tombstone, so any late charge with this ref is refused, or refunds a
       charge that landed in between), then `PAYMENT_FAILED`. "Not charged" is only declared final once the
       void is acknowledged.
  4. **Deadline.** If the provider cannot be reached for `UNKNOWN_DEADLINE` (60 s), the order moves to
     `VOIDING`. Stock is released immediately, and the worker keeps retrying the void, which refunds the
     charge if one happened. Inventory is never held hostage by an unavailable provider. A late charge is
     always reversed.
- **Why this over alternatives.** "Hold until the provider answers" can lock flash-sale stock indefinitely,
  which is the exact business complaint. "Assume failure after timeout" can charge customers for nothing.
  Query, then void, then deadline gives exact money and bounded stock holding.

### H3 — Allocation is a set-cover problem
- **Challenge.** Choose nodes so the order ships in the fewest shipments, then the shortest total distance,
  without ever touching safety stock.
- **Why it is hard.** Minimum set cover is NP-hard. Greedy "nearest node per line" splits shipments, as the
  PDF's W1/S7/W2 example shows. Quantities can also force a line to be split across nodes.
- **Approach.** Exact search by increasing number of shipments k = 1…4, over a candidate set reduced by
  **K-dominance**. The search has a deterministic effort budget. When the budget runs out it keeps the best
  set found, or falls back to greedy set cover if none was found (labelled `heuristic`). Full analysis in §8.
- **Why.** Carts are small (few lines). Dominance pruning provably keeps an optimal answer and shrinks 205
  nodes to a few dozen, so the exact search is cheap. An ILP solver would also be exact but is a heavy
  dependency, hard to bound, and hard to explain.

### H4 — Saga recovery after a crash
- **Challenge.** A replica is killed with `kill -9` at any instruction: before charging, during the charge,
  after a successful charge, or during allocation. Nothing in memory survives.
- **Why it is hard.** The charge is an external side effect that cannot be wrapped in a database transaction.
  Recovery must neither lose the order nor repeat the charge.
- **Approach.**
  - **Persisted state.** The order row holds `status`, `payment_ref`, `lease_owner`, `lease_until` and
    `unknown_since`; `order_events` holds the transition history. Every step is persisted **before** the next
    step's side effect.
  - **Who resumes.** A saga worker inside every replica. Each second it claims orders in a non-terminal state
    whose lease has expired (`FOR UPDATE SKIP LOCKED`) and resumes them from their persisted status.
  - **Why resuming is safe.** Every step is idempotent: the charge is deduplicated by `payment_ref` (and only
    the request handler ever sends it; the worker only queries, voids and confirms), and every transition is a
    compare-and-set under the order's row lock. Running a step twice has the same effect as running it once.
  - **Pivot.** The charge is the saga's point of no return. Before a successful charge, failures roll
    **backward** (release stock). After it, failures roll **forward** (retry allocation until it completes).
    Allocation cannot fail for lack of stock because the units were held at reservation (D2).

---

## 3. Assumptions and how they shape the design

| # | Gap in the problem statement | Assumption | Effect on design |
|---|---|---|---|
| A1 | How is "distance" defined? | Each order has a delivery `zone`. A table gives the km from every node to every zone. Total distance = sum of the km of the nodes used (one shipment per node). | Allocation cost = (number of nodes, sum of km). The PDF's km examples map directly onto it. |
| A2 | Where is stock held between reservation and checkout? | At (SKU, node) level, chosen by the allocator at reservation time. | D2. The checkout "allocate" step finalises the held units into shipments rather than searching again. |
| A3 | Does checkout require a prior reservation? | `POST /checkout` takes either a `reservation_id` **or** inline `{zone, lines}`. Inline means reserve and check out in one request. | Covers the "two shoppers check out in the same millisecond" example. The 409 comes from whichever step reserves stock. |
| A4 | Can one line be split across nodes? | Yes, when no single node has enough. Each node used is one shipment. | The allocator handles quantities, not only presence. |
| A5 | What is safety stock? | A per-(SKU, node) count that online orders can never take. There are no in-store sales in scope. | Enforced in the conditional update and in a `CHECK` constraint. |
| A6 | Is a reservation all-or-nothing? | Yes. A cart is either fully held or rejected with 409. | One transaction per reservation; no partial holds to clean up. |
| A7 | Which clock decides expiry? | Database time (`now()`) only, never the app server clock. | Two replicas cannot disagree about whether a hold has expired. |
| A8 | Does starting checkout extend the 5-minute hold? | Once checkout starts, the reservation leaves `HELD`, so the expiry sweeper no longer applies. Its lifetime is then bounded by the saga (lease plus payment deadline). | Removes the sweeper-vs-checkout race (§7.5). |
| A9 | What does "replay returns the original result" mean if the first call never answered (crash)? | **The first response ever sent to a client for a key is stored and becomes permanent.** If no response was ever sent, the saga's eventual outcome is stored. | One rule covers normal replays, concurrent duplicates and crashes. |
| A10 | Same key, different body? | Rejected with `422 IDEMPOTENCY_KEY_REUSED`. Keys are scoped per endpoint and kept for 24 h. | A request fingerprint (hash) is stored with the key. |
| A11 | What does the panel kill? | One app replica. Postgres and the payment provider stay up (a provider outage is still handled, §9). | Postgres is a single instance; its high availability is out of scope (§11). |
| A12 | Currency and amounts | One currency, integer minor units; prices come from a `skus` table. | No floating-point money anywhere. |
| A13 | What does "5,000 concurrent" mean? | 5,000 requests with up to about 200 in flight. | Connection pools and timeouts are sized for this. |
| A14 | When does the "after 6 minutes" check start? | After the load stops. | Bound proven in §7.8. |
| A15 | Where does stock come from? | The harness seeds it directly in the database. There is no restock or seed API. | `initial` is a fixed baseline per row. A restock would raise `initial` and `available` together. Because seeding is not an API, "every write takes an Idempotency-Key" applies to every endpoint that exists. |
| A16 | What can the payment provider do? | The provider (1) deduplicates charges by a client-supplied `payment_ref`, (2) answers a status query by `payment_ref`, and (3) supports a void that refunds a captured charge or, for an unseen ref, records a tombstone that rejects any later charge. Real providers offer the same primitives (idempotency keys, retrieve, cancel/refund). For a timed-out charge, the mock **records the outcome before delaying its reply**: this models "the provider charged but the response was lost". **Implemented in Phase 6:** one row per ref in the mock's own `payments` database (survives restarts); states `CHARGED` / `DECLINED` / `VOIDED` with `captured` / `refunded` flags guarded by CHECK constraints; a query of an unseen ref is `404 NOT_FOUND`; voiding a `DECLINED` charge is a no-op; a charge response is a snapshot, so the truth is always a query away. | H2 relies on these three primitives. The harness mock must implement them exactly. |
| A18 | Which nodes can fill an order for a zone? Is an unknown SKU "out of stock"? | Only nodes with a `node_distances` row for the order's zone deliver there; others are not candidates. An unknown SKU or zone is a client error (`422 UNKNOWN_SKU` / `UNKNOWN_ZONE`), not `409 OUT_OF_STOCK`. | The stock snapshot joins `node_distances`; references are checked before allocating. |
| A17 | Is `POST /allocations/preview` a write? | No. It reads stock and changes nothing, so it does not take an idempotency key. | The harness can compare optimal and greedy plans on the same stock without side effects. |

---

## 4. Architecture

### 4.1 Component diagram
```
                         clients / harness
                                │  HTTP :8080
                        ┌───────▼────────┐
                        │  nginx (LB)    │  round-robin, no session affinity
                        └───┬────────┬───┘
                 ┌──────────▼──┐  ┌──▼──────────┐
                 │ replica app1│  │ replica app2│   identical images, stateless; each runs 2 uvicorn
                 │─────────────│  │─────────────│   worker processes, and every process has all of:
                 │ API layer   │  │ API layer   │   validation, idempotency, routing
                 │ Reservation │  │ Reservation │   allocation + conditional holds
                 │ Checkout    │  │ Checkout    │   saga steps (CAS transitions)
                 │ Allocator   │  │ Allocator   │   pure function, no I/O
                 │ Sweeper  ⟳  │  │ Sweeper  ⟳  │   expires HELD reservations (1 s)
                 │ SagaWorker ⟳│  │ SagaWorker ⟳│   recovery + payment reconciliation (1 s)
                 └──┬───────┬──┘  └──┬───────┬──┘
                    │ SQL   │ HTTP   │ SQL   │ HTTP
            ┌───────▼───────┴────────▼──┐  ┌─▼─────────────────────────┐
            │ PostgreSQL 16             │  │ Payment mock (harness/)   │
            │ single source of truth:   │  │ charge / query / void,    │
            │ stock, reservations,      │  │ deduplicated by           │
            │ orders, shipments,        │  │ payment_ref; own          │
            │ idempotency keys          │  │ `payments` database on    │
            │ (+ separate `payments` DB │  │ the same Postgres server  │
            │  owned by the mock)       │  └───────────────────────────┘
            └───────────────────────────┘
```
- **Stack:** Python 3.13 (the same version in containers and in the local virtualenv), FastAPI, psycopg 3 with raw SQL (the locking SQL must be visible and
  explainable), PostgreSQL 16, nginx. The replicas have no shared memory; they coordinate only through
  Postgres.
- **Schema changes** are applied by a one-shot `migrate` container (versioned SQL files, checksums, advisory
  lock) that must exit successfully before either replica starts. Replicas never change the schema.
- **Why a modular monolith, not microservices.** Reservation, checkout and allocation share one consistency
  boundary (the stock rows). Splitting them across services would turn local transactions into distributed
  ones, with no benefit at this scale.
- **Why background workers live inside each replica.** Both replicas are identical, so there is no special
  "worker" process to lose. `SKIP LOCKED` and leases stop the four worker processes (2 replicas × 2) from doing
  the same work twice. Leases are owned per process, under a name `<replica>:<pid>-<random>/<component>`
  that is unique per process lifetime (§7.6).

### 4.2 Request flows

**Reserve** (`POST /reservations`, or the first half of an inline checkout)
1. Claim the idempotency key (§7.3).
2. Read a **snapshot** of sellable stock (`available - safety_stock > 0`) for the cart's SKUs, without locks.
3. Run the allocator on the snapshot to get a plan: a list of (SKU, node, qty).
4. In one transaction: insert the reservation and its lines, store the response (201 with the plan, guarded by
   the key's `owner_token`), and **last** apply the conditional decrement to each plan row **in sorted
   `(sku, node_id)` order**. The hot stock rows are then locked only from the decrement to COMMIT. If any row
   updates 0 rows, the snapshot was stale: the whole transaction (reservation and stored response included)
   rolls back, and the allocator plans again on a fresh snapshot (up to 5 attempts, then `409 STOCK_CONTENDED`,
   which is not stored).
5. If no plan exists on the snapshot, store and return `409 OUT_OF_STOCK`.

**Checkout** (`POST /checkout`)
1. **Start (one transaction):** CAS the reservation `HELD → CHECKING_OUT` (only if `expires_at > now()`).
   Insert the order as `PAYMENT_PENDING` with `payment_ref = order_id` and a 10 s lease, and link the
   idempotency key to the order. An inline checkout creates the reservation directly in `CHECKING_OUT`.
2. **Charge (outside any transaction):** `POST /charges` with a 2 s timeout. A database transaction is never
   held open across an HTTP call.
3. Act on the outcome:
   - **Approved** → CAS to `PAID`, then step 4.
   - **Declined** → in one transaction: CAS to `PAYMENT_DECLINED`, reservation to `RELEASED`, stock returned,
     response `402` stored.
   - **Timeout or error** → CAS to `PAYMENT_UNKNOWN`, lease released so the worker picks it up, response `202`
     stored.
4. **Allocate and confirm (one transaction, in the global lock order of §7.1):** CAS order `PAID → CONFIRMED`,
   then reservation `CHECKING_OUT → CONSUMED`, then one shipment per node, then response `201` stored, and
   **last** `reserved → sold` for each held line in sorted `(sku, node_id)` order (stock rows are locked only
   from there to COMMIT; the order → reservation → stock lock order is unchanged).

**Background (every replica process, every second)**
- **Sweeper:** expires `HELD` reservations whose `expires_at < now()` and returns their stock (§7.5).
- **Saga worker:** claims non-terminal orders whose lease has expired and resumes them (§6.2, §7.6).

**Checkout sequence, including a crash or timeout and its recovery.** T1–T4 are separate database
transactions; no transaction is open during an HTTP call.
```
 client        replica A (handler)               Postgres                 payment provider     replica B (recovery worker)
   │ POST /checkout │                               │                              │                       │
   │───────────────▶│ T1: claim key; reservation    │                              │                       │
   │                │ HELD→CHECKING_OUT; order      │                              │                       │
   │                │ PAYMENT_PENDING, lease 10 s;  │                              │                       │
   │                │ key linked to order ─────────▶│                              │                       │
   │                │ charge(payment_ref=order_id) ─┼─────────────────────────────▶│                       │
   │                │                               │                              │                       │
   │       ┌────────┴── approved ──────────────────────────────────────────────────┘                       │
   │       │ T2: PENDING→PAID                     ─▶│                                                      │
   │       │ T3: PAID→CONFIRMED; reservation CONSUMED; shipments; 201 stored; reserved→sold (last)         │
   │◀──201─┘                                        │                                                      │
   │                                                │                                                      │
   │       ┌── declined: one txn: PAYMENT_DECLINED; reservation RELEASED; 402 stored; stock returned       │
   │◀──402─┘                                        │                                                      │
   │                                                │                                                      │
   │       ┌── timeout / error: PENDING→PAYMENT_UNKNOWN, lease_until = now(); 202 stored                   │
   │◀──202─┘                                        │                                                      │
   │                                                │  T4 every 1 s: claim orders with an expired lease    │
   │           (or: replica A killed anywhere       │◀─────── FOR UPDATE SKIP LOCKED, new lease ───────────│
   │            above; its lease expires in 10 s)   │                                                      │
   │                                                │      PENDING → UNKNOWN (handler gone)                │
   │                                                │      query(payment_ref) ──────────────▶ provider     │
   │                                                │      CHARGED   → PAID → CONFIRMED (stores final answer if none was sent)
   │                                                │      DECLINED  → PAYMENT_DECLINED, stock returned    │
   │                                                │      NOT_FOUND → VOIDING (stock returned) → void → PAYMENT_FAILED
   │                                                │      no answer → back off; after 60 s → VOIDING      │
   │ retry, same key ──▶ any replica: stored answer (the 202 if one was sent; otherwise the final outcome) │
```

### 4.3 Behaviour when a component fails
| Component down | Effect | Why correctness holds |
|---|---|---|
| One replica, killed (`SIGKILL`) | nginx routes to the other; requests in flight on the dead replica get a 502 and are safe to retry with the same key. The other replica's saga worker resumes the dead replica's orders once their 10 s lease expires. | All state is in Postgres; every step is idempotent. |
| One replica, stopped gracefully (SIGTERM) | In-flight requests finish (uvicorn waits up to 10 s; Docker allows 20 s). Then the process cancels its background workers and releases the leases it owns, so another process resumes those orders at once instead of after 10 s. | Same; a lease release can only expire the process's own leases. |
| Payment provider | New checkouts end in `PAYMENT_UNKNOWN` (202). After 60 s they move to `VOIDING` and stock is released; the void is retried until the provider returns. | No order is confirmed without a confirmed charge, and no charge survives without an order. |
| Postgres | The API returns 503; workers pause and retry. Nothing is half-applied, because every step is a single transaction. | Atomicity per step; a step is retried once the database is back. |
| nginx | Clients cannot reach the system; no state is affected. | — |

---

## 5. Data model

### 5.1 Entity relationships
```
nodes 1──* node_distances *──1 (zone)          skus 1──* stock *──1 nodes
stock 1──* reservation_lines *──1 reservations 1──0..1 orders 1──* shipments 1──* shipment_lines
orders 1──* order_events            idempotency_keys *──0..1 orders
```

### 5.2 Tables
**`nodes`**: `node_id text PK`, `kind text CHECK IN ('WAREHOUSE','STORE')`, `name text`.

**`node_distances`**: `zone_id text`, `node_id text FK→nodes`, `km int CHECK (km >= 0)`.
PK `(zone_id, node_id)`.

**`skus`**: `sku text PK`, `price_minor bigint CHECK (price_minor > 0)`.

**`stock`** — one row per (SKU, node); the heart of the system.
| Column | Type | Notes |
|---|---|---|
| `sku` | text | FK→skus |
| `node_id` | text | FK→nodes |
| `initial` | int | seeded baseline |
| `available` | int | units not held or sold (includes safety stock) |
| `reserved` | int | units held by active reservations |
| `sold` | int | units in confirmed shipments |
| `safety_stock` | int | units online orders can never take |

PK `(sku, node_id)`, which also serves "all nodes for a SKU" lookups. **Constraints:**
- `CHECK (available + reserved + sold = initial)`: conservation, on every row and every write.
- `CHECK (reserved >= 0 AND sold >= 0)`.
- `CHECK (available >= LEAST(safety_stock, initial))`: online never takes safety stock.

**`reservations`**: `reservation_id uuid PK`, `zone_id text`,
`status text CHECK IN ('HELD','CHECKING_OUT','CONSUMED','RELEASED','EXPIRED')`, `expires_at timestamptz`,
`created_at`, `updated_at`. Partial index `(expires_at) WHERE status = 'HELD'` keeps the sweeper's query
cheap.

**`reservation_lines`**: `reservation_id uuid FK`, `sku text`, `node_id text`, `qty int CHECK (qty > 0)`.
PK `(reservation_id, sku, node_id)`; FK `(sku, node_id) → stock`.

**`orders`** — the saga state.
| Column | Type | Notes |
|---|---|---|
| `order_id` | uuid PK | also used as `payment_ref` |
| `reservation_id` | uuid UNIQUE NOT NULL FK | **one order per reservation, ever** |
| `status` | text CHECK | see §6.2 |
| `amount_minor` | bigint CHECK > 0 | computed from `skus` prices |
| `card_token` | text | opaque token passed to the mock |
| `payment_ref` | text UNIQUE | = order_id; the provider's deduplication key |
| `unknown_since` | timestamptz NULL | start of the payment-unknown period |
| `lease_owner` | text NULL | process currently driving the saga, `<replica>:<pid>-<random>/checkout` or `/recovery`; decides who works on the order next (scheduling, back-off, shutdown release), **not** used to fence state changes (status compare-and-set does that, §7.6) |
| `lease_until` | timestamptz | the saga worker may claim the order after this |
| `attempts` | int | number of worker resumptions |
| `failure_reason` | text NULL | |
| `created_at`, `updated_at` | timestamptz | |

Partial index `(lease_until) WHERE status IN ('PAYMENT_PENDING','PAYMENT_UNKNOWN','PAID','VOIDING')`
keeps the worker's query cheap.

**`order_events`**: `event_id bigserial PK`, `order_id FK`, `from_status`, `to_status`, `actor`
(replica + component), `detail jsonb`, `at timestamptz`. An append-only audit trail, written in the same
transaction as each transition.

**`shipments`**: `shipment_id uuid PK`, `order_id FK`, `node_id FK`, `km int`. `UNIQUE (order_id, node_id)`.

**`shipment_lines`**: `shipment_id FK`, `sku`, `qty int CHECK > 0`. PK `(shipment_id, sku)`.

**`idempotency_keys`**
| Column | Type | Notes |
|---|---|---|
| `endpoint`, `idem_key` | text | composite PK |
| `request_hash` | text | SHA-256 of the canonical request |
| `status` | text CHECK IN ('IN_PROGRESS','DONE') | |
| `response_code`, `response_body` | int, text | the stored original response, byte for byte (text since migration 002) |
| `order_id` | uuid NULL FK | set in the same transaction that creates the order |
| `owner_token` | uuid | random id of the request that currently holds the claim |
| `locked_until` | timestamptz | the owner's claim expires after this |
| `created_at` | timestamptz | indexed for a retention job (24 h was planned); **no clean-up job is implemented** (§11), so keys are kept |

### 5.3 Invariants
| # | Invariant | Enforced by |
|---|---|---|
| I1 | `available + reserved + sold = initial` per row | DB `CHECK` |
| I2 | `available >= LEAST(safety_stock, initial)` | DB `CHECK` and the conditional update |
| I3 | `reserved`, `sold` ≥ 0 | DB `CHECK` |
| I4 | `stock.reserved` = sum of `reservation_lines.qty` for reservations in `HELD` or `CHECKING_OUT` on that row | Every write path updates both in one transaction; the harness checker verifies |
| I5 | `stock.sold` = sum of `shipment_lines.qty` for that row | Same transaction in the confirm step; the harness checker verifies |
| I6 | At most one order per reservation | `UNIQUE (orders.reservation_id)` |
| I7 | At most one charge per order | `payment_ref` unique, and the provider deduplicates by it |
| I8 | Order `CONFIRMED` ⇔ provider `CHARGED`, after the system settles | Saga design; the harness checker verifies against the mock |
| I9 | One stored result per idempotency key | PK on `(endpoint, idem_key)` |
| I10 | After the system is idle, `SUM(reserved) = 0` | Sweeper + saga worker; bound proven in §7.8 |

**Why this model fits.** The invariants the evaluator checks (I1–I3) are properties of **single rows**, so the
database enforces them on every write, whatever the application code does. The cross-table invariants
(I4, I5) are always maintained inside one transaction, and the harness checks them independently.

---

## 6. State machines

### 6.1 Reservation
```
  (reserve) ─▶ HELD ──checkout start (API)──▶ CHECKING_OUT ──allocate+confirm (API/worker)──▶ CONSUMED
                 │                                  │
                 │ expires_at < now() (Sweeper)     │ declined / not charged / deadline (API/worker)
                 ▼                                  ▼
              EXPIRED                            RELEASED
```
| Transition | Actor | Guard (compare-and-set) | Stock effect, same transaction |
|---|---|---|---|
| → HELD | API reserve | conditional decrements all succeed | available → reserved |
| HELD → CHECKING_OUT | API checkout | `status='HELD' AND expires_at > now()` | none |
| HELD → EXPIRED | Sweeper | `status='HELD' AND expires_at < now()` | reserved → available |
| CHECKING_OUT → CONSUMED | API or worker | order CAS `PAID → CONFIRMED` succeeded | reserved → sold |
| CHECKING_OUT → RELEASED | API or worker | order CAS to `PAYMENT_DECLINED` or `VOIDING` succeeded | reserved → available |

Terminal states: `CONSUMED`, `EXPIRED`, `RELEASED`. Every path that holds stock ends in exactly one of them.

### 6.2 Order (the checkout saga)
```
                         ┌──approved──▶ PAID ──allocate+confirm──▶ CONFIRMED ✔
                         │
 (start) ─▶ PAYMENT_PENDING ──declined──▶ PAYMENT_DECLINED ✔ (stock released)
                         │
                         └──timeout / handler died──▶ PAYMENT_UNKNOWN
                                                        │ query = CHARGED  ──▶ PAID
                                                        │ query = DECLINED ──▶ PAYMENT_DECLINED ✔
                                                        │ query = NOT_FOUND ─┐
                                                        │ deadline passed ───┴─▶ VOIDING (stock released)
                                                        │                            │ void succeeded
                                                        │                            ▼
                                                        │                      PAYMENT_FAILED ✔
```
| Transition | Actor | Notes |
|---|---|---|
| → PAYMENT_PENDING | API | same transaction as reservation `HELD → CHECKING_OUT` |
| PENDING → PAID | API (approved) | |
| PENDING → PAYMENT_DECLINED | API (declined) | stock released in the same transaction |
| PENDING → PAYMENT_UNKNOWN | API (timeout or unusable answer: sets `lease_until = now()` so a worker picks it up at once) or worker (lease expired: the handler died or stalled; the worker never assumes the charge was not sent) | |
| UNKNOWN → PAID / PAYMENT_DECLINED | worker | after querying the provider |
| UNKNOWN → VOIDING | worker | query = NOT_FOUND, or `now() - unknown_since > 60 s`; stock released in the same transaction |
| VOIDING → PAYMENT_FAILED | worker | once the void (with tombstone) is acknowledged; a void on a captured charge refunds it |
| PAID → CONFIRMED | API or worker | stock reserved → sold, shipments created |

Terminal states: `CONFIRMED`, `PAYMENT_DECLINED`, `PAYMENT_FAILED`.
**Inventory-terminal** states (stock already settled): the three above plus `VOIDING`.

### 6.3 Idempotency key
```
 (claim) ─▶ IN_PROGRESS ──response stored (same txn as effect, or by worker)──▶ DONE
                │ locked_until < now() and no order linked
                └──▶ taken over by a retry: owner_token replaced (nothing was committed, so re-running is safe)
```
Every write by the owner (linking the order, storing the response) is guarded by
`WHERE owner_token = <mine> AND status = 'IN_PROGRESS'`. An owner that lost its claim matches 0 rows and
rolls back its whole transaction, effect included.

---

## 7. Consistency and concurrency

### 7.1 Isolation level and lock order
- **READ COMMITTED** everywhere. Correctness comes from conditional writes and constraints, not from snapshot
  reads.
- **Global lock order:** `orders` → `reservations` → `stock` rows sorted by `(sku, node_id)`. Every
  transaction that touches more than one of these follows this order, so lock cycles (deadlocks) cannot form.
  As a safety net, deadlock and serialization errors are retried with jittered backoff.
- **Short transactions:** no transaction spans an HTTP call; the payment call always happens between
  transactions.

### 7.2 Preventing oversell, and the last-unit race
Both buyers' transactions run `UPDATE … SET available = available - 1 … WHERE available - 1 >= safety_stock`
on the same row. The first takes the row lock and commits. The second waits, re-checks the WHERE clause on
the committed row, matches 0 rows, and its reservation rolls back → `409 OUT_OF_STOCK`. It makes no
difference which replica handled which buyer. Example: SKU B, 1 unit, two buyers → `sold = 1`, never 2.

A plan can also become stale between the snapshot and the update (stock taken at a node the plan chose).
The failed conditional update is detected, the transaction rolls back, and the allocator replans on a fresh
snapshot (up to 5 attempts). If the fresh snapshot shows the cart cannot be filled, the answer is
`409 OUT_OF_STOCK`. If it can be filled but every attempt lost a race, the answer is
`409 STOCK_CONTENDED`, which the client may retry.

### 7.3 Preventing duplicate orders: idempotency
1. **Claim:** `INSERT … (IN_PROGRESS, owner_token = <random>, locked_until = now()+30s) ON CONFLICT DO NOTHING`,
   in its own transaction. The caller that inserts the row owns the key.
2. **Owner** runs the business logic. Its final transaction writes the business effect **and** sets the key to
   `DONE` with the response. They commit together or not at all. For checkout, the start transaction also
   links `order_id` to the key. **Both writes are guarded by `owner_token`.** If a slow owner's claim expired
   and a retry took over, the slow owner's guarded update matches 0 rows and it rolls back its effect. Without
   this guard, a stalled request and its retry could both create a reservation for one key.
3. **Duplicate caller:**
   - A different `request_hash` → `422`.
   - `DONE` → return the stored status code and body unchanged.
   - `IN_PROGRESS` → poll every 50 ms for up to 10 s.
   - If the claim has expired and **no order is linked**, nothing was committed, so the duplicate takes over
     the claim (CAS on `locked_until`) and runs the request itself.
   - If an order is linked and the wait times out, the duplicate gets `409 REQUEST_IN_PROGRESS`
     (Retry-After: 1) and nothing is stored. *(Changed in Phase 7: the original plan stored a `202` here,
     which would freeze "unknown" as the answer for a client that never received any answer; now the
     recovery worker stores the real outcome and a retry replays it.)*
4. **Saga worker:** when it finishes an order whose handler died, it stores the final response for the
   linked key, if the key is still `IN_PROGRESS`.

There is one more layer: even if idempotency had a bug, `UNIQUE (orders.reservation_id)` still prevents two
orders for one reservation.

**Refinements made while implementing (Phase 5):**
5. **Request identity** is the SHA-256 of the endpoint plus the *validated, normalised* request in canonical
   JSON. For reservations that is the zone plus duplicate-merged lines sorted by SKU, so field order, line
   order and a SKU split over several lines do not change identity. A request that fails validation never
   claims a key.
6. **Only decisive outcomes are stored:** 201, `409 OUT_OF_STOCK`, `422 UNKNOWN_SKU/ZONE`. Transient outcomes
   (`409 STOCK_CONTENDED`, database errors, crashes) **release the claim** instead (or, if the owner died,
   its lease expires). Otherwise "please retry" would become the key's permanent answer and a retry with the
   same key could never succeed.
7. **An owner that lost its claim defers to the new owner.** Its guarded write fails, its transaction rolls
   back, and it waits for and returns the new owner's stored response. Every caller holding a key sees the
   same answer.
8. **Responses are stored verbatim** (migration 002: `response_body` is `text`, not `jsonb`, which reorders
   keys), so a replay is byte-identical and carries `Idempotent-Replayed: true`.
9. **A takeover compares the observed `owner_token`** as well as the expired lease, so of several callers
   seeing the same stale claim exactly one takes it over.
10. **Replaying an expired reservation** returns the original 201; it does not create a new hold.

### 7.4 Preventing duplicate payment
- `payment_ref = order_id`, and there is one order per reservation, so one cart has exactly one possible
  charge identity.
- The provider deduplicates on `payment_ref`: a second `POST /charges` returns the first result instead of
  charging again.
- The worker resolves "unknown" by **querying**, not by charging again. "Not charged" is made final by
  **voiding** (the tombstone blocks a late charge).

### 7.5 Reservation expiry vs checkout
- Checkout's first step is a CAS `HELD → CHECKING_OUT` guarded by `expires_at > now()`. The sweeper only
  touches rows where `status = 'HELD' AND expires_at < now()`. Both are atomic row updates, so exactly one of
  them wins.
- A reservation that has expired but **not yet been swept** is still rejected by checkout, because the
  guard checks the time, not the sweeper's progress. Correctness does not depend on how often the sweeper
  runs; only how soon stock reappears does.
- Sweeper transaction: `SELECT … WHERE status='HELD' AND expires_at < now() … LIMIT 100 FOR UPDATE SKIP LOCKED`
  → set those reservations to `EXPIRED` → return their stock. The stock release **adds up the quantities per
  (sku, node) first** and then updates in sorted order. Without that aggregation, `UPDATE … FROM` would
  apply only one of several matching lines to a row, losing stock.

### 7.6 Multiple workers processing the same task
- **Sweeper:** `SKIP LOCKED` means two replicas take disjoint batches. Each batch is one transaction, so a
  crash rolls it back completely and a later sweep redoes it. No lease is needed.
- **Saga worker:** claims with `FOR UPDATE SKIP LOCKED` and sets `lease_owner`/`lease_until` in the same
  statement. A slow owner whose lease expires may overlap with a new owner. That is safe, because every step
  is a CAS (the second attempt matches 0 rows) and the charge is deduplicated.
- **Lease length (10 s)** exceeds the longest legitimate step (2 s payment timeout plus database time), so
  overlaps only occur when a process stalls or dies. Startup validation enforces lease > payment timeout.
- **What fences a stale process is the order's status, not the lease.** Every saga step locks the order row
  and requires the expected status (`_transition`); a process that lost the order gets `Superseded`, changes
  nothing and returns the answer already stored for its key. The lease owner only decides who works on the
  order next. The worst a stale process can still do is repeat an idempotent provider query or void. It
  can never send a charge, and a late charge is refused by the tombstone or refunded by the void. Idempotency
  writes are fenced separately, by `owner_token`.
- **Lease owner names are unique per process lifetime** (`<replica>:<pid>-<random>/<component>`). A restarted
  container reuses PIDs, so the PID alone would let a new process share a name with the dead one.
- **Graceful shutdown hands leases over.** On SIGTERM, uvicorn first lets in-flight requests finish (up to
  10 s). Then the process cancels its sweeper and recovery worker, and expires the leases it owns
  (`release_own_leases`: `WHERE lease_owner = ANY(<its own names>)`), so another process resumes those orders
  at once. A `SIGKILL` skips this step; the leases then expire on their own within 10 s. Verified by
  `harness/graceful_shutdown.py` (TEST_RESULTS, Phase 10).

### 7.7 Inventory updates during failures
Every change to stock happens in the same transaction as the state transition that justifies it
(reservation created, expired, released or consumed). A crash at any point either commits both or neither.
The `CHECK` constraints reject any write that would break conservation.

### 7.8 Bound for "reserved reaches 0"
After load stops:
- `HELD` reservations expire within 300 s plus 1 s of sweep delay.
- `CHECKING_OUT` reservations reach an inventory-terminal order state within the lease (10 s) plus the
  provider's response time. If the provider is unreachable, they reach `VOIDING` within the 60 s deadline.

Worst case ≈ 301 s, which is under the required 360 s.

### 7.9 Trade-offs accepted
- **Optimistic planning can retry under extreme contention.** Accepted in exchange for parallelism across
  nodes. This is measured in the harness.
- **`VOIDING` releases stock before the provider confirms the void.** A charged customer is refunded later,
  which favours stock availability over a brief inconsistency in money. Every case is reversed and recorded
  in `order_events`.
- **A single Postgres instance is a single point of failure.** See §11.

---

## 8. Allocation

### 8.1 Objective
Given cart lines `{sku_i: q_i}`, sellable stock `s(n, i) = available − safety_stock` per node `n`, and
`km(n)` to the order's zone:
- choose a node set `S` and quantities `x(n, i) ≤ s(n, i)` with `Σₙ x(n, i) = q_i` for every line;
- minimise **lexicographically** `( |S| , Σ_{n∈S} km(n) , sorted[(km(n), id(n)) for n ∈ S] )`.
  The third component is the deterministic tie-break: among equally short plans, prefer the one whose
  nearest node is nearer (then the next one, and so on), and finally the lower node ID.

A set `S` can supply the cart iff, for every line, `Σ_{n∈S} s(n, i) ≥ q_i`. Given a feasible minimal `S`,
the quantities are filled nearest-first inside `S`. Every node in a minimum-size `S` receives at least one
unit; otherwise a smaller set would also have been feasible.

### 8.2 Approaches compared
| Approach | Optimal? | Cost | Verdict |
|---|---|---|---|
| Nearest node per line (the current system) | No: the W1+S7 vs W2 example | O(L·N) | **Baseline only**: the harness prints its split rate |
| Greedy set cover (most lines covered first) | No (≈ ln L approximation) | O(L²·N) | Used as the **fallback** when the search budget runs out |
| Integer linear programming solver | Yes | unbounded; heavy dependency | Rejected: hard to bound and explain in 24 h |
| Exhaustive search over node subsets | Yes | C(205, k) explodes at k = 3 | Rejected as-is |
| Dynamic programming over remaining demand | Yes | state space = ∏(q_i + 1) per node; large with many lines | Rejected: no natural ordering for the distance tie-break; harder to bound |
| **Increasing k + K-dominance pruning + branch-and-bound + step budget** | **Yes, for k ≤ K, within budget (and says so when not)** | see §8.4 | **Chosen** |

### 8.3 The chosen algorithm
1. **Capped coverage vector** per node: `c(n) = ( min(s(n, i), q_i) )` over the lines. Drop nodes whose
   vector is all zeros.
2. **K-dominance pruning (K = 4, the maximum shipments searched).** Node `A` dominates `B` if
   `c(A) ≥ c(B)` component-wise and `(km(A), id(A)) < (km(B), id(B))`. **Drop `B` if at least K nodes
   dominate it.**
   Dominators are counted among the nodes kept so far (a subset of all dominators, so this prunes no more
   than the rule allows).
   *Why this is safe, including the tie-break:* suppose the optimal set `S` (`|S| ≤ K`) contained `B`. At
   most `K − 1` of `B`'s dominators are in `S`, so some dominator `A` is outside `S`. `S − B + A` still
   supplies every line (capped coverage does not drop), has the same size, no more km, and a **strictly
   smaller** tie-break key (a node was replaced by an earlier one). That contradicts `S` being optimal. So
   the optimum never contains a pruned node, and searching only the survivors returns **exactly** the same
   plan as searching all nodes. The property tests check this against a brute-force search.
   *Why "at least K" dominators, not one:* a line of quantity 2 may need two 1-unit nodes; with one
   dominator the second of them could be pruned wrongly. A test confirms that this "one dominator" mutant
   is caught.
3. **Search by increasing k = 1 … K**, stopping at the first k that has any feasible set (fewer shipments
   always wins). k = 1 alone solves the PDF example: W2 (40 km) is the only node holding A, B and C.
4. **Inside a level: depth-first branch-and-bound** over the survivors in `(km, id)` order. Sets are
   visited in lexicographic order, so the first set found with a given km already wins the tie-break.
   Three bounds cut branches:
   - *distance:* the cheapest way to add the remaining `r` nodes is the next `r` in km order; if
     `partial_km + that ≥ best_km`, stop (an equal km would lose the tie-break);
   - *per-line coverage:* if `r × (best remaining single-node coverage of a line) < missing units of that
     line`, stop;
   - *total coverage:* if `r × (best remaining single-node coverage of the whole order) < total missing
     units`, stop. This one matters for many-line carts, where each node holds only a few lines; it cut p95
     on the hardest benchmark from 293 ms to 96 ms.

   Each bound only gets worse for later candidates, so failing one ends the whole loop, not just one branch.
5. **Step budget (default 100,000).** It counts search steps, not time, so a given input always gives the
   same output. Every plan carries a **quality label** and a proven **lower bound on shipments**:

   | Label | Meaning | When |
   |---|---|---|
   | `optimal` | Fewest shipments, then least km, then tie-break: proven | Search finished |
   | `min_shipments` | Shipment count proven minimal; km is the best found | Budget ran out inside the level holding the answer |
   | `heuristic` | No optimality claim; the lower bound says how far off it can be | No set of ≤ K nodes works, or the budget ran out before any feasible set; greedy set cover is used |
6. **Quantities:** inside the chosen set, each line is filled nearest-node-first. Every chosen node gets
   at least one unit (otherwise a smaller set would have been feasible), and no node ever gives more than
   its sellable stock (also checked independently in every test).
7. **Output:** shipments (node, km, lines), total km, quality, lower bound, and search statistics
   (candidates, pruned, steps, budget exhausted).
8. **"Why this node" (`explain`, Level 3).** For each chosen node and up to 8 of the nearest other candidates,
   the best plan that *must* use node `n` is `n` (contributing everything it can) plus the optimal plan for the
   remaining demand from the other nodes. `n`'s own shipment and km are fixed, so minimising the rest
   minimises the whole. Each verdict therefore compares a real optimal alternative with the chosen plan,
   and a property test checks every verdict against brute force. Exposed as `POST /allocations/explain`.

### 8.4 Complexity
- Coverage vectors: O(N·L). Pruning: sort by (km, id), then compare each node with the survivors:
  O(N·|P|·L), where `P` is the set of survivors.
- **Survivor bound:** nodes with the same capped vector are pruned after the first K, and each component lies
  in `0…q_i`. So `|P| ≤ K · (∏(q_i + 1) − 1)`. Example: 3 lines of quantity 1 gives `|P| ≤ 4 · 7 = 28`, so at
  most C(28,1) + … + C(28,4) ≈ 24,000 subsets in the worst case, each O(L). That is milliseconds.
- Search: worst case `Σ_{k ≤ K} C(|P|, k)` steps, each O(L); in practice the bounds cut most of it, and the
  budget caps it at 100,000 steps (≈ 350 ms in CPython on the development laptop).
- **Measured** (205 nodes, 50 SKUs, 300 orders per row; `python -m benchmarks.allocator_bench`; full table in
  TEST_RESULTS.md):

  | Scenario | p50 / p95 ms | Optimal | Split rate: optimised vs greedy |
  |---|---|---|---|
  | normal stock, 3 lines | 1.2 / 1.9 | 300/300 | 0.0% vs 99.7% |
  | normal stock, 8 lines | 3.0 / 5.4 | 300/300 | 6.7% vs 100% |
  | flash sale, 5 lines | 2.2 / 7.5 | 300/300 | 100% vs 100% (2.51 vs 4.78 shipments) |
  | flash sale, 8 lines | 13.2 / 95.8 | 298/300 | 100% vs 100% (3.23 vs 7.33 shipments) |
  | PDF-style traps | 0.2 / 0.4 | 300/300 | 0.0% vs 98.7% |

### 8.5 Edge cases and limits
- **A line larger than any single node's stock** → that line is split; the search naturally needs k ≥ 2.
- **The same SKU appearing twice in a cart** → merged into one line before planning.
- **Safety stock**: nodes with `s(n, i) ≤ 0` contribute 0. Example: S7 with 3 units and safety 2 gives
  `s = 1`, so a request for 2 must use another node or a split.
- **Total sellable < demand** → `409 OUT_OF_STOCK` without searching.
- **Limit: optimal only up to 4 shipments.** Above that, greedy set cover is used and the plan is labelled
  `heuristic`.
- **Limit: the plan is fixed at reservation time.** Stock freed later (for example by expiries) does not
  improve an existing reservation.
- **Limit: optimal per order, not across all orders.** Two concurrent orders are each planned optimally on
  their own; a global joint plan is out of scope.
- **Limit: the allocator is CPU-bound Python.** Typical carts take 1–5 ms; a scarce 8-line cart can take up
  to the budget (~350 ms). It runs **before** the reservation transaction, so it never holds row locks, and
  it runs in a worker thread (`asyncio.to_thread`), so one hard cart does not stall the event loop's other
  requests.
- **Limit: shorter distance is sacrificed for fewer shipments, by design.** The benchmark shows optimised
  plans travel more km on average than greedy (for example 117 vs 33 km for 3-line carts) because one
  farther node replaces several near ones. That is the objective the problem statement sets.

### 8.6 How allocation quality is measured
- **Split-shipment rate** = orders planned with more than one shipment ÷ orders that can be filled.
- The harness sends the same set of orders to `POST /allocations/preview` with `strategy=greedy` and with
  `strategy=optimal`, against the **same, unchanging stock**, so the two rates are directly comparable.
  The set deliberately includes the PDF's trap pattern (near nodes each holding part of the cart, one
  farther node holding all of it) alongside random carts.
- **Greedy baseline** = for each line, the nearest node with enough sellable stock; if none has enough,
  split nearest-first.

---

## 9. Failure scenarios

| # | Scenario | Expected behaviour | Why correctness holds |
|---|---|---|---|
| 1 | Two concurrent reservations for the last unit, on different replicas | One gets 201, the other `409 OUT_OF_STOCK` | Conditional decrement re-checked after the row lock (§7.2) |
| 2 | Plan goes stale between snapshot and write | The conditional update matches 0 rows → roll back, replan (≤ 5 attempts) | Nothing partial is committed |
| 3 | A cart line can only be filled from safety stock | That node contributes 0; another node is chosen or the answer is 409 | Conditional update guard plus `CHECK` constraint |
| 4 | Shopper abandons the cart | After 5 minutes the sweeper expires the hold and stock returns, with no API call | Background loop on both replicas; `SKIP LOCKED` |
| 5 | Checkout arrives just as the hold expires | Exactly one of checkout or sweeper wins the CAS. Checkout after `expires_at` → `409 RESERVATION_NOT_ACTIVE` | Time-based guard (§7.5) |
| 6 | Payment approved | `PAID → CONFIRMED`, shipments created, 201 | Allocation cannot fail: the units were held at reservation (D2) |
| 7 | Payment declined | `PAYMENT_DECLINED`, stock returns to its prior level, no allocation, 402 | Release happens in the same transaction as the state change |
| 8 | Payment timeout, card actually charged | 202 `PAYMENT_UNKNOWN` → worker query = CHARGED → `PAID → CONFIRMED` | Stock was never released while unknown |
| 9 | Payment timeout, card not charged | Query = NOT_FOUND → `VOIDING` (stock released in the same transaction) → void (tombstone) → `PAYMENT_FAILED` | The tombstone makes a late charge impossible; a charge that landed before the void is refunded by it |
| 10 | Provider unreachable for a long time | After 60 s → `VOIDING`: stock released, void retried until it succeeds; any charge is refunded | Stock hold is bounded; money is eventually exact |
| 11 | `kill -9` before the order row is committed | Nothing committed. The retry takes over the stale idempotency claim; the hold expires if no retry comes | Single-transaction steps; `owner_token` stops a stalled original from also committing |
| 12 | `kill -9` after `PAYMENT_PENDING`, before or during the charge | Lease expires → worker treats it as UNKNOWN → query → continues as in #8 or #9. If the charge was never sent, the query returns NOT_FOUND and the order fails safely (void + release). The worker never re-sends a charge: it only queries, voids and allocates, which keeps recovery logic one-directional | Charge deduplicated by `payment_ref`; tombstone blocks a late charge |
| 13 | `kill -9` after `PAID`, before allocation | Worker claims the order and runs allocate+confirm | Roll forward past the pivot; CAS makes it run once |
| 14 | `kill -9` of the saga worker while resuming | Its lease expires; the other replica claims the order | Leases plus idempotent steps |
| 15 | Both replicas down at once | When either starts again, its worker resumes all expired leases; the sweeper catches up on expired holds | State is entirely in Postgres |
| 16 | Duplicate request after completion | The stored response is returned unchanged; no new order | Idempotency key row `DONE` |
| 17 | Duplicate request while the first is still running | Waits (≤ 10 s) and returns the first result | Polling the `IN_PROGRESS` key |
| 18 | Same key, different body | `422 IDEMPOTENCY_KEY_REUSED` | Stored request hash |
| 19 | Postgres unavailable | API returns 503; workers back off and retry | Atomic steps; nothing half-applied |
| 20 | Deadlock or serialization error | Transaction retried with jittered backoff; if it persists, `503 DATABASE_CONFLICT` | Global lock order makes this rare (§7.1) |
| 21 | Graceful stop of a replica during a delayed or unknown payment | In-flight request finishes (202), the process releases its leases, another replica's worker settles the order at once | Status compare-and-set; verified live by `harness/graceful_shutdown.py` |
| 22 | A handler stalls past its lease while the charge is in flight; a worker takes the order over | The worker decides from the provider's answer; the stalled handler's next step is `Superseded` and it returns the stored answer | Only one transition per status; charge deduplicated; tombstone or refund for a late charge (verified live) |
| 23 | A database constraint fires (a defect) | Transaction rolled back; `500 INTEGRITY_VIOLATION`, logged at ERROR with the constraint name | `CHECK` / `UNIQUE` constraints are the last line of defence |

---

## 10. API contract

Checked against the route code. Interactive request schemas: Swagger UI at `http://localhost:8080/docs`.
Configuration (every variable, its default, and whether `docker-compose.yml` passes it through) is in the
README, section 6. Base URL `http://localhost:8080` (nginx); every response carries `X-Replica-Id` and
`X-Request-Id`. There is no authentication (assessment system).

| Method & path | Purpose | Idempotency key |
|---|---|---|
| `POST /reservations` | Hold a cart (all-or-nothing) for `RESERVATION_TTL_SECONDS`; returns the allocation plan | Required |
| `POST /checkout` | Checkout saga, for an existing reservation or inline (`zone` + `lines`); `201` / `202 PAYMENT_UNKNOWN` / `402` | Required |
| `GET /reservations/{id}`, `GET /orders/{id}`, `GET /stock/{sku}` | Current state from one `REPEATABLE READ, READ ONLY` snapshot; never a stored response | – (read) |
| `POST /allocations/preview` | Optimal or greedy plan on current stock; holds nothing (A17) | – (read-only) |
| `POST /allocations/explain` | "Why this node" (§8.3 step 8); holds nothing | – (read-only) |
| `GET /healthz` | Per-process readiness: database reachable and schema at least the expected version | – |

Rules that hold for every write:
- A missing or malformed key gives `400`; a key reused with a different request gives `422`.
- A duplicate of a request still running waits, then gets `409 REQUEST_IN_PROGRESS`.
- A replay returns the stored status and body byte for byte, with `Idempotent-Replayed: true`.
- Only decisive outcomes are stored (§7.3).
- Errors are `{"error": CODE, ...}`. Infrastructure failures are `503 DATABASE_UNAVAILABLE / DATABASE_CONFLICT`
  (retry with the same key); a fired constraint is `500 INTEGRITY_VIOLATION`.

**Responses per endpoint** (bodies are JSON; amounts are integer minor units):

| Endpoint | Success | Errors (stored for replay = S) |
|---|---|---|
| `POST /reservations` `{zone, lines:[{sku, qty}]}` (1–50 lines, qty 1–1000, duplicate SKUs merged) | `201 {reservation_id, status:"HELD", zone, expires_at, lines, allocation:{shipments:[{node_id, km, lines}], shipment_count, total_km, quality, min_shipments_lower_bound}}` (S) | `409 OUT_OF_STOCK {shortfalls:[{sku, missing}]}` (S); `409 STOCK_CONTENDED {attempts}` + `Retry-After`; `422 UNKNOWN_SKU {skus}` / `UNKNOWN_ZONE {zone}` (S); `422 VALIDATION_ERROR`; key errors as above; `503` |
| `POST /checkout` `{reservation_id, card_token}` or `{zone, lines, card_token}` | `201 {order_id, status:"CONFIRMED", reservation_id, payment_ref, amount_minor, shipments}` (S); `202 {…, status:"PAYMENT_UNKNOWN"}` (S): stock held, recovery settles it | `402 PAYMENT_DECLINED` (S); `402 PAYMENT_FAILED` (S, stored by recovery); `404 RESERVATION_NOT_FOUND`; `409 RESERVATION_NOT_ACTIVE {reservation_status, expired}`; inline: `409 OUT_OF_STOCK` / `STOCK_CONTENDED`, `422 UNKNOWN_SKU / UNKNOWN_ZONE`; `422 VALIDATION_ERROR` (e.g. both modes given); key errors; `503` |
| `GET /reservations/{id}` | `200 {reservation_id, status, checkoutable, zone, created_at, updated_at, expires_at, lines, allocation:[{sku, node_id, qty, km}], order:{order_id, status}\|null}` | `404 RESERVATION_NOT_FOUND`, `422` (not a UUID), `503` |
| `GET /orders/{id}` | `200 {order_id, status, final, reservation_id, amount_minor, payment:{payment_ref, state, unknown_since}, failure_reason, created_at, updated_at, shipments, history:[{from, to, by, at}]}` | `404 ORDER_NOT_FOUND`, `422`, `503` |
| `GET /stock/{sku}` | `200 {sku, totals, nodes:[{node_id, kind, initial, available, reserved, sold, safety_stock, sellable, on_hand}]}` | `404 SKU_NOT_FOUND`, `503` |
| `POST /allocations/preview` `{zone, lines, strategy:"optimal"\|"greedy"}` | `200 {strategy, fillable:true, plan, explanation:{search, candidate_nodes, pruned_nodes, search_steps, budget_exhausted}}` or `{strategy, fillable:false, shortfalls}` | `422 UNKNOWN_SKU / UNKNOWN_ZONE / VALIDATION_ERROR`, `503` |
| `POST /allocations/explain` `{zone, lines}` | `200 {fillable:true, plan, nodes:[{node_id, km, verdict:"chosen"\|"not_chosen", can_supply, best_plan_with_this_node:{shipments, total_km}, reason}]}` or `{fillable:false, shortfalls}` | as preview |
| `GET /healthz` | `200 {status:"ok", db:"ok", replica_id, expected_schema, database, schema_version, pool:{…}}` | `503 {status:"unavailable", db, reason: unreachable / schema_not_migrated / schema_behind_code}` |

`quality` is `optimal` / `min_shipments` / `heuristic` (§8.3). `payment.state` is `pending`, `unknown`, `charged`,
`declined`, `voiding` or `voided`. `history[].by` is the process that made the step, e.g. `app2:9-a761e8/recovery`.
Payment-mock test tokens: `tok_ok`, `tok_decline`, `tok_timeout_charged` (charged, reply delayed 5 s),
`tok_timeout_notcharged` (nothing recorded, 504 after 5 s); any other token gives 15 % decline / 5 % timeout,
decided by a hash of `payment_ref`.

Tests set short TTLs, leases and deadlines through the configuration variables.

---
## 11. Deliberately left out

| Item | Why | Remaining risk |
|---|---|---|
| Hot-SKU sharded counters / per-SKU queues (Level 3) | Needs its own benchmark to justify, and complicates the per-row invariant. The cheaper step that was tried (stock rows updated last in each transaction) measured 137 → 141 holds/s on one row, which is within noise (`harness/hot_sku_bench.py`) | Very hot rows serialise on one lock. Correct, but throughput is capped at ~140 holds/s per (SKU, node) on the dev laptop |
| Re-optimising allocation at checkout | Reservation-time plans keep "allocate" from failing after payment | Plans can be slightly worse than optimal at checkout time |
| Cancel-reservation endpoint | Not required; expiry covers abandonment | Stock returns after the TTL, not immediately |
| Restock, in-store sales, inventory feeds | Not in the problem | `initial` is a fixed baseline |
| Authentication, rate limiting | Not in the problem | — |
| Real geography | Zone distance table (A1) is enough to test the objective | — |
| Postgres high availability | Infrastructure concern beyond 24 h | Postgres is a single point of failure |
| Payment webhooks / outbox | Polling the provider is enough for the mock | More provider calls than a push model |
| Idempotency key clean-up job | 24 h retention noted; a cleanup job is trivial to add later | Table grows during long runs |

---

## 12. Implementation plan (historical: as written in Phase 1)

> Kept as the record of how the work was planned. Every phase below was delivered (Phases 2–11); what changed
> along the way is in §13. Item 1 of §12.3 was not dropped: the explanation
> endpoint was built (§8.3 step 8).

### 12.1 Order of work and dependencies
```
Phase 2  Infrastructure: compose (pg, app×2, nginx, payment mock), schema, migration lock, health
   │
Phase 3  Allocator (pure)  ──────────────────────────────┐   no dependency on the DB: test first
   │                                                     │
Phase 4  Reservations + sweeper  (needs 2, 3)            │
   │                                                     │
Phase 5  Idempotency layer (needs 2; wraps 4 and 7)      │
   │                                                     │
Phase 6  Payment mock (harness/)  (independent)          │
   │                                                     │
Phase 7  Checkout saga + saga worker (needs 4, 5, 6)     │
   │                                                     │
Phase 8  Read and preview endpoints (needs 3, 7) ◀───────┘
   │
Phase 9  Harness: seed, load, replay, chaos, invariant checker, allocation bench
   │
Phase 10 Hardening   →   Phase 11 README + final design   →   Phase 12 clean-room verification and zip
```

### 12.2 What to test first (highest risk first)
1. **Allocator:** the PDF examples (W2 single shipment, safety stock), plus a **property test against brute
   force** on small random instances (exact optimality), plus a determinism test (1,000 runs, same result).
2. **Last-unit race:** 50 concurrent reservations (and inline checkouts with an always-approve card token) for
   1 unit, split across both replicas by calling each replica directly → exactly one success, sold = 1.
3. **Expiry:** a hold returns to stock with no API call. Many holds on the same row expire in one batch and
   the totals still balance (catches the aggregation trap).
4. **Idempotency:** 20 parallel identical requests give one effect and identical responses; a different body
   gives 422.
5. **Saga:** decline (stock back to its prior level), unknown → charged, unknown → not charged (void
   observed), deadline → `VOIDING`.
6. **Crash recovery:** a test-only fault-injection switch kills the process (SIGKILL) right after `PAID`; the
   other replica must confirm the order and the key replay must return the same order.
7. **Harness:** 5,000 checkouts → invariant checker; 500-key replay; `docker kill --signal=KILL` mid-run →
   reserved = 0 within 6 minutes; allocation split rate vs greedy.

### 12.3 If time runs short (in order of what to drop)
1. The Level 3 explanation endpoint (keep the plan's explanation field only).
2. `STOCK_CONTENDED` handling refinements (keep the simple retry loop).
3. Never drop: conditional updates, `CHECK` constraints, CAS transitions, the saga worker, the idempotency
   layer, or the invariant checker. These are what the automatic-fail criteria test.

---

## 13. Change log

| Date | Change | Reason |
|---|---|---|
| 2026-11-27 | Added `owner_token` to idempotency claims; all owner writes are guarded by it (§5.2, §6.3, §7.3, §9) | A stalled request whose claim expired could commit alongside its retry, giving two effects for one key |
| 2026-11-27 | Confirm step now follows the global lock order: order → reservation → stock (§4.2) | The previous wording updated stock before the reservation, contradicting §7.1 |
| 2026-11-27 | Payment-provider contract made explicit (A16); the worker never re-sends a charge (§9 #12) | H2's correctness depends on deduplication, query and void-with-tombstone; these were implicit |
| 2026-11-27 | Budget exhaustion returns the best set already found at the current k (§8.3) | Falling back to greedy could return more shipments than a set already found |
| 2026-11-27 | Defined split-shipment rate and the comparison method (§8.6) | The Level 2 criterion needs a reproducible, like-for-like measurement |
| 2026-11-27 | Seeding is not an API (A15); preview is read-only and exempt from idempotency keys (A17) | Keeps "every write takes an Idempotency-Key" literally true |
| 2026-11-27 | Python 3.13 everywhere (§4.1) | Same version on the host (installed) and in containers |
| 2026-11-27 | Header pointed at the wrong section for the change log | Internal consistency |
| 2026-11-27 | Phase 2: schema migrations run in a one-shot `migrate` container before the replicas start (§4.1) | Exactly one process changes the schema; replicas never serve on a half-built schema |
| 2026-11-27 | Phase 3: tie-break defined as the sorted `(km, id)` list (§8.1); plain subset enumeration replaced by branch-and-bound with distance and two coverage bounds (§8.3); quality labels `optimal / min_shipments / heuristic` plus a proven shipment lower bound replace the single `optimal` flag | With this tie-break, pruning provably preserves the exact winner, so tests can demand equality with brute force. Branch-and-bound was needed for 8-line scarce carts (measured). The three labels say precisely what is and is not proven |
| 2026-11-27 | Phase 4: assumption A18 (zone eligibility; unknown SKU/zone are 422); reservation API contract detailed (§10) | Implementation needed an explicit answer; no design decision changed |
| 2026-11-27 | Phase 5: §7.3 items 5–10 (request identity; only decisive outcomes stored, transient ones release the claim; lost owner defers to new owner; verbatim storage via migration 002; token-compared takeover; replay after expiry) | The Phase 1 text did not say which outcomes become permanent or what a superseded owner returns; storing "retry" permanently would trap clients, and jsonb would break byte-identical replays |
| 2026-11-28 | Lease-owner names made unique per process lifetime (`<replica>:<pid>-<random>/<component>`); `stop_grace_period: 20s` for the replicas; §7.6 states that the status compare-and-set, not the lease, fences stale processes | Found while verifying graceful shutdown: restarted containers reuse PIDs; Docker's default 10 s grace equalled uvicorn's 10 s drain, so the lease hand-off could be cut off |
| 2026-11-28 | Phase 11 corrections to match the code: H2 and §9 #9 order of void and stock release; §6.2 worker transitions (always via `PAYMENT_UNKNOWN`); §4.2 reserve step order (response stored, stock updated last); idempotency key retention (no clean-up job); §10 rewritten as a per-endpoint contract; checkout sequence diagram; failure scenarios #21–#23 | The text described the Phase 1 plan in those places, not the final implementation |
| 2026-11-28 | Level 3 "why this node" API: `POST /allocations/explain` (read-only); for each chosen node and the nearest alternatives, the best plan that uses it and why it was or was not chosen | The §12.3 plan kept only the plan's explanation field; there was time to build the real item, and every verdict is checked against brute force |
| 2026-11-28 | Stock rows are updated as the LAST statements of reserve, confirm, decline and void transactions (§4.2); `release_stock` locks with `FOR NO KEY UPDATE` | Shortens hot-row lock hold time. Measured with `harness/hot_sku_bench.py`: 137 → 141 holds/s, within noise, so hot-SKU handling stays in §11 (not claimed) |
| 2026-11-27 | Phase 6: payment mock persists in its own `payments` database; outcome per ref is a deterministic function of the ref (or a forced test token); void is one atomic upsert; details added to A16 and the component diagram | Restarts must not lose payment state; a retry must never re-roll an outcome; charge/void races must never leave money taken |
| 2026-11-27 | Phase 7: checkout saga and recovery worker implemented as in §4.2/§6.2/H2/H4. Changes: duplicates of a key whose order is still being recovered get `409 REQUEST_IN_PROGRESS` instead of a stored `202` (§7.3); the final `402 PAYMENT_FAILED` is stored when the order enters `VOIDING` (the outcome is decided there); migration 003 indexes `idempotency_keys(order_id)` | A client that never received an answer should get the real outcome on retry, not a frozen "unknown"; the worker stores responses by order id |
| 2026-11-27 | Phase 8: read endpoints and preview contracts detailed (§10); reads use a read-only repeatable-read snapshot | A response combining reservation, order and shipments must not mix states from before and after a saga step; read-only makes accidental writes impossible |
| 2026-11-27 | Phase 9: uvicorn keep-alive (75 s) set longer than nginx's upstream keep-alive (60 s) | The harness load run found a 502 from nginx reusing an upstream connection uvicorn was closing |
| 2026-11-28 | Phase 10: each replica runs `WEB_CONCURRENCY` (default 2) worker processes; lease owner / order-history actor is per process (`app1:<pid>/checkout`); a stopping process releases its order leases | Measured: one process per replica queued ~99 % of connection checkouts behind a saturated event loop. Per-process actors keep one process from backing off or releasing a sibling's lease |
| 2026-11-28 | Phase 10: error contract — `500 INTEGRITY_VIOLATION` (constraint fired: a defect, logged at ERROR with SQLSTATE/constraint/table), `503 DATABASE_CONFLICT` (deadlock/serialization after retries), `503 DATABASE_UNAVAILABLE`, `500 INTERNAL_ERROR`; transition logs are emitted only after their transaction commits | A constraint violation is never a client error; logs must never show a transition that rolled back |

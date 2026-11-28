# P1 — Omnichannel Inventory Reservation and Allocation: Design Brief

Two-page design document. The full reference (proofs, every state machine, 23 failure scenarios, a checkout
sequence diagram) is [`DESIGN.md`](DESIGN.md), and section numbers below point there. The endpoints are in
[`API.md`](API.md).

## 1. Assumptions (the gaps in the brief, and what I chose)

| # | Assumption | Consequence |
|---|---|---|
| A1 | Distance = a km table from every node to every delivery zone; one shipment per node used | Cost of a plan = (shipments, total km), compared in that order |
| A2 | Stock is held per (SKU, node) at **reservation** time, chosen by the allocator | Checkout's "allocate" step ships exactly the held units, so it cannot fail after the card is charged |
| A3 | `POST /checkout` takes a `reservation_id` or an inline cart (reserve + check out in one call) | Covers "two shoppers check out in the same millisecond" |
| A5 | Safety stock is per (SKU, node) and never sellable online | Enforced in the conditional UPDATE and in a `CHECK` constraint |
| A6 | A reservation is all-or-nothing | One transaction per hold; no partial holds to clean up |
| A7 | Database time (`now()`) is the only clock | Replicas cannot disagree about expiry |
| A9 | The first response ever sent for a key is permanent; if none was sent, the saga's final outcome is stored | One rule covers replays, concurrent duplicates and crashes |
| A16 | The provider deduplicates by `payment_ref`, answers status queries, and supports void (refund or tombstone) | What makes "unknown" resolvable without double charges |

## 2. Components

```
              clients / harness ──HTTP :8080──▶ nginx (round-robin, no affinity)
                                          ┌──────────┴──────────┐
                                     app1 (2 workers)      app2 (2 workers)      identical, stateless
                                     API · Reservation · Checkout saga · Allocator (pure)
                                     ⟳ expiry sweeper 1 s   ⟳ saga recovery worker 1 s
                                          └──────┬──────────────┴──── HTTP ───▶ payment mock :8090
                                                 │ SQL                              (own `payments` DB)
                                     PostgreSQL 16 — the only source of truth
                      migrate (one-shot, versioned SQL + checksums) runs before either replica starts
```
No Redis and no broker: row locks, `CHECK` constraints, unique keys and `FOR UPDATE SKIP LOCKED` queues in one
store remove every dual-write problem. The replicas coordinate only through Postgres. Both run the same
background workers, so there is no special worker to lose.

## 3. Data model (§5)

| Table | Key columns | Guarantees enforced by the database |
|---|---|---|
| `stock` | (sku, node_id), initial, available, reserved, sold, safety_stock | `available + reserved + sold = initial`; `reserved, sold ≥ 0`; `available ≥ min(safety_stock, initial)` |
| `reservations` / `reservation_lines` | status HELD · CHECKING_OUT · CONSUMED · RELEASED · EXPIRED, expires_at; held (sku, node, qty) | Lines reference real stock rows |
| `orders` / `order_events` | saga status, `payment_ref` (unique), lease_owner, lease_until, deadline; every transition with its actor | One order per reservation (`UNIQUE`) |
| `shipments` / `shipment_lines` | one per (order, node), km | `UNIQUE (order_id, node_id)` |
| `idempotency_keys` | (endpoint, key), request hash, owner_token, lease, status, verbatim response | `DONE` implies a stored response |
| `skus`, `nodes`, `node_distances` | price in integer minor units; zone → node km | No floating-point money |

## 4. Consistency model (§7)

- **Zero oversell without a global lock.** Read a lock-free snapshot, plan, then in one READ COMMITTED
  transaction run `UPDATE stock … WHERE available - q >= safety_stock` per pick. A waiting UPDATE re-checks its
  WHERE clause against the committed row, so two buyers can never both take the last unit. Zero rows matched
  means the plan was stale: roll back everything and re-plan (up to 5 times, then `409 STOCK_CONTENDED`). The
  `CHECK` constraints reject any bug that slips past.
- **One lock order everywhere:** orders → reservations → stock rows sorted by (sku, node_id). Stock rows are
  updated last in each transaction, so they stay locked for the shortest time.
- **Every state change is a compare-and-set** (`UPDATE … WHERE status = <expected>`): when the HTTP handler,
  the sweeper and the recovery worker race, exactly one wins.
- **Idempotency:** the key is claimed first (`owner_token` + lease). The response is stored in the same
  transaction as the effect, so "effect done, response lost" cannot happen. A concurrent duplicate waits for the
  result; a different body gets `422`; transient errors release the claim and are never stored.
- **Checkout saga:** `PAYMENT_PENDING → PAID → CONFIRMED`; a decline releases stock in the same transaction
  (`PAYMENT_DECLINED`, 402). A timeout is **`PAYMENT_UNKNOWN`**: stock stays held, the worker queries the
  provider. Charged → allocate. Not found → void with tombstone (so a late charge cannot land) → `VOIDING`,
  stock released → `PAYMENT_FAILED`. Unresolved for 60 s → void. A DB transaction is never held across an
  HTTP call, and the worker never sends a charge.
- **Crash recovery:** saga state and a 10 s lease live on the order row. Either replica's worker claims
  expired leases with `SKIP LOCKED` and rolls forward from the persisted state. A stale process is fenced by
  the status compare-and-set, not by the lease. On a graceful stop, a process hands its leases over at once.
  Expired holds return within about 1 s of `expires_at`, with no API call.
- **Allocation (§8):** set cover, solved exactly with branch-and-bound over k = 1…4 shipments with
  dominance pruning and a 100,000-step budget. Each plan is labelled `optimal`, `min_shipments` or
  `heuristic`, and ties break deterministically on (km, node_id). Greedy (nearest node per line) is kept as
  the printed baseline. `/allocations/explain` reports why each node was chosen or not.

## 5. Failure modes (§9)

| Failure | Behaviour | Why it stays correct |
|---|---|---|
| Last unit, two replicas, same millisecond | One `201`, one `409 OUT_OF_STOCK` | Conditional UPDATE re-checked after the row lock |
| Shopper abandons the cart | Stock back after 5 min, no API call | Sweeper on both replicas, `SKIP LOCKED` |
| Checkout races expiry | Exactly one wins the CAS | `expires_at > now()` guard, database clock |
| Payment declined | Stock to prior level, `PAYMENT_DECLINED` | Release and state change in one transaction |
| Payment timeout | `202 PAYMENT_UNKNOWN`, reconciled by query, void | Stock never released while the money is unknown |
| `kill -9` after `PAID`, before allocation | The other replica (or the restarted one) confirms the order | Lease expires; CAS makes the step run once |
| `kill -9` before or during the charge | Query → charged: continue; not found: void + release | Charge deduplicated by `payment_ref`; tombstone |
| Retry with the same key, while the first call runs or after it | Same order ID and status code, one order | Claim-first key, response stored with the effect |
| Graceful stop during a slow payment | Request finishes (202); leases released; the other replica settles the order | Status compare-and-set; verified live |
| Postgres down | `503`, workers back off | Every step is one transaction |

## 6. Deliberately left out (§11)

| Item | Why | Remaining risk |
|---|---|---|
| Hot-SKU sharded counters | Lock-last ordering measured no gain beyond noise (137 → 141 holds/s on one row); sharding needs its own invariant checks | One very hot (SKU, node) row is capped at ~140 holds/s on the dev laptop |
| Re-optimising allocation at checkout | Holding the planned units is what makes allocation unable to fail after payment | A plan can be slightly worse than one on current stock |
| Postgres HA, auth, restock, cancel endpoint, key cleanup job, webhooks | Outside the problem, or covered by TTL and polling | Postgres is a single point of failure; the keys table grows |

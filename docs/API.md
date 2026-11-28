# API reference

Every endpoint of the inventory service, as implemented. The example bodies below were captured from the running
stack on 2026-11-28; IDs, timestamps, kilometres and prices depend on the seeded data.

- **Base URL:** `http://localhost:8080` (nginx, round-robin over `app1` and `app2`). The replicas can also be
  called directly on `http://127.0.0.1:8001` and `:8002`. Both replicas behave identically and share one
  database.
- **Interactive documentation:** FastAPI's Swagger UI at `http://localhost:8080/docs` and the schema at
  `/openapi.json`. They list every route and its request schema. Response bodies are written as raw JSON
  text (so that a replay can be byte-identical), so the generated response schemas are generic: this file
  is the reference for responses.
- **Format:** JSON request and response bodies. Amounts are integer minor units (`amount_minor`), never floats.
  Timestamps are ISO 8601 with a UTC offset, taken from the database clock.
- **Response headers on every call:** `X-Replica-Id` (which replica answered) and `X-Request-Id` (nginx's request
  id, also present in the application's log lines).
- **No authentication.** This is an assessment system; see [Security notes](#security-notes).

Contents: [Conventions](#conventions) · [POST /reservations](#post-reservations) · [POST /checkout](#post-checkout) ·
[GET /reservations/{id}](#get-reservationsreservation_id) · [GET /orders/{id}](#get-ordersorder_id) ·
[GET /stock/{sku}](#get-stocksku) · [POST /allocations/preview](#post-allocationspreview) ·
[POST /allocations/explain](#post-allocationsexplain) · [GET /healthz](#get-healthz) ·
[Payment mock](#payment-mock-harness-not-the-application)

---

## Conventions

### Idempotency (every write)
`POST /reservations` and `POST /checkout` change state. Both **require** an `Idempotency-Key` header, which is
1–255 printable ASCII characters and is scoped per endpoint.

| Situation | Answer |
|---|---|
| Header missing | `400 {"error":"IDEMPOTENCY_KEY_REQUIRED"}` |
| Header malformed (empty, too long, non-ASCII or non-printable) | `400 {"error":"INVALID_IDEMPOTENCY_KEY","detail":"1-255 printable ASCII characters"}` |
| Same key, **same** request, first call finished | The **stored** status code and body, byte for byte, plus `Idempotent-Replayed: true`. No new effect |
| Same key, same request, first call **still running** (on either replica) | Waits up to `IDEMPOTENCY_WAIT_SECONDS` (10 s) and then returns the first call's answer. If it is still not finished: `409 {"error":"REQUEST_IN_PROGRESS"}` with `Retry-After: 1`. Retry with the same key |
| Same key, **different** request | `422 {"error":"IDEMPOTENCY_KEY_REUSED"}` |

What counts as "the same request" is decided by a SHA-256 fingerprint of the validated, normalised body. The
order of JSON fields and of lines does not matter, and two lines for the same SKU are merged before
fingerprinting. Any difference in zone, SKU, quantity, reservation id or card token makes it a different
request.

The **first decisive answer is permanent**, and a replay returns it even after the state has moved on. For
example, a replayed reservation still says `HELD` after the hold has expired. Use the `GET` endpoints to see
current state. Outcomes that ask the client to retry are **not** stored: `409 STOCK_CONTENDED`,
`409 REQUEST_IN_PROGRESS`, every `503`, and `422 VALIDATION_ERROR` (a request that fails validation never
claims the key). A retry with the same key therefore runs again.

### Errors
Every error body is a JSON object with an `error` code. The codes produced by the framework-level handlers
(`VALIDATION_ERROR` from body/path validation, `DATABASE_*`, `INTEGRITY_VIOLATION`, `INTERNAL_ERROR`) also carry
`request_id`. No error ever contains a stack trace, a card token or an internal lease field.

| Status | Code | Meaning | Client action |
|---|---|---|---|
| 400 | `IDEMPOTENCY_KEY_REQUIRED`, `INVALID_IDEMPOTENCY_KEY` | Header problem | Fix the request |
| 422 | `VALIDATION_ERROR` | Body or path failed validation (`detail` lists the fields) | Fix the request |
| 503 | `DATABASE_UNAVAILABLE` | Connection failure or no pooled connection within `DB_POOL_TIMEOUT_SECONDS`; `Retry-After: 1` | Retry with the same key |
| 503 | `DATABASE_CONFLICT` | Deadlock / serialization failure that survived the automatic retries; `Retry-After: 1` | Retry with the same key |
| 500 | `INTEGRITY_VIOLATION` | A database constraint rejected a write. Never a client mistake: it means a defect; logged at ERROR | Report it |
| 500 | `INTERNAL_ERROR` | Anything unexpected; the traceback is only in the log | Report it |

Example:
```json
{"error":"VALIDATION_ERROR","detail":[{"type":"too_short","loc":["body","lines"],"msg":"List should have at least 1 item after validation, not 0","input":[],"ctx":{"field_type":"List","min_length":1,"actual_length":0}}],"request_id":"a405bc77c2f57e1885ca0f30f9b3250f"}
```

### Cart lines (shared by reservations, checkout, preview, explain)
`lines`: 1–50 objects `{"sku": string (1–64 chars), "qty": integer 1–1000}`. Unknown fields are rejected.
Lines for the same SKU are merged, and the merged quantity must still be ≤ 1000
(`422 VALIDATION_ERROR "merged qty per sku must be <= 1000"`). `zone` is a 1–64 character delivery-zone id.

### Allocation plan object
Returned by reservations, preview and explain:
```json
{"shipments":[{"node_id":"S139","km":160,"lines":[{"sku":"SKU00","qty":1}]},
              {"node_id":"W3","km":445,"lines":[{"sku":"SKU01","qty":1}]}],
 "shipment_count":2,"total_km":605,"quality":"optimal","min_shipments_lower_bound":2}
```
| Field | Meaning |
|---|---|
| `shipments` | One per node used, nearest first; the quantities that node supplies |
| `total_km` | Sum of the km from each used node to the zone |
| `quality` | `optimal`: fewest shipments, then least km, proven. `min_shipments`: shipment count proven minimal, km best found before the search budget ran out. `heuristic`: no optimality claim (more than `ALLOC_MAX_SHIPMENTS` nodes needed, budget ran out before any feasible set, or the greedy baseline) |
| `min_shipments_lower_bound` | Proven lower bound on the number of shipments |

Only nodes with a distance to the zone (`node_distances`) are candidates. Stock at or below a node's safety
stock is never offered: only `available − safety_stock` is sellable online.

---

## POST /reservations
Hold stock for a cart for `RESERVATION_TTL_SECONDS` (default 300 s). All-or-nothing: either every line is
held, or nothing is.

**Headers:** `Idempotency-Key` (required), `Content-Type: application/json`.
**Body:** `{"zone": "Z0", "lines": [{"sku": "SKU00", "qty": 1}, {"sku": "SKU01", "qty": 1}]}`

**201 Created**, stored for replay:
```json
{"reservation_id":"d8b3f8b8-38f4-4992-a72e-a7fa67be06eb","status":"HELD","zone":"Z0",
 "expires_at":"2026-11-28T06:09:00.418473+00:00",
 "lines":[{"sku":"SKU00","qty":1},{"sku":"SKU01","qty":1}],
 "allocation":{"shipments":[{"node_id":"S139","km":160,"lines":[{"sku":"SKU00","qty":1}]},
                            {"node_id":"W3","km":445,"lines":[{"sku":"SKU01","qty":1}]}],
               "shipment_count":2,"total_km":605,"quality":"optimal","min_shipments_lower_bound":2}}
```
For each `(sku, node)` in the plan, the hold moves units from `available` to `reserved`. The allocation is
fixed at this point: checkout ships exactly these units.

| Status | Body | Stored? |
|---|---|---|
| `409` | `{"error":"OUT_OF_STOCK","shortfalls":[{"sku":"SKU02","missing":975}]}`: sellable stock in the zone cannot fill the cart | Yes |
| `409` | `{"error":"STOCK_CONTENDED","attempts":5}` + `Retry-After: 1`: stock exists, but all `RESERVE_MAX_ATTEMPTS` (5) attempts lost a race for it | No: retry with the same key |
| `422` | `{"error":"UNKNOWN_SKU","skus":["NOPE"]}` / `{"error":"UNKNOWN_ZONE","zone":"..."}` | Yes |
| `400`, `409 REQUEST_IN_PROGRESS`, `422 IDEMPOTENCY_KEY_REUSED`, `422 VALIDATION_ERROR`, `503` | See [Conventions](#conventions) | No |

**Lifecycle:** the hold starts as `HELD`. Without a checkout, the expiry sweeper (running in every replica
process, every `SWEEP_INTERVAL_SECONDS` = 1 s) moves it to `EXPIRED` and returns its units to `available`, with
no API call. Checkout moves it to `CHECKING_OUT`, then to `CONSUMED` (paid) or `RELEASED` (declined or failed).
A hold past `expires_at` cannot be checked out, even if the sweeper has not reached it yet.

---

## POST /checkout
Run the checkout saga: start → charge → allocate → confirm. It has two modes. Give **exactly one** of
`reservation_id`, or `zone` + `lines`:

```json
{"reservation_id":"d8b3f8b8-38f4-4992-a72e-a7fa67be06eb","card_token":"tok_ok"}
{"zone":"Z0","lines":[{"sku":"SKU00","qty":1}],"card_token":"tok_ok"}
```
The inline mode reserves and checks out in one request. The reservation, the order and the key link commit
in one transaction.

**Headers:** `Idempotency-Key` (required). `card_token` (1–64 characters) is passed to the payment provider. It
is stored on the order for the provider call but never returned or logged. The payment mock's test tokens
are listed [below](#payment-mock-harness-not-the-application).

**Steps:**
1. The reservation goes `HELD → CHECKING_OUT`, and an order is created as `PAYMENT_PENDING` with
   `payment_ref = order_id` and a 10 s lease (one transaction).
2. The charge is sent, outside any transaction, with a `PAYMENT_TIMEOUT_SECONDS` (2 s) timeout.
3. On approval: `PAID`, then in one transaction `CONFIRMED`, shipments written, reserved → sold.

| Status | Body (stored for replay unless noted) |
|---|---|
| `201` | `{"order_id":"f3ac…","status":"CONFIRMED","reservation_id":"d8b3…","payment_ref":"f3ac…","amount_minor":4350,"shipments":[{"node_id":"S139","km":160,"lines":[{"sku":"SKU00","qty":1}]},{"node_id":"W3","km":445,"lines":[{"sku":"SKU01","qty":1}]}]}` |
| `202` | `{"order_id":"5394…","status":"PAYMENT_UNKNOWN","reservation_id":"04fb…","payment_ref":"5394…","amount_minor":1150}`: the provider did not answer in time, or answered something unusable. **Stock stays held**; a recovery worker resolves the order within seconds (see below). The 202 is the key's permanent answer; poll `GET /orders/{id}` for the outcome |
| `402` | `{"error":"PAYMENT_DECLINED","order_id":…,"status":"PAYMENT_DECLINED",…}`: declined; reservation `RELEASED`, stock back to its prior level, no shipments |
| `402` | `{"error":"PAYMENT_FAILED",…}`: stored by the recovery worker when the charge could not be confirmed and was voided. A client that retries after its first call died receives it |
| `404` | `{"error":"RESERVATION_NOT_FOUND","reservation_id":"…"}` |
| `409` | `{"error":"RESERVATION_NOT_ACTIVE","reservation_id":"…","reservation_status":"CONSUMED","expired":false}`: expired, already checked out, or released |
| `409` | `OUT_OF_STOCK` (stored) / `STOCK_CONTENDED` (not stored): inline mode only, as for reservations |
| `422` | `UNKNOWN_SKU` / `UNKNOWN_ZONE` (inline mode; stored); `VALIDATION_ERROR` (for example both modes given: `"give either reservation_id or zone+lines, not both"`) |
| `400`, `409 REQUEST_IN_PROGRESS`, `422 IDEMPOTENCY_KEY_REUSED`, `503` | See [Conventions](#conventions) |

**Payment "unknown" and recovery.** Every replica process runs a recovery worker every
`SAGA_INTERVAL_SECONDS` (1 s). It claims orders whose lease has expired, and it never sends a charge:

| Order state | Worker action |
|---|---|
| `PAYMENT_PENDING` (handler died) | → `PAYMENT_UNKNOWN` |
| `PAYMENT_UNKNOWN` | Query the provider. `CHARGED` → `PAID` → `CONFIRMED`. `DECLINED` → `PAYMENT_DECLINED` (stock released). `NOT_FOUND` → `VOIDING` (stock released) → void → `PAYMENT_FAILED`. Unreachable → retry with back-off; after `UNKNOWN_DEADLINE_SECONDS` (60 s) → `VOIDING` |
| `PAID` | → `CONFIRMED` |
| `VOIDING` | Void (refunds a charge that landed late, or writes a tombstone that refuses any later charge) → `PAYMENT_FAILED` |

A replica can be killed at any point of a checkout. Another replica process finishes the order once its lease
expires. A graceful stop hands the lease over at once (see `IMPLEMENTATION_NOTES.md`, Phase 10).

---

## GET /reservations/{reservation_id}
Current state of a reservation, read from one consistent snapshot. It is never the stored POST response.

**200:**
```json
{"reservation_id":"d8b3f8b8-…","status":"HELD","checkoutable":true,"zone":"Z0",
 "created_at":"2026-11-28T06:04:00.418473+00:00","updated_at":"…","expires_at":"2026-11-28T06:09:00.418473+00:00",
 "lines":[{"sku":"SKU00","qty":1},{"sku":"SKU01","qty":1}],
 "allocation":[{"sku":"SKU00","node_id":"S139","qty":1,"km":160},{"sku":"SKU01","node_id":"W3","qty":1,"km":445}],
 "order":null}
```
| Field | Meaning |
|---|---|
| `status` | `HELD`, `CHECKING_OUT`, `CONSUMED`, `RELEASED`, `EXPIRED` |
| `checkoutable` | `true` only for `HELD` with `expires_at` in the future. A lapsed hold can show `HELD` with `checkoutable:false` for up to about 1 s, until it is swept |
| `allocation` | Which node holds (or held) each unit |
| `order` | `null`, or `{"order_id","status"}` of the order created from this reservation |

**Errors:** `404 {"error":"RESERVATION_NOT_FOUND","reservation_id":"…"}`, `422 VALIDATION_ERROR` (not a UUID),
`503`.

## GET /orders/{order_id}
**200** (a confirmed order; the second example is an order that answered 202 and was then settled by recovery):
```json
{"order_id":"f3acf0c3-…","status":"CONFIRMED","final":true,"reservation_id":"d8b3f8b8-…","amount_minor":4350,
 "payment":{"payment_ref":"f3acf0c3-…","state":"charged","unknown_since":null},"failure_reason":null,
 "created_at":"…","updated_at":"…",
 "shipments":[{"node_id":"S139","km":160,"lines":[{"sku":"SKU00","qty":1}]},{"node_id":"W3","km":445,"lines":[{"sku":"SKU01","qty":1}]}],
 "history":[{"from":null,"to":"PAYMENT_PENDING","by":"app1:8-327267/checkout","at":"…"},
            {"from":"PAYMENT_PENDING","to":"PAID","by":"app1:8-327267/checkout","at":"…"},
            {"from":"PAID","to":"CONFIRMED","by":"app1:8-327267/checkout","at":"…"}]}
```
```json
{"order_id":"53943e5a-…","status":"PAYMENT_FAILED","final":true,…,
 "payment":{"payment_ref":"53943e5a-…","state":"voided","unknown_since":"2026-11-28T06:04:05.765690+00:00"},
 "failure_reason":"provider reported NOT_FOUND","shipments":[],
 "history":[{"from":null,"to":"PAYMENT_PENDING","by":"app2:9-a761e8/checkout",…},
            {"from":"PAYMENT_PENDING","to":"PAYMENT_UNKNOWN","by":"app2:9-a761e8/checkout",…},
            {"from":"PAYMENT_UNKNOWN","to":"VOIDING","by":"app2:9-a761e8/recovery",…},
            {"from":"VOIDING","to":"PAYMENT_FAILED","by":"app2:9-a761e8/recovery",…}]}
```
| Field | Meaning |
|---|---|
| `status` | `PAYMENT_PENDING`, `PAYMENT_UNKNOWN`, `PAID`, `CONFIRMED`, `PAYMENT_DECLINED`, `VOIDING`, `PAYMENT_FAILED` |
| `final` | `true` for `CONFIRMED`, `PAYMENT_DECLINED`, `PAYMENT_FAILED` |
| `payment.state` | What the application's records say about the money: `pending`, `unknown`, `charged`, `declined`, `voiding`, `voided`. The provider is not queried by a read |
| `shipments` | Non-empty only for `CONFIRMED` |
| `history[].by` | Which process and component made each transition: `<replica>:<pid>-<incarnation>/checkout` (request handler) or `/recovery` (recovery worker) |

**Errors:** `404 {"error":"ORDER_NOT_FOUND","order_id":"…"}`, `422 VALIDATION_ERROR`, `503`.

## GET /stock/{sku}
**200:**
```json
{"sku":"SKU00","totals":{"initial":30,"available":29,"reserved":0,"sold":1,"safety_stock":6,"sellable":23,"on_hand":29},
 "nodes":[{"node_id":"S139","kind":"STORE","initial":4,"available":3,"reserved":0,"sold":1,"safety_stock":2,"sellable":1,"on_hand":3},
          {"node_id":"S140","kind":"STORE","initial":2,"available":2,"reserved":0,"sold":0,"safety_stock":2,"sellable":0,"on_hand":2}, …]}
```
| Field | Meaning |
|---|---|
| `available` | Not held and not sold; **includes** safety stock |
| `reserved` | Held by `HELD` / `CHECKING_OUT` reservations |
| `sold` | In confirmed shipments |
| `initial` | Seeded baseline; always `available + reserved + sold` (a database `CHECK` constraint) |
| `sellable` | `max(0, available − safety_stock)`: what a new online reservation can take |
| `on_hand` | `available + reserved`: physically present |

**Errors:** `404 {"error":"SKU_NOT_FOUND","sku":"NOPE"}`, `503`.

## POST /allocations/preview
What the allocator, or the greedy "nearest node per line" baseline, would choose **now**. It holds nothing,
writes nothing and takes no idempotency key. The harness uses it to compare split-shipment rates on the same
stock.

**Body:** `{"zone":"Z0","lines":[…],"strategy":"optimal"}`. `strategy` is `optimal` (default) or `greedy`.

**200:**
```json
{"strategy":"greedy","fillable":true,
 "plan":{"shipments":[…],"shipment_count":2,"total_km":605,"quality":"heuristic","min_shipments_lower_bound":1},
 "explanation":{"search":"greedy_nearest","candidate_nodes":8,"pruned_nodes":0,"search_steps":0,"budget_exhausted":false}}
```
When the cart cannot be filled: `{"strategy":"optimal","fillable":false,"shortfalls":[{"sku":"…","missing":2}]}`.
`explanation` holds the search statistics (for `optimal`: `exact_branch_and_bound`, candidates after
dominance pruning, steps used, whether the budget ran out).

**Errors:** `422 UNKNOWN_SKU` / `UNKNOWN_ZONE` / `VALIDATION_ERROR` (for example an unknown `strategy`), `503`.

## POST /allocations/explain
"Why this node". It returns the plan the allocator would choose on current stock, and for each chosen node and
up to 8 of the nearest other candidates, what that node can supply, the best plan that uses it, and a
one-line reason. Read-only; no idempotency key.

**Body:** `{"zone":"Z0","lines":[{"sku":"SKU00","qty":1},{"sku":"SKU01","qty":1}]}`

**200:**
```json
{"fillable":true,"plan":{…,"shipment_count":2,"total_km":605,"quality":"optimal",…},
 "nodes":[{"node_id":"S139","km":160,"verdict":"chosen","can_supply":[{"sku":"SKU00","qty":1}],
           "best_plan_with_this_node":{"shipments":2,"total_km":605},
           "reason":"chosen: supplies 1 x SKU00; the plan needs 2 shipment(s), 605 km, which is the minimum (optimal)"},
          {"node_id":"W4","km":551,"verdict":"not_chosen","can_supply":[{"sku":"SKU01","qty":1}],
           "best_plan_with_this_node":{"shipments":2,"total_km":711}, "reason":"…"}, …]}
```
On the problem statement's example (W1 10 km has A and B, S7 5 km has C, W2 40 km has A, B and C), W2 is
`chosen` with `{shipments:1,total_km:40}`, and W1 is `not_chosen` with a reason containing
`needs 2 shipments instead of 1`. The other not-chosen reasons are "the best plan using it also needs N
shipment(s) but X km more" and "an equally good plan exists; the deterministic tie-break … preferred the chosen
one". `can_supply` excludes safety stock. The alternatives are the nearest nodes (before dominance pruning) that can supply at least one requested
unit to the zone. Unfillable: `{"fillable":false,"shortfalls":[…]}`.
**Errors:** as for preview.

## GET /healthz
Readiness of **this worker process**: the database answers through its own pool, and the schema is at least the
version the code expects. Docker's healthcheck uses it, and nginx skips replicas that refuse connections. The
payment provider is deliberately **not** checked: a provider outage is a handled business condition.

**200:**
```json
{"status":"ok","db":"ok","replica_id":"app1","expected_schema":"003","database":"inventory","schema_version":"003",
 "pool":{"pid":8,"size":3,"max":10,"idle":3,"waiting_now":0,"requests":864,"requests_queued":2,"wait_ms_total":46,"timeouts":0,"connections_lost":0}}
```
**503:** `{"status":"unavailable","db":"unreachable"|"ok","reason":"OperationalError"|"schema_not_migrated"|"schema_behind_code",…}`.
The pool figures are cumulative for the process that answered (each replica runs 2).

---

## Payment mock (harness, not the application)
`harness/payment_mock/` stands in for the card provider. It runs on `http://127.0.0.1:8090` and persists to its
own `payments` database. Every operation is keyed by `payment_ref` (the application uses the order id).

| Method & path | Behaviour |
|---|---|
| `POST /charges` `{"payment_ref","amount_minor","card_token"}` | `200 {"status":"CHARGED"\|"DECLINED",…}`. A repeat returns the stored record (no second charge); a different amount or card for the same ref gives `409 PAYMENT_REF_CONFLICT`; a charge after a void tombstone returns the `VOIDED` record and moves no money; a simulated lost request gives `504 GATEWAY_TIMEOUT` after the delay |
| `GET /charges/{ref}` | The persisted record, or `404 {"status":"NOT_FOUND"}` |
| `POST /charges/{ref}/void` | One atomic statement. `CHARGED` → `VOIDED` + refunded; no record → `VOIDED` tombstone (refuses every later charge); `DECLINED` / `VOIDED` unchanged |
| `GET /charges?ref_prefix=` | Ledger: `{"count","held_minor","payments":[…]}` |
| `GET /healthz` | `{"status":"ok","service":"payment-mock"}` |

| `card_token` | Outcome |
|---|---|
| `tok_ok` / `tok_decline` | Approved / declined immediately |
| `tok_timeout_charged` | Charged and committed, then the reply is delayed `PAYMENT_TIMEOUT_DELAY_SECONDS` (5 s): "charged but the response was lost" |
| `tok_timeout_notcharged` | Nothing recorded; `504` after 5 s: "lost before processing" |
| anything else | 15 % decline, 5 % timeout (`PAYMENT_DECLINE_RATE`, `PAYMENT_TIMEOUT_RATE`), decided by a hash of `payment_ref`, so a retry never re-rolls the outcome |

## Security notes
This system is built for the assessment, not hardened for production:
- **No authentication** on any endpoint, the payment mock included. The replica, mock and Postgres ports are
  bound to `127.0.0.1`; only nginx's `8080` listens on all interfaces.
- **API documentation (`/docs`, `/openapi.json`) is enabled.**
- **Database credentials** are development defaults (`inventory` / `inventory`), overridable in `.env`.
- The payment mock stores the `card_token` it receives in its own database, as a stand-in provider. The
  application never returns card tokens, and never logs card tokens or idempotency owner tokens.
- `FAULT_INJECTION` (honours `X-Fault` by SIGKILLing the process) is test-only and is not set in
  `docker-compose.yml`.

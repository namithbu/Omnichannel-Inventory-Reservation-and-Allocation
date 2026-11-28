# Assessment checklist — P1 Omnichannel inventory reservation and allocation

Every expectation stated in the two source documents, one line each, nothing summarised away:
- **[G]** "Aptos – Coding Guidelines" (Coding Assessment Round: Candidate Guidelines), 2 pages.
- **[Q]** "Aptos Intern Hiring 2027 – Coding Questions", pages 1–2 (common to all problems) and pages 3–4 (P1).
  Pages 5–10 describe P2, P3 and P4; only the parts that apply to every problem are included.

Status is deliberately left unchecked: this file lists what must be true; it does not yet claim anything is.
Where the two documents differ, both versions are listed and the difference is flagged with ⚠️.

---

## 1. Process, dates and submission logistics

### 1.1 About the round [G p1]
- [ ] It is a take-home assignment.
- [ ] Choose **one** of the four problems.
- [ ] Complete it at your own pace.
- [ ] Submit within **24 hours** of receiving the problem set.
- [ ] Evaluators are interested in **how the problem is approached**, **the design choices made**, and **how clearly the work is explained**.

### 1.2 The task in one sentence [Q p1]
- [ ] "Pick one, **design the architecture, build it, deploy it, and prove it works**."
- [ ] "Each problem looks small on the surface; each hides a **hard core problem that only good design solves**."
- [ ] (The PDF numbers the four problems 1, 2, 1, 2 and the deliverables 3–6: typos in the source; the problems are P1–P4.)

### 1.3 Key dates (IST) [G p1]
- [ ] Problem statements shared on: **27 November 2026**.
- [ ] Submission deadline: **28 November 2026, 11:00 PM IST**.
- [ ] Coding evaluation and results: on or before **10 December 2026**.

### 1.4 How it works [G p1]
- [ ] Read all four problem statements (P1–P4).
- [ ] Pick and attempt any one.
- [ ] Total time allotted: 24 hours.
- [ ] Build it and prepare what the problem statement asks for (see "What to submit").
- [ ] Save the work as a zip named with **full name and problem number**.
  - ⚠️ [G] example: `Joe123_P1.zip`; [Q] example: `JoeDane_P1.zip`; [Q] wording: `FullName_P1.zip` ("P1 means Problem 1").
- [ ] Share / email it to **hr.india@aptos.com** before the deadline.

### 1.5 Common rules [Q p1]
- [ ] Choose one problem and complete it in 24 hours.
- [ ] May hand-code or use any code-generation LLM.
- [ ] Originality: if the design or the code is copied, **both** participants are disqualified (whoever copied and whoever shared).
- [ ] **GitHub:** create the project in **your own GitHub account**.
- [ ] **Commit at least every 2 hours**; commit history is part of the evidence.
- [ ] When finished, save as `FullName_P1.zip` and email it to hr.india@aptos.com.
- [ ] Any language and framework may be used.
- [ ] If using Postgres, Redis, Kafka, RabbitMQ or similar: use the **open-source Docker images**.
- [ ] The application may run on any cloud or on the local machine.
- [ ] Build your **own data generator, mock external services, load script and invariant checker**.
- [ ] Keep them in a **`harness/` folder, separate from the application code**.
- [ ] The design document must reflect **your own reasoning**.

### 1.6 Rules [G p2]
- [ ] Work on your own.
- [ ] Keep the problems **and** your solution private.
- [ ] Any programming language and framework.
- [ ] Open-source libraries are fine.
- [ ] Datastores that run in Docker are fine.
- [ ] AI coding tools are allowed.
- [ ] You must be able to **explain every line**.
- [ ] The design doc must be **your own reasoning**.
- [ ] Do not copy from other candidates.
- [ ] Do not share your solution with anyone; copied work is disqualified.
- [ ] Do not share the problem statements outside this process.
- [ ] Submissions after the deadline will not be considered.

### 1.7 Tips [G p2]
- [ ] Read all four problems first, then pick the one you are most comfortable with.
- [ ] Get a simple version working first, then improve it.
- [ ] Write the README as you go, not in the last hour.
- [ ] **Unzip your own file and run it once before you send it.**
- [ ] Submit early; do not wait for the last few minutes.

### 1.8 Questions and next steps [G p2]
- [ ] Questions about the process, dates or submission go to hr.india@aptos.com.
- [ ] Shortlisted candidates get an **in-office interview** invitation by email.
- [ ] The panel may ask you to explain the solution: be ready to walk through **design decisions and code**.
- [ ] Candidates who clear the interview receive offers.

---

## 2. Deliverables (what the zip must contain)

[G p1]: "Your zip must contain the four items listed in the problem statement, inside **one project folder**."
- [ ] Everything is inside a single project folder in the zip.

### 2.1 Design document
- [ ] Length: **1 to 2 pages** [G][Q].
- [ ] Assumptions [G].
- [ ] Component diagram [G][Q].
- [ ] Data model [G][Q].
- [ ] How data is kept consistent [G] / consistency model [Q].
- [ ] What can fail and how it is handled [G] / failure modes and how each is handled [Q].
- [ ] What was left out on purpose [G] / what was deliberately left out [Q].
- [ ] Reflects your own reasoning [G][Q].
- [ ] Names the hard core **before coding starts** (rubric, Strong) [Q p2].
- [ ] Picks a consistency model **on purpose** and states its failure modes (rubric) [Q p2].
- [ ] **The diagram matches what was built** (rubric) [Q p2].

### 2.2 Code with automated tests
- [ ] Automated tests cover the **hard part** of the problem, not just the simple case [G].
- [ ] Tests target the hard core: **concurrency, money, ordering**, not only the happy path [Q].
- [ ] Includes tests that **try to break the design** (rubric, Strong) [Q p2].

### 2.3 Deployment
- [ ] `docker compose up` starts **everything** [G][Q].

### 2.4 README
- [ ] How to run it [G][Q].
- [ ] Its known limits [G][Q].
- [ ] What you would do next with **another week** [Q].
  - ⚠️ [G] lists only "how to run it, its known limits"; [Q] adds "another week". Include all three.

### 2.5 Harness (from the common rules) [Q p1]
- [ ] Data generator — in `harness/`.
- [ ] Mock external services (payment provider) — in `harness/`.
- [ ] Load script — in `harness/`.
- [ ] Invariant checker — in `harness/`.
- [ ] `harness/` is separate from the application code.

---

## 3. Evaluation (how it is scored)

### 3.1 Evaluation focus [G p2]
- [ ] Every submission is assessed using a **common evaluation rubric** (the same for all four problems [Q p2]).
- [ ] **Correctness:** works as described, especially the core technical challenge.
- [ ] **Design & architecture:** well thought out and clearly explained.
- [ ] **Code quality & testing:** maintainable, meaningful test coverage.
- [ ] **Trade-offs & scope:** design decisions, assumptions and limitations clearly communicated.
- [ ] **Documentation & usability:** another engineer can run and evaluate the solution from the README.

### 3.2 Rubric (same for all problems) [Q p2]
| Dimension | Weight | Strong (4) — must meet | Weak (1) — must avoid |
|---|---|---|---|
| Architecture and design | 25 | Names the hard core in the design doc before coding; picks a consistency model on purpose and states its failure modes; diagram matches what was built | Generic layered diagram; hard part appears only during coding or never |
| Correctness of the hard core | 30 | Harness invariants pass under concurrency and chaos; tests that try to break the design | Works with one user; fails or untested under load, retries or restarts |
| Code quality and tests | 15 | Clear module boundaries, small surface area, tests aimed at risk, no dead abstractions | Framework boilerplate, one giant handler, tests only for trivial paths |
| Trade-offs and scoping | 15 | Cuts scope deliberately; explains what was cut and the remaining risk; defends choices under pushback or changes them for a stated reason | Tries everything and finishes nothing; cannot explain why a choice was made |

- [ ] Architecture & design meets every Strong criterion and none of the Weak ones.
- [ ] Correctness of the hard core meets every Strong criterion and none of the Weak ones.
- [ ] Code quality & tests meets every Strong criterion and none of the Weak ones.
- [ ] Trade-offs & scoping meets every Strong criterion and none of the Weak ones.
- [ ] Score = Σ(rating ÷ 4 × weight), out of 100 (the four weights sum to 85; bonuses below).
- [ ] **Pass: 60 or more, with every Level 1 Definition of Done item met.**
- [ ] **Automatic fail:** an invariant broken in the **live harness run** — the PDF's full list: **oversell**, **money that does not add up**, a lost event, or events delivered out of order for one key (the last two are P4-specific; oversell and money apply to P1) — unless the candidate **finds it and explains the cause before the panel does**.
- [ ] Level bonus: completing Level 2 adds up to 5 points.
- [ ] Level bonus: any working Level 3 item adds up to 5 points.
- [ ] Total is capped at 100.

---

## 4. P1 — Omnichannel inventory reservation and allocation [Q p3–4]

Header: **PROBLEM ID: P1 | CONCURRENCY · SAGAS · OPTIMISATION** — the three themes the panel will probe.
- [ ] Concurrency (zero oversell across replicas) is demonstrably solved.
- [ ] Sagas (checkout with compensation and crash recovery) are demonstrably solved.
- [ ] Optimisation (allocation better than greedy, with a stated cost) is demonstrably solved.

### 4.1 Context (scale the solution must assume)
- [ ] Sales channels: web, mobile, and 200 stores.
- [ ] Stock in **5 warehouses** and **200 store backrooms**.
- [ ] A **10-minute flash sale on 50 scarce SKUs**.
- [ ] Past failures to prevent: **oversold 1,800 units**; **split many orders into 3–4 shipments**; **stock locked by abandoned carts for hours**.
- [ ] The engine **reserves, pays for and allocates every order**.

### 4.2 Requirements
- [ ] `POST /reservations` holds a cart's lines for **5 minutes**.
- [ ] Expired holds return to available stock **without anyone calling an API**.
- [ ] `POST /checkout` runs, in order: **confirm reservation → charge payment → allocate fulfilment nodes → confirm the order**.
- [ ] Payment is a **mock**: **15% decline**, **5% timeout with an unknown result**.
- [ ] **Every failure must undo exactly what was done before it.**
- [ ] Choose fulfilment nodes so the order ships in the **fewest shipments first**, then the **shortest total distance**.
- [ ] Each node keeps **safety stock** that online orders cannot use.
- [ ] **Every write** takes an **Idempotency-Key**.
- [ ] A replay returns the **original result**, **even if the first call is still running**.
- [ ] Runs on **two replicas**.
- [ ] A replica can be killed with **`kill -9` during checkout**.

### 4.3 The hard core (each must be solved and explained)
- [ ] **Zero oversell across replicas without one global lock** on the inventory table.
- [ ] A payment timeout is **neither success nor failure**: design how "unknown" is represented and resolved (e.g. reconcile, query or hold).
- [ ] Allocation is **set-cover-style**; naive greedy splits shipments. Show a **better approach** and **its cost (time limit or search bound)**.
- [ ] Explain **saga recovery after a crash**: **what state is persisted**, and **who resumes the saga**.

### 4.4 Completion levels
**Level 1 — pass bar (all required to pass)**
- [ ] Reserve with expiry.
- [ ] Zero oversell on two replicas.
- [ ] Checkout saga with undo on decline.
- [ ] Idempotency keys on every write.

**Level 2 — strong (up to +5)**
- [ ] Correct handling of payment "unknown".
- [ ] Allocation beats greedy on the harness split-shipment test set.
- [ ] Recovers after `kill -9` with no leaked reservations.

**Level 3 — exceptional (any working item, up to +5)**
- [ ] Hot-SKU handling (sharded stock counters or a queue per SKU) **with measured throughput gain**.
- [ ] Allocation explanation API ("why this node").

### 4.5 Worked examples ("Use these examples to check expected behaviour. The harness tests these cases and many more like them")
| # | Scenario | Given / when | Expected result |
|---|---|---|---|
| E1 | Hold and expiry | SKU A at W1 has 10 available; a cart reserves 3, shopper leaves | Immediately: **7 available, 3 reserved**. After 5 minutes, **without an API call**: **10 available, 0 reserved** |
| E2 | Last-unit race | SKU B has 1 unit; two shoppers **check out** in the same millisecond, **one on each replica** | **Exactly one 201 Created**; the other **409 OUT_OF_STOCK**. **Sold = 1, never 2** |
| E3 | Payment declined | Reservation confirmed, payment declined | Reservation **released**, **no allocation**, order state **PAYMENT_DECLINED**, stock back to its **prior level** |
| E4 | Payment unknown | Payment call times out; provider may or may not have charged | **Do not release stock or confirm**. Set **PAYMENT_UNKNOWN** and **reconcile with the provider**. If charged → continue to allocation; if not → release and fail |
| E5 | Fewest shipments | Order 1×A, 1×B, 1×C. W1 (10 km) has A, B; S7 (5 km) has C; W2 (40 km) has A, B, C | Ship everything from **W2 in one shipment**. Greedy "nearest per line" uses W1 + S7 and is **wrong** |
| E6 | Safety stock | S7 has 3 of A, safety stock 2 | Only **1** unit at S7 is available online; a request for 2 **must use another node** |
| E7 | Idempotent replay | `POST /checkout` with `Idempotency-Key: k-77` retried **before the first call finishes** | Retry **waits for or returns** the first call's result: **same order ID and status code**; **only one order** exists |
| E8 | Crash mid-saga | R1 killed with `kill -9` **after payment succeeds but before allocation** | **R2 (or R1 after restart)** finds the persisted saga and **finishes allocation**; **no stock stays reserved forever** |

- [ ] E1 behaves exactly as specified.
- [ ] E2 behaves exactly as specified (status codes **201** and **409 OUT_OF_STOCK**, across both replicas).
- [ ] E3 behaves exactly as specified (state name **PAYMENT_DECLINED**).
- [ ] E4 behaves exactly as specified (state name **PAYMENT_UNKNOWN**; reconciliation; both branches).
- [ ] E5 behaves exactly as specified.
- [ ] E6 behaves exactly as specified.
- [ ] E7 behaves exactly as specified (concurrent retry, same order ID and status code, one order).
- [ ] E8 behaves exactly as specified (other replica **or** restarted one finishes allocation).
- [ ] "Many more like them": the harness exercises variants of each case, not only the literal examples.

### 4.6 Definition of done (all must pass in the live harness run)
- [ ] The harness fires **5,000 concurrent checkouts** across **50 SKUs**, with stock for **about 1,200 units**.
- [ ] For **every SKU and node**: **sold + reserved + available = initial**.
- [ ] **No node falls below safety stock.**
- [ ] **No order is allocated to a node without stock.**
- [ ] Replaying **500 random idempotency keys** returns **identical responses** and creates **no new orders**.
- [ ] The panel **kills one replica mid-run**; **after 6 minutes, reserved stock is 0** and the invariant still holds.
- [ ] On the harness allocation set, split-shipment rate is **at or below the printed greedy baseline** (Level 2: **strictly below**).
- [ ] The greedy baseline is actually **printed** by the harness.

---

## 5. Cross-cutting expectations implied by the rubric and rules
- [ ] Works under **load**, **retries** and **restarts** (rubric Weak (1) wording to avoid) [Q p2].
- [ ] Harness invariants pass under **concurrency and chaos** [Q p2].
- [ ] No "one giant handler"; clear module boundaries; small surface area; no dead abstractions [Q p2].
- [ ] Scope cuts are deliberate and documented with their remaining risk [Q p2].
- [ ] Every choice can be defended under pushback, or was changed for a stated reason [Q p2].
- [ ] Another engineer can run and evaluate everything from the README alone [G p2].
- [ ] The solution works after **unzipping the submitted file** and running it once [G p2].
- [ ] Problem statements and the solution are not shared publicly (repository private; PDFs not committed) [G p2].

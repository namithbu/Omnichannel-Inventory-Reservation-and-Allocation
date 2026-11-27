# Test and harness results

_Filled in from Phase 3 onwards. Each entry records the command, the date, and the result. Raw outputs
are stored in `docs/evidence/`._

| Check | Definition of Done item | Command | Result |
|---|---|---|---|
| Unit + integration tests | Hard core covered by tests | _TBD_ | _not run_ |
| 5,000 concurrent checkouts | `sold + reserved + available = initial` per SKU and node | _TBD_ | _not run_ |
| Safety stock / allocation validity | No node below safety stock; no allocation without stock | _TBD_ | _not run_ |
| 500 idempotency replays | Identical responses, no new orders | _TBD_ | _not run_ |
| `kill -9` mid-run | Reserved stock = 0 after 6 minutes, invariants hold | _TBD_ | _not run_ |
| Allocation vs greedy | Split-shipment rate strictly below greedy | _TBD_ | _not run_ |

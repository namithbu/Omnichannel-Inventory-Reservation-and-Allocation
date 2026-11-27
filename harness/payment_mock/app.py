"""Mock payment provider (harness, not application code).

Phase 2 provides only the running service and its health endpoint. Phase 6 adds the provider contract
from docs/DESIGN.md assumption A16:
  POST /charges            charge, deduplicated by payment_ref (15% decline, 5% timeout with unknown result)
  GET  /charges/{ref}      CHARGED | DECLINED | VOIDED | NOT_FOUND
  POST /charges/{ref}/void refund a captured charge, or tombstone an unseen ref
  GET  /charges            full ledger, for the invariant checker
"""
from fastapi import FastAPI

app = FastAPI(title="Payment provider mock")


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "payment-mock"}

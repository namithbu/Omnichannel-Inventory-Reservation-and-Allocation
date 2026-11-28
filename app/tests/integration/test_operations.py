"""Operational behaviour (Phase 10): structured transition logs and lease hand-over on shutdown."""
from __future__ import annotations

import asyncio
import json
import logging

import pytest

from inventory.checkout import CheckoutRequest, process_checkout
from inventory.logs import JsonFormatter
from inventory.saga_worker import claim_due, recover_once, release_own_leases
from tests.integration.test_checkout_saga import hold, recover_all, saga, settings, started_order  # noqa: F401

pytestmark = pytest.mark.integration

SECRET = "tok_ok"


def events(caplog, name=None):
    out = [r for r in caplog.records if getattr(r, "fields", None)]
    return [r for r in out if r.fields.get("event") == name] if name else out


def test_checkout_lifecycle_is_traceable_and_never_logs_the_card(settings, world, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    w = world.seed([("A", "N1", 5)], km={"N1": 3})

    async def main():
        async with saga(settings, actor="t:1/checkout") as ctx, saga(settings, actor="t:1/recovery") as rec:
            ok = await process_checkout(ctx, w.new_key(), CheckoutRequest(
                SECRET, (await hold(ctx, w, {"A": 2})).reservation_id))
            unknown = await process_checkout(ctx, w.new_key(), CheckoutRequest(
                "tok_timeout_charged", (await hold(ctx, w, {"A": 1})).reservation_id))
            await recover_all(rec, w)
            return json.loads(ok.body)["order_id"], json.loads(unknown.body)["order_id"]
    ok_id, unknown_id = asyncio.run(main())

    def chain(order_id):
        return [(r.fields["from"], r.fields["to"]) for r in events(caplog, "order.transition")
                if str(r.fields["order_id"]) == order_id]
    assert chain(ok_id) == [(None, "PAYMENT_PENDING"), ("PAYMENT_PENDING", "PAID"), ("PAID", "CONFIRMED")]
    assert chain(unknown_id) == [(None, "PAYMENT_PENDING"), ("PAYMENT_PENDING", "PAYMENT_UNKNOWN"),
                                 ("PAYMENT_UNKNOWN", "PAID"), ("PAID", "CONFIRMED")]
    # Who did each step: the handler, then the recovery worker for the unknown one.
    actors = {r.fields["actor"].split("/")[1] for r in events(caplog, "order.transition")
              if str(r.fields["order_id"]) == unknown_id and r.fields["to"] in ("PAID", "CONFIRMED")}
    assert actors == {"recovery"}
    assert [str(r.fields["order_id"]) for r in events(caplog, "order.allocated")] == [ok_id, unknown_id]
    assert {r.fields["result"] for r in events(caplog, "payment.charge")} == {"CHARGED", "UNKNOWN"}
    assert any(r.fields["to"] == "HELD" for r in events(caplog, "reservation.transition"))

    # Sensitive data: render every record exactly as production would and look for the card token.
    rendered = [JsonFormatter("t").format(r) for r in caplog.records]
    assert not any(SECRET in line for line in rendered)
    assert not any("owner_token" in line or "card_token" in line for line in rendered)


def test_shutdown_hands_this_processes_leases_to_others_immediately(settings, world):  # noqa: F811
    w = world.seed([("A", "N1", 5)], km={"N1": 3})

    async def main():
        async with saga(settings, actor="me:1/recovery") as mine, saga(settings, actor="other:2/recovery") as other:
            await started_order(mine, w, {"A": 1}, charge_token="tok_ok", paid=True)   # PAID, lease 10 s
            w.expire_order_leases()
            assert len(await claim_due(mine)) == 1               # "me" now holds a fresh 10 s lease
            assert await recover_once(other) == []               # nobody else may touch it ...
            released = await release_own_leases(mine.pool, ("me:1/recovery", "me:1/checkout"))
            not_mine = await release_own_leases(mine.pool, ("someone-else/recovery",))
            return released, not_mine, await recover_once(other)  # ... until "me" shuts down
    released, not_mine, outcomes = asyncio.run(main())
    assert (released, not_mine) == (1, 0)
    assert outcomes == ["confirmed"]
    w.assert_invariants()

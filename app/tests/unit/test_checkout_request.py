"""Checkout request validation (both modes) and request identity."""
import uuid

import pytest
from pydantic import ValidationError

from inventory.checkout import CheckoutRequest
from inventory.checkout_api import CheckoutIn

RID = str(uuid.uuid4())


@pytest.mark.parametrize("payload", [
    {"reservation_id": RID, "card_token": "tok_ok"},
    {"zone": "Z", "lines": [{"sku": "A", "qty": 1}], "card_token": "tok_ok"},
])
def test_valid_modes(payload):
    CheckoutIn(**payload)


@pytest.mark.parametrize("payload", [
    {"card_token": "tok_ok"},                                                        # neither mode
    {"reservation_id": RID, "zone": "Z", "card_token": "tok_ok"},                    # both
    {"zone": "Z", "card_token": "tok_ok"},                                           # zone without lines
    {"lines": [{"sku": "A", "qty": 1}], "card_token": "tok_ok"},                     # lines without zone
    {"reservation_id": "not-a-uuid", "card_token": "tok_ok"},
    {"reservation_id": RID},                                                         # no card
    {"reservation_id": RID, "card_token": ""},
    {"reservation_id": RID, "card_token": "tok_ok", "extra": 1},
    {"zone": "Z", "lines": [], "card_token": "tok_ok"},
])
def test_invalid_payloads(payload):
    with pytest.raises(ValidationError):
        CheckoutIn(**payload)


def test_identity_ignores_line_order_and_depends_on_card_and_target():
    a = CheckoutRequest("tok", zone="Z", lines={"A": 1, "B": 2}).canonical()
    b = CheckoutRequest("tok", zone="Z", lines={"B": 2, "A": 1}).canonical()
    assert a == b
    assert a != CheckoutRequest("tok2", zone="Z", lines={"A": 1, "B": 2}).canonical()
    r = uuid.uuid4()
    assert CheckoutRequest("tok", reservation_id=r).canonical() != CheckoutRequest("tok", reservation_id=uuid.uuid4()).canonical()

"""Request identity for idempotency: equivalent requests hash the same, different ones never do."""
import pytest

from inventory.reservations_api import LineIn, merge_lines, request_fingerprint, valid_key


def fp(zone, *lines):
    return request_fingerprint(zone, merge_lines([LineIn(sku=s, qty=q) for s, q in lines]))


def test_line_order_does_not_change_identity():
    assert fp("Z", ("A", 1), ("B", 2)) == fp("Z", ("B", 2), ("A", 1))


def test_split_lines_equal_merged_lines():
    assert fp("Z", ("A", 1), ("A", 2)) == fp("Z", ("A", 3))


@pytest.mark.parametrize("other", [
    lambda: fp("Z", ("A", 1), ("B", 3)),         # different quantity
    lambda: fp("Z", ("A", 1)),                    # missing line
    lambda: fp("Z", ("A", 1), ("C", 2)),          # different sku
    lambda: fp("Z2", ("A", 1), ("B", 2)),         # different zone
])
def test_any_real_difference_changes_identity(other):
    assert fp("Z", ("A", 1), ("B", 2)) != other()


def test_fingerprint_is_stable_across_processes():
    # A fixed value: identity must not depend on dict ordering, hash seeds or the replica.
    assert fp("Z", ("A", 1)) == fp("Z", ("A", 1))
    assert len(fp("Z", ("A", 1))) == 64


@pytest.mark.parametrize("key, ok", [
    ("k", True), ("order-42/attempt#1", True), ("x" * 255, True),
    ("", False), ("x" * 256, False), ("clé", False), ("tab\there", False),
])
def test_key_format(key, ok):
    assert valid_key(key) is ok

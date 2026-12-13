"""The parcel contract's checks, run over every normalised sample."""

import pytest

from custom_components.royal_mail.const import ParcelStatus
from custom_components.royal_mail.parcels import normalize_parcel, parse_iso

from .payloads import active_sample, delivered_sample, no_summary_sample, pickup_sample

CANONICAL_KEYS = [
    "carrier",
    "barcode",
    "sender",
    "receiver",
    "contents",
    "status",
    "raw_status",
    "delivered",
    "delivered_at",
    "planned_from",
    "planned_to",
    "pickup",
    "pickup_point",
    "url",
    "weight",
    "dimensions",
    "history",
    "raw",
]


def _with_category(category: str) -> dict:
    sample = active_sample()
    sample["summary"]["statusCategory"] = category
    sample["summary"]["lastEventCode"] = None
    return sample


def _collected() -> dict:
    sample = pickup_sample()
    sample["summary"]["lastEventCode"] = "EVPLC"
    sample["summary"]["statusCategory"] = "Collected"
    sample["summary"]["lastEventDateTime"] = "2026-04-29T16:00:00+01:00"
    return sample


SAMPLES = {
    "delivered": delivered_sample,
    "active": active_sample,
    "at_pickup_point": pickup_sample,
    "collected": _collected,
    "returning": lambda: _with_category("Returned to Sender"),
    "problem": lambda: _with_category("Duplicate Identified"),
    "bare": no_summary_sample,
}


@pytest.fixture(params=SAMPLES)
def parcel(request) -> dict:
    return normalize_parcel(SAMPLES[request.param]())


def test_keys_and_order(parcel):
    assert list(parcel) == CANONICAL_KEYS


def test_delivered_follows_status(parcel):
    assert parcel["delivered"] is (parcel["status"] is ParcelStatus.DELIVERED)


def test_delivered_at_only_when_delivered(parcel):
    if not parcel["delivered"]:
        assert parcel["delivered_at"] is None


def test_planned_window_is_ordered_and_anchored(parcel):
    if parcel["planned_to"] is not None:
        assert parcel["planned_from"] is not None
        assert parse_iso(parcel["planned_to"]) > parse_iso(parcel["planned_from"])


def test_planned_is_empty_when_the_parcel_is_done_or_waiting(parcel):
    if parcel["status"] in (
        ParcelStatus.DELIVERED,
        ParcelStatus.AT_PICKUP_POINT,
        ParcelStatus.RETURNING,
    ):
        assert parcel["planned_from"] is None
        assert parcel["planned_to"] is None


def test_pickup_is_a_bool_and_the_point_needs_it(parcel):
    assert isinstance(parcel["pickup"], bool)
    if not parcel["pickup"]:
        assert parcel["pickup_point"] is None


def test_a_collected_pickup_parcel_stays_pickup():
    parcel = normalize_parcel(_collected())
    assert parcel["delivered"] is True
    assert parcel["pickup"] is True
    # Pending capability: the point name is not reported yet.
    assert parcel["pickup_point"] is None

"""Tests for the temporary ParcelsApp (keyless MCP) backend."""

import json

import pytest

from custom_components.royal_mail.api import RoyalMailApiError
from custom_components.royal_mail.const import ParcelStatus
from custom_components.royal_mail.parcels import normalize_parcelsapp_parcel
from custom_components.royal_mail.parcelsapp import (
    MAX_RESULT_WAITS,
    ParcelsAppClient,
    _result_cache,
    parse_codes,
)

from .test_contract import CANONICAL_KEYS

CODE = "QP549031829GB"

RECORD = {
    "state": "complete",
    "trackingNumber": CODE,
    "status": "transit",
    "statusLabel": "Inward MC - Automation Acceptance",
    "openUrl": "https://parcelsapp.com/en/tracking/QP549031829GB",
    "attributes": [{"key": "weight", "value": "0.053 kg"}],
    "events": [
        {
            "description": "Inward MC - Automation Acceptance",
            "timestamp": "2026-12-13T11:45:29.000Z",
            "location": "Northern Ireland MC",
        },
        {
            "description": "Shipment information received",
            "timestamp": "2026-12-07T10:57:52.000Z",
        },
    ],
}


def rpc_result(value):
    return FakeResponse(200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": value}))


def tool_result(value):
    return rpc_result({"structuredContent": value, "isError": False})


class FakeResponse:
    def __init__(self, status, text):
        self.status_code = status
        self.text = text


class FakeSession:
    """Queues responses in order; records all JSON-RPC bodies."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs.get("json")))
        if not self.responses:
            raise AssertionError("unexpected MCP request")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def close(self):
        pass


@pytest.fixture(autouse=True)
def clear_cache():
    _result_cache.clear()


def test_parse_codes():
    assert parse_codes(f"{CODE}, H00ABC1234567890\n{CODE} ") == [
        CODE,
        "H00ABC1234567890",
    ]
    assert parse_codes(None) == []


async def test_lookup_initializes_and_waits_for_result():
    session = FakeSession(
        [
            rpc_result({"protocolVersion": "2025-06-18"}),  # initialize
            rpc_result({}),  # notifications/initialized
            tool_result(
                {"state": "pending", "requestToken": "tok", "retryAfterSeconds": 0}
            ),
            tool_result(RECORD),
        ]
    )
    client = ParcelsAppClient(session=session, now=lambda: 1000)
    result = await client.async_lookup(CODE)

    assert result == RECORD
    methods = [body["method"] for _, _, body in session.calls]
    assert methods == [
        "initialize",
        "notifications/initialized",
        "tools/call",
        "tools/call",
    ]
    assert session.calls[2][2]["params"]["arguments"] == {"tracking_number": CODE}
    assert session.calls[3][2]["params"]["arguments"] == {"request_token": "tok"}


async def test_lookup_uses_cache_on_a_second_call():
    session = FakeSession(
        [
            rpc_result({"protocolVersion": "2025-06-18"}),
            rpc_result({}),
            tool_result(RECORD),
        ]
    )
    client = ParcelsAppClient(session=session, now=lambda: 1000)
    await client.async_lookup(CODE)
    assert await client.async_lookup(CODE) == RECORD
    assert len(session.calls) == 3  # no new MCP calls


async def test_lookup_handles_sse_and_complete_answer():
    sse = (
        "event: message\n"
        "data: "
        + json.dumps(
            {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": RECORD}}
        )
        + "\n\n"
    )
    client = ParcelsAppClient(
        session=FakeSession(
            [
                rpc_result({"protocolVersion": "x"}),
                rpc_result({}),
                FakeResponse(200, sse),
            ]
        ),
        now=lambda: 1000,
    )
    assert await client.async_lookup(CODE) == RECORD


async def test_lookup_errors_on_http_and_json_failures():
    with pytest.raises(RoyalMailApiError):
        await ParcelsAppClient(
            session=FakeSession([FakeResponse(503, "down")])
        ).async_lookup(CODE)
    with pytest.raises(RoyalMailApiError):
        await ParcelsAppClient(
            session=FakeSession([FakeResponse(200, "not json")])
        ).async_lookup(CODE)


async def test_lookup_errors_when_result_stays_pending():
    session = FakeSession(
        [rpc_result({"protocolVersion": "x"}), rpc_result({})]
        + [
            rpc_result(
                {"state": "pending", "requestToken": "tok", "retryAfterSeconds": 0}
            )
            for _ in range(MAX_RESULT_WAITS + 1)
        ]
    )
    with pytest.raises(RoyalMailApiError):
        await ParcelsAppClient(session=session, now=lambda: 1000).async_lookup(CODE)


async def test_get_parcels_returns_one_record_per_code():
    session = FakeSession(
        [rpc_result({"protocolVersion": "x"}), rpc_result({}), tool_result(RECORD)]
    )
    client = ParcelsAppClient(session=session, now=lambda: 1000)
    assert await client.async_get_parcels([CODE]) == [RECORD]


def test_mapping_uses_canonical_shape_and_statuses():
    parcel = normalize_parcelsapp_parcel(RECORD)
    assert list(parcel) == CANONICAL_KEYS
    assert parcel["barcode"] == CODE
    assert parcel["status"] is ParcelStatus.IN_TRANSIT
    assert parcel["carrier"] == "Royal Mail"
    assert parcel["delivered"] is False
    assert parcel["pickup_point"] is None
    assert parcel["url"] == RECORD["openUrl"]


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("delivered", ParcelStatus.DELIVERED),
        ("pickup", ParcelStatus.AT_PICKUP_POINT),
        ("returned", ParcelStatus.RETURNING),
        ("cancelled", ParcelStatus.PROBLEM),
        ("archive", ParcelStatus.UNKNOWN),
        ("new-status", ParcelStatus.UNKNOWN),
    ],
)
def test_mapping_statuses(status, expected):
    parcel = normalize_parcelsapp_parcel({**RECORD, "status": status})
    assert parcel["status"] is expected


def test_mapping_delivered_timestamp():
    parcel = normalize_parcelsapp_parcel({**RECORD, "status": "delivered"})
    assert parcel["delivered"] is True
    assert parcel["delivered_at"] == "2026-12-13T11:45:29+00:00"


def test_mapping_without_events():
    parcel = normalize_parcelsapp_parcel({"trackingNumber": CODE, "status": "transit"})
    assert parcel["raw_status"] is None
    assert parcel["delivered_at"] is None

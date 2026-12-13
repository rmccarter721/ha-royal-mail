"""Sample Royal Mail tracked-item payloads shared by the test modules.

Shaped like the merged record the API client hands to the coordinator: a
tracked-items history entry (``mailPieceId``, ``alias``) plus the item's
summary. Values are the documented shape with placeholder codes and personal
data removed.
"""

from __future__ import annotations

ACTIVE_CODE = "AB123456789GB"
DELIVERED_CODE = "CD987654321GB"


def event(event_code: str, event_datetime, event_name: str) -> dict:
    """One entry of Royal Mail's event timeline."""
    return {
        "eventCode": event_code,
        "eventDateTime": event_datetime,
        "eventName": event_name,
    }


def summary(
    *,
    status_category: str = "In Transit",
    event_code: str | None = "EVGPD",
    event_name: str | None = "Due to be delivered today",
    event_time: str | None = "2026-04-29T08:46:00+01:00",
    location: str | None = "Example Delivery Office",
    product: str = "Royal Mail Tracked 48",
    description: str | None = None,
    summary_line: str | None = None,
) -> dict:
    """A tracked item's summary, as the website's web API returns it."""
    return {
        "productId": "TO4",
        "productName": product,
        "productDescription": "Aims to deliver within 2-3 days with online tracking",
        "originCountryName": "United Kingdom",
        "destinationCountryName": "United Kingdom",
        "lastEventCode": event_code,
        "lastEventName": event_name,
        "lastEventDateTime": event_time,
        "lastEventLocationName": location,
        "statusCategory": status_category,
        "statusDescription": description or status_category,
        "summaryLine": summary_line or event_name,
        "detailedStatusCategory": status_category,
    }


def merged(
    code: str,
    *,
    summary_data: dict | None = None,
    alias: str | None = None,
    sender: str | None = None,
) -> dict:
    """A history entry merged with its summary, as ``async_get_parcels`` returns."""
    return {
        "mailPieceId": code,
        "alias": alias,
        "lastAccessedTimestamp": 1760259000000,
        "carrierShortName": "RM",
        "carrierFullName": "Royal Mail Group Ltd",
        "summary": summary_data,
        "greenCredentials": {"totalCO2e": 205, "dataAccuracy": "Average"},
        "preadvice": {"senderName": sender} if sender else None,
    }


def delivered_sample(code: str = DELIVERED_CODE) -> dict:
    """A delivered parcel."""
    return merged(
        code,
        sender="Example Shop",
        summary_data=summary(
            status_category="Delivered",
            event_code="EVKOP",
            event_name="Delivered by",
            event_time="2026-04-29T13:12:42+01:00",
            description="Delivered",
            summary_line="Your item was delivered on 29-04-2026.",
        ),
    )


def active_sample(code: str = ACTIVE_CODE) -> dict:
    """An out-for-delivery parcel."""
    return merged(
        code,
        summary_data=summary(
            status_category="In Transit",
            event_code="EVGPD",
            event_name="Due to be delivered today",
            event_time="2026-04-29T08:46:00+01:00",
            description="Ready for delivery",
        ),
    )


def pickup_sample(code: str = ACTIVE_CODE) -> dict:
    """A parcel waiting at a collection point."""
    return merged(
        code,
        summary_data=summary(
            status_category="In Transit",
            event_code="EVPLA",
            event_name="Available for collection",
            event_time="2026-04-29T09:30:00+01:00",
            location="Example Post Office",
            description="Available for collection",
        ),
    )


def registered_sample(code: str = ACTIVE_CODE) -> dict:
    """A parcel the sender has announced but Royal Mail has not scanned."""
    return merged(
        code,
        summary_data=summary(
            status_category="We're expecting it",
            event_code="EVAIE",
            event_name="Sender preparing item",
            event_time=None,
            location=None,
        ),
    )


def no_summary_sample(code: str = ACTIVE_CODE) -> dict:
    """A tracked code Royal Mail has no tracking for yet."""
    return merged(code)

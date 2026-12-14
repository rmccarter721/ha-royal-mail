"""Canonical parcel shape, status mapping and list helpers.

Everything in this module is a **pure function** — no I/O, no Home Assistant
objects beyond the config entry's options. That is deliberate: it keeps the
carrier-specific mapping (which you rewrite per carrier) apart from the
coordinator (which is nearly identical everywhere), and it makes the mapping
trivially unit-testable without spinning up HA.

Royal Mail is described by an event code plus a status category, so the
carrier-specific parts are the four maps at the top and the field lookups in
:func:`normalize_parcel`. Everything else — timestamp parsing, the history
builder, the sort contract, the delivered filter, the one-shot warning for
unmapped statuses — is suite-wide machinery and should be left alone.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, date, datetime, time, timedelta, tzinfo
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry

from .const import (
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    DEFAULT_DELIVERED_FILTER_AMOUNT,
    DEFAULT_DELIVERED_FILTER_TYPE,
    HISTORY_MAX_EVENTS,
    NEW_ISSUE_URL,
    TRACKING_URL,
    ParcelStatus,
)

_LOGGER = logging.getLogger(__name__)

# Royal Mail's status vocabulary, mapped onto the contract.
#
# A status category that says the item went wrong wins over everything else:
# a returned item's last event is an ordinary one, such as "Delivered by"
# when it reaches the sender. Categories are lowercased for comparison.
_PRIORITY_CATEGORIES: dict[str, ParcelStatus] = {
    "returned to sender": ParcelStatus.RETURNING,
    "duplicate identified": ParcelStatus.PROBLEM,
    "restricted or prohibited contents": ParcelStatus.PROBLEM,
}

# Tracking event codes that name a state outright. Anything else falls back
# to the summary's status category.
_EVENT_STATUSES: dict[str, ParcelStatus] = {
    "EVAIE": ParcelStatus.REGISTERED,
    "EVAIP": ParcelStatus.REGISTERED,
    "EVGPD": ParcelStatus.OUT_FOR_DELIVERY,
    "EVKPD": ParcelStatus.OUT_FOR_DELIVERY,
    "EVKNA": ParcelStatus.PROBLEM,
    "EVKNR": ParcelStatus.PROBLEM,
    "EVNDA": ParcelStatus.AT_PICKUP_POINT,
    "EVKLS": ParcelStatus.AT_PICKUP_POINT,
    "EVPLA": ParcelStatus.AT_PICKUP_POINT,
    "EVKOP": ParcelStatus.DELIVERED,
    "EVKSF": ParcelStatus.DELIVERED,
    "EVKSP": ParcelStatus.DELIVERED,
    "EVPLC": ParcelStatus.DELIVERED,
    "EVPLF": ParcelStatus.DELIVERED,
    "EVJIC": ParcelStatus.IN_TRANSIT,
}

# Fallback for codes not listed above, from the summary's statusCategory.
# "Ready for Delivery" stays in transit: it has not left the delivery office
# yet, and EVGPD is the code that means it is on its way today.
_CATEGORY_STATUSES: dict[str, ParcelStatus] = {
    "we're expecting it": ParcelStatus.REGISTERED,
    "we've got it": ParcelStatus.IN_TRANSIT,
    "left origin country": ParcelStatus.IN_TRANSIT,
    "in customs": ParcelStatus.IN_TRANSIT,
    "released from customs": ParcelStatus.IN_TRANSIT,
    "left the uk": ParcelStatus.IN_TRANSIT,
    "in transit": ParcelStatus.IN_TRANSIT,
    "ready for delivery": ParcelStatus.IN_TRANSIT,
    "delivery attempted": ParcelStatus.PROBLEM,
    "pending": ParcelStatus.IN_TRANSIT,
    "delivered": ParcelStatus.DELIVERED,
    "collected": ParcelStatus.DELIVERED,
    "no status": ParcelStatus.UNKNOWN,
}

# Codes that mean the item waits at a collection point, so ``pickup`` stays
# true once it has been collected.
_PICKUP_CODES = frozenset({"EVNDA", "EVKLS", "EVPLA", "EVPLC", "EVPLF"})

# Categories that likewise mean the route ends at a pickup point — notably
# "Collected", which only arrives via the category fallback when the event
# code is unmapped, so the code set alone would miss it.
_PICKUP_CATEGORIES = frozenset({"collected"})

# Status codes we have already warned about, so each unmapped one is logged
# only once per HA session instead of on every poll.
_unmapped_statuses_logged: set[str] = set()

# Pre-1.0 assumptions not yet confirmed on a real parcel (guessed event-code
# mapping, pickup inference, timestamp shapes). Each logs once per HA
# session, structure only — never a parcel's values, which may identify it.
_assumptions_logged: set[str] = set()


def _warn_assumption(key: str, detail: str) -> None:
    """Log an unconfirmed mapping assumption once, with the issue link."""
    if key in _assumptions_logged:
        return
    _assumptions_logged.add(key)
    _LOGGER.warning(
        "Unconfirmed Royal Mail mapping — please report what you saw: %s\n  %s: %s",
        NEW_ISSUE_URL,
        key,
        detail,
    )


def _warn_unmapped_status(code: str) -> None:
    """Log an unmapped carrier status once, with a copy-paste issue link."""
    if code in _unmapped_statuses_logged:
        return
    _unmapped_statuses_logged.add(code)
    _LOGGER.warning(
        "Unrecognised Royal Mail status — help us map it. Open an issue "
        "and paste this line: %s\n  status=%s → reported as 'unknown'",
        NEW_ISSUE_URL,
        code,
    )


def map_parcel_status(code: str | None, category: str | None = None) -> ParcelStatus:
    """Map Royal Mail's event code and status category to a canonical status.

    ``None`` (a not-yet-scanned parcel) reports ``unknown`` silently; an
    unrecognised code or category reports ``unknown`` with a one-shot warning.
    """
    category_key = (category or "").strip().lower()
    if (priority := _PRIORITY_CATEGORIES.get(category_key)) is not None:
        return priority
    if code and (mapped := _EVENT_STATUSES.get(code.upper())) is not None:
        return mapped
    if category_key:
        if (mapped := _CATEGORY_STATUSES.get(category_key)) is not None:
            if code and code.upper() not in _EVENT_STATUSES:
                _warn_assumption(
                    "category_fallback",
                    "status mapped from category; event code not in map",
                )
            return mapped
        _warn_unmapped_status(f"{code or ''} / {category}")
        return ParcelStatus.UNKNOWN
    if code:
        _warn_unmapped_status(code)
    return ParcelStatus.UNKNOWN


def map_event_status(code: str | None) -> ParcelStatus | None:
    """Map a history entry's event code to a canonical status, or ``None``.

    Unmapped codes keep ``status: null`` on the history entry (rather than
    ``unknown``, so a consumer can tell "no mapping" from "mapped to unknown")
    and warn once, reusing the parcel-status one-shot set.
    """
    if not code:
        return None
    mapped = _EVENT_STATUSES.get(code.upper())
    if mapped is not None:
        return mapped
    _warn_unmapped_status(code)
    return None


def parse_iso(value: str | None) -> datetime | None:
    """Parse an ISO 8601 string to an aware datetime, or ``None`` on failure.

    Naive values are treated as UTC so a list always sorts without crashing on
    a mixed set.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        _warn_assumption("timestamp", "unparseable timestamp shape")
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def to_iso_timestamp(value: Any) -> str | None:
    """Return an ISO 8601 string for an API timestamp field.

    Numbers are treated as **epoch milliseconds** — the common case for the
    consumer APIs in this suite. Strings pass through untouched; their
    consumers are guarded by :func:`parse_iso`. Adjust the numeric branch if
    your carrier stamps in seconds.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000, tz=UTC).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    return str(value)


def format_dimensions(
    length: float | None, width: float | None, height: float | None
) -> dict[str, Any] | None:
    """Return the canonical ``dimensions`` dict, or ``None`` when incomplete.

    Units contract: **centimetres**, with ``text`` pre-formatted as
    ``"L x W x H cm"`` (integer values, lowercase ``x``) so dashboards can show
    a dimension without doing their own formatting. Convert before calling if
    the carrier reports millimetres or inches.
    """
    if length is None or width is None or height is None:
        return None
    return {
        "length": length,
        "width": width,
        "height": height,
        "text": f"{round(length)} x {round(width)} x {round(height)} cm",
    }


def build_history(
    events: list | None, *, max_events: int = HISTORY_MAX_EVENTS
) -> list[dict]:
    """Build the canonical ``history`` list from Royal Mail's event list.

    Each entry is ``{timestamp, status, raw_status}`` — identical across all
    suite carriers, and top-level (not under ``raw``) so it survives the
    aggregator's ``strip_raw()``. ``raw_status`` is the event's own text, or
    its code when the API has no human-readable text. Sorted oldest → newest
    and capped to the most recent ``max_events``.
    """
    parseable: list[tuple[datetime, dict]] = []
    unparseable: list[dict] = []
    for event in events or []:
        if not isinstance(event, dict):
            continue
        timestamp = to_iso_timestamp(event.get("eventDateTime"))
        if not timestamp:
            continue
        entry = {
            "timestamp": timestamp,
            "status": map_event_status(event.get("eventCode")),
            "raw_status": event.get("eventName") or event.get("eventCode"),
        }
        parsed = parse_iso(timestamp)
        if parsed is None:
            unparseable.append(entry)
        else:
            parseable.append((parsed, entry))
    parseable.sort(key=lambda item: item[0])
    ordered = [entry for _, entry in parseable] + unparseable
    return ordered[-max_events:]


def tracking_url(tracking_code: str | None) -> str | None:
    """Construct the consumer tracking deep-link for a parcel."""
    if not tracking_code:
        return None
    return TRACKING_URL.format(tracking_code=tracking_code)


def _moment(value: Any, zone: tzinfo) -> tuple[datetime, bool, str] | None:
    """Return ``(aware datetime, date_only, text)`` for a carrier time, or ``None``.

    A naive time or a bare date gets ``zone``; an aware time keeps its offset
    and, when it came in as a string, its own spelling.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        moment = datetime.combine(value, time.min, tzinfo=zone)
        return moment, True, moment.isoformat()
    elif isinstance(value, str) and value:
        try:
            if len(value) == 10:
                moment = datetime.combine(
                    date.fromisoformat(value), time.min, tzinfo=zone
                )
                return moment, True, moment.isoformat()
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo:
            return parsed, False, value
    else:
        return None
    moment = parsed if parsed.tzinfo else parsed.replace(tzinfo=zone)
    return moment, False, moment.isoformat()


def _end_of_day(moment: datetime, zone: tzinfo) -> datetime:
    local = moment.astimezone(zone)
    return datetime.combine(local.date(), time(23, 59, 59), tzinfo=zone)


def planned_window(
    start: Any, end: Any, *, zone: tzinfo
) -> tuple[str | None, str | None]:
    """Return ``(planned_from, planned_to)`` in the canonical window shape.

    ``start`` and ``end`` are ISO strings, dates or datetimes, or ``None``; an
    epoch number must be converted first (see ``to_iso_timestamp``). A window
    keeps both ends. One moment with a time ends at ``23:59:59`` the same local
    day; a date covers ``00:00:00`` to ``23:59:59``; two dates run from the
    first day's start to the last day's end. Equal values are one moment,
    reversed values are swapped, and ``planned_to`` is never set without
    ``planned_from``. ``zone`` is the carrier's own zone: it dates naive times
    and bare dates and decides which day a moment ends on, so a ``Z`` moment
    still ends on the carrier's local day. When nothing is left of that day
    after the moment, there is no ``planned_to``.
    """
    first = _moment(start, zone)
    last = _moment(end, zone)
    if first is None:
        first, last = last, None
    if first is None:
        return None, None

    def closing(moment: tuple[datetime, bool, str]) -> datetime:
        return _end_of_day(moment[0], zone) if moment[1] else moment[0]

    if last is not None and closing(last) < first[0]:
        first, last = last, first
    if last is not None and closing(last) == first[0]:
        last = None

    if last is None:
        end_of_day = _end_of_day(first[0], zone)
        return first[2], end_of_day.isoformat() if end_of_day > first[0] else None
    return first[2], closing(last).isoformat() if last[1] else last[2]


_NO_WINDOW_STATUSES = frozenset(
    {ParcelStatus.AT_PICKUP_POINT, ParcelStatus.RETURNING, ParcelStatus.DELIVERED}
)


def planned_for_status(
    status: ParcelStatus, planned_from: str | None, planned_to: str | None
) -> tuple[str | None, str | None]:
    """Empty the delivery window once the parcel is at its destination or done."""
    if status in _NO_WINDOW_STATUSES:
        return None, None
    return planned_from, planned_to


def is_pickup(
    route_flag: bool | None,
    status: ParcelStatus,
    event_statuses: Iterable[ParcelStatus | None] = (),
) -> bool:
    """Whether the delivery route ends at a pickup point.

    The carrier's own route flag wins; otherwise the parcel having reached
    ``AT_PICKUP_POINT`` at any point counts, so the value survives collection.
    """
    if route_flag:
        return True
    return status is ParcelStatus.AT_PICKUP_POINT or any(
        event is ParcelStatus.AT_PICKUP_POINT for event in event_statuses
    )


def normalize_parcel(raw: dict, *, include_history: bool = False) -> dict:
    """Return a carrier-agnostic parcel dict with the payload under ``raw``.

    ``raw`` is one merged tracked item: the history entry's ``mailPieceId``
    and ``alias`` plus the item's untouched ``summary`` (``None`` while Royal
    Mail has no tracking for it yet). The keys of the returned dict are the
    contract: every carrier in the suite returns exactly these, in this order.
    """
    tracking_code = raw.get("mailPieceId")
    summary = raw.get("summary") or {}
    status = map_parcel_status(
        summary.get("lastEventCode"), summary.get("statusCategory")
    )
    delivered = status is ParcelStatus.DELIVERED

    delivered_at = None
    if delivered and (moment := parse_iso(summary.get("lastEventDateTime"))):
        delivered_at = moment.isoformat()

    code = (summary.get("lastEventCode") or "").upper()
    category_key = (summary.get("statusCategory") or "").strip().lower()
    pickup = (
        is_pickup(None, status)
        or code in _PICKUP_CODES
        or category_key in _PICKUP_CATEGORIES
    )
    if pickup:
        # Guessed until a real collection parcel confirms it (pre-1.0); the
        # point's name stays pending — see pickup_point below.
        _warn_assumption(
            "pickup",
            "pickup inferred from event code/category; point name unconfirmed",
        )

    return {
        "carrier": "Royal Mail",
        "barcode": tracking_code,
        "sender": _clean((raw.get("preadvice") or {}).get("senderName")),
        "receiver": None,
        "contents": None,
        "status": status,
        "raw_status": (
            _clean(summary.get("statusDescription"))
            or _clean(summary.get("lastEventName"))
            or _clean(summary.get("statusCategory"))
        ),
        "delivered": delivered,
        "delivered_at": delivered_at,
        # The summary carries no expected delivery window; the live-tracking
        # page has one, but only on the day of delivery.
        "planned_from": None,
        "planned_to": None,
        "pickup": pickup,
        # Pending capability: the summary's lastEventLocationName is the last
        # scan location, which may be a depot rather than the collection
        # point, so it is not reported as one until a real parcel confirms it.
        "pickup_point": None,
        "url": tracking_url(tracking_code),
        # The tracked-items summary has no weight, size or item description.
        "weight": None,
        "dimensions": None,
        # The summary is not a timeline and the client sets no events, so
        # there is no history to report even when the option is on.
        "history": None,
        "raw": raw,
    }


def sort_parcels_by_ts(
    parcels: list[dict], key_field: str, *, descending: bool = False
) -> list[dict]:
    """Return normalised parcels sorted by the ISO timestamp at ``key_field``.

    The suite's sort contract: incoming/outgoing ascending on ``planned_from``,
    delivered descending on ``delivered_at``. Parcels whose value is missing or
    unparseable always sort to the end, regardless of ``descending``.
    """
    with_ts: list[tuple[datetime, dict]] = []
    without_ts: list[dict] = []
    for parcel in parcels:
        parsed = parse_iso(parcel.get(key_field))
        if parsed is None:
            without_ts.append(parcel)
        else:
            with_ts.append((parsed, parcel))
    with_ts.sort(key=lambda item: item[0], reverse=descending)
    return [parcel for _, parcel in with_ts] + without_ts


def apply_delivered_filter(parcels: list[dict], entry: ConfigEntry) -> list[dict]:
    """Trim the delivered list per the entry's retention option.

    ``parcels`` must already be sorted newest-first. ``days`` keeps deliveries
    from the last N days (an unparseable ``delivered_at`` is kept rather than
    silently dropped); the ``parcels`` type keeps the N most recent. Parcels
    stay *tracked* either way — this only controls what the delivered sensor
    shows.
    """
    options = entry.options
    filter_type = options.get(CONF_DELIVERED_FILTER_TYPE, DEFAULT_DELIVERED_FILTER_TYPE)
    amount = int(
        options.get(CONF_DELIVERED_FILTER_AMOUNT, DEFAULT_DELIVERED_FILTER_AMOUNT)
    )
    if filter_type == "days":
        cutoff = datetime.now(UTC) - timedelta(days=amount)
        return [
            parcel
            for parcel in parcels
            if (parsed := parse_iso(parcel.get("delivered_at"))) is None
            or parsed >= cutoff
        ]
    return parcels[:amount]


def _clean(value: Any) -> str | None:
    """Strip the website's **bold** markup and blank values."""
    if not isinstance(value, str):
        return None
    return value.replace("**", "").strip() or None


# ParcelsApp's seven normalized statuses -> the suite's eight canonical ones.
# "arrived" is still in progress (an international arrival, not a pickup), so
# it maps to in_transit. Unknown values follow the contract too.
_PARCELSAPP_STATUSES: dict[str, ParcelStatus] = {
    "transit": ParcelStatus.IN_TRANSIT,
    "arrived": ParcelStatus.IN_TRANSIT,
    "pickup": ParcelStatus.AT_PICKUP_POINT,
    "delivered": ParcelStatus.DELIVERED,
    "returned": ParcelStatus.RETURNING,
    "cancelled": ParcelStatus.PROBLEM,
    "archive": ParcelStatus.UNKNOWN,
}


def normalize_parcelsapp_parcel(raw: dict) -> dict:
    """Map one ParcelsApp MCP record onto the canonical parcel shape.

    This backend is a temporary workaround (see README). It publishes the
    same keys, in the same order, as :func:`normalize_parcel`, so every
    sensor, event and automation works unchanged.
    """
    # The API masks the number ("QP5…29GB"), so the configured code wins.
    code = raw.get("_requested_code") or raw.get("trackingNumber") or ""
    status = _PARCELSAPP_STATUSES.get(
        str(raw.get("status") or "").casefold(), ParcelStatus.UNKNOWN
    )
    events = raw.get("events") or []
    latest = events[0] if events and isinstance(events[0], dict) else {}
    delivered = status is ParcelStatus.DELIVERED
    delivered_at = None
    if delivered and (moment := parse_iso(latest.get("timestamp"))):
        delivered_at = moment.isoformat()

    sender = None
    for attribute in raw.get("attributes") or []:
        if isinstance(attribute, dict) and attribute.get("key") == "sender":
            sender = _clean(attribute.get("value"))

    return {
        "carrier": "Royal Mail",
        "barcode": code,
        "sender": sender,
        "receiver": None,
        "contents": None,
        "status": status,
        "raw_status": (
            _clean(raw.get("statusLabel")) or _clean(latest.get("description"))
        ),
        "delivered": delivered,
        "delivered_at": delivered_at,
        # ParcelsApp's MCP result carries no trustworthy delivery window.
        "planned_from": None,
        "planned_to": None,
        "pickup": status is ParcelStatus.AT_PICKUP_POINT,
        # Pending capability — see CAPABILITIES / PENDING_CAPABILITIES.
        "pickup_point": None,
        "url": _clean(raw.get("openUrl")) or tracking_url(code),
        "weight": None,
        "dimensions": None,
        "history": None,
        "raw": raw,
    }

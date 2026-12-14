"""Client for the keyless ParcelsApp MCP tracking tool.

Temporary workaround backend: Royal Mail's own public tracking lookup is
hCaptcha-gated and its login POSTs are refused by Akamai, so this integration
can instead ask ParcelsApp to look up tracking codes with an ordinary,
keyless MCP call. No account, no credentials, no captcha.

MCP uses JSON-RPC over HTTP. Responses may be plain JSON or SSE-framed; both
are handled. Each lookup is asynchronous: ``track_shipment`` returns a
request token, then ``get_tracking_result`` returns the finished record.

This module has no Home Assistant imports so it can be tested on its own.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from curl_cffi.requests import AsyncSession

from .api import RoyalMailApiError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

MCP_URL = "https://parcelsapp.com/mcp"
TOOL_TRACK = "track_shipment"
TOOL_RESULT = "get_tracking_result"

# ParcelsApp's anonymous tier allows one *live* unique number per rolling UTC
# hour per IP. Cached lookups do not consume that allowance, so results are
# kept here for an hour and re-used on later polls.
LIVE_LIMIT_SECONDS = 3600
MAX_RESULT_WAITS = 12

# Statuses after which ParcelsApp publishes nothing more, so a live lookup on
# them would waste the hourly allowance.
FINAL_STATUSES = frozenset({"delivered", "returned", "cancelled", "archive"})

_result_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def _is_final(record: dict[str, Any] | None) -> bool:
    """Whether a cached record is in a state that will not change again."""
    if not record:
        return False
    return str(record.get("status") or "").casefold() in FINAL_STATUSES


def parse_codes(value: object) -> list[str]:
    """Parse the comma/newline-separated tracking-code field into a list."""
    if not isinstance(value, str):
        return []
    parts = [part.strip().upper() for part in value.replace("\n", ",").split(",")]
    return list(dict.fromkeys(part for part in parts if part))


class ParcelsAppClient:
    """Look up tracking codes through the keyless ParcelsApp MCP endpoint."""

    def __init__(
        self,
        session: AsyncSession | None = None,
        *,
        now: Any = time.time,
        postal_code: str | None = None,
    ) -> None:
        """Create the client, with an optional injectable HTTP session.

        ``postal_code`` is the destination postcode. Passing it makes every
        lookup a live carrier check instead of a cached answer.
        """
        self._session = session or AsyncSession(impersonate="chrome")
        self._now = now
        self._postal_code = postal_code or None
        self._initialized = False
        self._request_id = 0

    async def async_close(self) -> None:
        """Close the HTTP session."""
        await self._session.close()

    async def _rpc(self, method: str, params: dict[str, Any] | None = None) -> Any:
        """Send one JSON-RPC message and return its ``result``."""
        self._request_id += 1
        body: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": self._request_id,
            "method": method,
        }
        if params is not None:
            body["params"] = params
        try:
            response = await self._session.request(
                "POST",
                MCP_URL,
                json=body,
                headers={
                    # suite: allow browser user-agent (ParcelsApp's MCP gateway
                    # refuses clients whose UA does not match Chrome's TLS)
                    "User-Agent": (
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/150.0.0.0 Safari/537.36"
                    ),
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                },
                timeout=30,
            )
        except Exception as err:
            raise RoyalMailApiError(f"ParcelsApp MCP: {err}") from err
        if response.status_code >= 400:
            raise RoyalMailApiError(
                f"ParcelsApp MCP returned HTTP {response.status_code}",
                status_code=response.status_code,
            )
        text = response.text or ""
        try:
            payload = json.loads(text)
        except ValueError:
            # Streamable HTTP may answer with SSE: the last ``data:`` line is
            # the JSON-RPC message.
            lines = [
                line[5:].strip()
                for line in text.splitlines()
                if line.startswith("data:")
            ]
            if not lines:
                raise RoyalMailApiError("ParcelsApp MCP returned no JSON") from None
            try:
                payload = json.loads(lines[-1])
            except ValueError as err:
                raise RoyalMailApiError("ParcelsApp MCP returned invalid JSON") from err
        if "error" in payload:
            raise RoyalMailApiError(f"ParcelsApp MCP error: {payload['error']}")
        return payload.get("result")

    async def _async_initialize(self) -> None:
        """Perform the MCP handshake once per session."""
        if self._initialized:
            return
        await self._rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": DOMAIN, "version": "1"},
            },
        )
        # The initialized message is a notification, not a method call: it
        # carries no id and the server answers 202 with an empty body. Sending
        # it with an id gets "Method not found" from ParcelsApp.
        try:
            await self._session.request(
                "POST",
                MCP_URL,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                },
                timeout=30,
            )
        except Exception as err:  # noqa: BLE001 - notifications are best-effort
            _LOGGER.debug("ParcelsApp ignored the initialized notification: %s", err)
        self._initialized = True

    async def _tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Call an MCP tool and return its structured content."""
        result = await self._rpc("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise RoyalMailApiError(f"ParcelsApp tool {name} failed")
        structured = result.get("structuredContent") or {}
        if not structured:
            for part in result.get("content") or []:
                if part.get("type") == "text":
                    try:
                        structured = json.loads(part["text"])
                        break
                    except ValueError:
                        continue
        if not structured:
            raise RoyalMailApiError(f"ParcelsApp tool {name} returned no data")
        return structured

    def seed(self, records: dict[str, dict[str, Any]]) -> None:
        """Preload last-known records (persisted across a restart).

        They are stored as stale, so the next poll refreshes the code whose
        turn it is instead of trusting them.
        """
        for code, record in (records or {}).items():
            if isinstance(record, dict) and code not in _result_cache:
                _result_cache[code] = (0.0, record)

    def last_record(self, code: str) -> dict[str, Any] | None:
        """Return the newest record for a code, however old.

        With one live lookup per poll, a rotation means most codes are older
        than the freshness window at every poll. Returning the last known
        record keeps the parcel and its sensors alive between turns; only the
        refreshed code gets new data.
        """
        cached = _result_cache.get(code)
        return cached[1] if cached else None

    def cached(self, code: str) -> dict[str, Any] | None:
        """Return a cached record that is still fresh, else ``None``."""
        cached = _result_cache.get(code)
        if cached and self._now() - cached[0] < LIVE_LIMIT_SECONDS:
            return cached[1]
        return None

    async def async_lookup(self, code: str, *, force: bool = False) -> dict[str, Any]:
        """Look up one code, waiting for the asynchronous result.

        Results cached within ``LIVE_LIMIT_SECONDS`` are returned immediately
        and do not consume the anonymous one-live-number-per-hour allowance.
        ``force`` skips that cache and performs a live lookup.
        """
        if not force and (hit := self.cached(code)) is not None:
            return hit

        await self._async_initialize()
        arguments: dict[str, Any] = {"tracking_number": code}
        if self._postal_code:
            arguments["postal_code"] = self._postal_code
        started = await self._tool(TOOL_TRACK, arguments)
        token = started.get("requestToken")
        if started.get("state") == "complete" or not token:
            record = started
        else:
            record = started
            for _ in range(MAX_RESULT_WAITS):
                delay = int(record.get("retryAfterSeconds") or 5)
                await asyncio.sleep(min(delay, 30))
                record = await self._tool(TOOL_RESULT, {"request_token": token})
                if record.get("state") != "pending":
                    break
            else:
                raise RoyalMailApiError("ParcelsApp lookup stayed pending")
        if record.get("state") == "error" or record.get("shipment", {}).get("error"):
            raise RoyalMailApiError("ParcelsApp could not look up this parcel")
        _result_cache[code] = (self._now(), record)
        return record

    async def async_get_parcels(
        self, codes: list[str], *, refresh_code: str | None = None
    ) -> list[dict[str, Any]]:
        """Return records for every code, refreshing at most one live.

        The anonymous tier allows one live lookup per rolling hour per IP, so
        a poll refreshes a single code (``refresh_code``) and answers the rest
        from cache. A code with no cache yet is looked up live only when no
        refresh was requested, which covers the first run for a single code.
        """
        records: list[dict[str, Any]] = []
        failed = 0
        for code in codes:
            try:
                if code == refresh_code:
                    record = await self.async_lookup(code, force=True)
                    records.append({**record, "_requested_code": code})
                    continue
                last = self.last_record(code)
                if last is not None:
                    records.append({**last, "_requested_code": code})
                elif refresh_code is None:
                    record = await self.async_lookup(code)
                    records.append({**record, "_requested_code": code})
            except RoyalMailApiError as err:
                # One unknown or failing code must not take the whole entry
                # down; the other parcels keep updating.
                failed += 1
                _LOGGER.warning("Could not look up %s: %s", code, err)
        if codes and failed == len(codes) and not records:
            raise RoyalMailApiError("ParcelsApp could not look up any tracking code")
        return records

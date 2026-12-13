"""Tests for Royal Mail setup and unload."""

import json
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.royal_mail as CLIENT_MOD
from custom_components.royal_mail.api import (
    RoyalMailApiClient,
    RoyalMailApiError,
    RoyalMailAuthError,
)
from custom_components.royal_mail.const import CONF_SESSION, DOMAIN

from .payloads import ACTIVE_CODE, active_sample
from .test_api import (
    API,
    CLIENT_ID,
    CONFIG_PAYLOAD,
    HISTORY,
    LOGIN_PAGE,
    SUMMARY,
    WEB,
    FakeResponse,
    FakeSession,
    _jwt,
)

EMAIL = "user@example.test"
CLIENT = "custom_components.royal_mail.api.RoyalMailApiClient"


def _entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title=EMAIL,
        unique_id=EMAIL,
        data={CONF_EMAIL: EMAIL, CONF_PASSWORD: "hunter2"},
    )


async def test_setup_and_unload(hass):
    entry = _entry()
    entry.add_to_hass(hass)

    with (
        patch(f"{CLIENT}.async_resume_session", new=AsyncMock(return_value={})),
        patch(
            f"{CLIENT}.async_get_parcels",
            new=AsyncMock(return_value=[active_sample()]),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED

    incoming = hass.states.get("sensor.royal_mail_incoming_parcels")
    assert incoming is not None
    assert incoming.state == "1"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_rejected_credentials_start_reauth(hass):
    entry = _entry()
    entry.add_to_hass(hass)

    with patch(
        f"{CLIENT}.async_resume_session",
        new=AsyncMock(side_effect=RoyalMailAuthError("HTTP 401")),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert any(
        flow["context"]["source"] == "reauth"
        for flow in hass.config_entries.flow.async_progress()
    )


@pytest.mark.parametrize(
    "error",
    [RoyalMailApiError("HTTP 500")],
)
async def test_outage_retries_instead_of_reauth(hass, error):
    """A 5xx must retry with backoff — never push the user into reauth."""
    entry = _entry()
    entry.add_to_hass(hass)

    with patch(f"{CLIENT}.async_resume_session", new=AsyncMock(side_effect=error)):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not hass.config_entries.flow.async_progress()


async def test_setup_retries_when_first_refresh_fails(hass):
    """The first refresh runs in __init__.py, before platforms are forwarded.

    A failure there fails the whole entry (SETUP_RETRY) instead of — too late —
    half-setting-up the entry from a forwarded platform.
    """
    entry = _entry()
    entry.add_to_hass(hass)

    with (
        patch(f"{CLIENT}.async_resume_session", new=AsyncMock(return_value={})),
        patch(
            f"{CLIENT}.async_get_parcels",
            new=AsyncMock(side_effect=RoyalMailApiError("HTTP 503")),
        ),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_failed_platform_setup_closes_the_session(hass):
    """Every failed-setup path must close the per-entry session, or each retry
    leaks one."""
    entry = _entry()
    entry.add_to_hass(hass)

    with (
        patch(f"{CLIENT}.async_resume_session", new=AsyncMock(return_value={})),
        patch(
            f"{CLIENT}.async_get_parcels",
            new=AsyncMock(return_value=[active_sample()]),
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new=AsyncMock(side_effect=RuntimeError("platform blew up")),
        ),
        patch("curl_cffi.requests.AsyncSession.close", new=AsyncMock()) as close,
    ):
        # Home Assistant catches the platform error itself and marks the entry
        # failed; what matters here is that the session went with it.
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    close.assert_awaited()


async def test_per_parcel_sensor_spawn_and_remove(hass):
    entry = _entry()
    entry.add_to_hass(hass)

    parcels = AsyncMock(return_value=[active_sample()])
    with (
        patch(f"{CLIENT}.async_resume_session", new=AsyncMock(return_value={})),
        patch(f"{CLIENT}.async_get_parcels", new=parcels),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        registry = er.async_get(hass)
        assert registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_{ACTIVE_CODE}"
        )

        # The next poll returns a different parcel: the summary sensor spawns a
        # new per-parcel sensor and removes the stale one via the registry.
        parcels.return_value = [active_sample("EXAMPLE222222")]
        await entry.runtime_data.coordinator.async_request_refresh()
        await hass.async_block_till_done()

        assert registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_EXAMPLE222222"
        )
        assert (
            registry.async_get_entity_id(
                "sensor", DOMAIN, f"{entry.entry_id}_{ACTIVE_CODE}"
            )
            is None
        )


async def test_setup_resumes_the_saved_session_without_a_login(hass):
    """Setup must not burn a login when the saved session still works.

    Royal Mail blocks repeated logins, so a restart/reload resumes the
    cached session; the login form is only posted when it has expired.
    """
    entry = _entry()
    entry.add_to_hass(hass)

    resume = AsyncMock(return_value={"userId": "user-1", "email": EMAIL})
    login = AsyncMock(side_effect=AssertionError("login form must not be posted"))
    with (
        patch(f"{CLIENT}.async_resume_session", new=resume),
        patch(f"{CLIENT}.async_login", new=login),
        patch(
            f"{CLIENT}.async_get_parcels",
            new=AsyncMock(return_value=[active_sample()]),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    resume.assert_awaited_once()
    login.assert_not_awaited()


async def test_setup_with_a_saved_session_never_posts_a_login(hass):
    """An entry carrying a saved session loads and polls without the login
    form — a restart after any successful sign-in must not burn another.

    The fake session has no login route at all: any POST would fail the
    test with "unexpected request".
    """
    # produce a real saved session with a throwaway sign-in over a fake
    # session of its own
    source = FakeSession()
    source.route("GET", f"{WEB}/login", FakeResponse(200, LOGIN_PAGE))
    source.route(
        "POST",
        f"{WEB}/login",
        FakeResponse(200, "welcome", url=f"{WEB}/?check_logged_in=1"),
        cookie=("SSESSabc", "session-value"),
    )
    source.route(
        "GET",
        "spalp/rml_track_and_trace/json",
        FakeResponse(200, json.dumps(CONFIG_PAYLOAD)),
    )
    source.route(
        "GET",
        f"{WEB}/user-data/jwt-token",
        FakeResponse(200, json.dumps({"jwt_token": _jwt()})),
    )
    signed_in = RoyalMailApiClient(EMAIL, "hunter2", session=source)
    await signed_in.async_login()
    saved_state = signed_in.state
    await signed_in.async_close()

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=EMAIL,
        unique_id=EMAIL,
        data={
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: "hunter2",
            CONF_SESSION: saved_state,
        },
    )
    entry.add_to_hass(hass)

    session = FakeSession()
    session.route(
        "GET",
        "spalp/rml_track_and_trace/json",
        FakeResponse(200, json.dumps(CONFIG_PAYLOAD)),
    )
    session.route(
        "GET",
        f"{WEB}/user-data/jwt-token",
        FakeResponse(200, json.dumps({"jwt_token": _jwt()})),
    )
    session.route(
        "GET",
        f"{API}user/user-1/history/{CLIENT_ID}",
        FakeResponse(200, json.dumps(HISTORY)),
    )
    session.route("GET", f"{API}summary", FakeResponse(200, json.dumps(SUMMARY)))
    real_client = CLIENT_MOD.RoyalMailApiClient

    def factory(*args, **kwargs):
        kwargs["session"] = session
        return real_client(*args, **kwargs)

    with patch("custom_components.royal_mail.RoyalMailApiClient", new=factory):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.royal_mail_incoming_parcels") is not None
    assert not any(call[0] == "POST" for call in session.calls)

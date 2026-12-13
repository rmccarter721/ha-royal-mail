"""Tests for the Royal Mail config and options flow."""

from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.royal_mail.api import RoyalMailApiError, RoyalMailAuthError
from custom_components.royal_mail.const import (
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    CONF_INCLUDE_HISTORY,
    CONF_LOGIN_LINK,
    CONF_SESSION,
    CONF_SESSION_COOKIE,
    DOMAIN,
)

from .payloads import active_sample

EMAIL = "user@example.test"
CLIENT = "custom_components.royal_mail.api.RoyalMailApiClient"
PASSWORD = "hunter2"
CREDENTIALS = {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}

LOGIN = "custom_components.royal_mail.config_flow.RoyalMailApiClient.async_login"


def _entry(email: str = EMAIL) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title=email,
        unique_id=email,
        data={CONF_EMAIL: email, CONF_PASSWORD: PASSWORD},
        options={
            CONF_DELIVERED_FILTER_TYPE: "days",
            CONF_DELIVERED_FILTER_AMOUNT: 7,
            CONF_INCLUDE_HISTORY: False,
        },
    )


# ---------------------------------------------------------------------------
# user step
# ---------------------------------------------------------------------------


async def test_user_flow_creates_entry(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["step_id"] == "user"

    with patch(LOGIN, new=AsyncMock(return_value={"accountId": "abc"})):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CREDENTIALS
        )

    assert result["type"] == "create_entry"
    assert result["title"] == EMAIL
    assert result["data"][CONF_EMAIL] == EMAIL
    assert result["data"][CONF_PASSWORD] == PASSWORD
    assert CONF_SESSION in result["data"]  # the fresh session is saved


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (RoyalMailAuthError("HTTP 401"), "invalid_auth"),
        (RoyalMailApiError("HTTP 500"), "cannot_connect"),
        # A refused login (temporary block / Akamai 403 on the login POST)
        # must not look like an outage or bad credentials.
        (RoyalMailApiError("refused", retry_after=1800), "blocked"),
        (RoyalMailApiError("login returned HTTP 403", status_code=403), "blocked"),
    ],
)
async def test_user_flow_surfaces_errors(hass, error, expected):
    """Bad credentials and an outage must not look the same to the user."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    with patch(LOGIN, new=AsyncMock(side_effect=error)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CREDENTIALS
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": expected}


async def test_user_flow_aborts_on_duplicate_account(hass):
    _entry().add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    with patch(LOGIN, new=AsyncMock(return_value={})):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CREDENTIALS
        )

    assert result["type"] == "abort"
    assert result["reason"] == "already_configured"


# ---------------------------------------------------------------------------
# reauth
# ---------------------------------------------------------------------------


async def test_reauth_form_names_the_account(hass):
    """The reauth description interpolates {account}; it must be passed."""
    entry = _entry()
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)

    assert result["step_id"] == "reauth_confirm"
    # HA adds its own "name" placeholder alongside ours.
    assert result["description_placeholders"]["account"] == EMAIL


async def test_user_flow_lowercases_the_unique_id(hass):
    """The same account typed with different casing must not double-register."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    with patch(LOGIN, new=AsyncMock(return_value={})):
        await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_EMAIL: "User@Example.Test", CONF_PASSWORD: PASSWORD},
        )

    entries = hass.config_entries.async_entries(DOMAIN)
    assert [entry.unique_id for entry in entries] == ["user@example.test"]


async def test_reauth_updates_the_password(hass):
    entry = _entry()
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"

    with patch(LOGIN, new=AsyncMock(return_value={})):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: "new-password"}
        )
        await hass.async_block_till_done()

    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new-password"


async def test_reauth_rejects_a_different_account(hass):
    """Entering another account's credentials must not silently rebind."""
    entry = _entry()
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    with patch(LOGIN, new=AsyncMock(return_value={})):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_EMAIL: "someone-else@example.test", CONF_PASSWORD: PASSWORD},
        )

    assert result["type"] == "abort"
    assert result["reason"] == "wrong_account"
    assert entry.data[CONF_EMAIL] == EMAIL


async def test_reauth_surfaces_invalid_credentials(hass):
    entry = _entry()
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    with patch(LOGIN, new=AsyncMock(side_effect=RoyalMailAuthError("HTTP 401"))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CREDENTIALS
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_auth"}


async def test_reauth_surfaces_connection_errors(hass):
    entry = _entry()
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    with patch(LOGIN, new=AsyncMock(side_effect=RoyalMailApiError("HTTP 500"))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CREDENTIALS
        )

    assert result["errors"] == {"base": "cannot_connect"}


# ---------------------------------------------------------------------------
# options
# ---------------------------------------------------------------------------


async def test_options_flow_reloads_with_the_new_options(hass):
    entry = _entry()
    entry.add_to_hass(hass)

    seen = []
    real_schedule = hass.config_entries.async_schedule_reload

    def _record(entry_id):
        seen.append(dict(entry.options))
        return real_schedule(entry_id)

    with (
        patch(f"{CLIENT}.async_resume_session", new=AsyncMock(return_value={})),
        patch(
            f"{CLIENT}.async_get_parcels",
            new=AsyncMock(return_value=[active_sample()]),
        ),
        patch.object(hass.config_entries, "async_schedule_reload", side_effect=_record),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["step_id"] == "init"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "delivered": {
                    CONF_DELIVERED_FILTER_TYPE: "parcels",
                    CONF_DELIVERED_FILTER_AMOUNT: 5,
                },
            },
        )
        await hass.async_block_till_done()

    expected = {
        CONF_DELIVERED_FILTER_TYPE: "parcels",
        CONF_DELIVERED_FILTER_AMOUNT: 5,
    }
    assert result["type"] == "create_entry"
    assert result["data"] == expected
    # The reload must see the saved options, not the ones from before the form.
    assert seen == [expected]


# ---------------------------------------------------------------------------
# session cookie
# ---------------------------------------------------------------------------


async def test_user_flow_accepts_a_session_cookie_without_a_login(hass):
    """A pasted cookie validates with GETs only and lands in the entry data."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    verify = AsyncMock(return_value={})
    login = AsyncMock(side_effect=AssertionError("login form must not be posted"))
    with (
        patch(f"{CLIENT}.async_verify_session_cookie", new=verify),
        patch(f"{CLIENT}.async_login", new=login),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_SESSION_COOKIE: "SSESSabc=cookie-value",
            },
        )

    assert result["type"] == "create_entry"
    assert result["data"][CONF_SESSION_COOKIE] == "SSESSabc=cookie-value"
    verify.assert_awaited_once()
    login.assert_not_awaited()


async def test_a_rejected_session_cookie_shows_invalid_session(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    with patch(
        f"{CLIENT}.async_verify_session_cookie",
        new=AsyncMock(side_effect=RoyalMailAuthError("nope")),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_SESSION_COOKIE: "SSESSabc=expired",
            },
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_session"}


async def test_a_malformed_session_cookie_shows_invalid_session(hass):
    """A bad format is refused locally, with no network attempt."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    with patch(
        f"{CLIENT}.async_verify_session_cookie",
        new=AsyncMock(side_effect=AssertionError("must not run")),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_SESSION_COOKIE: "just-a-value",
            },
        )

    assert result["errors"] == {"base": "invalid_session"}


async def test_reauth_accepts_a_session_cookie(hass):
    entry = _entry()
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    with patch(f"{CLIENT}.async_verify_session_cookie", new=AsyncMock(return_value={})):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_SESSION_COOKIE: "SSESSabc=fresh",
            },
        )
        await hass.async_block_till_done()

    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_SESSION_COOKIE] == "SSESSabc=fresh"


# ---------------------------------------------------------------------------
# one-time login link
# ---------------------------------------------------------------------------


async def test_user_flow_accepts_a_one_time_login_link(hass):
    """A pasted reset link validates with GETs only, and the session is saved
    so setup never has to post the refused login form."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    verify = AsyncMock(return_value={})
    login = AsyncMock(side_effect=AssertionError("login form must not be posted"))
    with (
        patch(f"{CLIENT}.async_verify_login_link", new=verify),
        patch(f"{CLIENT}.async_login", new=login),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_LOGIN_LINK: "https://www.royalmail.com/user/reset/1/2/3/login",
            },
        )

    assert result["type"] == "create_entry"
    # the single-use link must not be kept
    assert CONF_LOGIN_LINK not in result["data"]
    assert CONF_SESSION in result["data"]
    verify.assert_awaited_once()
    login.assert_not_awaited()


async def test_a_used_login_link_shows_invalid_link(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    with patch(
        f"{CLIENT}.async_verify_login_link",
        new=AsyncMock(side_effect=RoyalMailAuthError("used")),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_LOGIN_LINK: "https://www.royalmail.com/user/reset/1/2/3/login",
            },
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_link"}


async def test_a_foreign_login_link_shows_invalid_link(hass):
    """A wrong-domain or malformed link is refused locally, network-free."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    with patch(
        f"{CLIENT}.async_verify_login_link",
        new=AsyncMock(side_effect=ValueError("not a royalmail.com link")),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_LOGIN_LINK: "https://example.test/user/reset/1/2/3/login",
            },
        )

    assert result["errors"] == {"base": "invalid_link"}


async def test_reauth_accepts_a_one_time_login_link(hass):
    entry = _entry()
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    with patch(f"{CLIENT}.async_verify_login_link", new=AsyncMock(return_value={})):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_LOGIN_LINK: "https://www.royalmail.com/user/reset/1/2/4/login",
            },
        )
        await hass.async_block_till_done()

    assert result["reason"] == "reauth_successful"
    assert CONF_LOGIN_LINK not in entry.data
    assert CONF_SESSION in entry.data

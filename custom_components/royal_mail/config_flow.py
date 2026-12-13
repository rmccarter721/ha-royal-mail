"""Config flow for the Royal Mail parcel tracker integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector
import voluptuous as vol

from .api import (
    RoyalMailApiClient,
    RoyalMailApiError,
    RoyalMailAuthError,
    state_from_session_cookie,
)
from .const import (
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    CONF_LOGIN_LINK,
    CONF_SESSION,
    CONF_SESSION_COOKIE,
    DEFAULT_DELIVERED_FILTER_AMOUNT,
    DEFAULT_DELIVERED_FILTER_TYPE,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


def _error_key(err: RoyalMailApiError) -> str:
    """Map a sign-in failure to a form error the user can act on.

    A refused login (Royal Mail's temporary block, or its Akamai edge
    answering the login POST with 403 for a flagged connection) is not a
    connectivity problem and must not be presented as one: retrying at once
    only prolongs the block.
    """
    _LOGGER.warning("Royal Mail sign-in validation failed: %s", err)
    if err.retry_after is not None or err.status_code == 403:
        return "blocked"
    return "cannot_connect"


_PASSWORD_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)


# Royal Mail signs in with the account's e-mail address and password. Two
# optional escape hatches exist for connections whose sign-in POSTs Royal
# Mail's bot protection refuses: the one-time login link from the site's
# "forgotten password" email (recommended — sign in once in your browser,
# paste the link) and the browser's SSESS session cookie (advanced). Both
# establish the session with GETs only.
_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): str,
        vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
        vol.Optional(CONF_LOGIN_LINK): str,
        vol.Optional(CONF_SESSION_COOKIE): _PASSWORD_SELECTOR,
    }
)


class RoyalMailConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the UI-driven configuration flow for the Royal Mail integration."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> RoyalMailOptionsFlowHandler:
        """Return the options flow handler."""
        return RoyalMailOptionsFlowHandler()

    async def _validate(
        self,
        email: str,
        password: str,
        session_cookie: str | None = None,
        login_link: str | None = None,
    ) -> dict[str, Any]:
        """Validate credentials or an escape hatch; return the client state.

        The returned state carries the fresh session, so the entry sets up
        by resuming it instead of signing in again — which matters when the
        login form is refused for this connection.
        """
        if session_cookie:
            # Cookie mode verifies with GETs only: it must never post the
            # login form, which may be refused and prolong a connection flag.
            try:
                state = state_from_session_cookie(session_cookie)
            except ValueError as err:
                raise RoyalMailAuthError(str(err)) from err
            client = RoyalMailApiClient(email, password, state)
            try:
                await client.async_verify_session_cookie()
                return client.state
            finally:
                await client.async_close()
        if login_link:
            client = RoyalMailApiClient(email, password)
            try:
                await client.async_verify_login_link(login_link, password)
                return client.state
            finally:
                await client.async_close()
        client = RoyalMailApiClient(email, password)
        try:
            await client.async_login()
            return client.state
        finally:
            await client.async_close()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the credential form and validate on submit."""
        errors: dict[str, str] = {}

        if user_input is not None:
            email = user_input[CONF_EMAIL]
            session_cookie = user_input.get(CONF_SESSION_COOKIE)
            login_link = user_input.get(CONF_LOGIN_LINK)
            if session_cookie:
                auth_error_key = "invalid_session"
            elif login_link:
                auth_error_key = "invalid_link"
            else:
                auth_error_key = "invalid_auth"
            try:
                client_state = await self._validate(
                    email, user_input[CONF_PASSWORD], session_cookie, login_link
                )
            except (ValueError, RoyalMailAuthError) as err:
                _LOGGER.warning("Royal Mail sign-in validation failed: %s", err)
                errors["base"] = auth_error_key
            except RoyalMailApiError as err:
                errors["base"] = _error_key(err)
            else:
                await self.async_set_unique_id(email.strip().lower())
                self._abort_if_unique_id_configured()
                # The one-time link is single-use — it must not be kept.
                data = dict(user_input)
                data.pop(CONF_LOGIN_LINK, None)
                data[CONF_SESSION] = client_state
                return self.async_create_entry(
                    title=email,
                    data=data,
                    options={
                        CONF_DELIVERED_FILTER_TYPE: DEFAULT_DELIVERED_FILTER_TYPE,
                        CONF_DELIVERED_FILTER_AMOUNT: DEFAULT_DELIVERED_FILTER_AMOUNT,
                    },
                )

        return self.async_show_form(
            step_id="user", data_schema=_USER_SCHEMA, errors=errors
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start reauth after the credentials stopped working."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for fresh credentials and update the existing entry."""
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()
        account = reauth_entry.data.get(CONF_EMAIL) or reauth_entry.title

        if user_input is not None:
            email = user_input[CONF_EMAIL]
            session_cookie = user_input.get(CONF_SESSION_COOKIE)
            login_link = user_input.get(CONF_LOGIN_LINK)
            if session_cookie:
                auth_error_key = "invalid_session"
            elif login_link:
                auth_error_key = "invalid_link"
            else:
                auth_error_key = "invalid_auth"
            try:
                client_state = await self._validate(
                    email, user_input[CONF_PASSWORD], session_cookie, login_link
                )
            except (ValueError, RoyalMailAuthError) as err:
                _LOGGER.warning("Royal Mail sign-in validation failed: %s", err)
                errors["base"] = auth_error_key
            except RoyalMailApiError as err:
                errors["base"] = _error_key(err)
            else:
                # Entering *another* account's credentials must abort rather
                # than silently rebind this entry to a different account.
                await self.async_set_unique_id(email.strip().lower())
                self._abort_if_unique_id_mismatch(reason="wrong_account")
                # The one-time link is single-use — it must not be kept.
                data_updates = dict(user_input)
                data_updates.pop(CONF_LOGIN_LINK, None)
                data_updates[CONF_SESSION] = client_state
                return self.async_update_reload_and_abort(
                    self._get_reauth_entry(), data_updates=data_updates
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_USER_SCHEMA,
            errors=errors,
            description_placeholders={"account": account},
        )


class RoyalMailOptionsFlowHandler(OptionsFlowWithReload):
    """Manage the delivered-parcels retention in one sectioned form."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and handle the single sectioned options form."""
        if user_input is not None:
            delivered = user_input["delivered"]
            # OptionsFlowWithReload reloads once the new options are saved; a
            # reload scheduled here would start before that, on the old ones.
            return self.async_create_entry(
                title="",
                data={
                    CONF_DELIVERED_FILTER_TYPE: delivered[CONF_DELIVERED_FILTER_TYPE],
                    CONF_DELIVERED_FILTER_AMOUNT: int(
                        delivered[CONF_DELIVERED_FILTER_AMOUNT]
                    ),
                },
            )

        current = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Required("delivered"): section(
                    vol.Schema(
                        {
                            vol.Required(
                                CONF_DELIVERED_FILTER_TYPE,
                                default=current.get(
                                    CONF_DELIVERED_FILTER_TYPE,
                                    DEFAULT_DELIVERED_FILTER_TYPE,
                                ),
                            ): selector.SelectSelector(
                                selector.SelectSelectorConfig(
                                    options=["days", "parcels"],
                                    translation_key=CONF_DELIVERED_FILTER_TYPE,
                                    mode=selector.SelectSelectorMode.LIST,
                                )
                            ),
                            vol.Required(
                                CONF_DELIVERED_FILTER_AMOUNT,
                                default=current.get(
                                    CONF_DELIVERED_FILTER_AMOUNT,
                                    DEFAULT_DELIVERED_FILTER_AMOUNT,
                                ),
                            ): selector.NumberSelector(
                                selector.NumberSelectorConfig(
                                    min=1,
                                    max=365,
                                    step=1,
                                    mode=selector.NumberSelectorMode.BOX,
                                )
                            ),
                        }
                    ),
                    {"collapsed": False},
                ),
            }
        )

        return self.async_show_form(step_id="init", data_schema=schema)

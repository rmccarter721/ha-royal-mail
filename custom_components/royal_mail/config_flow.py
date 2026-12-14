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

from .api import RoyalMailApiClient, RoyalMailApiError, RoyalMailAuthError
from .const import (
    BACKEND_ACCOUNT,
    BACKEND_PARCELSAPP,
    CONF_BACKEND,
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    CONF_LOGIN_LINK,
    CONF_POSTAL_CODE,
    CONF_SESSION,
    CONF_TRACKING_CODES,
    DEFAULT_DELIVERED_FILTER_AMOUNT,
    DEFAULT_DELIVERED_FILTER_TYPE,
    DOMAIN,
)
from .parcelsapp import parse_codes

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


# Royal Mail signs in with the account's e-mail address and password. The
# one-time login link is optional: when Royal Mail's bot protection refuses
# sign-in POSTs from the user's connection, the link's confirm and
# set-password steps (on /user/reset and /register paths) establish the
# session without the refused login form.
_USER_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_BACKEND, default=BACKEND_ACCOUNT): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[BACKEND_ACCOUNT, BACKEND_PARCELSAPP],
                translation_key=CONF_BACKEND,
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        ),
        vol.Optional(CONF_EMAIL, default=""): str,
        vol.Optional(CONF_PASSWORD, default=""): _PASSWORD_SELECTOR,
        vol.Optional(CONF_LOGIN_LINK): str,
        vol.Optional(CONF_TRACKING_CODES): str,
        vol.Optional(CONF_POSTAL_CODE): str,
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
        login_link: str | None = None,
    ) -> dict[str, Any]:
        """Validate credentials or an escape hatch; return the client state.

        The returned state carries the fresh session, so the entry sets up
        by resuming it instead of signing in again — which matters when the
        login form is refused for this connection.
        """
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
            backend = user_input.get(CONF_BACKEND, BACKEND_ACCOUNT)
            if backend == BACKEND_PARCELSAPP:
                codes = parse_codes(user_input.get(CONF_TRACKING_CODES))
                if not codes:
                    errors["base"] = "invalid_tracking_codes"
                    return self.async_show_form(
                        step_id="user", data_schema=_USER_SCHEMA, errors=errors
                    )
                await self.async_set_unique_id(f"{BACKEND_PARCELSAPP}-codes")
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title="Royal Mail — tracking codes",
                    data={
                        CONF_BACKEND: BACKEND_PARCELSAPP,
                        CONF_TRACKING_CODES: codes,
                        CONF_POSTAL_CODE: (
                            user_input.get(CONF_POSTAL_CODE) or ""
                        ).strip(),
                    },
                    options={
                        CONF_DELIVERED_FILTER_TYPE: DEFAULT_DELIVERED_FILTER_TYPE,
                        CONF_DELIVERED_FILTER_AMOUNT: DEFAULT_DELIVERED_FILTER_AMOUNT,
                    },
                )
            email = user_input[CONF_EMAIL]
            login_link = user_input.get(CONF_LOGIN_LINK)
            if login_link:
                auth_error_key = "invalid_link"
            else:
                auth_error_key = "invalid_auth"
            try:
                client_state = await self._validate(
                    email, user_input[CONF_PASSWORD], login_link
                )
            except RoyalMailAuthError as err:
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
            login_link = user_input.get(CONF_LOGIN_LINK)
            if login_link:
                auth_error_key = "invalid_link"
            else:
                auth_error_key = "invalid_auth"
            try:
                client_state = await self._validate(
                    email, user_input[CONF_PASSWORD], login_link
                )
            except RoyalMailAuthError as err:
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
            data: dict[str, Any] = {
                CONF_DELIVERED_FILTER_TYPE: delivered[CONF_DELIVERED_FILTER_TYPE],
                CONF_DELIVERED_FILTER_AMOUNT: int(
                    delivered[CONF_DELIVERED_FILTER_AMOUNT]
                ),
            }
            if self.config_entry.data.get(CONF_BACKEND) == BACKEND_PARCELSAPP:
                parcels = user_input.get("parcels") or {}
                data[CONF_TRACKING_CODES] = parse_codes(
                    parcels.get(CONF_TRACKING_CODES)
                )
                data[CONF_POSTAL_CODE] = (parcels.get(CONF_POSTAL_CODE) or "").strip()
            return self.async_create_entry(title="", data=data)
            # OptionsFlowWithReload reloads once the new options are saved.

        current = self.config_entry.options
        sections: dict[Any, Any] = {}
        if self.config_entry.data.get(CONF_BACKEND) == BACKEND_PARCELSAPP:
            stored = (
                current.get(CONF_TRACKING_CODES)
                or self.config_entry.data.get(CONF_TRACKING_CODES)
                or []
            )
            sections[vol.Required("parcels")] = section(
                vol.Schema(
                    {
                        vol.Required(
                            CONF_TRACKING_CODES, default=", ".join(stored)
                        ): str,
                        vol.Optional(
                            CONF_POSTAL_CODE,
                            default=current.get(
                                CONF_POSTAL_CODE,
                                self.config_entry.data.get(CONF_POSTAL_CODE, ""),
                            ),
                        ): str,
                    }
                ),
                {"collapsed": False},
            )
        sections[vol.Required("delivered")] = section(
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
        )
        schema = vol.Schema(sections)

        return self.async_show_form(step_id="init", data_schema=schema)

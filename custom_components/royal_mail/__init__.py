"""Royal Mail parcel tracker custom component for Home Assistant."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any, cast

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady

from .api import RoyalMailApiClient, RoyalMailApiError, RoyalMailAuthError
from .const import (
    BACKEND_PARCELSAPP,
    CONF_BACKEND,
    CONF_LAST_RECORDS,
    CONF_POSTAL_CODE,
    CONF_SESSION,
    DOMAIN,
    PLATFORMS,
)
from .contents import ContentsStore
from .coordinator import RoyalMailCoordinator
from .parcelsapp import ParcelsAppClient
from .services import async_setup_services, async_unload_services

_LOGGER = logging.getLogger(__name__)


@dataclass
class RoyalMailData:
    """Runtime data attached to a Royal Mail config entry."""

    client: RoyalMailApiClient | ParcelsAppClient
    coordinator: RoyalMailCoordinator
    account: dict[str, Any]


type RoyalMailConfigEntry = ConfigEntry[RoyalMailData]


async def async_setup_entry(hass: HomeAssistant, entry: RoyalMailConfigEntry) -> bool:
    """Set up Royal Mail from a config entry."""
    backend = entry.data.get(CONF_BACKEND, "account")
    client: RoyalMailApiClient | ParcelsAppClient
    if backend == BACKEND_PARCELSAPP:
        # Temporary workaround backend: no account, no session, no login.
        client = ParcelsAppClient(
            postal_code=entry.options.get(CONF_POSTAL_CODE)
            or entry.data.get(CONF_POSTAL_CODE)
        )
        client.seed(entry.data.get(CONF_LAST_RECORDS) or {})
        account = {"userId": "", "email": entry.title}
    else:
        client = RoyalMailApiClient(
            entry.data[CONF_EMAIL],
            entry.data[CONF_PASSWORD],
            entry.data.get(CONF_SESSION),
        )

    try:
        # Resume the saved session where possible: a restart must not burn a
        # fresh login (Royal Mail blocks repeated logins), and a working
        # saved session is enough even while logins are refused.
        if backend != BACKEND_PARCELSAPP:
            account = await cast(RoyalMailApiClient, client).async_resume_session()
    except RoyalMailAuthError as err:
        # Credentials rejected — start reauth instead of retrying a password
        # that will never work again.
        await client.async_close()
        raise ConfigEntryAuthFailed("Royal Mail authentication failed") from err
    except RoyalMailApiError as err:
        # Non-auth failure (outage, or a login block) — retry with backoff.
        await client.async_close()
        raise ConfigEntryNotReady("Royal Mail sign-in failed") from err

    coordinator = RoyalMailCoordinator(hass, client, entry)
    await coordinator.contents_store.async_load()

    try:
        # Fetch initial data here, before forwarding to platforms. Raising
        # ConfigEntryNotReady from a forwarded platform is too late for HA to
        # catch cleanly (it logs a warning and half-sets-up the entry); doing
        # the first refresh here lets a transient failure fail the whole entry
        # so HA retries it with backoff.
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        # Without this, every setup retry leaks a client session.
        await client.async_close()
        raise

    entry.runtime_data = RoyalMailData(
        client=client, coordinator=coordinator, account=account
    )

    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        await client.async_close()
        raise

    async_setup_services(hass)

    # No entry.add_update_listener: the options flow is an
    # OptionsFlowWithReload, which may not be combined with one.
    return True


async def async_unload_entry(hass: HomeAssistant, entry: RoyalMailConfigEntry) -> bool:
    """Unload a Royal Mail config entry."""
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.client.async_close()
        # The services are shared by every account, so they go with the last one.
        if not any(
            other.state is ConfigEntryState.LOADED
            for other in hass.config_entries.async_entries(DOMAIN)
            if other.entry_id != entry.entry_id
        ):
            async_unload_services(hass)
        return True
    return False


async def async_remove_entry(hass: HomeAssistant, entry: RoyalMailConfigEntry) -> None:
    """Delete the contents the user set for the removed entry."""
    await ContentsStore(hass, entry.entry_id).async_remove()

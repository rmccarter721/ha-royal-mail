"""Services for the Royal Mail parcel tracker integration.

`royal_mail.update_contents` sets or clears the text describing what is in
a parcel. The account lists its own parcels, so there is nothing to track by
hand — this is the only service. With several accounts it goes to the
account(s) that list the code, or to the one named by ``config_entry_id``.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
import voluptuous as vol

from .const import (
    BACKEND_PARCELSAPP,
    CONF_BACKEND,
    CONF_CONFIG_ENTRY_ID,
    CONF_CONTENTS,
    CONF_TRACKING_CODE,
    CONF_TRACKING_CODES,
    DOMAIN,
)
from .contents import normalize_code

SERVICE_UPDATE_CONTENTS = "update_contents"
SERVICE_TRACK_PARCEL = "track_parcel"
SERVICE_UNTRACK_PARCEL = "untrack_parcel"

_PARCEL_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_TRACKING_CODE): cv.string,
        vol.Optional(CONF_CONTENTS): cv.string,
        vol.Optional(CONF_CONFIG_ENTRY_ID): cv.string,
    }
)

_UPDATE_CONTENTS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_TRACKING_CODE): cv.string,
        vol.Optional(CONF_CONTENTS): cv.string,
        vol.Optional(CONF_CONFIG_ENTRY_ID): cv.string,
    }
)


def async_setup_services(hass: HomeAssistant) -> None:
    """Register the Royal Mail services (idempotent)."""
    if hass.services.has_service(DOMAIN, SERVICE_UPDATE_CONTENTS):
        return

    def _code_entries(call: ServiceCall) -> list[ConfigEntry]:
        """Loaded code-based entries, narrowed by config_entry_id if given."""
        entries = [
            entry
            for entry in hass.config_entries.async_entries(DOMAIN)
            if entry.state is ConfigEntryState.LOADED
            and entry.data.get(CONF_BACKEND) == BACKEND_PARCELSAPP
        ]
        if entry_id := call.data.get(CONF_CONFIG_ENTRY_ID):
            entries = [entry for entry in entries if entry.entry_id == entry_id]
        if not entries:
            raise ServiceValidationError("No Royal Mail tracking-code entry is loaded")
        return entries

    async def _change_codes(call: ServiceCall, *, add: bool) -> None:
        """Add or remove a code, then reload; ``contents`` is applied after."""
        code = normalize_code(call.data[CONF_TRACKING_CODE])
        if not code:
            raise ServiceValidationError("A tracking code is required")
        for entry in _code_entries(call):
            current = list(
                entry.options.get(CONF_TRACKING_CODES)
                or entry.data.get(CONF_TRACKING_CODES)
                or []
            )
            if add and code not in current:
                current.append(code)
            if not add and code in current:
                current.remove(code)
            hass.config_entries.async_update_entry(
                entry, options={**entry.options, CONF_TRACKING_CODES: current}
            )
            await hass.config_entries.async_reload(entry.entry_id)
            # The reload replaced runtime_data, so look the coordinator up again.
            if add and (contents := call.data.get(CONF_CONTENTS)) is not None:
                store = entry.runtime_data.coordinator.contents_store
                if store.async_set(code, contents):
                    entry.runtime_data.coordinator.async_reapply_contents()

    async def _track_parcel(call: ServiceCall) -> None:
        await _change_codes(call, add=True)

    async def _untrack_parcel(call: ServiceCall) -> None:
        await _change_codes(call, add=False)

    async def _update_contents(call: ServiceCall) -> None:
        tracking_code = normalize_code(call.data[CONF_TRACKING_CODE])
        if not tracking_code:
            raise ServiceValidationError("A tracking code is required")
        loaded = [
            candidate
            for candidate in hass.config_entries.async_entries(DOMAIN)
            if candidate.state is ConfigEntryState.LOADED
        ]
        if not loaded:
            raise ServiceValidationError("Royal Mail is not set up")
        if entry_id := call.data.get(CONF_CONFIG_ENTRY_ID):
            targets = [entry for entry in loaded if entry.entry_id == entry_id]
            if not targets:
                raise ServiceValidationError(
                    f"'{entry_id}' is not a loaded Royal Mail account"
                )
        elif len(loaded) == 1:
            targets = loaded
        else:
            # A code can sit in two accounts, so every account that lists it
            # gets the value; guessing an account would write to the wrong one.
            targets = [
                entry
                for entry in loaded
                if tracking_code in entry.runtime_data.coordinator.known_codes
            ]
            if not targets:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="update_contents_entry_required",
                )
        for entry in targets:
            coordinator = entry.runtime_data.coordinator
            if coordinator.contents_store.async_set(
                tracking_code, call.data.get(CONF_CONTENTS)
            ):
                coordinator.async_reapply_contents()

    hass.services.async_register(
        DOMAIN,
        SERVICE_UPDATE_CONTENTS,
        _update_contents,
        schema=_UPDATE_CONTENTS_SCHEMA,
    )
    for name, handler in (
        (SERVICE_TRACK_PARCEL, _track_parcel),
        (SERVICE_UNTRACK_PARCEL, _untrack_parcel),
    ):
        hass.services.async_register(DOMAIN, name, handler, schema=_PARCEL_SCHEMA)


def async_unload_services(hass: HomeAssistant) -> None:
    """Remove the Royal Mail services once no account is loaded."""
    for name in (SERVICE_UPDATE_CONTENTS, SERVICE_TRACK_PARCEL, SERVICE_UNTRACK_PARCEL):
        if hass.services.has_service(DOMAIN, name):
            hass.services.async_remove(DOMAIN, name)

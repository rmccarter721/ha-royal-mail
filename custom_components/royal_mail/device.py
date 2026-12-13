"""The device every entity of this integration belongs to.

One place, because sensors, the button and the calendar must all land on the
*same* device entry. An account-based integration can have several devices
(one per account); they are told apart by their identifiers, not by their
name — the account e-mail must not be published in the device name.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceEntryType
from homeassistant.helpers.entity import DeviceInfo

from .const import DOMAIN

CONFIGURATION_URL = "https://www.royalmail.com"

ATTRIBUTION = "Data provided by Royal Mail"


def build_device_info(entry: ConfigEntry) -> DeviceInfo:
    """Return the DeviceInfo shared by every entity of this account.

    Entities inherit the name via ``has_entity_name``, yielding names like
    "Royal Mail Incoming parcels".
    """
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="Royal Mail",
        manufacturer="Royal Mail",
        entry_type=DeviceEntryType.SERVICE,
        configuration_url=CONFIGURATION_URL,
    )

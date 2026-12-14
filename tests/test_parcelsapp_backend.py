"""Config flow, options, services and setup for the temporary code-based backend."""

from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.royal_mail.const import (
    BACKEND_PARCELSAPP,
    CONF_BACKEND,
    CONF_TRACKING_CODE,
    CONF_TRACKING_CODES,
    DOMAIN,
)

from .test_parcelsapp import CODE, RECORD

CLIENT = "custom_components.royal_mail.parcelsapp.ParcelsAppClient.async_get_parcels"


async def test_flow_creates_a_code_entry(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_BACKEND: BACKEND_PARCELSAPP, CONF_TRACKING_CODES: f"{CODE}, CODE2"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_BACKEND: BACKEND_PARCELSAPP,
        CONF_TRACKING_CODES: [CODE, "CODE2"],
    }


async def test_flow_rejects_an_empty_code_list(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BACKEND: BACKEND_PARCELSAPP}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_tracking_codes"}


def _entry(codes=None):
    return MockConfigEntry(
        domain=DOMAIN,
        title="Royal Mail — tracking codes",
        unique_id="parcelsapp-codes",
        data={
            CONF_BACKEND: BACKEND_PARCELSAPP,
            CONF_TRACKING_CODES: codes or [CODE],
        },
        options={"delivered_filter_type": "days", "delivered_filter_amount": 7},
    )


async def test_setup_loads_parcels_and_sensors(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    with patch(CLIENT, new=AsyncMock(return_value=[RECORD])):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{CODE}")
    assert hass.states.get("sensor.royal_mail_incoming_parcels").state == "1"


async def test_options_edit_the_code_list(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert "parcels" in result["data_schema"].schema

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "parcels": {CONF_TRACKING_CODES: f"{CODE}, CODE2"},
            "delivered": {
                "delivered_filter_type": "days",
                "delivered_filter_amount": 7,
            },
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TRACKING_CODES] == [CODE, "CODE2"]


async def test_track_and_untrack_services(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    with patch(CLIENT, new=AsyncMock(return_value=[RECORD])):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    with patch(CLIENT, new=AsyncMock(return_value=[RECORD])):
        await hass.services.async_call(
            DOMAIN,
            "track_parcel",
            {CONF_TRACKING_CODE: "CODE2"},
            blocking=True,
        )
    assert "CODE2" in entry.options[CONF_TRACKING_CODES]

    with patch(CLIENT, new=AsyncMock(return_value=[RECORD])):
        await hass.services.async_call(
            DOMAIN,
            "untrack_parcel",
            {CONF_TRACKING_CODE: CODE},
            blocking=True,
        )
    assert CODE not in entry.options[CONF_TRACKING_CODES]

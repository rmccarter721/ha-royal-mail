"""Config flow, options, services and setup for the temporary code-based backend."""

from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.royal_mail.const import (
    BACKEND_PARCELSAPP,
    CONF_BACKEND,
    CONF_LAST_CHECKED,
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
        "postal_code": "",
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


async def test_round_robin_refreshes_the_stalest_parcel(hass):
    """Each poll refreshes one parcel: the one checked longest ago."""
    entry = _entry(["A", "B", "C"])
    entry.add_to_hass(hass)
    # A was checked most recently, C least: C must go first.
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_LAST_CHECKED: {"A": 300.0, "B": 200.0, "C": 100.0},
        },
    )

    calls = []

    async def fake_get_parcels(_self, codes, *, refresh_code=None):
        calls.append(refresh_code)
        return []

    with patch(
        "custom_components.royal_mail.parcelsapp.ParcelsAppClient.async_get_parcels",
        new=fake_get_parcels,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert calls == ["C"]
    assert entry.data[CONF_LAST_CHECKED]["C"] > 100.0


async def test_delivered_parcels_do_not_use_up_the_hourly_lookup(hass):
    """With a delivered parcel present, an active one is refreshed instead."""
    entry = _entry(["DONE", "LIVE"])
    entry.add_to_hass(hass)

    delivered = {"trackingNumber": "DONE", "status": "delivered", "events": []}
    active = {"trackingNumber": "LIVE", "status": "transit", "events": []}
    calls = []

    async def fake_get_parcels(_self, codes, *, refresh_code=None):
        calls.append(refresh_code)
        return [delivered, active]

    with patch(
        "custom_components.royal_mail.parcelsapp.ParcelsAppClient.async_get_parcels",
        new=fake_get_parcels,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entry.runtime_data.coordinator._refresh_code(["DONE", "LIVE"])

    assert entry.runtime_data.coordinator._refresh_code(["DONE", "LIVE"]) == "LIVE"


async def test_track_parcel_accepts_a_contents_note(hass):
    """The dashboard's "what is it" field must be accepted by the service."""
    entry = _entry()
    entry.add_to_hass(hass)
    with patch(CLIENT, new=AsyncMock(return_value=[RECORD])):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    with patch(CLIENT, new=AsyncMock(return_value=[RECORD])):
        await hass.services.async_call(
            DOMAIN,
            "track_parcel",
            {CONF_TRACKING_CODE: CODE, "contents": "Running shoes"},
            blocking=True,
        )

    store = entry.runtime_data.coordinator.contents_store
    assert store.get(CODE) == "Running shoes"


async def test_an_archived_parcel_does_not_take_a_rotation_turn(hass):
    """A collected months ago parcel reports 'archive' (not delivered), and
    must not spend the hourly lookup on itself."""
    entry = _entry(["OLD", "LIVE"])
    entry.add_to_hass(hass)

    old = {"trackingNumber": "OLD", "status": "archive", "events": []}
    live = {"trackingNumber": "LIVE", "status": "transit", "events": []}

    with patch(
        "custom_components.royal_mail.parcelsapp.ParcelsAppClient.async_get_parcels",
        new=AsyncMock(return_value=[old, live]),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    coordinator = entry.runtime_data.coordinator
    assert coordinator._refresh_code(["OLD", "LIVE"]) == "LIVE"

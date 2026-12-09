"""Run real HA platform setup and services over a simulated authenticated device."""

import asyncio
from unittest.mock import patch

import pytest
from homeassistant.components.climate import HVACAction, HVACMode
from homeassistant.const import CONF_ADDRESS
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.busch_jaeger_1095_bt.const import CONF_SECRET, DOMAIN
from custom_components.busch_jaeger_1095_bt.diagnostics import async_get_config_entry_diagnostics
from custom_components.busch_jaeger_1095_bt.protocol import Thermostat
from tests.test_protocol import TEST_SECRET, Peripheral


@pytest.mark.parametrize("report_preset", [True, False])
async def test_climate_services_and_unload(hass, report_preset):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Thermostat",
        unique_id="AA:BB:CC:DD:EE:FF",
        data={CONF_ADDRESS: "AA:BB:CC:DD:EE:FF", CONF_SECRET: TEST_SECRET.hex()},
    )
    entry.add_to_hass(hass)

    async def connect():
        peripheral = Peripheral()
        peripheral.report_preset = report_preset
        await peripheral.connect()
        return peripheral

    def create(hass, address, secret, destination, on_event):
        return Thermostat(
            address,
            bytes.fromhex(secret),
            destination=destination,
            on_event=on_event,
            connection_factory=connect,
        )

    with patch("custom_components.busch_jaeger_1095_bt.coordinator.create_thermostat", create):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entity_id = "climate.thermostat"
        coordinator = entry.runtime_data
        # The first poll runs in the connection task; values come only from device reads.
        for _ in range(100):
            if "measured_temperature" in coordinator.data:
                break
            await asyncio.sleep(0.01)
        await hass.async_block_till_done()
        state = hass.states.get(entity_id)
        assert state is not None and state.state == HVACMode.HEAT
        assert state.attributes["current_temperature"] == 20.5
        assert state.attributes["temperature"] == 21.0
        assert state.attributes["preset_mode"] == "comfort"
        assert state.attributes["hvac_action"] == HVACAction.IDLE
        assert Peripheral.instances[-1].reads == [9, 2, 5, 1, 4]
        # Heartbeat and clock on every connect.
        assert Peripheral.instances[-1].rpc == [1, 4]
        # Nothing is written during connection/setup.
        assert not Peripheral.instances[-1].commands
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": entity_id, "temperature": 21.5},
            blocking=True,
        )
        await hass.async_block_till_done()
        assert hass.states.get(entity_id).attributes["temperature"] == 21.5
        # Acknowledgements alone must refresh HA even without a mode report.
        for preset in ("eco", "comfort", "eco", "comfort"):
            await hass.services.async_call(
                "climate",
                "set_preset_mode",
                {"entity_id": entity_id, "preset_mode": preset},
                blocking=True,
            )
            await hass.async_block_till_done()
            assert hass.states.get(entity_id).attributes["preset_mode"] == preset
            assert Peripheral.instances[-1].eco == (preset == "eco")
            assert hass.states.get(entity_id).attributes["temperature"] == (
                18.0 if preset == "eco" else 21.5
            )
        assert Peripheral.instances[-1].reads[5:] == [2, 2, 2, 2]
        # Local/app changes reported later remain authoritative.
        for status, preset in ((100, "eco"), (97, "comfort")):
            Peripheral.instances[-1].report(
                bytes.fromhex("11003ce002018ffd022080") + bytes([status])
            )
            await hass.async_block_till_done()
            assert hass.states.get(entity_id).attributes["preset_mode"] == preset
        # Heating demand from the actuating value (output 1).
        Peripheral.instances[-1].actuating = 128
        await coordinator._poll()
        await hass.async_block_till_done()
        state = hass.states.get(entity_id)
        assert state.attributes["hvac_action"] == HVACAction.HEATING
        assert state.attributes["actuating_value"] == 50.2
        # Off is input 6 = 0 (protection mode); state follows the controller-on output.
        await hass.services.async_call(
            "climate", "set_hvac_mode", {"entity_id": entity_id, "hvac_mode": "off"}, blocking=True
        )
        assert Peripheral.instances[-1].commands[-1] == (6, b"\x00")
        await coordinator._poll()
        await hass.async_block_till_done()
        state = hass.states.get(entity_id)
        assert state.state == HVACMode.OFF and state.attributes["hvac_action"] == HVACAction.OFF
        await hass.services.async_call(
            "climate", "set_hvac_mode", {"entity_id": entity_id, "hvac_mode": "heat"}, blocking=True
        )
        await coordinator._poll()
        await hass.async_block_till_done()
        assert hass.states.get(entity_id).state == HVACMode.HEAT
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        assert diagnostics["entry"]["data"][CONF_SECRET] == "**REDACTED**"
        assert diagnostics["entry"]["data"][CONF_ADDRESS] == "**REDACTED**"
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert not Peripheral.instances[-1].is_connected


async def test_locked_after_power_cut_raises_issue(hass):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.busch_jaeger_1095_bt.coordinator import ThermostatCoordinator

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Thermostat",
        unique_id="AA:BB:CC:DD:EE:FF",
        data={CONF_ADDRESS: "AA:BB:CC:DD:EE:FF", CONF_SECRET: TEST_SECRET.hex()},
    )
    entry.add_to_hass(hass)

    locked = [True]

    async def connect():
        peripheral = Peripheral()
        peripheral.locked = locked[0]
        await peripheral.connect()
        return peripheral

    def create(hass, address, secret, destination, on_event):
        return Thermostat(
            address, bytes.fromhex(secret), destination, on_event, connection_factory=connect
        )

    coordinator = ThermostatCoordinator(hass, entry)
    with patch("custom_components.busch_jaeger_1095_bt.coordinator.create_thermostat", create):
        await coordinator._connect()
        with pytest.raises(TimeoutError):
            await coordinator._poll()
        issue_id = f"locked_{entry.entry_id}"
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
        # Unlocked again (e.g. by the app): the next good poll clears the warning.
        await coordinator.device.close()
        locked[0] = False
        await coordinator._connect()
        await coordinator._poll()
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
        await coordinator.async_stop()

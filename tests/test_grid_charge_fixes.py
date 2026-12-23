"""Auto grid charge against a real Home Assistant instance (0.3.19).

The inverter is a fake: it shows what the integration asks for and how it
reacts when a command fails, not how any real inverter behaves.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pv_excess_control.const import DOMAIN
from custom_components.pv_excess_control.forecast import ForecastSolarProvider
from custom_components.pv_excess_control.models import (
    ForecastData,
    HourlyForecast,
    PowerState,
    TariffInfo,
)

from . import scenario_sim as S
from .test_live_home_assistant import ENTRY_DATA, POOL

CHEAP = TariffInfo(current_price=0.10, feed_in_tariff=0.06, cheap_price_threshold=0.2,
                   battery_charge_price_threshold=0.2)
DEAR = TariffInfo(current_price=0.45, feed_in_tariff=0.06, cheap_price_threshold=0.2,
                  battery_charge_price_threshold=0.2)
FORCE_SWITCH = "switch.pv_excess_control_force_charge"


class Inverter:
    """Records commands; set ``broken`` to entity ids that refuse them."""

    def __init__(self, hass):
        self.hass, self.log, self.broken = hass, [], set()

    def write(self, entity_id, value):
        if entity_id in self.broken:
            raise HomeAssistantError("inverter offline")
        self.log.append((entity_id, value))
        self.hass.states.async_set(entity_id, value)


@pytest.fixture
async def setup(hass, freezer, enable_custom_integrations):
    await hass.config.async_set_time_zone("Australia/Brisbane")
    inverter = Inverter(hass)

    async def _turn_on(call):
        inverter.write(call.data["entity_id"], "on")

    async def _turn_off(call):
        inverter.write(call.data["entity_id"], "off")

    async def _select(call):
        inverter.write(call.data["entity_id"], call.data["option"])

    async def _noop(call):
        return None

    hass.services.async_register("input_boolean", "turn_on", _turn_on)
    hass.services.async_register("input_boolean", "turn_off", _turn_off)
    hass.services.async_register("input_select", "select_option", _select)
    hass.services.async_register("persistent_notification", "create", _noop)
    for eid, value, unit in (
        ("sensor.pv", "0", "W"), ("sensor.load", "500", "W"), ("sensor.grid", "-500", "W"),
        ("sensor.batt", "0", "W"), ("sensor.soc", "50", "%"),
        ("sensor.pool_power", "0", "kW"), ("sensor.price", "0.10", "AUD/kWh"),
    ):
        hass.states.async_set(eid, value, {"unit_of_measurement": unit})
    hass.states.async_set("input_boolean.pool", "off")

    async def _setup(hour, minute=0, **data):
        freezer.move_to(S.DAY.replace(hour=hour, minute=minute).astimezone(timezone.utc))
        entry = MockConfigEntry(
            domain=DOMAIN, title="PV Excess Control",
            data={
                **ENTRY_DATA, "auto_battery_grid_charge": True,
                "battery_grid_charge_power_w": 5000, "battery_target_time": "07:00:00",
                "inverter_force_charge_enable_entity": "input_boolean.charge",
                "inverter_force_charge_enable_engage_value": "on",
                "inverter_force_charge_enable_disengage_value": "off", **data,
            },
            subentries_data=[{"data": POOL, "subentry_type": "appliance", "title": "Pool",
                              "unique_id": None}],
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        coordinator._last_forecast_data = ForecastData(remaining_today_kwh=0.0)
        return coordinator, inverter

    return _setup


def _power(soc=50.0, battery=0.0):
    return PowerState(
        pv_production=0.0, grid_export=0.0, grid_import=500.0, load_power=500.0,
        excess_power=-500.0, battery_soc=soc, battery_power=battery, ev_soc=None,
        timestamp=datetime.now(),
    )


def _move(freezer, hour, minute=0, days=0):
    freezer.move_to(
        (S.DAY.replace(hour=hour, minute=minute) + timedelta(days=days)).astimezone(timezone.utc))


# --- Target time ------------------------------------------------------------

@pytest.mark.parametrize("target", ["07:00", "07:00:00"])
async def test_target_time_with_or_without_seconds(setup, target):
    # 11.2 kWh at 5 kW needs 2.2 h, and 1 h is left.
    coordinator, inverter = await setup(6, battery_target_time=target)
    await coordinator._run_grid_charge_state_machine(CHEAP, _power())
    assert inverter.log == [("input_boolean.charge", "on")]


@pytest.mark.parametrize(("hour", "power_w", "engages"), [
    (22, 1200, True),    # 9.3 h needed, 9 h left until 07:00
    (22, 5000, False),   # 2.2 h needed: solar or a later hour can still do it
])
async def test_morning_target_counts_from_the_evening_before(setup, hour, power_w, engages):
    coordinator, inverter = await setup(hour, battery_grid_charge_power_w=power_w)
    await coordinator._run_grid_charge_state_machine(CHEAP, _power())
    assert bool(inverter.log) is engages


async def test_daytime_target_does_not_engage_after_it_has_passed(setup):
    """Tomorrow's solar has yet to have its chance."""
    coordinator, inverter = await setup(
        17, battery_target_time="16:00:00", battery_grid_charge_power_w=500)
    await coordinator._run_grid_charge_state_machine(CHEAP, _power())
    assert inverter.log == []


# --- Battery-priority hold ---------------------------------------------------

async def _hold_pool(coordinator):
    configs = coordinator._get_appliance_configs()
    pool = configs[0]
    states = coordinator._get_appliance_states(configs)
    states[pool.id].is_on = True
    states[pool.id].current_power = 1800.0
    states[pool.id].runtime_today = timedelta(hours=5)
    await coordinator._run_grid_charge_state_machine(CHEAP, _power(), configs, states)
    assert coordinator._battery_priority_hold == {pool.id}


async def test_hold_ends_at_the_target_time_while_still_cheap(setup, freezer):
    coordinator, _ = await setup(15, battery_target_time="15:50:00")
    await _hold_pool(coordinator)
    _move(freezer, 15, 45)
    await coordinator._run_grid_charge_state_machine(CHEAP, _power())
    assert coordinator._battery_priority_hold
    _move(freezer, 15, 50)
    await coordinator._run_grid_charge_state_machine(CHEAP, _power())
    assert coordinator._battery_priority_hold == set()


async def test_hold_for_a_morning_target_lasts_overnight(setup, freezer):
    coordinator, _ = await setup(23, battery_grid_charge_power_w=1200)
    await _hold_pool(coordinator)
    _move(freezer, 6, 30, days=1)
    await coordinator._run_grid_charge_state_machine(CHEAP, _power())
    assert coordinator._battery_priority_hold
    _move(freezer, 7, 1, days=1)
    await coordinator._run_grid_charge_state_machine(CHEAP, _power())
    assert coordinator._battery_priority_hold == set()


async def test_hold_restored_after_the_target_time_is_released(setup):
    coordinator, _ = await setup(17, battery_target_time="15:50:00",
                                 _battery_priority_hold=["pool"])
    await coordinator._run_grid_charge_state_machine(CHEAP, _power())
    assert coordinator._battery_priority_hold == set()


# --- Inverter commands --------------------------------------------------------

async def test_failed_engage_is_not_recorded_and_is_retried(setup, caplog):
    coordinator, inverter = await setup(6)
    inverter.broken = {"input_boolean.charge"}
    await coordinator._run_grid_charge_state_machine(CHEAP, _power())
    assert coordinator._grid_charge_engaged is False
    assert not coordinator.config_entry.data.get("_grid_charge_engaged")
    assert "inverter offline" in caplog.text

    inverter.broken = set()
    await coordinator._run_grid_charge_state_machine(CHEAP, _power())
    assert coordinator._grid_charge_engaged is True
    assert inverter.log == [("input_boolean.charge", "on")]


async def test_failed_disengage_stays_engaged_and_is_retried(setup, freezer):
    coordinator, inverter = await setup(6, grid_charge_engage_min_duration_minutes=0)
    await coordinator._run_grid_charge_state_machine(CHEAP, _power())
    inverter.broken = {"input_boolean.charge"}
    await coordinator._run_grid_charge_state_machine(DEAR, _power())
    assert coordinator._grid_charge_engaged is True

    inverter.broken = set()
    await coordinator._run_grid_charge_state_machine(DEAR, _power())
    assert coordinator._grid_charge_engaged is False
    assert inverter.log[-1] == ("input_boolean.charge", "off")


async def test_half_finished_engage_is_undone(setup):
    """The mode was changed but the start command failed: put the mode back."""
    coordinator, inverter = await setup(
        6, inverter_force_charge_mode_entity="input_select.mode",
        inverter_force_charge_mode_engage_value="Forced",
        inverter_force_charge_mode_disengage_value="Self")
    inverter.broken = {"input_boolean.charge"}
    await coordinator._run_grid_charge_state_machine(CHEAP, _power())
    assert inverter.log == [("input_select.mode", "Forced"), ("input_select.mode", "Self")]


async def test_force_charge_switch_reports_only_what_the_inverter_took(hass, setup):
    coordinator, inverter = await setup(12, auto_battery_grid_charge=False)
    inverter.broken = {"input_boolean.charge"}
    await hass.services.async_call("switch", "turn_on", {"entity_id": FORCE_SWITCH}, blocking=True)
    assert coordinator.force_charge is True  # the request stands, so the cycle retries it
    assert coordinator._grid_charge_engaged is False

    inverter.broken = set()
    await coordinator._run_grid_charge_state_machine(DEAR, _power())
    assert coordinator._grid_charge_engaged is True

    await hass.services.async_call("switch", "turn_off", {"entity_id": FORCE_SWITCH}, blocking=True)
    assert coordinator._grid_charge_engaged is False
    assert inverter.log == [("input_boolean.charge", "on"), ("input_boolean.charge", "off")]


# --- Forecast times without a zone ---------------------------------------------

async def test_forecast_solar_times_without_a_zone_are_local(hass, setup):
    coordinator, _ = await setup(12, battery_target_time="16:00:00")
    forecast = ForecastSolarProvider("sensor.f").get_forecast({"sensor.f": {
        "state": "40", "attributes": {"watts": {"2026-09-26 12:00:00": 9000, "2026-09-26 13:00:00": 9000}},
    }})
    assert forecast.hourly_breakdown[0].start == S.DAY.replace(hour=12)
    coordinator._last_forecast_data = forecast
    # 17 kWh of net solar covers the 11.2 kWh needed; this used to raise.
    assert coordinator._solar_can_fill_battery(_power(battery=3000.0), 50.0, 100.0) is True


# --- Clearing grid charge settings in the options form ----------------------------

GRID_KEYS = {
    "battery_grid_charge_power_w", "inverter_force_charge_enable_entity",
    "inverter_force_charge_enable_engage_value", "inverter_force_charge_enable_disengage_value",
    "inverter_force_charge_mode_entity", "inverter_force_charge_mode_engage_value",
    "inverter_force_charge_mode_disengage_value", "inverter_force_charge_power_entity",
}


BATTERY_STEP = {
    "battery_strategy": "balanced", "battery_target_soc": 100, "battery_target_time": "16:00:00",
    "allow_grid_charging": False, "auto_battery_grid_charge": False,
    "grid_charge_engage_min_duration_minutes": 5,
}


@pytest.mark.parametrize(("inverter_type", "battery"), [
    ("hybrid", True),     # every grid charge field cleared in the form
    ("standard", False),  # no battery any more, so the form never asks
])
async def test_unused_grid_charge_settings_are_removed(hass, setup, inverter_type, battery):
    coordinator, _ = await setup(
        12, inverter_force_charge_mode_entity="input_select.mode",
        inverter_force_charge_mode_engage_value="Forced",
        inverter_force_charge_mode_disengage_value="Self",
        inverter_force_charge_power_entity="input_number.power")
    entry = coordinator.config_entry
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    for step in (
        {"inverter_type": inverter_type, "grid_voltage": 240},
        {"pv_power": "sensor.pv", "import_export_power": "sensor.grid", "load_power": "sensor.load",
         **({"battery_soc": "sensor.soc", "battery_power": "sensor.batt",
             "battery_capacity": 22.4} if battery else {})},
        {"tariff_provider": "generic", "price_sensor": "sensor.price"},
        {"forecast_provider": "none"},
        *([BATTERY_STEP] if battery else []),
        {"controller_interval": "60", "planner_interval": "900"},
    ):
        assert flow["type"] == "form", flow
        flow = await hass.config_entries.options.async_configure(flow["flow_id"], step)
        assert not flow.get("errors"), flow
    await hass.async_block_till_done()
    assert flow["type"] == "create_entry"
    assert GRID_KEYS & set(entry.data) == set()
    assert ("auto_battery_grid_charge" in entry.data) is battery

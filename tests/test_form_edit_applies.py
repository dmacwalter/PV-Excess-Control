"""Edits made in the appliance form must take effect without a restart.

The coordinator keeps priority and min/max runtime in runtime dicts that win
over the stored subentry data, and an edit skips the reload. The dicts have to
follow the edit, or the old values stay in use until the next restart.
"""
from __future__ import annotations

from datetime import timedelta, timezone

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pv_excess_control.const import DOMAIN

from . import scenario_sim as S
from .test_live_home_assistant import ENTRY_DATA, POOL

PREFIX = "number.pv_excess_control_pool_"


@pytest.fixture
async def entry(hass, freezer, enable_custom_integrations):
    await hass.config.async_set_time_zone("Australia/Brisbane")
    freezer.move_to(S.DAY.replace(hour=12).astimezone(timezone.utc))

    async def _noop(call):
        return None

    for domain, service in (("input_boolean", "turn_on"), ("input_boolean", "turn_off"),
                            ("persistent_notification", "create")):
        hass.services.async_register(domain, service, _noop)
    for eid, value, unit in (
        ("sensor.pv", "6000", "W"), ("sensor.load", "500", "W"), ("sensor.grid", "4000", "W"),
        ("sensor.batt", "1500", "W"), ("sensor.soc", "50", "%"),
        ("sensor.pool_power", "0", "kW"), ("sensor.price", "0.25", "AUD/kWh"),
        ("sensor.forecast", "40", "kWh"),
    ):
        hass.states.async_set(eid, value, {"unit_of_measurement": unit})
    hass.states.async_set("input_boolean.pool", "off")

    entry = MockConfigEntry(
        domain=DOMAIN, title="PV Excess Control",
        data={**ENTRY_DATA, "forecast_provider": "solcast", "forecast_sensor": "sensor.forecast"},
        subentries_data=[{"data": POOL, "subentry_type": "appliance", "title": "Pool",
                          "unique_id": None}],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _edit(hass, entry, remove=(), **changes):
    sub = next(iter(entry.subentries.values()))
    data = {k: v for k, v in {**sub.data, **changes}.items() if k not in remove}
    hass.config_entries.async_update_subentry(entry, sub, data=data)
    await hass.async_block_till_done()


async def test_form_edit_is_used_at_once_without_a_reload(hass, entry):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await _edit(hass, entry, appliance_priority=5, min_daily_runtime=60, max_daily_runtime=300)

    assert hass.data[DOMAIN][entry.entry_id] is coordinator  # a reload blacks out control
    config = coordinator._get_appliance_configs()[0]
    assert config.priority == 5
    assert config.min_daily_runtime == timedelta(minutes=60)
    assert config.max_daily_runtime == timedelta(minutes=300)


async def test_form_edit_shows_on_the_number_entities(hass, entry):
    await _edit(hass, entry, appliance_priority=5, min_daily_runtime=60, max_daily_runtime=300)
    assert float(hass.states.get(PREFIX + "priority").state) == 5
    assert float(hass.states.get(PREFIX + "min_daily_runtime").state) == 60
    assert float(hass.states.get(PREFIX + "max_daily_runtime").state) == 300


async def test_clearing_a_limit_in_the_form_removes_it(hass, entry):
    await _edit(hass, entry, remove=("max_daily_runtime",))
    config = hass.data[DOMAIN][entry.entry_id]._get_appliance_configs()[0]
    assert config.max_daily_runtime is None
    assert config.min_daily_runtime == timedelta(minutes=180)


async def test_number_entity_change_still_applies_and_is_stored(hass, entry):
    await hass.services.async_call(
        "number", "set_value", {"entity_id": PREFIX + "min_daily_runtime", "value": 200}, blocking=True)
    await hass.async_block_till_done()
    config = hass.data[DOMAIN][entry.entry_id]._get_appliance_configs()[0]
    assert config.min_daily_runtime == timedelta(minutes=200)
    assert next(iter(entry.subentries.values())).data["min_daily_runtime"] == 200


async def test_coordinator_tells_the_planner_what_has_already_run(hass, entry, monkeypatch):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    sid = next(iter(entry.subentries))
    seen = {}

    real = coordinator.planner.create_plan

    def _spy(**kwargs):
        seen.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(coordinator.planner, "create_plan", _spy)
    coordinator.appliance_states[sid].runtime_today = timedelta(minutes=90)
    await coordinator._run_planner()
    assert seen["runtime_today"] == {sid: timedelta(minutes=90)}

"""The planner must not schedule into hours that have already passed.

A tariff that lists the whole day (00:00-24:00) makes every timeline start at
midnight. An appliance with a deadline is scheduled earliest slot first, so
its runtime was always placed in the small hours, whatever the time was.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.pv_excess_control.models import (
    ApplianceConfig,
    ForecastData,
    HourlyForecast,
    TariffInfo,
    TariffWindow,
)
from custom_components.pv_excess_control.planner import Planner

TZ = ZoneInfo("Australia/Brisbane")
DAY = datetime(2026, 9, 26, tzinfo=TZ)


def _at(hour: int, minute: int = 0) -> datetime:
    return DAY + timedelta(hours=hour, minutes=minute)


def _pool(**overrides) -> ApplianceConfig:
    base = dict(
        id="pool", name="Pool", entity_id="switch.pool", priority=10, phases=1,
        nominal_power=1800.0, actual_power_entity=None, dynamic_current=False,
        current_entity=None, min_current=6.0, max_current=16.0,
        ev_soc_entity=None, ev_connected_entity=None, is_big_consumer=False,
        battery_max_discharge_override=None, on_only=False,
        min_daily_runtime=timedelta(hours=3), max_daily_runtime=None,
        schedule_deadline=time(15, 50), switch_interval=300,
        allow_grid_supplement=False, max_grid_power=None,
    )
    return ApplianceConfig(**{**base, **overrides})


def _window(start: datetime, end: datetime, price: float) -> TariffWindow:
    return TariffWindow(start=start, end=end, price=price, is_cheap=False)


def _tariff(windows=None) -> TariffInfo:
    if windows is None:
        windows = [
            _window(_at(0), _at(11), 0.25),
            _window(_at(11), _at(16), 0.18),
            _window(_at(16), _at(24), 0.45),
        ]
    return TariffInfo(
        current_price=0.18, feed_in_tariff=0.06, cheap_price_threshold=0.0,
        battery_charge_price_threshold=0.0, windows=windows,
    )


def _plan(appliance=None, tariff=None, forecast=None, **kwargs):
    return Planner(timezone_str="Australia/Brisbane").create_plan(
        forecast=forecast or ForecastData(remaining_today_kwh=0.0),
        tariff=tariff or _tariff(),
        appliances=[appliance or _pool()],
        battery_config=None, current_soc=None, export_limit=None, **kwargs,
    )


def test_deadline_appliance_is_not_planned_into_the_past(freezer):
    freezer.move_to(_at(12, 30))
    plan = _plan()
    assert [(e.window.start, e.window.end) for e in plan.entries] == [
        (_at(12, 30), _at(16))
    ]


def test_appliance_without_deadline_is_not_planned_into_the_past(freezer):
    freezer.move_to(_at(12, 30))
    # Cheapest window of the day is over; the scheduler sorts by price.
    tariff = _tariff([
        _window(_at(0), _at(6), 0.05), _window(_at(6), _at(24), 0.30),
    ])
    plan = _plan(_pool(schedule_deadline=None), tariff)
    assert [e.window.start for e in plan.entries] == [_at(12, 30)]


def test_solar_already_gone_is_not_available(freezer):
    freezer.move_to(_at(12, 30))
    forecast = ForecastData(remaining_today_kwh=30.0, hourly_breakdown=[
        HourlyForecast(start=_at(h), end=_at(h + 1), expected_kwh=5.0, expected_watts=5000.0 + h)
        for h in range(7, 16)
    ])
    plan = _plan(forecast=forecast)
    # Half an hour of the 12:00 hour is left, then 13:00, 14:00 and 15:00.
    assert [(e.window.start, e.window.end) for e in plan.entries] == [
        (_at(12, 30), _at(13)), (_at(13), _at(14)), (_at(14), _at(15)), (_at(15), _at(16)),
    ]


@pytest.mark.parametrize(("hours_done", "planned"), [(0, True), (2.5, True), (3, False), (5, False)])
def test_runtime_already_done_today_is_credited(freezer, hours_done, planned):
    """Without this the plan asks for a fresh 3 h from now, all day long."""
    freezer.move_to(_at(12, 30))
    plan = _plan(runtime_today={"pool": timedelta(hours=hours_done)})
    assert bool(plan.entries) is planned


def test_runtime_credit_shortens_what_is_left_to_plan(freezer):
    freezer.move_to(_at(10, 0))
    # 1 h fits before 11:00. With 2 h done nothing is needed after that.
    plan = _plan(runtime_today={"pool": timedelta(hours=2)})
    assert [(e.window.start, e.window.end) for e in plan.entries] == [(_at(10), _at(11))]

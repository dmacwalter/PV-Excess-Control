# Changelog — dmacwalter fork of PV Excess Control

All changes documented here are **additions to** the upstream project by
[Henrik Wasserfuhr / InventoCasa](https://github.com/InventoCasa/PV-Excess-Control),
which is the origin of essentially all of this integration's code: the
architecture, planner, optimizer, tariff and forecast providers, config flow,
dashboards, documentation and test suite are all his work. This fork adds a
small number of battery-SoC-aware safety gates and external-controller options
on top of that engine.

**New features are additive and opt-in.** With their options left at the
defaults (`False` / empty), they behave as upstream does. Bug fixes and
corrections to false readings (for example sections 5, 9 and 24) have no
setting and apply to everyone. These changes are intended to be offered back
upstream.

---

## Overview

| Area | Upstream behaviour | This fork |
|---|---|---|
| PREEMPT phase | Turns on any IDLE appliance once enough wattage is freed by shedding lower-priority ones — no SoC awareness | Skips appliances flagged `battery_target_gated` once the battery has met the plan's target SoC |
| Grid supplement (3 paths) | Activates on cheap tariff + power budget alone | Same, plus respects `battery_target_gated` |
| Externally-managed loads (evcc etc.) | Counted as consumption; this integration yields to them | Optional add-back so this integration's appliances take priority instead — with an optional override to reverse it |
| Cheap-window target current field | Pre-fills with `max_current` even when unset | Genuinely empty until deliberately set |
| Forced grid charge vs. shedding | No way to guarantee a specific appliance sheds first | `shed_before_grid_charge` flag + hold until the charge cycle resolves (0.3.2) |
| Battery power during grid charge | Can be double-counted as "excess" | Not counted as excess while charging from the grid, whoever ordered the charge (0.3.17; this integration's own charge only before that) |
| SHED near appliance deadlines | Reacts to instantaneous excess only | Deadline-aware shed protection via per-appliance averaged excess |
| Appliance running post-deadline | No battery-state check | Blocked unless battery met its target |
| Last hours before battery target | Grid supplement and averaged-excess shed skip unaffected by SoC | Unchanged. The battery target gate of 0.3.11-0.3.14 was removed in 0.3.15 |

---

## Changes

### 1. Battery target gate (`battery_target_gated`)

**Problem.** PREEMPT is a pure power-budget feasibility check. If shedding a
lower-priority appliance frees enough PV budget on paper, PREEMPT turns the
higher-priority IDLE appliance on. That is correct for a load that draws only
what the surplus supports — but not for a switch that *commands an inverter to
charge*. Such a switch isn't wattage-limited: it tells the inverter to charge,
and the inverter pulls whatever it needs, including from the grid.

Observed in production (GoodWe hybrid + 22.4 kWh battery):

```
14:40:22  Pool heater shed — "insufficient excess (priority 10)"
14:41:21  switch.goodwe_fast_charging_switch → ON
14:42:21  status: "Preemption: started after shedding lower-priority appliances"
```

Battery SoC was 98 % at 14:38 and had been climbing on solar alone all day
(87 % at 12:08 → 98 % at 14:38). Grid power was imported into an effectively
full battery. The switch only stopped when SoC hit 100 %.

This is not the documented grid-charging path
(`docs/features/battery-management.md`), which correctly gates on *"the battery
cannot reach its target using solar alone"* and on the price threshold. PREEMPT
bypasses that reasoning entirely — it never even tags its decisions as grid
supplement, because from its point of view it is allocating solar.

**Fix.**
- New `ApplianceConfig.battery_target_gated: bool` (default `False`).
- New `Optimizer._battery_target_reached()` comparing `power_state.battery_soc`
  against `plan.battery_target.target_soc`. Returns `False` (does not block)
  when the plan, target or SoC reading is missing — it only ever blocks on
  positive confirmation, never on absent data.
- Applied at all four places such an appliance can be switched on outside the
  normal solar-excess path:
  1. Opportunity-cost grid supplement (`_allocate_appliance`)
  2. Standard-appliance grid supplement (`_allocate_standard`)
  3. Dynamic-current grid supplement (`_allocate_dynamic_current`)
  4. **PREEMPT** (`_preempt`) — the actual trigger in the incident above

**Files:** `models.py`, `const.py`, `config_flow.py`, `coordinator.py`,
`optimizer.py`, `strings.json`, `translations/en.json`

**UI:** *"Block Fast-Charge Preemption Once Battery Full"* on the appliance
config page.

---

### 2. Externally-managed load add-back

**Problem.** A large load controlled by *another* system — evcc, an OEM wallbox
app — still appears in the grid meter reading. From this integration's point of
view the solar surplus has vanished, so it sheds its own appliances and the
external controller takes everything. When both systems are surplus-following,
they compete for the same watts and whichever samples first wins.

This was previously solved outside the integration with a template sensor that
added EV charger power back onto the grid reading before feeding it in. That
works, but bakes a `* 1000` kW→W assumption into a Jinja template and is
invisible to anyone else running the integration.

**Fix.** Three optional fields on the **Sensor Mapping** page:

| Config key | UI label |
|---|---|
| `external_load_power` | Externally-Managed Load Power Sensor |
| `external_load_priority_entity` | External Load Priority Mode Entity |
| `external_load_priority_state` | Priority Mode State Value |

When `external_load_power` is set, that load's live draw is added back onto the
computed excess after all topology branches, so the optimizer sees the surplus
that *would* exist if the external load weren't drawing. Its own appliances
allocate against that figure first; the external controller then backs off to
whatever remains (evcc does this via `residualPower` / aux meters).

**Both configurations are valid and supported:**

- **Sensor set** → this integration's appliances take priority over the
  external load.
- **Sensor empty** → the external load takes priority. This is upstream
  behaviour and remains the default.

The priority-mode pair temporarily reverses whichever choice was made. While
`external_load_priority_entity` matches `external_load_priority_state`, the
add-back is skipped — so an explicit "charge now" request is honoured: the
optimizer sees the genuinely reduced surplus and sheds its own appliances out
of the way like any other load, rather than protecting them against a charge
the user deliberately asked for. For evcc the entity is the charge-mode select
and the value is `now` (the raw mode value behind the Fast Charge button — the
entity reports the raw value, not the UI label).

**Implementation notes:**
- Power is read via `_parse_sensor_float(power=True)`, which normalises W / kW /
  MW from each sensor's own `unit_of_measurement` — no hardcoded unit
  assumption.
- The add-back is skipped when `excess_power is None`. A sensor outage must
  propagate as `None` so the optimizer's safety-only path engages; adding to
  `None` would fabricate a trustworthy-looking number from missing data.
- State matching is case-insensitive and whitespace-trimmed on both sides.
- If the priority entity is missing or unavailable, the add-back **is** applied
  — same as if no override were configured.
- Config-flow validation rejects setting the priority fields without the load
  sensor, or one half of the pair without the other.

**Files:** `const.py`, `coordinator.py`, `config_flow.py`, `strings.json`,
`translations/en.json`

---

### 3. Cheap-window target current pre-fill fix

`config_flow.py` set `suggested_value` for `cheap_grid_target_current` to
`d.get(CONF_MAX_CURRENT, 16.0)` when the field had never been set. HA renders
`suggested_value` as a pre-filled number, so every dynamic-current appliance
appeared deliberately configured for a cheap-window target at max current.

That is not cosmetic: `_cheap_window_target_amps()` treats "field has a value"
as "the user wants cheap-window grid-supplement targeting at that amperage", so
appliances with `allow_grid_supplement` could silently opt into cheap-tariff
grid charging at max current.

Now reads `d.get(CONF_CHEAP_GRID_TARGET_CURRENT)` with no fallback.

> **Note:** this only prevents *new* pre-fills. Configs saved while the old
> pre-fill was showing may already have the value persisted — audit existing
> appliances for accidental carryovers.

---

### 4. `shed_before_grid_charge`

Flags an appliance to always be shed before the forced-grid-charge state
machine engages — regardless of whether `min_daily_runtime` is met, and
regardless of whether shedding it alone is projected to close the gap.
Engagement is deferred one cycle so the freed power has a chance to register in
`battery_power` first, avoiding a race where grid charge engages against stale
readings.

> **Superseded in 0.3.2.** The one-cycle deferral alone was not sufficient —
> see section 8. The shed intent is now held until the charge cycle resolves.

### 5. Grid-charge false-positive fix

Prevents battery power being credited back as "excess" while the battery is
being charged *from the grid*. Upstream's hybrid-branch adjustment adds
`battery_power` to recover solar going into the battery, which is correct in
normal self-consumption but double-counts during forced grid charge —
potentially masking a large grid draw as surplus for any downstream consumer
reading the same figure.

> **Extended in 0.3.17.** This fix covered only this integration's own forced
> grid charge, and only on a combined meter. Section 24 applies it to a grid
> charge from any source, on every meter topology.

### 6. Deadline-aware shed protection

In `_shed`, appliances with both a `schedule_deadline` and an
`averaging_window` are judged against their own averaged excess rather than the
shared instantaneous budget, until the deadline passes. SHED reads instantaneous
excess by design, but that urgency isn't warranted while there is no deadline
pressure — this stops a brief dip from shedding an appliance that had time to
ride it out. Falls through to normal instant-based shedding once the deadline
passes or the averaged figure also looks bad.

### 7. Post-deadline battery lock

`_check_post_deadline_battery`: once both the appliance's `schedule_deadline`
and the battery's target time have passed, the appliance is blocked unless the
battery has met its target SoC — stopping a deadline-constrained appliance
(e.g. a pool) from draining the battery during peak tariff after the solar
window has closed.

---

### 8. Battery-priority shed hold (0.3.2)

**Problem.** The `shed_before_grid_charge` deferral (section 4) shed the
appliance and waited one cycle before engaging grid charge, so the freed power
could register. But `battery_priority_shed` was set in exactly one place and
read in exactly one place, and **both required `is_on`**.
`_get_appliance_states` rebuilds every `ApplianceState` each cycle without that
field, so it defaulted to `False` on the cycle after a shed — and could not be
re-set, because the setter requires the appliance to still be on.

During the deferral cycle the optimizer therefore saw an ordinary OFF appliance
plus excess that existed *only because that appliance had just been shed*, and
restarted it via ALLOCATE. Observed in production as
`Excess available (3822W >= 2010W needed)` one cycle after
`Battery priority: min runtime met, freeing solar for battery`, followed by the
appliance and the grid-charge state machine oscillating against each other —
each spurious engagement costing a guaranteed 5 minutes of grid import via
`grid_charge_engage_min_duration_minutes`.

**Fix.**

- `_battery_priority_hold: set[str]` tracks appliances currently held OFF, and
  is persisted to `config_entry.data` via the runtime-state-key bypass (the
  same no-reload pattern as `_grid_charge_engaged`). A restart mid-hold
  previously dropped the intent and restarted the appliance on inflated excess.
- `_get_appliance_states` carries `battery_priority_shed` forward from that set
  instead of defaulting it to `False`.
- The optimizer's battery-priority branch now handles the OFF case as well,
  returning `IDLE` rather than falling through to ALLOCATE.
- The hold releases on target SoC reached, past target time, or price no longer
  cheap — deliberately **not** on "solar now covers target", which is circular:
  solar only covers it because the appliance is being held off.
- `_is_behind_deadline_raw()` mirrors the optimizer's deadline must-run test.
  Appliances behind their runtime deadline are neither shed nor held, so
  runtime commitments still win. Without this the two fight one cycle apart —
  must-run turns the appliance on, the shed knocks it straight back off.

**Note on scope.** This fixes the oscillation *after* a shed decision. It does
not change when the shed fires: `_solar_can_fill_battery` remains a reactive
per-cycle judgement, and `_balanced_strategy` in the planner is still
deadline-unaware (a flat 50/50 split of each slot's excess that never reads
`target_time`). Making the planner anticipate the battery deadline is a
separate design change.

---

### 9. Per-appliance averaging window used the wrong controller cadence (0.3.4)

**Problem.** `Optimizer.optimize()` converted a per-appliance
`averaging_window` (seconds) into a count of `power_history` entries with
`entries_needed = int(averaging_window / controller_interval)`, but
`controller_interval` was hardcoded to `30` and never received the real
value from the coordinator's configured `controller_interval` (which
defaults to 30s but is user-configurable — e.g. 60s in production here).

At a 60s controller cadence this silently doubled the effective averaging
window for any appliance with a custom `averaging_window` set: a configured
5-minute window actually averaged the last 10 minutes of history. The one
existing test for this path built its fixture history at 30s spacing, which
happened to match the hardcoded constant, so it passed without exercising
the real cadence.

**Fix.** `optimize()` now accepts `controller_interval_s` (default `30`,
preserving prior behaviour for any caller that doesn't pass it), and the
coordinator passes its real `self.update_interval.total_seconds()` on every
call.

**Testing status.**

- Full suite: 903 passed (901 pre-existing + 2 new), 0 failed.
- Along the way, fixed three stale test-fixture gaps unrelated to production
  code (hand-built coordinator mocks in `test_init.py` / `test_coordinator.py`
  missing fields added to `__init__` after the fixtures were written; one
  setup test leaking a real HA timer onto the event loop). None were
  production defects — the real `__init__` path was correct throughout.
- New: `tests/test_averaging_window_edge_cases.py` — two tests exercising a
  real 60s controller cadence (rather than the previously-hardcoded-matching
  30s), including a regression guard asserting the same `averaging_window`
  yields a different, correctly-scaled result at 30s vs 60s.

---

### 10. Backported fixes from Kolbi/PV-Excess-Control (0.3.5)

While comparing against [Kolbi's independent fork](https://github.com/Kolbi/PV-Excess-Control),
found they'd separately landed a fix for the same averaging-window bug as
section 9 (their PR #12, merged five days before this fork's 0.3.4), plus an
unrelated EV-budget fix. Backported both, with two refinements over the
0.3.4 fix along the way:

**a) `math.ceil()` instead of `int()` when converting `averaging_window` to
an entry count.** `int()` truncates: a 250s window at a 60s controller
interval gave 4 entries (240s of actual coverage), falling short of what was
configured. `math.ceil()` gives 5 entries (300s), never under-covering the
requested window.

**b) `power_history` retention now scales with the real controller interval
too.** The buffer was capped at a flat `MAX_HISTORY_SIZE = 60` entries
(~30 min at a 30-60s interval) independent of `averaging_window`. The 0.3.4
fix corrected the *conversion* from window to entry count, but a
sufficiently long `averaging_window` at a fast controller interval could
still be silently capped by this second, separate constant before the
conversion ever got a chance to matter. Replaced with
`_history_size_for_interval()`, which sizes the buffer to always cover the
new `MAX_AVERAGING_WINDOW` constant (1800s) at whatever interval is
configured.

**c) EV-connected budget fix (unrelated to averaging windows).** A
dynamic-current appliance with `override_active=True` and OFF unconditionally
reserved `max_current * grid_voltage * phases` worth of budget for
lower-priority appliances to work around -- even when its
`ev_connected_entity` explicitly reported the vehicle disconnected. No
vehicle plugged in means no load can actually be created, so this starved
other appliances of budget for a charger with nothing attached. Fixed to
reserve `0.0` in that specific case; the override command itself is
unchanged (still sent, in case a vehicle connects mid-cycle).

The `Optimizer` constructor now takes `controller_interval` directly
(matching Kolbi's cleaner design) instead of the 0.3.4 per-call
`controller_interval_s` parameter, which is retained only as an optional
override for any caller not yet updated to construct the optimizer with the
real interval.

**Testing status.**

- Full suite: 905 passed (903 pre-existing + 2 new), 0 failed.
- New: `test_averaging_window_entries_needed_uses_ceil_not_floor` --
  constructs history where a floor'd 4-entry window and a ceil'd 5-entry
  window give measurably different averages, confirming the fix actually
  takes effect rather than being masked by coincidentally-equal values.
- New: `test_manual_override_off_ev_disconnected_reserves_no_power` --
  verified to fail against the pre-fix code (a lower-priority pool appliance
  gets starved of budget by a disconnected EV's phantom 3680W reservation)
  before confirming it passes against the fix.

---

### 11. Local brand icon (0.3.6)

**Problem.** The integration's tile in Settings → Devices & Services showed
"icon not available" — the logo added in 0.3.4 only lived in the GitHub
README, which HA's frontend has no way to read. HA icons come either from
the centralized `home-assistant/brands` repo (requires a separate PR there)
or, since HA 2026.3, from a `brand/` folder shipped inside the integration
itself.

**Fix.** Added `custom_components/pv_excess_control/brand/` with
`icon.png` (256×256), `icon@2x.png` (512×512), `logo.png`, and
`logo@2x.png`, generated from the existing `logo.png`/`logo.svg` (transparent
background, circular badge fully contained in-frame — already correctly
composed for icon use). Local brand images take priority over the CDN
automatically; no manifest or config changes needed. Requires HA 2026.3+ to
take effect — on older HA the folder is silently ignored and the tile falls
back to its previous "icon not available" state, so this is a safe no-op on
older installs rather than a hard requirement bump.

---

---

### 12. Trim microsecond precision from the max-daily-runtime status message (0.3.7)

**Problem.** The "Max daily runtime reached" status/log message
interpolated `state.runtime_today` and `appliance.max_daily_runtime`
(both `timedelta`) directly into an f-string, which renders as
`str(timedelta)` -- e.g. `"7:00:13.042882 >= 7:00:00"`. The
microsecond suffix comes from HA's controller-cycle timing jitter and
carries no useful information for a person reading the pool pump's
status history.

**Fix.** Round both values to the nearest second before formatting:
`timedelta(seconds=round(td.total_seconds()))`. Message now reads
`"7:00:13 >= 7:00:00"`.

**Testing status.** Full suite: 906 passed (905 pre-existing + 1 new),
0 failed. New test asserts no `"."` appears in the rendered reason
string.

---

---

### 13. Documentation audit: fix stale upstream references, fill undocumented fork features (0.3.8)

**Problem.** `docs/installation.md`, `docs/advanced/troubleshooting.md`,
and `manifest.json`'s `codeowners`/`documentation`/`issue_tracker` fields
all still pointed at `InventoCasa/PV-Excess-Control` rather than this fork
-- `manifest.json`'s fields in particular are what HA's integration-page
"?" button and "Documentation" link actually use, so they silently sent
anyone clicking those to the upstream repo instead of this one.

Separately, five things this fork added since diverging from upstream had
**no documentation anywhere** in `docs/`:

- `battery_target_gated` (blocks fast-charge preemption once battery's hit target)
- `shed_before_grid_charge` (shed an appliance before forcing grid charge)
- The externally-managed-load add-back (evcc/external EV charger surplus correction)
- The averaging-window ↔ controller-interval relationship (the exact thing 0.3.5 fixed)
- The EV-disconnected budget behaviour from 0.3.5

Worse, `docs/configuration/sensor-mapping.md` actively contradicted the
current code: it stated *"Battery power is not added to the excess
calculation"*, which hasn't been true since this fork's very first commit.

**Fix.**

- `docs/installation.md`, `docs/advanced/troubleshooting.md`,
  `manifest.json`: repointed at `dmacwalter/PV-Excess-Control`.
  `docs/installation.md` also gets an explicit "this is the dmacwalter
  fork, see InventoCasa for upstream" pointer at the top.
- `docs/configuration/sensor-mapping.md`: corrected the battery_power
  claim, documented the actual sign convention and the
  grid-charge-engaged exception, and added a full "Externally-Managed
  Load Add-Back" section covering the sensor + priority-entity/state
  fields.
- `docs/features/battery-management.md`: added "Shed Before Grid
  Charge" and "Battery Target Gated" sections under Grid Charging.
- `docs/configuration/adding-appliances.md`: expanded "Averaging
  Window" to explain the `ceil(window / controller_interval)`
  conversion, and expanded "EV-Specific Fields" to cover the
  manual-override/disconnected-EV budget behaviour from 0.3.5.

No Python logic changed; 906 tests unaffected.

---

### 14. Slack-aware minimum runtime (0.3.9)

**Problem.** The SHED guard on `min_daily_runtime` was absolute — an appliance
below its daily total was never shed:

```python
if (not force_shed
        and appliance.min_daily_runtime is not None
        and state.runtime_today < appliance.min_daily_runtime):
    continue
```

A daily runtime requirement is a *total*, not a block, but this forced it to be
served as one contiguous run: the appliance could not be interrupted until the
whole amount was banked.

Observed 2026-08-23: the pool ran unbroken from 08:46:35 until
`Max daily runtime reached (7:00:00 >= 7:00:00)` at 15:46:38, straight through
a 13.5 kW house peak, with hours of operating window still available to make
the runtime up later. Seen again 2026-08-25 at 10:44:01, when instantaneous
excess reached -1344 W and the pool — 2h15m into a 3h minimum, window open
until 17:20 — was not even a shed candidate despite roughly four hours of
slack.

**Fix.** `_runtime_slack_seconds()` returns the spare time remaining after
reserving the outstanding runtime plus a 10% buffer:

    slack = time_until_deadline - (remaining_runtime * 1.1)

Positive slack means the appliance is merely mid-block and may be shed; zero or
negative means it is genuinely behind and is protected. The effective deadline
is `schedule_deadline` when set, otherwise `end_before` — runtime can only
accrue inside the operating window, so that is the real cut-off. When neither
is configured slack is unknowable and the previous conservative behaviour is
kept. `force_charge` still bypasses the guard entirely, as before.

The 10% buffer and the overnight wraparound deliberately mirror the deadline
must-run arithmetic in `_allocate_appliance`. The two must agree: if SHED and
must-run disagree about whether an appliance is behind, they fight one cycle
apart — must-run turns it on, SHED knocks it straight back off.

`shed_sort_key` is unchanged, so appliances that have already met their minimum
are still preferred as shed candidates over those that have not.

**Consequence.** Appliances with a daily minimum will cycle more than before,
because they can now be interrupted mid-block for the first time. This is the
intended trade — runtime is deferred, not lost — but it is the most
behaviourally visible change in this release. Watch toggle counts on marginal
days; equipment with compressors (pool heat pumps) is the main concern.

### 16. Pre-target battery protection window (0.3.11)

**Problem.** Excess is measured as PV minus load, so whatever the battery is
absorbing counts as available to appliances. Two paths could then run an
appliance off the battery shortly before `battery_target_time`:

- The grid-supplement paths only check tariff and power budget. A daytime rate
  under `cheap_price_threshold` makes an appliance startable with little or no
  real surplus.
- Once running, the deadline-aware shed skip (item 6) uses the appliance's
  averaged excess while its `schedule_deadline` is still ahead. A dip that
  keeps bouncing positive never pulls the average below the off threshold.

The post-deadline battery lock (item 7) only engages at the target time itself,
which is too late to help.

Observed 2026-09-26, target 100% by 15:50: at 15:21, with SoC 90%, the pool
started on `Grid supplement: 298W from grid (tariff 0.180 <= threshold 0.200)`
with 1049 W of averaged excess against 2010 W needed. It then logged
"shed imminent" at -681, -1228 and -1064 W without shedding, while the battery
discharged at up to about 1.5 kW. It was switched off by hand at 15:31.

**Fix.** A new global option, `battery_protect_window_minutes` (Battery step,
default 0 = off). While SoC is below `battery_target_soc` and the time is within
`[battery_target_time - window, battery_target_time)`:

- the opportunity-cost, standard and dynamic grid-supplement paths are closed,
  and `_cheap_window_target_amps()` returns `None`, so no grid top-up can start
  an appliance or raise its current;
- SHED skips the deadline-aware averaged-excess exemption and acts on the
  instantaneous balance.

Appliances with genuine surplus above their normal on-threshold still start.
Deadline must-run (`bypasses_cooldown`) is untouched. `battery_target_gated`
appliances are exempt, because they are the battery charging path. As with the
other gates, missing data never blocks: with no plan, no target or no SoC
reading, the window is treated as inactive.

**Tests.** `tests/test_battery_protect_window.py`, 14 cases. With the window at
0, the suite reproduces both the 15:21 start and the held-on shed exactly as
observed. With it set, both are closed. Also covered: target already reached,
window not yet open, after target time, charge-path exemption, missing SoC,
timezone-aware targets, real surplus still starting the appliance, and the
cheap-window current override. Full suite: 929 passed.

### 17. Battery target protection is now a feasibility check (0.3.12)

**Problem with 0.3.11.** The fixed window blocked grid supplement for its whole
length whenever SoC was below target. On Ergon 14C that is the wrong answer:
the 0.18 day rate is the cheapest grid energy of the day (0.25 overnight, 0.45
peak), so running the pool from the grid before the peak is correct, even when
the energy is routed through the battery, provided the battery can still be
refilled before the target. On 2026-09-26 it could: a grid charge from 15:31
took SoC from 90% to 99% by 15:49, about 7 kW averaged across the top of
charge.

**Fix.** `battery_protect_window_minutes` is retired. Two options replace it on
the Battery step:

- `battery_protect_charge_rate_w`: the charge rate you can rely on near the top
  of charge (CC-CV taper included), from grid if grid charging is available.
  0 disables, which is the default.
- `battery_protect_margin_minutes`: reserve time on top of the calculated
  charge time. Default 5.

Protection engages only when

    (target_soc - soc) / 100 * battery_capacity / rate + margin >= time left

and SoC is below target before `battery_target_time`. What it does once engaged
is unchanged from 0.3.11: grid-supplement paths are closed, and SHED drops the
deadline-aware averaged-excess skip. The same exemptions apply
(`battery_target_gated`, deadline must-run), and missing data, including an
unset `battery_capacity`, never engages it.

With 22.4 kWh, 7000 W and 5 min, the 15:21 start on 2026-09-26 (10% short,
29 min left to 15:50) is allowed: 19 + 5 min needed. The gate would close at
about 24 minutes out
for a 10% shortfall, or earlier for a larger one.

**Tests.** `tests/test_battery_protect_target.py` replaces
`test_battery_protect_window.py`, 17 cases. Adds: allowed while recovery time
remains, blocked once it runs out, larger shortfalls engage earlier, the shed
hold kept while recoverable, and a missing capacity. Full suite: 932 passed.

### 18. Battery target protection: grid-charge exemption and two-stage charge model (0.3.13)

**Problem with 0.3.12.** A minute-by-minute simulation of one installation
(22.4 kWh GoodWe, Ergon 14C, pool 1.8 kW needing 3 h a day, deadline 17:20;
see `tests/battery_protect_sim.py`) found one case where protection made
things worse. On an overcast day (PV 20% of 2026-09-26, SoC 40% at 11:00) it
engaged at 12:19 and blocked the pool's 0.18 slots. Must-run later forced the
pool on after 15:50, in the 0.45 peak, running from the battery: 81 minutes
and 1.78 kWh, against 32 minutes and 0.70 kWh with protection off. There were two causes:

- The gate kept blocking while the battery was already being grid-charged.
  Appliance load is then met by extra import and does not slow the charge,
  so blocking it only moves runtime out of the cheap window.
- One charge rate for the whole shortfall. A rate that is right for the
  tapered top of charge overstates the time needed from low SoC by about a
  third, so the gate engaged hours too early.

**Fix.**

- The gate stands aside while the battery charges at 500 W or more and the
  site imports at 200 W or more at the same time. In self-consumption that
  combination only happens during a forced grid charge.
- Two new options on the Battery step: `battery_protect_bulk_rate_w` (default
  0, which means the assured rate applies throughout, as in 0.3.12) and
  `battery_protect_taper_soc` (default 90). Below the taper SoC the bulk rate
  applies; above it, the assured rate.

**Results** (off vs 6000 W assured, 10 min margin, 9000 W bulk):

- Overcast: 0.73 kWh from the battery after 15:50, against 0.70 with
  protection off and 1.78 with the 0.3.12 logic.
- Cloudy with no grid charge: SoC at 15:50 is 32.6% vs 27.1%, 3 h still met.
- Sunny or mixed days: runtime and SoC unchanged within minutes.

Setting the pool's end time and deadline to 15:50 kept every scenario out of
the peak whatever the gate setting, with the 3 h minimum still met to within
a few minutes.

**Tests.**

- `tests/test_battery_protect_target.py` adds 11 cases covering the
  two-stage times, the grid-charge exemption and its thresholds, and that
  shed is still instantaneous without a grid charge.
- `tests/test_battery_protect_scenarios.py` adds 20 whole-afternoon
  scenarios through the real optimizer, compared against protection off.
  Run against the 0.3.12 logic, 9 of the new tests fail, including the
  overcast regression.
- Full suite: 963 passed.

Also corrected: sections 16 and 17 described 2026-09-26 against a 16:00
target. The target on the day was 15:50. The conclusions are unchanged.

### 19. Battery target protection: minimum runtime first, wider grid exemption (0.3.14)

**Found by randomised testing.** The 0.3.13 scenario simulator was driven with
randomly drawn afternoons, varying:

- PV level, cloud noise and PV collapse,
- start SoC and runtime already done,
- six grid-charge policies,
- random extra loads and SoC dropouts,
- three pool deadline settings,
- two recorded days (2026-09-23 and 2026-09-26).

Each afternoon was compared with protection off. At first, some peak-time
battery use looked like a regression, but it was only shifted: end-of-day SoC
was the same. Judged on that, 0.3.13 still had one real failure mode, in 4 of
300 scenarios. If the gate blocked an appliance that had not yet met its
minimum daily runtime, it could finish 15-30 min short. Must-run starts late,
and SHED's slack check can stop it again before the window closes.

**Fix.**

- The gate does not apply to an appliance until it has met its minimum daily
  runtime.
- The grid exemption now covers any state where the battery is not supplying
  the house: the site importing at 200 W or more while the battery charges,
  idles or sits at its floor (discharge under 200 W). 0.3.13 required
  charging, so a battery held in standby or at its floor still blocked
  appliances whose load was coming from the grid anyway.

**Results** (recommended settings, 1300 random scenarios across five seeds):
no violations. Mean SoC at target is +0.56 to +0.77 points against off, and
mean runtime change is -8 to -10 min, all above the minimum.

**Tests.**

- `tests/test_battery_protect_properties.py`: 40 fixed-seed random
  scenarios checked against the four invariants. Run against the 0.3.13
  logic, 4 of the 40 fail.
- `tests/test_battery_protect_config.py`: 10 tests covering the options
  flow schema, defaults, saved values and range checks. They also build the
  real coordinator and confirm it hands the settings to the optimizer, the
  retired 0.3.11 window key included.
- `tests/test_battery_protect_target.py`: minimum-runtime-first and the
  wider exemption. The test power states are now physically consistent, with
  a deficit met by the battery rather than by import.
- `tests/test_battery_protect_scenarios.py`: three 2026-09-23 replays.
- Full suite: 1023 passed.

### 20. Grid supplement and must-run fixes (0.3.14)

The same simulation turned up four faults that predate the battery gate.

1. **Grid supplement cycled on and off.** An appliance started on grid
   supplement was shed on the next check once its own grid draw showed as a
   deficit. It could not restart until the switch interval had passed, so it
   cycled about 10 min on and 10 min off through the cheap window. A running
   non-dynamic appliance is now held on, with the reason "Grid supplement
   (staying on)", while grid supplement is still permitted. That means a
   cheap tariff, the battery gates clear, and the grid share within
   `max_grid_power`. Without `max_grid_power` the appliance's own measured
   draw is allowed, since a pool heater draws ~1.95 kW against 1.81 kW
   nominal. SHED already leaves grid-supplement decisions alone.
2. **Must-run was masked by grid supplement.** A grid-supplement start is
   evaluated before must-run, but it did not carry must-run's cooldown
   bypass. Inside the switch interval the start was deferred and must-run
   was never reached. Grid-supplement starts now carry the bypass whenever
   must-run is also due.
3. **Slack ignored the switch interval.** SHED released an appliance still
   owed runtime with any positive slack. Once shed, it could not restart for
   the switch interval, so it could finish short. SHED now requires more
   slack than the switch interval.
4. **Starts too close to the end of a cheap window.** A grid-supplement
   start less than one switch interval before the window ends commits the
   appliance into the dearer period. In the simulation, a start at 15:46 ran
   until 15:56 in the 0.45 peak. Such starts are now refused unless must-run
   is due. This uses the price sensor's `price_windows` (consecutive cheap
   windows merge). Without windows, behaviour is unchanged.

**Results**, 250 random afternoons (same simulator, gate off, before/after):

- Switchings per afternoon: 17.4 to 2.0.
- Pool runtime: +45 min on average.
- Minimum runtime met: 247/250 to 250/250.
- Pool running in the peak: 2.5 to 1.7 min.
- Overcast day: 36 switchings and 3 h become 2 switchings and 4 h 48 min,
  with no peak running.

**Trade-off.** In self-consumption, "grid supplement" draws from the battery
until the battery is held or empty. With a grid charge that starts when
needed, the extra runtime is refilled at 0.18 and SoC is unchanged. With
fixed-time or no grid charging, mean SoC at the target is 1.3 to 4.9 points
lower, and the battery gate recovers some of that. Across 1250 random
scenarios with the gate on, three marginal cases fell outside the invariants:

- SoC at target 1.2 points below off, twice.
- 8 extra switchings once, with the battery at its floor.

**Tests.**

- `tests/test_grid_supplement_hold.py`: 17 tests. Each fix was reverted in
  turn to confirm that at least one test fails.
- Two new scenario tests: no cycling through the cheap window, and target
  still reached with a just-in-time charge.
- The simulator now supplies `price_windows` and holds a just-in-time grid
  charge once started, as the real one was held on 2026-09-26.
- Full suite: 1043 passed.

### 21. Battery target protection removed (0.3.15)

The battery target protection added in 0.3.11-0.3.14 (sections 16-19) is
gone, along with its settings. It depended on too many site-specific factors
to be worth configuring: charge rate and taper, margin, and whether and when
something else grid-charges the battery. On a tariff where the pre-peak rate
is the cheapest grid energy, a grid charge that starts when needed makes it
largely redundant. Its settings are no longer offered or read. Any values
saved under 0.3.11-0.3.14 stay in the config entry unused.

Kept: the four grid supplement and must-run fixes (section 20). None has a
setting. Compared with v0.3.10, the integration now differs only in those
fixes.

**Tests.**

- The battery-protection tests are removed.
- The simulator is now `tests/scenario_sim.py`, and
  `tests/test_pool_scenarios.py` checks outcomes directly: minimum runtime
  met where the day allows, no more than 4 switchings, and no peak-time
  running from the battery. It covers 18 named scenarios and 40 fixed-seed
  random ones. Reverting any one fix makes these tests or
  `tests/test_grid_supplement_hold.py` (16 tests) fail.
- Offline, 900 more random afternoons had one marginal case: a pool on
  solar excess until 16:23 drew just over 0.1 kWh from the battery after
  15:50.
- Full suite: 991 tests. Two upstream tests in `TestDeadlineReasonStrings`
  depend on the wall clock and fail after 14:00 UTC. They fail the same way
  on v0.3.10.

### 22. Streamlining, no behaviour change (0.3.16)

The integration drops from 11,593 to 11,121 lines.

**Dead code removed.**

- `controller.py` (432 lines) was an unused duplicate of the coordinator's
  sensor-reading and apply path. It was inherited from upstream, and nothing
  imported it except its own tests.
- Unused imports, constants, a local variable and the `RunRecord` dataclass.
- Its tests went with it, except the ones that still describe live
  behaviour. Those were rewritten against `coordinator._apply_decisions`:
  service domain follows the entity domain, the switch interval blocks
  changes, and the bypass flag overrides it.

**Repeated logic consolidated in the optimizer.**

- Deadline arithmetic was written out four times: must-run standard,
  must-run dynamic, the must-run check on grid-supplement starts, and SHED's
  runtime slack. It now lives in `_until_deadline()`.
- The must-run test and reason text were duplicated. They now live in
  `_must_run_reason()`.
- Both grid-supplement start sites now use `_grid_supplement_allowed()`.

**Grid supplement is an explicit flag, not a word in the reason.**

`ControlDecision.grid_supplement` replaces four checks for "grid supplement"
in the reason text: the SHED skip, the pre-emption skip, the battery
discharge block, and analytics source attribution. Previously, rewording a
status message could silently change what got shed.

**Verification.**

- While developing, a temporary assertion checked on every decision that
  the flag matched the old text test. It held across the whole suite and 278
  simulated afternoons.
- Every optimizer decision (action, current, reason text, cooldown bypass)
  and the battery discharge action, minute by minute across those 278
  afternoons, is identical before and after. That covers 218 with the pool
  as configured and 60 as a variable-current appliance.
- Two upstream tests in `TestDeadlineReasonStrings` read the real clock and
  failed after 14:00. They now pin it.
- Full suite: 939 passed.

### 23. End-to-end tests in a real Home Assistant (tests only, no release)

`tests/test_live_home_assistant.py` loads the integration into a real Home
Assistant instance. It sets up a config entry with an appliance subentry,
forwards the platforms and runs the coordinator on its update timer. Sensors
are fed minute by minute from the scenario simulator, and a stand-in pool is
switched by the integration. There are four tests:

- setup creates the expected entities and unloads cleanly;
- a sunny day starts the pool once and runs it steadily on solar;
- an overcast day holds it on grid supplement from 11:02 and stops it at
  15:50;
- cloud flicker does not cycle it.

With the grid-supplement hold reverted, three of the four fail. Set
`PVEC_TRACE_DIR` to write a minute-by-minute trace of switch calls, every
entity state and analytics, for diffing two versions. Used this way, 0.3.15
and 0.3.16 produced identical traces on four days.

`requirements_test.txt` now pins `pytest-homeassistant-custom-component`
0.13.366 (Home Assistant 2026.9.3, Python 3.14). The old loose pin resolved
to Home Assistant 2025.1, which is older than the declared minimum (2025.8)
and has no config subentries. The full suite passes on the new pin: 943
tests.

### 24. Grid-charged battery is not counted as excess (0.3.17)

**Problem.** Excess includes whatever the battery is charging at. In the
combined-meter branch the battery's charge power is added back explicitly;
in the other hybrid branches it is implicit in `pv - load`. That is right
when the battery is taking solar, because an appliance switched on would take
that solar instead. It is wrong when something charges the battery from the
grid at a fixed rate. The charge does not slow down for the appliance, so
every watt the appliance draws is extra import.

Section 5 covered this for the integration's own forced grid charge, and only
in the combined-meter branch. A grid charge ordered by anything else, such as
Predbat or the inverter's own schedule, was still counted as excess in every
branch.

Observed 2026-10-15 14:33. Predbat was grid-charging the battery at 9.6 kW
before the peak:

- PV 6.2 kW, house 4.2 kW including the pool, import 7.6 kW.
- Excess read +2,015 W (PV minus load), and the pool stayed on:
  "Staying on (900W drawn) - shed at -100W (current: +2031W)".

**Fix.** `_exclude_grid_charged_battery()` runs after the branch logic in
`_collect_power_state`. The trigger is the battery charging at 500 W or more
while the site imports at 200 W or more. These are the same thresholds the
0.3.13-0.3.14 grid exemption used for "charging from the grid". Import comes
from the combined meter when there is one. Otherwise it is worked out from
the energy balance: load + battery charge - PV - export. The state has to
hold on two consecutive controller cycles, so the few seconds of import an
inverter shows while it catches up with a cloud edge are ignored. Once
confirmed, excess is capped at the grid balance (export minus import), which
drops the battery credit.

The cap can only lower excess. Solar-only charging, a discharging battery, a
trickle charge under 500 W and missing readings are all unchanged. For this
integration's own forced grid charge on a combined meter, the result is the
same as before. Entering and leaving the state are logged at INFO.

No setting. Like section 5, this corrects a false excess reading.

**Effect.** With the 14:33 readings, excess goes from +2,015 W to -7,613 W
on the second cycle. From there the normal rules decide, and they read the
appliance's draw as grid energy, not solar:

- If grid supplement is allowed for the appliance at the current tariff, it
  stays on as "Grid supplement (staying on)". The grid share counts against
  `max_grid_power` and is attributed to the grid in analytics. On Ergon 14C
  that is the case before the peak: 0.18 is under a 0.20 cheap threshold.
- Otherwise it is shed under the usual SHED rules. The slack check
  (section 14) still protects an appliance behind its minimum daily runtime,
  and deadline must-run still wins.

So whether an appliance runs during a grid charge is now decided by its
grid-supplement settings, not by a false solar reading. To keep it off during
any grid charge, set its cheap price threshold below the rate at which the
battery is grid-charged, or set a `max_grid_power` below its draw.

When the grid charge ends, the battery credit returns on the first cycle.

**Tests.** `tests/test_grid_charged_battery.py`, 24 cases.

20 run on the excess reading. 18 of these are six scenarios, each run on three
meter topologies (combined, export-only, and no grid sensor):

- the 14:33 readings;
- solar charging still counted;
- one cycle of import ignored, using a recorded cloud edge;
- the credit returning when the charge ends;
- a discharging battery;
- a trickle charge under 500 W.

The other 2 run on the combined meter only, where the case arises:

- the integration's own forced charge unchanged;
- a missing battery reading.

4 feed the 14:33 readings through the real optimizer, with the pool past its
minimum runtime:

- with the reading not yet confirmed (what every cycle read before 0.3.17),
  the pool stays on as if solar-powered;
- after it, at 0.18 against a 0.20 threshold, it stays on as grid supplement;
- with grid supplement off, or a threshold under 0.18, it is shed.

With the cap removed, 6 cases fail: the 14:33 reading on all three
topologies and the three optimizer cases that depend on it. Full suite on
Home Assistant 2026.9.3: 967 passed.

### 25. Planner looks forward only, and form edits apply at once (0.3.18)

**Hours already past.** A tariff usually lists the whole day, so the planning
timeline started at midnight at any time of day. An appliance with a deadline
is scheduled earliest slot first, so its minimum runtime always went into the
small hours. A pool needing 3 h by 15:50 was "planned" for 00:00-11:00 even
when the plan was made at 13:00, and lost the plan's lower start threshold
from 11:00.

`create_plan()` now drops slots that are over and starts the slot in progress
at the current time. The scheduler also counts the runtime an appliance has
already had today, so a plan made at 13:00 asks only for what is still owed,
and for nothing once the minimum is met.

**Edits in the appliance form.** Priority and minimum/maximum daily runtime
are held in runtime values that win over the saved appliance data. They were
filled at startup only, and a form edit does not reload the integration, so
the old values stayed in use until the next restart. They now follow every
saved change, still without a reload. The number entities were not affected.

**Tests.** `tests/test_planner_past_slots.py` (8 cases) and
`tests/test_form_edit_applies.py` (5 cases). 12 of the 13 fail on 0.3.17; the
other guards the number entities. `tests/test_planner.py` now runs with the
clock set to the start of the day its slots are on.

### 26. Auto grid charge fixes (0.3.19)

> **Not tried on a real inverter.** These changes pass the automated tests
> against a simulated inverter only. The author does not use auto grid charge.
> If you do, watch the first few charges. The manual Force Charge switch sends
> the same inverter commands, so it is affected too.

**Target time.** Three faults kept auto grid charge from starting:

- A target time stored as `16:00` instead of `16:00:00` was not understood,
  and auto grid charge never ran, with nothing in the log. The form's default
  is `16:00`.
- Once the target time had passed for the day, nothing engaged until midnight.
  For a target such as 07:00 that ruled out the whole evening. A target before
  noon now means the next morning once today's has passed. Later targets still
  wait for the next day, so solar gets its chance first.
- The time came from the system clock's zone, not Home Assistant's. The two
  can differ, for example in a container without a time zone set.

**Battery-priority hold.** The hold from section 8 was meant to end at the
target time but did not check it. An appliance stayed off for as long as the
price was cheap and the battery below target. It now ends at the target time.

**Inverter commands.** Commands were sent without waiting for the result, so
they could overlap, and the integration recorded a charge as started or stopped
even when the inverter refused. Each command now waits for the one before it
(30 s limit). A failure is logged and tried again on the next cycle, and a
half-finished start is undone. The switches use the same code.

**Forecast.Solar.** Forecast times without a time zone raised an error in the
solar check and stopped the whole control cycle. They are now read as local.

**Options form.** Clearing a grid charge field, or changing the inverter type
from hybrid to standard, left the old grid charge settings in place.

**Still open.** Charging starts at the latest time that reaches the target by
the target time. It does not look at when the cheap price ends, so a cheap
period that ends well before the target time can be missed. Set the target
time to the end of the cheap period.

**Tests.** `tests/test_grid_charge_fixes.py`, 15 cases, 14 of which fail on
0.3.18.

---

## Testing status

- **0.3.19:** full suite 995 passed (Python 3.14). Not tried on a real
  inverter. See section 26.
- **0.3.18:** full suite 980 passed (Python 3.14). See section 25.
- **0.3.17:** full suite 967 passed on Home Assistant 2026.9.3 (Python 3.14).
  24 new tests in `tests/test_grid_charged_battery.py`; 6 of them fail with
  the cap removed. See section 24.
- **0.3.9:** full suite 915 passed, zero failures. 9 new tests in
  `tests/test_runtime_slack.py`, of which 8 fail against unpatched 0.3.8 —
  covering the slack boundaries (met, behind, overnight deadline, window-end
  fallback, no deadline configured, 10% buffer) plus two end-to-end cases that
  drive the real `Optimizer` and assert SHED's candidate set actually changes.
- **0.3.2:** the upstream `pytest` suite now runs — 888 passed. The 13
  remaining failures and 1 error are pre-existing and byte-identical before and
  after the change (the test environment resolves to HA 2025.1.4 while the
  integration targets 2026.x); no regressions introduced.
- **0.3.2:** 11 new tests in `tests/test_battery_priority_hold.py`, of which 5
  fail against unpatched source. These are the first tests to cover
  `battery_priority_shed`, `shed_before_grid_charge`, or the hold's persistence
  across restarts — `grep` for any of them previously returned nothing.
- **0.3.2:** the interaction was additionally exercised by driving the real
  `Optimizer` through a simulation harness across ten edge cases plus
  adversarial restart, starvation, cloud-flicker and engage-floor scenarios.
  Headline results (before -> after): observed incident 3 -> 1 toggles;
  marginal excess 13 -> 0; cloud flicker 15 -> 1 with grid import 0.107 -> 0.000
  kWh; unreachable battery target 179 -> 1; restart mid-hold 2 -> 0. A
  genuinely-needed grid charge still engages on the identical cycle.
  Caveat: the harness modelled the real-time path of `_solar_can_fill_battery`,
  not the Solcast forecast path that triggers it in production, so trigger
  thresholds there will differ. The interaction is downstream of that decision.
- All modified modules compile cleanly.
- The external-load add-back decision table was verified in isolation across
  ten cases: PV mode, priority mode, case and whitespace variants, unavailable
  priority entity, unavailable power sensor, zero draw, `None` excess, feature
  unconfigured, and incomplete override config.
- **Not run before 0.3.2:** the upstream `pytest` suite, which requires the
  `homeassistant` package. Config-flow wiring is verified by compilation and inspection only —
  walk the config flow once after installing to confirm the new fields render
  as expected.

---

## Suggested upstream PR description

> ### Add battery-SoC-aware gating for inverter-commanded charge switches
>
> Adds an opt-in `battery_target_gated` flag for appliances that command an
> inverter to charge (e.g. a GoodWe "fast charge" switch) rather than being
> wattage-limited to actual solar excess.
>
> **Problem:** PREEMPT and the grid-supplement paths are pure power-budget
> checks with no battery SoC awareness. In production this let PREEMPT free
> wattage by shedding a lower-priority appliance and use it to justify enabling
> a battery fast-charge switch — with the battery already at 98 % SoC and
> climbing on solar alone, resulting in grid import into a nearly-full battery.
> This bypasses the documented grid-charging logic, which correctly gates on
> "cannot reach target using solar alone" plus a price threshold.
>
> **Fix:** flagged appliances are excluded from PREEMPT and all three
> grid-supplement paths once `battery_soc >= plan.battery_target.target_soc`.
> Default `False`, fully backward compatible. The gate never blocks on missing
> data (no plan / no target / no SoC reading → not blocked).
>
> Also included: a UI fix where the "cheap window target current" field's
> suggested value defaulted to `max_current`, making every dynamic-current
> appliance look deliberately configured for max-current grid draw.

<div align="center">

<img src="logo.png" width="420" alt="Wattson — smart home battery control">

# Wattson

**Explainable smart home battery control for Home Assistant**

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-1565C0.svg?style=for-the-badge)](https://github.com/hacs/integration)
[![Version](https://img.shields.io/badge/version-3.5.16-00B4B0.svg?style=for-the-badge)](#)
[![License](https://img.shields.io/badge/license-MIT-1565C0.svg?style=for-the-badge)](#)
[![Maintained](https://img.shields.io/badge/maintained-yes-22C55E.svg?style=for-the-badge)](#)

</div>

---

Wattson recalculates the most economical way to use your home battery every
few minutes, based on dynamic electricity prices, expected household demand,
solar production, battery limits, and conversion losses. It can publish the
plan as advice only or apply the first action directly to your battery.

Wattson is designed to be inspectable. Every decision includes the calculated
setpoint, the reason for the action, the expected state of charge, and the
inputs used by the planner.

## Highlights

- **Rolling-horizon DP planner.** A dynamic-programming planner selects the
  lowest-cost path across the available hourly price forecast.
- **Safe by default.** Wattson starts in shadow mode and does not control the
  battery until you enable the master switch.
- **No battery export by default.** Discharge is limited to household demand.
  Deliberate export requires the separate selling switch and price threshold.
- **EV guard.** Battery discharge and selling stop immediately when a configured
  EV charger starts drawing power.
- **Multi-brand control.** Built-in adapters support Zendure, Marstek (Local
  API and RS485/Modbus), and generic number-based battery controls.
- **Live peak and solar assistance.** An optional real-time layer responds to
  unexpected demand peaks and surplus solar. It can also use conservatively
  forecast solar that would otherwise no longer fit in the battery to reduce
  grid import before that solar arrives.
- **Explainable operation.** Advice entities expose the complete plan, reason,
  next action, reserve, inputs, and recent decision history.
- **Local and dependency-free.** The planner runs locally in Home Assistant and
  does not require a cloud service or third-party Python package.

## Installation through HACS

1. Open **HACS → Integrations**.
2. Open the menu in the upper-right corner and choose **Custom repositories**.
3. Add this repository URL and select the **Integration** category.
4. Find **Wattson** in HACS and install it.
5. Restart Home Assistant.
6. Open **Settings → Devices & services → Add integration** and search for
   **Wattson**.

Only one Wattson instance is required for one battery and one planner.

## Initial setup

The four-step setup wizard creates the integration only after all required
measurements and control entities have been selected:

1. **Battery adapter** — Zendure, Marstek (Local API), Marstek (RS485/Modbus),
   or Generic.
2. **Measurements and forecasts** — price, state of charge, grid power, and
   optional EV/PV sources.
3. **Battery control** — the adapter-specific entities Wattson is allowed to
   control.
4. **Battery limits** — usable capacity, minimum state of charge, maximum charge
   and discharge power, and the optional selling threshold.

New installations do not inherit entity IDs from the developer's Home
Assistant instance. All settings remain editable later through the integration's
**Options** dialog.

### Required and optional sources

| Source | Expected value |
|---|---|
| Dynamic price sensor | Current import price and an hourly `forecast` attribute |
| Battery SoC | State of charge in percent |
| Grid/P1 power | Positive for grid import, negative for grid export |
| EV charger 1/2 | Optional charging power sensors |
| Current PV power | Optional current solar production |
| PV remaining today | Optional remaining solar-energy forecast |
| PV tomorrow | Optional next-day solar-energy forecast |
| Battery charge/discharge power | Optional telemetry used by the watchdog and load correction |

Power sensors and control numbers may use `W`, `kW`, or `MW`. Wattson
normalizes them internally to watts. Solar-energy forecasts may use `Wh`,
`kWh`, or `MWh`.

### Supported price forecast formats

Each item in the price sensor's `forecast` attribute may use either format:

```json
{"datetime": "2026-07-10T12:00:00Z", "electricity_price": 2450000}
```

The Zonneplan `electricity_price` value is divided by `1e7`, or:

```json
{"start": "2026-07-10T12:00:00Z", "price": 0.245}
```

Generic forecasts may use `datetime`, `start`, or `from` for the timestamp and
`price` or `value` for the price. Prices are normalized from common `€/kWh`,
`ct/kWh`, or `€/MWh` sensor units.

If the forecast begins at the next hour, Wattson inserts the current sensor
price for the active hour so that it does not execute a future setpoint early.

### Solar forecast treatment

The packaged forecast calibration is `pv_bias = 1.05` (measured: the daily
forecast source underestimates actual production by ~5%). Current PV power is
taken from the live power sensor without bias — that is a measurement, not a
forecast. Forecast quality remains installation-specific, so it should be
checked against actual daily production before active control is enabled.

Solar-backed real-time discharge is deliberately more conservative than the
hourly plan. It uses only the remaining complete hours of the current day,
counts 75% of forecast PV, subtracts expected household load and the battery's
existing free capacity, and keeps an additional 0.75 kWh uncertainty buffer.
Only the energy still expected not to fit in the battery becomes available for
early discharge.

**Nowcast.** When the measured PV output right now deviates from the forecast
for the current hour (forecast at least 150 W), the rest of today's forecast is
scaled by that ratio (clamped to 0.1–1.5), fading back to the plain forecast
with a two-hour time constant. Tomorrow is never touched. This keeps a rainy
afternoon from looking like an upcoming solar surplus, which otherwise made the
planner keep postponing grid charging to 'sunny' quarters that never came.

## Battery adapters

### Zendure

The Zendure adapter controls the
[Zendure Home Assistant integration](https://github.com/FireSon/Zendure-HA).
It uses:

- an operation-mode `select`;
- a manual-power `number`;
- charge and discharge limit `number` entities;
- optionally the AC-mode `select` (strongly recommended: the device only
  charges from AC while it is set to `input` and only discharges on `output`,
  and Zendure's own manager does not switch it reliably — Wattson sets it to
  match every charge/discharge command);
- optional HEMS/AI-state and measured charge/discharge sensors.

Normal discharge uses a stable manual setpoint. Wattson reconstructs household
demand from P1 plus measured battery output, raises the setpoint immediately
when demand increases, and cuts it back immediately when P1 export appears.
This deliberately gives the real-time target a single owner: Wattson changes
the manager's manual-power entity, while the Zendure manager alone translates
that target to the device's physical `outputLimit`. Running native
`smart_discharging` alongside Wattson's tracking loop made both controllers
write the same target and caused repeated zero-output intervals. If the
battery's own HEMS/AI mode is active, Wattson continues publishing advice but
does not issue commands.

Zendure's native `smart_charging` mode owns the physical input limit while it
tracks solar export. Configure the Zendure Manager fuse group to the same
ceiling as Wattson's maximum charge power (for example `group2000` for 2000 W).
This lets native matching respect the configured ceiling without Wattson and
the vendor manager repeatedly overwriting each other's input limit. The input
limit, output limit, and AC-mode entities are also used for directional safety
stops and must refer to the same physical battery.

The fuse group also caps discharge: on `group2000` the device delivers at most
2000 W even when Wattson's maximum discharge power is set to 2400 W. Wattson
reads `select.<device>_fuse_group` (derived from the configured
`number.<device>_output_limit`) and plans with the lower of the two; the
effective ceiling is published as `ontlaad_max_w` on the advice sensor. If the
select entity has been renamed, set the maximum discharge power option to the
fuse-group value yourself.

Grid limit: with three per-phase P1 power sensors, the main fuse rating per
phase and the phase the battery is connected to (options `ent_p1_fasen`,
`hoofdzekering_a`, `accu_fase`), Wattson never charges so hard that the
battery phase exceeds 90 % of the fuse. When an EV or heat pump starts on that
phase while charging, the charge power drops immediately; the active cap is
published as `netbegrenzing_w`. Fuse 0 disables the limit.

Low manual setpoints also require the Zendure manager to wake one idle device
at its official 50 W start threshold. The compatibility patch used by the
validated Home Assistant installation is versioned as
`patches/zendure_ha-manual-idle-kickstart.patch`. HACS updates of `zendure_ha`
can overwrite that third-party file; re-run the patch check after every such
update before enabling active control.

### Marstek

Wattson ships two Marstek adapters. Pick the one that matches how the battery
is connected to Home Assistant.

#### Marstek (Local API)

For a Venus C/D/E connected over Wi-Fi through the Marstek **Local API**
(UDP port 30000, enabled in the Marstek app under Open API). Works with the
HACS integrations
[jaapp/ha-marstek-local-api](https://github.com/jaapp/ha-marstek-local-api)
(and its Flodesirat fork) and
[taurgis/has-marstek-local-api](https://github.com/taurgis/has-marstek-local-api).
Wattson controls the battery through the integration's `set_passive_mode`
service: one signed power value (positive discharges, negative charges) plus a
countdown.

Configure:

- the battery **device** of the Local API integration;
- the integration domain, or leave it on `auto` (Wattson detects which
  integration provides `set_passive_mode`);
- optional measured charge and discharge power sensors (for example
  `battery_power_in` / `battery_power_out`).

Every command, including rest, is sent with a 15-minute countdown and
refreshed every 5 minutes while control is enabled. That countdown is a
dead man's switch: if Wattson stops, is unloaded, trips, or blocks itself,
nothing is refreshed and the battery returns to its own operating mode within
15 minutes. Note that the Local API integrations poll telemetry at 60 s, so
Wattson's watchdog sees battery power with that delay. Venus E 2.0 units do
not offer the Local API.

#### Marstek (RS485/Modbus)

For a Venus E/A/D controlled through RS485/Modbus, for example using
[ViperRNMC/marstek_venus_modbus](https://github.com/ViperRNMC/marstek_venus_modbus),
the
[LilyGO ESPHome configuration](https://github.com/whyisthisbroken/marstek-lilygo-rs485)
or the
[Home Assistant Modbus configuration](https://github.com/reschcloud/marstek_venus_e_modbus_home_assistant).

Configure:

- a force-mode `select` (labels such as None/Charge/Discharge or Dutch
  equivalents), or a numeric mode entity using `0 = stop`, `1 = charge`, and
  `2 = discharge` (register 42010);
- forced charge power (register 42020);
- forced discharge power (register 42021);
- optionally the RS485 control mode `switch` (register 42000): the battery
  silently ignores force registers while RS485 control is off, so Wattson
  turns the switch on before its first command when it finds it off;
- optionally the charge/discharge-to-SoC `number` (register 42011): the
  battery stops a forced charge at this SoC, so Wattson sets it to the plan
  ceiling when charging (100 % in the calibration window) and to the minimum
  SoC when discharging. Without it, a low value left behind by the app
  silently caps every charge;
- optional measured charge and discharge power sensors.

Rest matches labels such as `standby`, `stop`, `none` and Dutch `uit`; power
values are rounded to the entity's step (50 W on the Modbus integration).

With [ViperRNMC/marstek_venus_modbus](https://github.com/ViperRNMC/marstek_venus_modbus)
the control entities (`force_mode`, `set_charge_power`, `set_discharge_power`,
`rs485_control_mode`, `charge_to_soc`) are **disabled by default**: enable
them on the device page before selecting them in Wattson. That integration
only exposes a signed `battery_power` sensor; create two template sensors
(charge = positive part, discharge = negative part, verify the sign on your
unit) to give Wattson's watchdog separate charge and discharge power. Venus E
1.x/2.x units use the same force registers as v3; they have no Local API, so
Modbus is the only control path for them.

### Generic

The Generic adapter works with integrations that expose battery control through
Home Assistant `number` entities. Configure either:

- one signed power number where positive means charging and negative means
  discharging; or
- separate charge and discharge power numbers.

Optional measured charge/discharge sensors enable watchdog protection and allow
Wattson to remove the battery's own power from the household-load estimate.

Marstek and Generic controls use fixed setpoints rather than native P1
matching, so Wattson performs the matching in software. For the strongest
protection, also configure a hardware or vendor-app export limit when the
battery supports one.

### Demand tracking

The planner sets an hourly target, but household demand changes by the second.
Wattson therefore tracks demand asymmetrically, because the two directions
have different urgency:

- **Giving headroom is urgent.** While the setpoint sits below actual demand,
  the difference is drawn from the grid. This runs event-driven on the P1
  meter, so the battery follows a consumption spike within seconds rather than
  waiting for the next replan.
- **Taking headroom back is guarded.** Zendure, Marstek, and Generic normal
  discharge use fixed setpoints. The discharge guard cuts back immediately on
  P1 export; a 30-second loop also trims stale headroom and promotes fixed
  valley charging to native surplus matching as soon as surplus appears.
  For surplus-capable batteries, confirmed source export also closes manual
  discharge and resumes native surplus charging without waiting for the next
  planner or assist-stop interval. Source export is calculated conservatively:
  the full unconfirmed discharge command is removed before the guard decides.

All planner, real-time, user, lifecycle, and safety commands pass through one
command arbiter. Adapter writes therefore never overlap. A safety stop also
invalidates commands that were already waiting, so an older real-time request
cannot restart the battery after the stop. Replan triggers are serialized in
the same way: a trigger during a running plan requests one fresh rerun instead
of starting a second coordinator cycle.

### Adding a new brand adapter

All brand-specific logic lives in `custom_components/wattson_ems/adapters.py`.
The planner, watchdog, and guards are brand-independent and act on each
adapter's declared capabilities rather than its name:

- subclass `BatteryAdapter`, map your control entities, and implement
  `apply(action, power_w)` (and optionally `emergency_stop` / `enforce_rest`
  when the device has its own limit entities);
- declare `AdapterCaps` honestly — `p1_matching` decides whether Wattson runs
  its own export guard, `surplus_mode` whether solar-surplus assist can use a
  native mode, and `min_setpoint_w` the smallest useful setpoint;
- register the class in `create_adapter` and run all standalone suites:
  `python tests/contract_tests.py`, `python tests/planner_tests.py`,
  `python tests/control_logic_tests.py`, `python tests/scenario_tests.py`,
  `python tests/coordinator_tests.py`, and
  `python tests/ha_data_scenario_tests.py`, and
  `python tests/safety_regression_tests.py`. They
  exercise command translation, P1 capping, unit conversion (W/kW/MW),
  emergency stops, stale telemetry, cumulative reserve calculation,
  solar-backed budgeting, ineffective boundary actions, EV at-home gates, and
  fixed-setpoint feedback acknowledgement, and recovery from confirmed source
  export during discharge. A new adapter is expected to pass the same contract
  scenarios.

Adapter requests with a working entity mapping (what does your battery expose
in Home Assistant?) are welcome as GitHub issues.

## Entities created by Wattson

- `sensor.wattson_advies` — current advice, with the plan, setpoint, inputs,
  reason, next action, adapter protection status, and recent history.
- `sensor.wattson_verwachte_besparing` — expected plan benefit over the current
  horizon. The entity ID remains stable for compatibility; the calculation
  compares the plan and no-action paths using the same starting SoC and terminal
  energy value. It is an optimization estimate, not guaranteed cash savings.
- `switch.wattson_sturing` — master control switch. Off means shadow mode.
- `switch.wattson_bijspringen` — real-time peak and solar-surplus assistance.
- `switch.wattson_verkopen` — permits deliberate export above the configured
  selling threshold.
- `select.wattson_agressiviteit` — controls how strongly degradation cost
  discourages cycling.

All entities are grouped under one virtual **Wattson EMS** device in Home
Assistant.

## Lovelace cards

Wattson ships two dependency-free cards in `www/`:

- `wattson-v3-card.js` — the full picture: decision tree with energy trace,
  price-zone meter, hourly plan and battery/grid strip; detail on tap.
- `wattson-card.js` — a compact advice/setpoint/SoC card with a mini plan chart.

HACS installs only the integration; it does not serve the `www/` files of an
integration repository. Copy the card file(s) from this repository into your
`/config/www/` folder and register the resource through
**Settings → Dashboards → Resources** (or YAML):

```yaml
resources:
  - url: /local/wattson-v3-card.js
    type: module
```

Add the card:

```yaml
type: custom:wattson-v3-card
entity: sensor.wattson_advies  # Optional; this is the default
```

The card reads state of charge, battery power and grid power from the advice
sensor's `berekend_met` attributes, so it works for every adapter without
further configuration. Separate entities can still be set as overrides (`soc`,
`chg_w`, `dis_w`, `p1`, and `mode` for a Zendure operation select); the visual
editor lists them as optional. Bump `?v=` on the resource URL after replacing
the file so browsers pick up the new version.

## Theme and branding

Copy [`themes/wattson.yaml`](themes/wattson.yaml) into your Home Assistant
`themes/` directory to use the matching dark blue/teal theme.

Wattson ships local light and dark brand assets for Home Assistant 2026.3 and
newer. The same mark is used by HACS, the integration and device pages, the
README, and the Lovelace card. Older Home Assistant releases may show the
generic custom-integration icon unless the brand is also published through the
central Home Assistant Brands repository.

## Decision transparency

The advice sensor exposes:

- `reden` — why Wattson selected the current action;
- `volgende_actie` — the next planned charge or discharge action;
- `historie` — the last 50 decisions with timestamp, setpoint, and reason;
- `marginale_waarde_eur_kwh` — the marginal value (λ) of stored energy at the
  current SoC, straight from the planner's value function;
- `zelfvoorziening_horizon_pct` — the share of expected household demand that
  the current plan covers from own PV and battery;
- `berekend_met` — the price, load, PV, EV, SoC, and horizon inputs, plus the
  discharge floor and charge ceiling derived from λ;
- `fout` — the most important current planning or watchdog error.

Decision changes are also written to the Home Assistant logbook. When source
entities are slow after a restart, Wattson retries every 45 seconds until a
valid plan can be calculated.

## Real-time assistance

With `switch.wattson_bijspringen` enabled, Wattson adds a throttled real-time
layer above the hourly plan. It reacts to forecast deviations with the **same
decision rule as the planner itself**: compare the current (preference-adjusted)
price against the marginal value λ of stored energy at the actual SoC.

- **Unexpected demand peak**: discharge as soon as covering the import is worth
  more than keeping the energy (`price + alpha > discharge floor`). Starts
  above 150 W import.
- **Unexpected solar surplus**: store it as soon as storing beats exporting
  (`export price − beta < charge ceiling`).
- The old budget heuristics (plan reserve, front-running, solar-backed budget,
  stranded-remainder budget) are special cases of this rule and no longer exist
  as separate code paths: as the battery drains, λ rises and discharging stops
  by itself; when the plan ends with a surplus, λ drops to the terminal value
  and serving any reasonable peak becomes worthwhile.
- Start/stop decisions use the P1 flow reconstructed without Wattson's own
  battery power. A battery that successfully brings grid flow close to zero
  therefore no longer cancels its own assist action.
- The EV guard always takes priority.
- Hysteresis (€0.005 margin, stop-grace, warm-up window) avoids rapid switching
  around thresholds.

## Price and export model

The planner optimizes an **explicit objective: money and self-sufficiency
together**. For each forecast hour it values imports at
`import price + alpha` and exports at `import price − wedge − beta`, where
alpha/beta express how much the user values energy independence beyond pure
cash (the `select.wattson_agressiviteit` entity maps to these). The dynamic
program then includes import cost, export revenue, conversion losses, and the
selected battery-degradation cost. With alpha = beta = 0 the battery becomes a
pure price-arbitrage machine; higher values make self-consumption structurally
preferred. Self-consumption is thus a consequence of the objective, not a
hard-coded constraint.

Under Dutch net metering the wedge is **measured ≈ €0.00** (export earns the
full hourly tariff); from 2027-01-01 the scenario layer switches to the
configured post-net-metering wedge. The provenance and validation of every
economic parameter is documented in [docs/economie.md](docs/economie.md).

## Selling

Selling is disabled by default. When `switch.wattson_verkopen` is enabled, the
planner may discharge beyond household demand whenever the DP finds that
export revenue beats the marginal value of keeping the energy — there is no
fixed price threshold; the objective (including beta and degradation cost)
decides per hour.

- The advice state becomes `verkopen`.
- Zendure uses a fixed manual discharge setpoint instead of P1 matching.
- Generic and Marstek deliberately bypass the no-export P1 cap for this action.
- The EV guard immediately stops selling when an EV starts charging.

## Planning stability

Around break-even prices the optimal choice between idle and (dis)charging can
flip on every replan. Wattson damps these marginal switches economically
instead of with a blunt hysteresis: when the planner wants a mode change, an
extra planner run computes exactly what the switch is worth over the horizon.
Below the threshold (€0.02) Wattson keeps its current state and accumulates
the forgone advantage; the switch happens as soon as the cumulative benefit
exceeds the threshold. Genuinely profitable actions (peak discharge, valley
charging) pass immediately, and the maximum forgone margin per mode change is
bounded by the threshold. Selling and all safety stops are never damped.
An active mode that can no longer produce at least 50 W because of SoC, PV, or
load constraints bypasses the damping immediately instead of remaining stuck
in an ineffective charge/discharge state.

## Safety behavior

- **Fresh-data watchdog.** Only telemetry updated within three minutes is used
  as evidence of a runaway condition.
- **Adapter-routed emergency stop.** Every adapter receives its own idle/stop
  command. Zendure additionally closes the affected device-level limit.
- **Stale-data guard.** If all relevant telemetry remains stale for ten minutes
  while control is enabled, Wattson performs a safe stop. Active commands from
  both planning and real-time control remain blocked until the guard observes
  fresh battery telemetry. The advice sensor's `fout` attribute shows the block.
- **Missing planning data.** If a planning cycle cannot read the battery SoC or
  usable prices, active control stops the battery and blocks further active
  commands. A new successful planning cycle clears this block.
- **Idle enforcement.** Zendure limits are closed when fresh telemetry proves
  the battery remains active after an idle command.
- **EV guard.** Discharge and selling stop when a configured EV charger becomes
  active. Guard interventions are recorded in the decision history.
- **Suspected EV start.** Some charger power sensors lag by up to a minute.
  When household load jumps by more than 3 kW within one cycle without wallbox
  confirmation, Wattson defers discharging for one cycle until the telemetry
  settles.
- **No idle drain.** Commanded idle also closes the device discharge limit
  (Zendure), preventing the battery from trickling ~50 W into the home while
  it is supposed to rest.
- **Safe unload.** Reloading or unloading the integration cancels retries and
  commands the battery to idle. The old instance rejects further commands,
  including results from calculations that were already running. Command
  permission is checked again after waiting for any preceding adapter write.
- **Own battery flow in demand.** Household demand is P1 corrected for the
  battery's own flow. Right after a command the worst case of command and
  measurement counts (telemetry lags 20-30 s); after two minutes the measurement
  of a live device wins, even when it has been constant for hours. At the SoC
  floor (or ceiling) a discharge (or charge) command never counts as flow, so an
  empty battery cannot inflate demand with its last discharge setpoint.
- **Range clamping.** Values sent to number entities are clamped to their native
  minimum and maximum.

## FAQ

### Does Wattson work with every battery?

It works directly with the three control patterns described above. A battery
that cannot expose compatible Home Assistant control entities can still use
Wattson in shadow mode, with an automation consuming its advice sensor.

### How often does Wattson replan?

Every ten minutes and immediately when the master switch or a planning option
changes. Faster layers are event-driven and independent of the replan
interval: EV charging, unexpected P1 export, and optional real-time
assistance react to meter events, and a dedicated safety loop runs the
watchdog and stale-data guard every minute.

### Can Wattson guarantee zero export?

No software controller can guarantee it between meter updates. Normal
discharge uses Wattson's event-driven P1 guard for Zendure, Generic, and
Marstek and can react only after updated P1 telemetry is received. Always
configure a device-level export limit when available.

### Is the expected plan benefit a savings guarantee?

No. It is a model-based comparison across the current planning horizon. Actual
results depend on forecast quality, sensor accuracy, battery behavior,
efficiency, degradation, tariffs, and household demand.

## Disclaimer

Wattson is provided for personal use without warranty. Incorrect source data,
units, entity selection, battery limits, forecasts, or device behavior can lead
to incorrect advice or control commands. Start in shadow mode, verify the plan
and setpoints for your installation, and enable active control only when you are
comfortable with the results.

No guarantee is provided regarding savings, battery lifetime, export behavior,
or correct operation of connected equipment.

---

<div align="center">
<sub>Built with a local pure-Python rolling-horizon planner — no cloud and no runtime dependencies.</sub>
</div>

## v3.5.16 — realized value holds across days

- The battery stock is valued at a running weighted purchase price
  (`voorraad_prijs`) instead of today's charge price or the price of the
  moment, so the same kWh no longer leaves at a different price than it came in.
- Accounting is saved every minute while charging or discharging and on
  unload; a restart could previously lose up to five minutes.
- "This week" is Monday up to now, including today.
- `training/data/dataset.json` is no longer part of the repository; build it
  locally with `training/fetch_dataset.cjs` and `training/dataset.py`
  (`HA_URL`, `HA_TOKEN` and optionally `WATTSON_EV_SENSOR`).

## v3.5.15 — uncertainty only on forecasts

- The planner discounts only what is forecast (house load, PV), not known
  prices, so a later purchase at a known price no longer looks cheaper.
- The value function is interpolated between SoC grid points instead of
  rounded, which removed apparently profitable loss cycles.

## v3.5.14 — unexecuted commands are detected without new telemetry

- With write-on-change telemetry the last value counts while the device is
  alive: a command that never arrives now escalates and notifies.
- No verification at the SoC edge, where the BMS legitimately stops the flow.

## v3.5.13 — main fuse limit

- Charging keeps the battery phase below the main fuse; realized accounting is
  written regularly again; the real-time export price equals the plan's.

## v3.5.9 – v3.5.12 — model corrections

- Discharge fades out at the SoC floor; BMS top-up at the floor is not treated
  as a runaway.
- PV fallback without a measurement, daylight window from sunrise and sunset,
  the plan follows the device's discharge limit, efficiency recalibrated to
  0.935 per direction.

## v3.5.7 – v3.5.8 — measured battery power and PV nowcast

- Battery power in the house load follows the measurement, not an old command.
- The PV output measured now corrects today's forecast (nowcast).

## v3.5.6 — v3 card: agressiviteit `zelfvoorzienend`

- `www/wattson-v3-card.js` (v3.8): the `zelfvoorzienend` aggressiveness
  level (integration since 2026-09-13) was missing from the card, so the
  decision-tree wire crashed on every render and resize
  (`getBoundingClientRect` on null, hundreds of console errors per day).
  Level added; the wire now skips an unknown option instead of throwing.
  Copy the file to `/config/www/` again and bump `?v=` on the resource.

## v3.5.2 — brand-independent v3 card

- `www/wattson-v3-card.js` (v3.7) added to the repository. SoC, battery and
  grid power now default to the advice sensor's `berekend_met` attributes and
  the device level is derived from `laatst_gestuurd`; the previous build used
  the developer's Zendure entity IDs as defaults, leaving those parts empty on
  other installations (for example Marstek).
- README: cards must be copied to `/config/www/` and registered as `/local/`
  resources; HACS does not serve `www/` for integration repositories.

## v3.5.1 — Marstek Modbus fixes

- Rest now matches the `standby` label used by ViperRNMC/marstek_venus_modbus;
  previously a rest command raised "geen passende optie" on that integration.
- Number writes are rounded to the entity's step (50 W on Marstek Modbus).
- Optional charge/discharge-to-SoC number (register 42011): plan ceiling when
  charging, minimum SoC when discharging.

## v3.5.0 — Marstek Local API adapter

- New `marstek_local` adapter for Venus batteries on the Marstek Local API
  (jaapp / Flodesirat / taurgis HACS integrations) via `set_passive_mode`:
  signed power plus countdown. The integration domain is auto-detected.
- Expiring commands are refreshed from the 60-second watch loop through the
  command arbiter; rest is refreshed too. Without refresh (stop, unload, trip,
  data block) the countdown returns the battery to its own mode.
- Marstek RS485/Modbus adapter: optional RS485 control mode switch (register
  42000) is turned on before the first command when it is off.
- Contract and coordinator tests for both paths.

## v3.4.1 — persistent safety stops and safe unload

- Missing planning data explicitly stops the battery and blocks active commands
  until a successful plan is available again.
- A stale-telemetry stop blocks planning and real-time commands until fresh
  battery telemetry returns. The advice sensor exposes the reason.
- Unload rejects late callbacks and results from in-flight planning. Command
  permission is rechecked inside the adapter lock.
- Startup reads packaged parameters in a worker thread instead of blocking
  Home Assistant's event loop.
- Standalone tests cover stop/recovery and concurrent planning/adapter writes;
  older tests now exercise the current controllers and planner resolution.

## v3.1.2 — time-consistent planning and safe restart

- Future costs and revenues remain in the same euros throughout the rolling
  horizon. A certainty premium applies only to an action that can be taken now,
  preventing a cheapest solar hour from being postponed on every replan.
- Historical HA scenarios reconstruct demand without battery influence and
  verify charging, waiting, house-demand discharge, and export behavior.
- A fully solar-backed planned charge may start through the normal switching
  deadband, while a restart first commands idle and then explicitly reapplies
  the selected battery direction after data becomes available.

## v3.1.0 — typed decisions and serialized control

- `control.py` defines typed advice modes, physical battery actions, command
  sources, and the single command arbiter. Existing Dutch sensor-state labels
  remain unchanged for dashboard and automation compatibility.
- `planning_service.py` owns DP evaluation, cash-savings simulation, plan
  presentation, and first-step classification. The coordinator now has
  explicit `build context -> evaluate -> stabilize -> apply` phases.
- Concurrent replan triggers are coalesced, and safety/user/lifecycle stops
  invalidate older queued hardware commands before commanding idle.
- Coordinator regressions now cover command serialization, safety precedence,
  replan coalescing, and listener lifecycle in addition to planner/realtime
  behavior.

## v3.0.0 — explicit objective and marginal-value dispatch

The foundation changed from a self-consumption optimizer with economic
patches to an explicit objective: **money and self-sufficiency together**.

- The DP objective now prices imports at `price + alpha` and exports at
  `price − wedge − beta`; the aggressiveness select maps to (alpha, beta, deg).
- The planner exports its value function as a marginal-value table λ(t, SoC);
  the real-time layer makes every decision by comparing the current price with
  λ — the plan-reserve, front-run, solar-backed and stranded-remainder budget
  heuristics are gone (`budget.py` removed, replaced by `values.py`).
- Deliberate export no longer has a fixed price threshold
  (`verkoop_drempel_eur` removed); the DP decides per hour whether selling
  beats keeping, gated only by the sell switch.
- The measured net-metering wedge (≈ €0.00, see docs/economie.md) and a
  recalibrated degradation cost (€0.03/kWh) went into the retrained parameters;
  device powers now match reality (2000 W charge / 1400 W discharge).
- Backtest (95 days, walk-forward, EV-cleaned training set): savings are about
  **€166/yr under net metering** and €174/yr post-2027 in aggressive mode.
  The aggressiveness knob trades cash value against self-sufficiency:
  aggressive €166/€174 at 41.6/59.1%, balanced €153/€169 at 52.3/63.0%, and
  quiet €119/€163 at 61.6/65.7% (net metering/post-2027).

## v2.0.0 — architecture and model calibration

The coordinator has been decomposed into single-responsibility components
(`telemetry`, `ev`, `forecast`, `scenario`, `safety`, `realtime`, `values`).
Since v3.1, pure plan evaluation and classification live in
`planning_service.py`; the coordinator owns lifecycle, source snapshots,
decision stabilization, and execution routing.

Model changes, all calibrated against measured device data:

- **Loss model**: one-way efficiency 0.955 with no power-dependent penalty
  (mass balance over 179 h matched within 0.02 kWh; the old 0.92 + 25 W
  assumptions overestimated losses 2.3x and rejected profitable cycles).
- **Standby drain**: the device draws ~6 W from the battery continuously;
  the planner now prices "holding" accordingly (`standby_w`).
- **Load profile**: retrained with an EV home-gate — vehicle telemetry from
  charging elsewhere no longer suppresses the evening demand profile (it was
  50-90% too low between 17:00 and 21:00).
- **Stranded-energy assist**: each plan tick forecasts the expected demand and
  the residual charge at the end of the horizon. Residual energy that has no
  better destination within the horizon may be used to displace current grid
  import at any price above its terminal value.
- **Net-metering transition**: the export-price wedge is now date-aware. Until
  2027-01-01 the trained net-metering wedge applies; after that a configurable
  post-net-metering wedge (option, default 0.10 EUR/kWh). The advice sensor
  warns 60 days ahead of the transition.

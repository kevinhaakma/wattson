"""Standalone tests voor de coordinator-kern en de realtime-lagen.

Draait zonder Home Assistant: de homeassistant-modules worden gestubd en het
wattson_ems-pakket wordt zonder __init__.py (dat de HA-setup importeert)
geladen. De adapter is een fake die commando's registreert; tijd (monotonic)
is een instelbare klok zodat dwell/grace/throttle deterministisch testbaar zijn.

Gedekt (het gat dat de losse suites lieten liggen):
- plan-tick: advies, sturing, verkopen-switch
- wissel-demping: debt-accumulatie, stale-stand-override, piek-override
- EV: house-share-pad, ev_blind bij stale wallbox, lastsprong-guard, EV-guard
- set_battery: laden_overschot-downgrade zonder surplus-modus
- realtime: surplus-peakmemory, discharge-guard, assist start/stop-grace,
  export-recovery
- safety: runaway-trip en stop-grace
"""
import asyncio
import importlib
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG_DIR = HERE.parent / "custom_components" / "wattson_ems"

# Windows PowerShell gebruikt vaak cp1252; testnamen bevatten λ.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


# ---------------------------------------------------------------------------
# homeassistant-stubs (alleen wat de geteste modules echt aanraken)
# ---------------------------------------------------------------------------

def _module(name):
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    return mod


_ha = _module("homeassistant")
_core = _module("homeassistant.core")
_core.HomeAssistant = type("HomeAssistant", (), {})
_core.callback = lambda fn: fn
_ce = _module("homeassistant.config_entries")
_ce.ConfigEntry = type("ConfigEntry", (), {})
_module("homeassistant.helpers")
_storage = _module("homeassistant.helpers.storage")


class FakeStore:
    def __init__(self, *args):
        self.data = None

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data

    def async_delay_save(self, data_func, delay=0):
        self.delayed = getattr(self, "delayed", []) + [delay]
        self.data = data_func()


_storage.Store = FakeStore
_event = _module("homeassistant.helpers.event")
_event.async_call_later = lambda hass, delay, cb: (lambda: None)
_event.async_track_state_change_event = lambda *a, **k: (lambda: None)
_event.async_track_time_interval = lambda *a, **k: (lambda: None)
_util = _module("homeassistant.util")
_dt = _module("homeassistant.util.dt")
_dt.utcnow = lambda: datetime.now(timezone.utc)
_dt.now = lambda: datetime.now(timezone.utc).astimezone()
_dt.as_local = lambda value: value.astimezone()
_dt.as_utc = lambda value: value.astimezone(timezone.utc)
_util.dt = _dt

# pakket-anker: relatieve imports werken, __init__.py blijft ongeladen
_pkg = types.ModuleType("wattson_ems")
_pkg.__path__ = [str(PKG_DIR)]
sys.modules["wattson_ems"] = _pkg

C = importlib.import_module("wattson_ems.coordinator")
R = importlib.import_module("wattson_ems.realtime")
SAF = importlib.import_module("wattson_ems.safety")
A = importlib.import_module("wattson_ems.adapters")
P = importlib.import_module("wattson_ems.planner")
F = importlib.import_module("wattson_ems.forecast")
K = importlib.import_module("wattson_ems.const")
CTRL = importlib.import_module("wattson_ems.control")


class Clock:
    """Instelbare monotonic-klok voor dwell-, grace- en throttle-gedrag."""

    def __init__(self):
        self.t = 10_000.0

    def monotonic(self):
        return self.t


CLOCK = Clock()
C.time = CLOCK
R.time = CLOCK
SAF.time = CLOCK
# Dezelfde instelbare klok voor meetleeftijd en regeltijden. Losse Windows-
# klokmetingen kunnen identieke timestamps geven en samples laten verdwijnen.
_dt.utcnow = lambda: datetime(2026, 9, 15, tzinfo=timezone.utc) + timedelta(seconds=CLOCK.t)
_dt.now = _dt.utcnow
_dt.as_local = lambda value: value.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------

class FakeState:
    def __init__(self, state, attributes=None, age_s=0.0):
        self.state = state
        self.attributes = attributes or {}
        self.last_updated = _dt.utcnow() - timedelta(seconds=age_s)


class FakeStates(dict):
    def get(self, key, default=None):  # noqa: A003 - HA-contract
        return dict.get(self, key, default)


class FakeBus:
    def async_fire(self, *a, **k):
        pass


class FakeServices:
    async def async_call(self, *a, **k):
        pass


class FakeHass:
    def __init__(self):
        self.states = FakeStates()
        self.bus = FakeBus()
        self.services = FakeServices()
        self.pending = []

    def async_create_task(self, coro):
        self.pending.append(coro)
        return coro

    async def async_add_executor_job(self, func, *args):
        return func(*args)


async def drain(hass):
    while hass.pending:
        await hass.pending.pop(0)


class FakeAdapter:
    """Registreert commando's; gedraagt zich als een braaf apparaat."""

    def __init__(self, c, caps):
        self.c = c
        self.caps = caps
        self.calls = []

    async def apply(self, action, power_w, *, p1_cap=True):
        self.calls.append((action, round(power_w), p1_cap))
        self.c.last_applied = f"{action} ({power_w:+.0f} W, fake)"
        return power_w if action in ("laden", "laden_overschot", "ontladen", "verkopen") else 0.0

    async def emergency_stop(self, richting):
        self.calls.append(("noodstop", richting, True))

    async def adjust_discharge_limit(self, power_w):
        self.calls.append(("ontlaadlimiet", round(power_w), False))
        return power_w

    async def enforce_rest(self):
        pass

    def telemetry_entities(self):
        return ("sensor.bat_chg", "sensor.bat_dis")


CAPS_SURPLUS = A.AdapterCaps(p1_matching=False, device_limits=True, surplus_mode=True,
                             control_latency_s=5.0, min_setpoint_w=50.0, feedback_ack=True)
CAPS_FIXED = A.AdapterCaps(p1_matching=False, device_limits=False, surplus_mode=False,
                           control_latency_s=1.0, min_setpoint_w=50.0)


def make_coordinator(*, caps=CAPS_SURPLUS, wallbox=False):
    hass = FakeHass()
    options = {
        K.CONF_ENT_PRICE: "sensor.prijs",
        K.CONF_ENT_SOC: "sensor.soc",
        K.CONF_ENT_P1: "sensor.p1",
    }
    if wallbox:
        options[K.CONF_ENT_WALLBOX_1] = "sensor.wb1"
    entry = types.SimpleNamespace(options=options)
    c = C.WattsonCoordinator(hass, entry, C.load_params())
    c.adapter_impl = FakeAdapter(c, caps)
    c.caps = caps
    # deterministische toekomst-huislast (het getrainde profiel verandert
    # per hertraining en hoort geen testuitkomsten te sturen)
    c.load_profile = F.LoadProfile({})
    return c


def set_state(c, entity, value, attributes=None, age_s=0.0):
    state = FakeState(value, attributes, age_s)
    previous = c.hass.states.get(entity)
    if age_s == 0 and previous and previous.last_updated >= state.last_updated:
        state.last_updated = previous.last_updated + timedelta(microseconds=1)
    c.hass.states[entity] = state


def set_prices(c, now_price, future_prices):
    """Prijssensor + forecast-attribuut (generiek {start, price}-contract)."""
    now = _dt.utcnow().replace(minute=0, second=0, microsecond=0)
    forecast = [{"start": now.isoformat(), "price": now_price}]
    for i, price in enumerate(future_prices, start=1):
        forecast.append({"start": (now + timedelta(hours=i)).isoformat(),
                         "price": price})
    set_state(c, c.ent_price, now_price, {"forecast": forecast})


def basis(c, *, soc_pct=50.0, p1_w=350.0):
    set_state(c, c.ent_soc, soc_pct)
    set_state(c, c.ent_p1, p1_w)


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# tests
# ---------------------------------------------------------------------------

def test_plan_basis():
    """Goedkoop uur -> laden; sturing uit blijft schaduw, aan stuurt de adapter.

    SoC laag: met een volle accu dekt de bestaande lading de horizon al en is
    rust de (correcte) DP-uitkomst."""
    c = make_coordinator()
    basis(c, soc_pct=20.0)
    set_prices(c, 0.05, [0.40] * 6)
    run(c._tick(None))
    ok_advies = c.advies == "laden" and c.plan_error is None
    ok_schaduw = c.adapter_impl.calls == []

    c.control_enabled = True
    run(c._tick(None))
    laad_calls = [call for call in c.adapter_impl.calls if call[0] == "laden"]
    return {
        "goedkoop uur geeft laadadvies": ok_advies,
        "schaduwmodus stuurt niets": ok_schaduw,
        "sturing aan stuurt laden naar adapter": bool(laad_calls) and laad_calls[-1][1] > 0,
    }


def test_geen_data():
    c = make_coordinator()
    run(c._tick(None))
    ok_shadow = c.advies == "geen data"

    # Live restart-regressie 17 juli: de Zendure-select herstelde eerder dan de
    # prijsbron, waardoor 1999 W laden kort als runaway werd gezien. Vóór het
    # eerste geldige plan is dit een gecontroleerde startupfase: geen trip,
    # maar wel direct een expliciet rustcommando.
    c2 = make_coordinator()
    c2.control_enabled = True
    set_state(c2, "sensor.bat_chg", 1999.0)
    run(c2._tick(None))
    return {
        "zonder bronnen: advies 'geen data'": ok_shadow,
        "startup zonder plandata veroorzaakt geen valse watchdog-trip":
            c2.safety.tripped is None and c2.safety.watch_error is None,
        "startup zonder plandata stuurt de accu direct naar rust":
            any(call[0] == "rust" for call in c2.adapter_impl.calls),
    }


def test_verkopen_switch():
    """v3: export voorbij de huisvraag alleen met de verkoop-switch aan."""
    c = make_coordinator()
    basis(c, soc_pct=90.0, p1_w=350.0)
    set_prices(c, 0.60, [0.05] * 6)
    run(c._tick(None))
    ok_zonder = c.advies == "ontladen" and abs(c.setpoint_w) <= 450

    c2 = make_coordinator()
    basis(c2, soc_pct=90.0, p1_w=350.0)
    set_prices(c2, 0.60, [0.05] * 6)
    c2.sell_enabled = True
    run(c2._tick(None))
    ok_met = c2.advies == "verkopen" and abs(c2.setpoint_w) > 450
    return {
        "zonder verkoop-switch begrensd op huisvraag": ok_zonder,
        "met verkoop-switch exporteert het plan": ok_met,
    }


def test_wissel_demping():
    """Marginale wissel wordt vastgehouden; de gemiste marge telt op tot de
    drempel en dan volgt de wissel alsnog."""
    c = make_coordinator()
    basis(c, soc_pct=10.0)  # lege accu: het laadvolume (en dus de marge) is klein
    set_prices(c, 0.19, [0.19, 0.19])
    run(c._tick(None))
    ok_rust = c.advies == "rust"

    # kleine winstkans: laden nu is nipt voordelig, ver onder de drempel
    # (gekalibreerd: ~€0,006 gemiste marge per tick bij deze prijzen)
    set_prices(c, 0.10, [0.19, 0.19])
    run(c._tick(None))
    debt = c._switch_debt
    ok_hold = (c.advies == "rust" and 0.0 < debt < K.SWITCH_DEADBAND_EUR
               and "houdt rust vast" in c.reden)

    ticks = 0
    while c.advies == "rust" and ticks < 20:
        run(c._tick(None))
        ticks += 1
    ok_flip = c.advies == "laden" and 1 <= ticks < 20
    return {
        "vlakke prijzen geven rust": ok_rust,
        "marginale wissel vastgehouden met debt in band": ok_hold,
        "debt-accumulatie laat de wissel alsnog door": ok_flip,
    }


def test_demping_piek_override():
    """Een grote spread gaat direct door de demping heen."""
    c = make_coordinator()
    # op de vloer: bij vlakke prijzen kan en hoeft er niets. Op 20 % dekt de
    # (sinds 16-11 exact rekenende) DP de huislast nu liever dan 7 u standby
    # te betalen op lading die maar de terugkoopwaarde waard is.
    basis(c, soc_pct=10.0)
    set_prices(c, 0.30, [0.30] * 6)
    run(c._tick(None))
    ok_rust = c.advies == "rust"
    set_prices(c, 0.05, [0.60] * 6)
    run(c._tick(None))
    return {
        "vlak begin geeft rust": ok_rust,
        "grote spread wisselt direct": c.advies == "laden",
    }


def test_zongedekte_start_volgt_euro_deadband():
    """Ook zonladen gebruikt de huidige economische wisseldemping.

    Een zonnige laadstart met verwaarloosbaar voordeel hoeft niet onmiddellijk
    het relais te schakelen; voldoende werkelijk planvoordeel gaat wel door.
    """
    c = make_coordinator()
    previous = CTRL.Decision(CTRL.AdviceMode.IDLE)
    c.set_decision(CTRL.Decision(
        CTRL.AdviceMode.CHARGE, 1500.0, "goedkoopste zonne-uur"
    ))
    steps = [
        P.Step(0.24967, 0.24967, 508.0, 2740.0),
        P.Step(0.2499725, 0.2499725, 1071.0, 3520.0),
    ]
    context = types.SimpleNamespace(
        steps=steps,
        ev_now=False,
        soc_kwh=0.69,
        terminal_value=0.228,
    )
    idle_cost, soc1, _, _ = P.hour_result(steps[0], 0, context.soc_kwh, c.params)
    _, rest = P.plan(steps[1:], soc1, c.params, context.terminal_value)
    evaluation = types.SimpleNamespace(setpoints=[1500.0, 0.0], cost=idle_cost + rest - 0.001)
    run(c._stabilize_decision(previous, context, evaluation))
    held = c.mode is CTRL.AdviceMode.IDLE and 0 < c._switch_debt < K.SWITCH_DEADBAND_EUR
    c.set_decision(CTRL.Decision(CTRL.AdviceMode.CHARGE, 1500))
    evaluation.cost = idle_cost + rest - K.DWELL_OVERRIDE_EUR - K.SWITCH_DEADBAND_EUR
    run(c._stabilize_decision(previous, context, evaluation))
    return {
        "marginale zonnestart wacht op voldoende voordeel": held,
        "zonnestart met voldoende voordeel gaat direct door":
            c.mode is CTRL.AdviceMode.CHARGE
            and c.setpoint_w == 1500.0
            and c._switch_debt == 0.0,
    }


def test_demping_stale_stand():
    """Een vastgehouden actieve stand die fysiek niets meer kan (SoC-bodem)
    mag nooit door de euro-demping blijven hangen."""
    c = make_coordinator()
    basis(c, soc_pct=10.0)  # op de bodem: ontladen kan fysiek niet meer
    set_prices(c, 0.60, [0.05] * 6)
    c.advies = "ontladen"
    c.setpoint_w = -700.0
    run(c._tick(None))
    ok_bodem = c.advies == "rust" and c._switch_debt == 0.0

    # 07-11 regressie: verkopen op 10,5 % (binnen SOC_EDGE_PCT = 1,0 % van de
    # 10 %-vloer) bij kwartierprijzen mag niet blijven hangen op voordeel=0
    now = _dt.utcnow()
    base = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
    c2 = make_coordinator()
    basis(c2, soc_pct=10.5)
    c2.sell_enabled = True
    c2.advies = "verkopen"
    c2.setpoint_w = -700.0
    fc_q = [
        {"start_date": (base + timedelta(minutes=15 * i)).isoformat(),
         "price_tax_included": {"amount": int(p * 1e7)}}
        for i, p in enumerate([0.42, 0.42, 0.43, 0.44, 0.48, 0.50, 0.52, 0.52])
    ]
    set_state(c2, c2.ent_price, 0.42, {"forecast": fc_q, "unit_of_measurement": "EUR/kWh"})
    run(c2._tick(None))
    ok_vloerrand = c2.advies == "rust" and c2._switch_debt == 0.0

    # 07-11 regressie: kwartier-dal (09:45..13:30 rond €0,397-0,404) vóór een
    # avondpiek mag niet elk kwartier 15 min vooruitgeschoven worden
    c3 = make_coordinator()
    c3.params.alpha = 0.02
    c3.params.beta = 0.04
    c3.params.deg_cost = 0.02
    basis(c3, soc_pct=10.5)
    q_prices = (
        [0.397, 0.401, 0.402, 0.403, 0.404, 0.405, 0.406, 0.409]
        + [0.45] * 4
        + [0.56] * 8
    )
    # 16-11: piek €0,522 -> €0,56. Bij €0,522 was de marge na rendement 0,935,
    # slijtage en prognose-onzekerheid ~0,1 ct; dat de oude DP toen laadde kwam
    # door afronding op het SoC-raster (oude DP met fijn raster laadde ook niet).
    # Waar deze test om gaat blijft: een winstgevend dal niet uitstellen.
    fc_valley = [
        {"start_date": (base + timedelta(minutes=15 * i)).isoformat(),
         "price_tax_included": {"amount": int(p * 1e7)}}
        for i, p in enumerate(q_prices)
    ]
    set_state(c3, c3.ent_price, 0.397, {"forecast": fc_valley, "unit_of_measurement": "EUR/kWh"})
    run(c3._tick(None))
    ok_kwartier_dal = c3.advies == "laden" and c3.setpoint_w > 0

    # 08-11 regressie: op 10,5 % SoC bij dure kwartierprijs (€0,52) mag de DP
    # geen -110 W ontladen meer adviseren op de 0,5 %-BMS-marge
    c4 = make_coordinator()
    basis(c4, soc_pct=10.5, p1_w=1500.0)
    fc_peak = [
        {"start_date": (base + timedelta(minutes=15 * i)).isoformat(),
         "price_tax_included": {"amount": int(p * 1e7)}}
        for i, p in enumerate([0.52, 0.51, 0.50, 0.48, 0.38, 0.38, 0.38, 0.38])
    ]
    set_state(c4, c4.ent_price, 0.52, {"forecast": fc_peak, "unit_of_measurement": "EUR/kWh"})
    run(c4._tick(None))
    ok_geen_micro_ontladen = c4.advies == "rust" and c4.setpoint_w == 0.0

    # 08-11 regressie: wissel vanuit 'laden' naar 'rust' evalueert at_ceil_edge
    # via _effective_max_soc_pct() zonder AttributeError (en laat los op plafond)
    c5 = make_coordinator()
    basis(c5, soc_pct=89.5)
    c5.advies = "laden"
    c5.setpoint_w = 1500.0
    set_state(c5, c5.ent_price, 0.42, {"forecast": fc_q, "unit_of_measurement": "EUR/kWh"})
    run(c5._tick(None))
    ok_plafond_laden_vrij = c5.plan_error is None and c5.advies == "rust"

    # 08-11 regressie: levende accutelemetrie (1999 W gemeten bij 2000 W laden)
    # telt als volgend, ook als P1-ack unconfirmed >= 2 heeft opgebouwd
    c6 = make_coordinator(caps=CAPS_FIXED)
    c6.control_enabled = True
    c6._last_charge_w = 2000.0
    c6.charge_ctl.loop.unconfirmed = 2
    c6.charge_ctl.loop.cmd_t = CLOCK.t - 120
    set_state(c6, "sensor.bat_chg", 1999.0)
    ok_live_chg_volgt = c6.charge_ctl._device_following() and c6.charge_ctl.loop.unconfirmed == 0

    return {
        "stale ontlaadstand wisselt direct naar rust": ok_bodem,
        "verkopen op vloerrand (10.5%) bij kwartierprijzen wisselt direct naar rust": ok_vloerrand,
        "kwartier-dal vóór avondpiek start direct met laden zonder uitstel": ok_kwartier_dal,
        "geen -110 W ontladen op 10.5% SoC bij kwartierprijzen": ok_geen_micro_ontladen,
        "laden op plafondrand (89.5%) laat direct los zonder AttributeError": ok_plafond_laden_vrij,
        "levende laadmeting (1999 W op 2000 W) voorkomt valse niet-volgen schop": ok_live_chg_volgt,
    }


def test_ev_house_share():
    """EV laadt met verse wallbox-telemetrie: accu dekt exact het huisdeel
    via het vaste verkopen-pad (omzeilt de P1-cap)."""
    c = make_coordinator(wallbox=True)
    c.control_enabled = True
    basis(c, soc_pct=60.0, p1_w=7350.0)
    set_state(c, "sensor.wb1", 7000.0)  # vers
    set_prices(c, 0.60, [0.05] * 6)
    run(c._tick(None))
    calls = c.adapter_impl.calls
    share = [call for call in calls if call[0] == "verkopen"]
    return {
        "house-share stuurt vast verkopen-commando": bool(share),
        "house-share-vermogen is het huisdeel (350 W)": share and share[-1][1] == 350,
        "house-share-vlag gezet (EV-guard laat hem met rust)": c.ev.house_share_active,
        "setpoint toont het huisdeel": c.setpoint_w == -350,
    }


def test_ev_blind_zonder_verse_wallbox():
    """Wallbox-telemetrie niet vers: planner blokkeert ontladen (ev_blind)."""
    c = make_coordinator(wallbox=True)
    c.control_enabled = True
    basis(c, soc_pct=60.0, p1_w=7350.0)
    set_state(c, "sensor.wb1", 7000.0, age_s=400)  # stale
    set_prices(c, 0.60, [0.05] * 6)
    run(c._tick(None))
    rust = [call for call in c.adapter_impl.calls if call[0] == "rust"]
    return {
        "stale wallbox: geen ontladen tijdens EV": c.advies == "rust",
        "accu expliciet naar rust gestuurd": bool(rust),
    }


def test_lastsprong_guard():
    """Huisvraag springt hard omhoog zonder wallbox-bevestiging: één tick rust."""
    c = make_coordinator()
    c.control_enabled = True
    basis(c, soc_pct=60.0, p1_w=600.0)
    set_prices(c, 0.60, [0.05] * 6)
    run(c._tick(None))
    ok_eerst = c.advies == "ontladen"
    # De huidige regelaar filtert losse uitschieters; het oude 600 W-sample
    # moet uit het bronvenster zijn voordat dit als echte lastsprong telt.
    CLOCK.t += K.ASSIST_START_CONFIRM_S + 1
    set_state(c, c.ent_p1, 4800.0)
    run(c._tick(None))
    return {
        "eerste tick ontlaadt normaal": ok_eerst,
        "verdachte lastsprong parkeert op rust (EV-check)": c.advies == "rust (EV-check)",
        "setpoint naar nul tijdens de EV-check": c.setpoint_w == 0.0,
    }


def test_ev_guard_direct():
    """EV begint te laden: ontladen stopt direct, behalve bij bewust huisdeel."""
    c = make_coordinator(wallbox=True)
    c.control_enabled = True
    set_state(c, "sensor.wb1", 7000.0)
    c.advies = "ontladen"
    c.ev.guard(c, None)
    run(drain(c.hass))
    ok_stop = (c.advies == "rust (EV-guard)"
               and any(call[0] == "rust" for call in c.adapter_impl.calls))

    c2 = make_coordinator(wallbox=True)
    c2.control_enabled = True
    set_state(c2, "sensor.wb1", 7000.0)
    c2.advies = "ontladen"
    c2.ev.house_share_active = True
    c2.ev.guard(c2, None)
    run(drain(c2.hass))
    return {
        "EV-guard stopt ontladen direct": ok_stop,
        "house-share overleeft de EV-guard": c2.advies == "ontladen"
                                             and c2.adapter_impl.calls == [],
    }


def test_overschot_downgrade():
    """Zonder native surplus-modus wordt laden_overschot een vast laden-
    commando en klopt de boekhouding met wat er echt is gestuurd."""
    c = make_coordinator(caps=CAPS_FIXED)
    c.control_enabled = True
    run(c.set_battery("laden_overschot", 500.0))
    call = c.adapter_impl.calls[-1]
    return {
        "downgrade naar vast laden op de adapter": call[0] == "laden",
        "boekhouding volgt de effectieve actie": c._last_action == "laden",
        "laadvermogen geregistreerd": c._last_charge_w == 500.0,
    }


def test_surplus_peakmemory():
    """surplus_carried onthoudt de piek over het venster (anti-flapping)."""
    c = make_coordinator()
    c.track.note_applied("laden_overschot", 800.0)
    ok_seed = c.track.surplus_carried(800.0)
    ok_hoger = not c.track.surplus_carried(1200.0)
    CLOCK.t += K.SURPLUS_DEMOTE_WINDOW_S + 1
    return {
        "vers gepromoveerd geldt als gedragen": ok_seed,
        "boven piek + marge niet gedragen": ok_hoger,
        "buiten het venster vervalt het geheugen": not c.track.surplus_carried(800.0),
    }


def test_discharge_guard():
    """De huidige volglus verlaagt pas na latentie en aanhoudende export."""
    c = make_coordinator(caps=CAPS_FIXED)
    c.control_enabled = True
    c.advies = "ontladen"
    run(c.set_battery("ontladen", 800.0, p1_cap=False))
    c.adapter_impl.calls.clear()
    set_state(c, c.ent_p1, -200.0)
    c.discharge_ctl.on_p1(None)
    before_latency = not c.hass.pending
    CLOCK.t += K.DIS_LOOP_LATENCY_S
    c.discharge_ctl.on_p1(None)
    before_window = not c.hass.pending
    CLOCK.t += K.DIS_LOOP_WINDOW_S
    set_state(c, c.ent_p1, -200.0)
    c.discharge_ctl.on_p1(None)
    run(drain(c.hass))
    calls = [call for call in c.adapter_impl.calls if call[0] == "ontladen"]
    return {
        "volglus wacht op latentie en bewijsvenster": before_latency and before_window,
        "volglus verlaagt naar setpoint + aanhoudende P1": calls and calls[-1][1] == 600,
        "guard slaat de P1-cap over (delta is al berekend)":
            calls and calls[-1][2] is False,
    }


def test_assist_start_en_stopgrace():
    """Assist start op een piek als dekken meer waard is dan bewaren, en
    stopt pas na opwarmvenster + stop-grace."""
    c = make_coordinator()
    c.control_enabled = True
    c.assist_enabled = True
    basis(c, soc_pct=60.0, p1_w=350.0)
    set_prices(c, 0.30, [0.30] * 6)
    run(c._tick(None))  # vult values/λ; vlakke prijzen -> advies rust
    ok_rust = c.advies == "rust"

    set_state(c, c.ent_price, 0.60, {"forecast": []})  # actuele prijs boven de vloer
    CLOCK.t += K.ASSIST_START_CONFIRM_S + 1
    set_state(c, c.ent_p1, 500.0)
    c.source.sample()
    run(c.assist.apply())
    ok_single = c.assist_active is None
    CLOCK.t += K.ASSIST_START_CONFIRM_S
    set_state(c, c.ent_p1, 500.0)
    run(c.assist.apply())
    ok_start = (c.assist_active == "ontladen"
                and c.advies == "bijspringen: ontladen"
                and any(call[0] == "ontladen" for call in c.adapter_impl.calls))

    # piek "voorbij" binnen het opwarmvenster is geen stopbewijs
    # (bron-P1 = p1 + gemeten ontladen = 20 W, onder ASSIST_STOP_W)
    set_state(c, c.ent_p1, 10.0)
    set_state(c, "sensor.bat_dis", 10.0)
    CLOCK.t += K.ASSIST_THROTTLE_S + 1
    run(c.assist.apply())
    ok_warmup = c.assist_active == "ontladen"

    # voorbij opwarmvenster: einde gemeten, maar de stop-grace moet nog lopen
    CLOCK.t += K.ASSIST_MIN_RUN_S
    set_state(c, c.ent_p1, 10.0)
    set_state(c, "sensor.bat_dis", 10.0)
    run(c.assist.apply())
    ok_grace = c.assist_active == "ontladen" and c.assist.end_since is not None

    CLOCK.t += K.ASSIST_STOP_GRACE_S + 1
    set_state(c, c.ent_p1, 10.0)
    set_state(c, "sensor.bat_dis", 10.0)
    run(c.assist.apply())
    ok_stop = (c.assist_active is None and c.advies == "rust"
               and c.adapter_impl.calls[-1][0] == "rust")
    return {
        "vlakke prijzen: plan blijft rust": ok_rust,
        "losse piekmeting start geen bijspringen": ok_single,
        "piek boven de λ-vloer start bijspringen": ok_start,
        "opwarmvenster negeert vals piek-einde": ok_warmup,
        "stop-grace houdt de assist nog vast": ok_grace,
        "na de grace stopt de assist netjes": ok_stop,
    }


def test_export_recovery():
    """Aanhoudende bevestigde bronexport breekt vastgelopen ontladen af."""
    c = make_coordinator()
    c.control_enabled = True
    basis(c, soc_pct=60.0, p1_w=350.0)
    set_prices(c, 0.60, [0.60] * 6)
    run(c._tick(None))  # λ hoog: opslaan van de export is niet economisch
    c.advies = "ontladen"
    c._last_action = "ontladen"
    c._last_discharge_w = K.DIS_LOOP_FLOOR_W
    c.adapter_impl.calls = []
    set_state(c, c.ent_p1, -400.0)
    set_state(c, "sensor.bat_dis", K.DIS_LOOP_FLOOR_W)
    c.export_recovery.check(None)
    ok_timer = c.export_recovery.since is not None and not c.export_recovery.pending
    CLOCK.t += K.DISCHARGE_EXPORT_ABORT_HOLD_S + 1
    c.export_recovery.check(None)
    run(drain(c.hass))
    return {
        "exporttimer start zonder direct te vuren": ok_timer,
        "bevestigde export breekt ontladen af": any(
            call[0] == "rust" for call in c.adapter_impl.calls),
        "reden meldt het afbreken": "afgebroken" in c.reden,
    }


def test_watchdog():
    """Ongecommandeerd ontladen tript; een eigen stop krijgt eerst grace."""
    c = make_coordinator()
    c.control_enabled = True
    c.advies = "rust"
    set_state(c, "sensor.bat_dis", 900.0)
    CLOCK.t += K.STARTUP_GRACE_S + 1
    run(c.safety.watchdog())
    ok_trip = (c.safety.tripped == "ontladen"
               and any(call[0] == "noodstop" for call in c.adapter_impl.calls))

    c2 = make_coordinator()
    c2.control_enabled = True
    c2.advies = "rust"
    set_state(c2, "sensor.bat_dis", 900.0)
    CLOCK.t += K.STARTUP_GRACE_S + 1
    c2.safety.note_own_stop("ontladen")
    run(c2.safety.watchdog())
    ok_grace = c2.safety.tripped is None
    CLOCK.t += K.WATCH_STOP_GRACE_S + 1
    run(c2.safety.watchdog())
    return {
        "runaway zonder opdracht tript de watchdog": ok_trip,
        "uitloop na eigen stop krijgt grace": ok_grace,
        "na de grace geldt de bewaking weer": c2.safety.tripped == "ontladen",
    }


def test_typed_decision():
    """UI-labels blijven compatibel, maar machinestatus is een enum."""
    c = make_coordinator()
    c.set_decision(CTRL.Decision(
        CTRL.AdviceMode.ASSIST_DISCHARGE,
        -450.0,
        "getypeerde test",
    ))
    typed = (c.mode is CTRL.AdviceMode.ASSIST_DISCHARGE
             and c.mode.expects_discharge)
    ui = (c.advies == "bijspringen: ontladen"
          and c.setpoint_w == -450.0
          and c.reden == "getypeerde test")
    c.advies = "rust"  # bestaand extern/testcontract
    return {
        "beslisstatus is getypeerd": typed,
        "UI-contract behoudt bestaande labels": ui,
        "compat-setter vertaalt naar enum": c.mode is CTRL.AdviceMode.IDLE,
    }


def test_command_arbitrage():
    """Writes overlappen nooit; safety maakt een wachtend commando ongeldig."""

    class BlockingAdapter(FakeAdapter):
        def __init__(self, c, caps):
            super().__init__(c, caps)
            self.active = 0
            self.max_active = 0
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.block_first = True

        async def apply(self, action, power_w, *, p1_cap=True):
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                if self.block_first:
                    self.block_first = False
                    self.started.set()
                    await self.release.wait()
                await asyncio.sleep(0)
                return await super().apply(action, power_w, p1_cap=p1_cap)
            finally:
                self.active -= 1

    async def scenario():
        c = make_coordinator()
        c.control_enabled = True
        adapter = BlockingAdapter(c, CAPS_FIXED)
        c.adapter_impl = adapter
        first = asyncio.create_task(c.set_battery("laden", 500.0))
        await adapter.started.wait()
        stale = asyncio.create_task(c.set_battery(
            "ontladen", 400.0, source=CTRL.CommandSource.REALTIME))
        await asyncio.sleep(0)
        c.command_arbiter.invalidate_pending()
        stop = asyncio.create_task(c.set_battery(
            "rust", 0.0, source=CTRL.CommandSource.SAFETY))
        adapter.release.set()
        first_result, stale_result, stop_result = await asyncio.gather(
            first, stale, stop)
        actions = [call[0] for call in adapter.calls]
        return {
            "adapterwrites zijn strikt geserialiseerd": adapter.max_active == 1,
            "wachtend realtimecommando is geïnvalideerd": stale_result is None,
            "safety-rust volgt als eerstvolgende geldige opdracht":
                actions == ["laden", "rust"] and stop_result == 0.0,
            "boekhouding eindigt in veilige rust":
                first_result == 500.0 and c._last_action == "rust",
        }

    return run(scenario())


def test_tick_serialisatie():
    """Gelijktijdige plantriggers overlappen niet en worden samengevoegd."""

    async def scenario():
        c = make_coordinator()
        started = asyncio.Event()
        release = asyncio.Event()
        active = 0
        maximum = 0
        calls = 0

        async def fake_plan():
            nonlocal active, maximum, calls
            calls += 1
            active += 1
            maximum = max(maximum, active)
            try:
                c.set_decision(CTRL.Decision(CTRL.AdviceMode.IDLE))
                if calls == 1:
                    started.set()
                    await release.wait()
            finally:
                active -= 1

        c._plan_and_apply = fake_plan
        first = asyncio.create_task(c._tick(None))
        await started.wait()
        second = asyncio.create_task(c._tick(None))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)
        return {
            "planticks overlappen niet": maximum == 1,
            "trigger tijdens plantick geeft precies één rerun": calls == 2,
            "planlock komt weer vrij": not c._tick_lock.locked(),
        }

    return run(scenario())


def test_lifecycle_listeners():
    """Start registreert boekhouding en regellussen; stop meldt alles af."""

    async def scenario():
        c = make_coordinator()
        c.control_enabled = True
        intervals = []
        states = []
        cancelled = []

        def cancel(kind):
            return lambda: cancelled.append(kind)

        old_interval = C.async_track_time_interval
        old_state = C.async_track_state_change_event
        old_later = C.async_call_later
        C.async_track_time_interval = lambda hass, cb, delta: (
            intervals.append(round(delta.total_seconds())) or cancel("interval"))
        C.async_track_state_change_event = lambda hass, entities, cb: (
            states.append(tuple(entities)) or cancel("state"))
        C.async_call_later = lambda hass, delay, cb: cancel("retry")
        try:
            await c.async_start()
            listener_count = len(c.listeners)
            await c.async_stop()
        finally:
            C.async_track_time_interval = old_interval
            C.async_track_state_change_event = old_state
            C.async_call_later = old_later
        return {
            "lifecycle registreert plan/safety/track-intervallen":
                intervals == [60, K.UPDATE_MINUTES * 60,
                              K.WATCH_INTERVAL_S,
                              K.TRACK_INTERVAL_S],
            "lifecycle registreert bronlisteners": bool(states),
            "stop meldt alle listeners af":
                len([x for x in cancelled if x != "retry"]) == listener_count,
            "stop stuurt de accu naar rust":
                any(call[0] == "rust" for call in c.adapter_impl.calls),
        }

    return run(scenario())


def test_aflopend_commando_verversen():
    """Marstek-passive-achtige adapters: aflopend commando wordt via de
    arbiter herhaald zolang sturing aan staat; na stop/trip verloopt het."""

    class ExpiringAdapter(FakeAdapter):
        def __init__(self, c, caps):
            super().__init__(c, caps)
            self.expiring = False

        def needs_refresh(self):
            return self.expiring

    async def scenario():
        c = make_coordinator(caps=CAPS_FIXED)
        adapter = ExpiringAdapter(c, CAPS_FIXED)
        c.adapter_impl = adapter
        c.control_enabled = True
        await c.set_battery("ontladen", 300.0, p1_cap=False)
        adapter.calls.clear()

        await c._refresh_expiring_command()
        geen_refresh_vers = adapter.calls == []

        adapter.expiring = True
        await c._refresh_expiring_command()
        herhaald = adapter.calls == [("ontladen", 300, False)]
        adapter.calls.clear()

        # rust wordt ook ververst: de accu moet stil blijven zolang het plan dat wil
        await c.set_battery("rust", 0.0)
        adapter.calls.clear()
        await c._refresh_expiring_command()
        rust_herhaald = adapter.calls == [("rust", 0, False)]
        adapter.calls.clear()

        # sturing uit -> niets herhalen; het commando verloopt op het apparaat
        c.control_enabled = False
        await c._refresh_expiring_command()
        uit_niets = adapter.calls == []

        # na unload ook niet, zelfs met sturing 'aan' in de oude boekhouding
        c.control_enabled = True
        c._stopped = True
        await c._refresh_expiring_command()
        gestopt_niets = adapter.calls == []

        # trip: ontladen wordt niet herhaald (stuurpoort dicht), rust wel toegestaan
        c._stopped = False
        c.safety.tripped = "ontladen"
        c._last_action = CTRL.BatteryAction.DISCHARGE
        c._last_discharge_w = 300.0
        await c._refresh_expiring_command()
        trip_niets = adapter.calls == []
        return {
            "vers commando wordt niet herhaald": geen_refresh_vers,
            "aflopend ontladen wordt via de arbiter herhaald": herhaald,
            "aflopende rust wordt herhaald": rust_herhaald,
            "sturing uit: commando verloopt op het apparaat": uit_niets,
            "na unload wordt niets meer herhaald": gestopt_niets,
            "na trip wordt actief sturen niet herhaald": trip_niets,
        }

    return run(scenario())


def test_lege_accu_oud_ontlaadcommando():
    """09-10: ontlaadcommando 2400 W bleef na het leeglopen als accuvermogen
    in de huislast staan (meting 0 W, constant sinds uren) -> huis 'vroeg'
    2,6-3,7 kW en het geplande laden kwam nooit door."""
    c = make_coordinator()
    vloer = c._min_soc_pct
    oud = _dt.utcnow() - timedelta(hours=3)

    def oude_opdracht():
        c._last_action = "ontladen"
        c._last_discharge_w = 2400.0
        c._last_command_at = oud
        set_state(c, "sensor.bat_dis", 0.0, age_s=3 * 3600)

    # 1. op de SoC-vloer telt het commando niet, ook zonder device-register
    basis(c, soc_pct=vloer, p1_w=1200.0)
    oude_opdracht()
    vloer_dis = c.battery_flow_w()[1]
    vloer_bron = c.source.corrected(1200.0)

    # 2. halfvolle accu, levend apparaat: de constante 0 W-meting is leidend
    c2 = make_coordinator()
    basis(c2, soc_pct=50.0, p1_w=1200.0)
    c, c_vloer = c2, c
    oude_opdracht()
    c.t.device_alive = lambda ent, max_age_s: True
    levend_dis = c.battery_flow_w()[1]

    # 3. levendigheid niet vast te stellen: conservatief het commando houden
    c.t.device_alive = lambda ent, max_age_s: None
    onbekend_dis = c.battery_flow_w()[1]

    # 4. vlak na een commando: ongunstigste geval max(commando, meting)
    c.t.device_alive = lambda ent, max_age_s: True
    c._last_command_at = _dt.utcnow()
    vers_dis = c.battery_flow_w()[1]

    # 5. plan-tick op de vloer: huislast = P1, niet P1 + 2400
    c = c_vloer
    set_prices(c, 0.19, [0.19, 0.20, 0.27, 0.28, 0.26, 0.15])
    run(c._tick(None))
    huislast = c.inputs.get("huislast_nu_w")
    return {
        "lege accu: oud ontlaadcommando telt niet als accuvermogen": vloer_dis == 0.0,
        "lege accu: bronvraag = kale P1": vloer_bron == 1200.0,
        "levend apparaat: constante meting 0 W is leidend": levend_dis == 0.0,
        "onbekende levendigheid: commando blijft (conservatief)": onbekend_dis == 2400.0,
        "vlak na commando: ongunstigste geval": vers_dis == 2400.0,
        "plan-tick op de vloer: huislast niet opgeblazen": huislast is not None and huislast < 2000,
    }


def _klok(hour, minute=0):
    """Zet de testklok vooruit naar het eerstvolgende hh:mm (klok loopt nooit terug)."""
    day = 86400.0
    target = (CLOCK.t // day) * day + hour * 3600.0 + minute * 60.0
    while target <= CLOCK.t:
        target += day
    CLOCK.t = target


def test_pv_nowcast():
    """09-10: regen, meting 30 W tegen uur-forecast 620 W. De rest van vandaag
    moet meeschalen (uitdempend), morgen niet; kleine forecasts niet."""
    _klok(12, 20)   # de uur-forecast geldt voor het klokuur waarin hij is geschreven
    c = make_coordinator()
    kwh = {"unit_of_measurement": "kWh"}
    set_state(c, "sensor.pv_rest", 2.0, kwh)
    set_state(c, "sensor.pv_morgen", 7.2, kwh)
    set_state(c, "sensor.pv_uur", 0.62, kwh)
    pv = F.PvCurve(c.t, "sensor.pv_now", "sensor.pv_rest", "sensor.pv_morgen",
                   1.0, ent_hour_now="sensor.pv_uur")
    local_now = _dt.now()
    base = local_now.replace(hour=12, minute=0, second=0, microsecond=0)
    hours = [_dt.as_utc(base + timedelta(hours=h)) for h in range(0, 6)]
    hours.append(_dt.as_utc(base + timedelta(days=1)))  # morgen 12:00
    dts = [1.0] * len(hours)

    set_state(c, "sensor.pv_now", 620.0)          # meting = forecast: neutraal
    ref = pv.curve(hours, dts)
    set_state(c, "sensor.pv_now", 30.0)           # regen
    nat = pv.curve(hours, dts)
    k1 = nat[hours[1]] / ref[hours[1]]
    k4 = nat[hours[4]] / ref[hours[4]]
    verwacht1 = 1.0 + (0.1 - 1.0) * 2.718281828 ** (-1.0 / K.NOWCAST_TAU_H)

    set_state(c, "sensor.pv_uur", 0.05, kwh)      # forecast nu < drempel
    set_state(c, "sensor.pv_now", 10.0)
    klein = pv.curve(hours, dts)
    set_state(c, "sensor.pv_now", 50.0)
    klein_ref = pv.curve(hours, dts)

    return {
        "nowcast: huidig slot = meting": nat[hours[0]] == 30.0,
        "nowcast: +1 u geschaald met gedempte verhouding": abs(k1 - verwacht1) < 1e-6,
        "nowcast: dempt uit naar forecast (+4 u minder gekort dan +1 u)": k1 < k4 < 1.0,
        "nowcast: morgen ongemoeid": nat[hours[-1]] == ref[hours[-1]],
        "nowcast: kleine forecast nu -> geen correctie": klein[hours[2]] == klein_ref[hours[2]],
    }


def _fake_sun(rise_hm, set_hm):
    """Installeer een homeassistant.helpers.sun-stub met vaste zontijden."""
    mod = types.ModuleType("homeassistant.helpers.sun")

    def get_astral_event_date(hass, event, day):
        h, m = rise_hm if event == "sunrise" else set_hm
        return datetime(day.year, day.month, day.day, h, m, tzinfo=timezone.utc)

    mod.get_astral_event_date = get_astral_event_date
    sys.modules["homeassistant.helpers.sun"] = mod


def _no_sun():
    sys.modules.pop("homeassistant.helpers.sun", None)


def test_pv_daglichtvenster():
    """10-11: DAGLICHT (7, 21) plande 364 W PV om 17 u terwijl de zon om 16:48
    onder ging. De bel volgt nu zonsopkomst/-ondergang; het dagbudget blijft
    behouden. Zonder zonpositie blijft de oude terugval werken."""
    c = make_coordinator()
    kwh = {"unit_of_measurement": "kWh"}
    set_state(c, "sensor.pv_rest", 4.8, kwh)
    set_state(c, "sensor.pv_morgen", 3.6, kwh)
    pv = F.PvCurve(c.t, "", "sensor.pv_rest", "sensor.pv_morgen", 1.0)
    base = _dt.now().replace(hour=8, minute=0, second=0, microsecond=0)
    hours = [_dt.as_utc(base + timedelta(minutes=15 * q)) for q in range(0, 4 * 40)]
    dts = [0.25] * len(hours)

    def uur(dt):
        loc = _dt.as_local(dt)
        return loc.hour + loc.minute / 60.0

    vandaag = [dt for dt in hours if _dt.as_local(dt).date() == base.date()]
    morgen = [dt for dt in hours if _dt.as_local(dt).date() != base.date()]
    try:
        _fake_sun((7, 50), (16, 48))
        zon = pv.curve(hours, dts)
    finally:
        _no_sun()
    oud = pv.curve(hours, dts)
    piek = max(vandaag, key=lambda dt: zon[dt])
    return {
        "daglicht: geen PV na zonsondergang (vandaag)":
            all(zon[dt] == 0.0 for dt in vandaag if uur(dt) >= 16.75),
        "daglicht: geen PV voor zonsopkomst en na zonsondergang (morgen)":
            all(zon[dt] == 0.0 for dt in morgen if uur(dt) < 7.75 or uur(dt) >= 16.75),
        "daglicht: wel PV kort voor zonsondergang": zon[_dt.as_utc(base.replace(hour=16, minute=0))] > 0.0,
        "daglicht: dagbudget blijft behouden":
            abs(sum(zon[dt] for dt in vandaag) * 0.25 - 4800.0) < 1e-6
            and abs(sum(zon[dt] for dt in morgen) * 0.25 - 3600.0) < 1e-6,
        "daglicht: piek rond de zonnemiddag, niet om 14 u": 12.0 <= uur(piek) <= 12.5,
        "daglicht: zonder zonpositie blijft de terugval 7-21 u":
            oud[_dt.as_utc(base.replace(hour=17, minute=0))] > 0.0,
    }


def test_pv_uurforecast_eigen_uur():
    """05-11 17:03-17:33: 'dit uur' stond nog op de waarde van 16 u (2,097 kWh,
    geschreven 16:33) en werd op alle kwartieren van 17 u gezet. Een
    uur-forecast geldt alleen voor het klokuur waarin hij is geschreven."""
    _klok(16, 33)
    c = make_coordinator()
    kwh = {"unit_of_measurement": "kWh"}
    set_state(c, "sensor.pv_rest", 0.5, kwh)
    set_state(c, "sensor.pv_morgen", 3.6, kwh)
    set_state(c, "sensor.pv_uur", 2.097, kwh)        # geschreven 16:33, geldt voor 16 u
    set_state(c, "sensor.pv_uur_volgend", 0.0, kwh)  # geschreven 16:33, geldt voor 17 u
    _klok(17, 10)
    base = _dt.now().replace(minute=0, second=0, microsecond=0)
    hours = [_dt.as_utc(base + timedelta(minutes=15 * q)) for q in range(0, 12)]
    dts = [0.25] * len(hours)
    alleen_nu = F.PvCurve(c.t, "", "sensor.pv_rest", "sensor.pv_morgen", 1.05,
                          ent_hour_now="sensor.pv_uur")
    beide = F.PvCurve(c.t, "", "sensor.pv_rest", "sensor.pv_morgen", 1.05,
                      ent_hour_now="sensor.pv_uur", ent_hour_next="sensor.pv_uur_volgend")
    try:
        _fake_sun((7, 50), (16, 48))
        oud_uur = alleen_nu.curve(hours, dts)
        verschoven = beide.curve(hours, dts)
    finally:
        _no_sun()
    set_state(c, "sensor.pv_uur", 0.4, kwh)          # ververst om 17:10: geldt nu voor 17 u
    vers = beide.curve(hours, dts)
    return {
        "uur-forecast: waarde van het vorige uur telt niet voor dit uur":
            all(oud_uur[dt] == 0.0 for dt in hours[:4]),
        "uur-forecast: 'volgend uur' van een uur geleden geldt voor dit uur":
            all(verschoven[dt] == 0.0 for dt in hours[:4]),
        "uur-forecast: verse waarde geldt voor het eigen klokuur":
            all(abs(vers[dt] - 420.0) < 1e-6 for dt in hours[:4]),
        "uur-forecast: verse waarde raakt het volgende uur niet":
            all(abs(vers[dt] - 420.0) > 1.0 for dt in hours[4:8]),
    }


def _pv_coordinator():
    c = make_coordinator()
    c._started_mono = CLOCK.t - 10_000.0   # opwarmtijd voorbij: leren mag
    c.ent_pv_now = "sensor.pv_now"
    c.pv = F.PvCurve(c.t, "sensor.pv_now", "sensor.pv_rest", "sensor.pv_morgen", 1.05,
                     ent_hour_now="sensor.pv_uur")
    kwh = {"unit_of_measurement": "kWh"}
    set_state(c, "sensor.pv_rest", 0.5, kwh)
    set_state(c, "sensor.pv_morgen", 3.6, kwh)
    return c, kwh


def test_pv_terugval_zonder_meting():
    """Slot 17|0 leerde 2022 W bij 1052 W gemeten: na zonsondergang is de
    omvormer unavailable en telde de forecast-PV bij de huislast. Zonder
    PV-meting: in het donker 0 W en gewoon leren; bij daglicht is de opbrengst
    onbekend en wordt er niets geleerd en geen forecast opgeteld."""
    # --- na zonsondergang: verouderde uur-forecast, omvormer slaapt ---
    _klok(16, 33)
    c, kwh = _pv_coordinator()
    set_state(c, "sensor.pv_uur", 2.097, kwh)
    _klok(17, 10)
    basis(c, soc_pct=50.0, p1_w=1052.0)
    set_state(c, "sensor.pv_now", "unavailable")
    set_prices(c, 0.30, [0.30] * 6)
    try:
        _fake_sun((7, 50), (16, 48))
        run(c._tick(None))
    finally:
        _no_sun()
    donker_last = c.inputs.get("huislast_nu_w")
    donker_pv = c.inputs.get("pv_nu_w")
    donker_geleerd = list(c._load_samples)

    # --- daglicht, meting weg, huis exporteert 500 W ---
    _klok(12, 10)
    d, kwh = _pv_coordinator()
    set_state(d, "sensor.pv_uur", 0.9, kwh)
    basis(d, soc_pct=50.0, p1_w=-500.0)
    set_state(d, "sensor.pv_now", "unavailable")
    set_prices(d, 0.30, [0.30] * 6)
    try:
        _fake_sun((7, 50), (16, 48))
        run(d._tick(None))
    finally:
        _no_sun()
    dag_last = d.inputs.get("huislast_nu_w")
    dag_pv = d.inputs.get("pv_nu_w")
    dag_geleerd = list(d._load_samples)

    # --- daglicht met meting: last = netto + gemeten PV, wel leren ---
    e, kwh = _pv_coordinator()
    set_state(e, "sensor.pv_uur", 0.9, kwh)
    basis(e, soc_pct=50.0, p1_w=-500.0)
    set_state(e, "sensor.pv_now", 800.0)
    set_prices(e, 0.30, [0.30] * 6)
    try:
        _fake_sun((7, 50), (16, 48))
        run(e._tick(None))
    finally:
        _no_sun()
    return {
        "pv-terugval: donker zonder meting -> geen forecast-PV in de last":
            donker_last == 1052 and donker_pv == 0,
        "pv-terugval: donker zonder meting -> last wordt wel geleerd":
            donker_geleerd == [1052.0],
        "pv-terugval: daglicht zonder meting -> netto blijft kloppen":
            dag_last == 0 and dag_pv == 500,
        "pv-terugval: daglicht zonder meting -> niets geleerd": dag_geleerd == [],
        "pv-terugval: met meting -> last = netto + gemeten PV, geleerd":
            e.inputs.get("huislast_nu_w") == 300 and e.inputs.get("pv_nu_w") == 800
            and e._load_samples == [300.0],
    }


def test_ontlaadgrens_apparaat():
    """09-11: optie 2400 W, maar de Zendure staat op zekeringgroep group2000 en
    levert nooit meer dan 2000 W. Het plan volgt de grens van het apparaat."""
    hass = FakeHass()
    options = {
        K.CONF_ENT_PRICE: "sensor.prijs",
        K.CONF_ENT_SOC: "sensor.soc",
        K.CONF_ENT_P1: "sensor.p1",
        K.CONF_P_DISCHARGE: 2400.0,
        K.CONF_ENT_ZD_OUTLIM: "number.sf_output_limit",
    }
    c = C.WattsonCoordinator(hass, types.SimpleNamespace(options=options), C.load_params())
    echte_adapter = isinstance(c.adapter_impl, A.ZendureAdapter)
    start = c.params.p_discharge_max_w
    set_state(c, "number.sf_output_limit", 0.0, {"min": 0, "max": 2400})
    set_state(c, "select.sf_fuse_group", "group2000")
    c._apply_device_limits()
    op_2000 = (c.params.p_discharge_max_w, c.params.discharge_levels)

    # plan-tick: dure prijs nu, verkopen aan -> niet meer dan 2000 W gepland
    c.adapter_impl = FakeAdapter(c, CAPS_SURPLUS)
    c.caps = CAPS_SURPLUS
    c.load_profile = F.LoadProfile({})
    c.sell_enabled = True
    basis(c, soc_pct=80.0, p1_w=300.0)
    set_prices(c, 0.90, [0.20] * 6)
    c.adapter_impl.discharge_limit_w = A.ZendureAdapter(c).discharge_limit_w
    run(c._tick(None))
    advies, gepland = c.advies, c.setpoint_w
    ontlaad_max = c.inputs.get("ontlaad_max_w")

    set_state(c, "select.sf_fuse_group", "unavailable")
    c._apply_device_limits()
    onleesbaar = c.params.p_discharge_max_w
    set_state(c, "select.sf_fuse_group", "group800")
    c._apply_device_limits()
    op_800 = c.params.p_discharge_max_w
    set_state(c, "select.sf_fuse_group", "group3600")
    c._apply_device_limits()
    ruim = c.params.p_discharge_max_w
    return {
        "ontlaadgrens: zendure-adapter leest de zekeringgroep": echte_adapter and start == 2400.0,
        "ontlaadgrens: group2000 begrenst het plan op 2000 W":
            op_2000 == (2000.0, (0.0, 500.0, 1000.0, 1500.0, 2000.0)),
        "ontlaadgrens: plan-tick verkoopt niet boven 2000 W":
            ontlaad_max == 2000 and advies == "verkopen" and gepland == -2000.0,
        "ontlaadgrens: onleesbare groep houdt de laatst bekende grens": onleesbaar == 2000.0,
        "ontlaadgrens: kleinere groep verlaagt verder": op_800 == 800.0,
        "ontlaadgrens: ruimere groep gaat niet boven de optie (bereik number 2400)": ruim == 2400.0,
    }


def _grid_coordinator(fuse_a=25.0, bat_phase=1):
    hass = FakeHass()
    options = {
        K.CONF_ENT_PRICE: "sensor.prijs",
        K.CONF_ENT_SOC: "sensor.soc",
        K.CONF_ENT_P1: "sensor.p1",
        K.CONF_ENT_P1_PHASES: ["sensor.l1", "sensor.l2", "sensor.l3"],
        K.CONF_MAIN_FUSE_A: fuse_a,
        K.CONF_BAT_PHASE: bat_phase,
    }
    c = C.WattsonCoordinator(hass, types.SimpleNamespace(options=options), C.load_params())
    c.adapter_impl = FakeAdapter(c, CAPS_SURPLUS)
    c.caps = CAPS_SURPLUS
    c.load_profile = F.LoadProfile({})
    return c


def _fasen(c, l1, l2, l3):
    for ent, w in (("sensor.l1", l1), ("sensor.l2", l2), ("sensor.l3", l3)):
        set_state(c, ent, w, {"unit_of_measurement": "W"})


def test_netbegrenzing():
    """Hoofdzekering 3x25 A, accu op fase 1. 10-11 04:22: WP + accu 2 kW + auto
    7 kW; fase 1 haalde 5196 W, fase 2 5817 W. Laden mag fase 1 hoogstens
    tot 0,9 x 25 A x 230 V = 5175 W brengen."""
    c = _grid_coordinator()
    c._last_action = C.BatteryAction.CHARGE
    c._last_charge_w = 2000.0
    set_state(c, "sensor.bat_chg", 2000.0, {"unit_of_measurement": "W"})
    _fasen(c, 4800.0, 5800.0, 1000.0)
    ruim = c.grid_capped_charge_w(2000.0)
    _fasen(c, 6000.0, 1000.0, 1000.0)          # auto start op fase 1
    krap = c.grid_capped_charge_w(2000.0)
    _fasen(c, 7500.0, 1000.0, 1000.0)
    vol = c.grid_capped_charge_w(2000.0)
    # fase onbekend: zwaarste fase telt
    o = _grid_coordinator(bat_phase=0)
    o._last_action = C.BatteryAction.CHARGE
    o._last_charge_w = 2000.0
    set_state(o, "sensor.bat_chg", 2000.0, {"unit_of_measurement": "W"})
    _fasen(o, 3000.0, 6000.0, 1000.0)
    onbekend = o.grid_capped_charge_w(2000.0)
    # uit of zonder verse meting: niets begrenzen
    u = _grid_coordinator(fuse_a=0.0)
    _fasen(u, 9000.0, 9000.0, 9000.0)
    uit = u.grid_capped_charge_w(2000.0)
    s = _grid_coordinator()
    set_state(s, "sensor.l1", 9000.0, {"unit_of_measurement": "W"}, age_s=600)
    set_state(s, "sensor.l2", 0.0, {"unit_of_measurement": "W"})
    set_state(s, "sensor.l3", 0.0, {"unit_of_measurement": "W"})
    oud = s.grid_capped_charge_w(2000.0)
    # via de commandopoort: de adapter krijgt het begrensde vermogen
    c.control_enabled = True
    _fasen(c, 6000.0, 1000.0, 1000.0)
    cmd = c.command_arbiter.command(C.BatteryAction.CHARGE, 2000.0, p1_cap=False,
                                    source=C.CommandSource.PLANNER)
    run(c._apply_command(cmd))
    gestuurd = c.adapter_impl.calls[-1]
    _fasen(c, 7500.0, 1000.0, 1000.0)
    run(c._apply_command(cmd))
    gestopt = c.adapter_impl.calls[-1]
    return {
        "netbegrenzing: ruimte op de accufase -> ongemoeid (fase 2 telt niet)": ruim == 2000.0,
        "netbegrenzing: auto op de accufase -> laden terug tot de grens": abs(krap - 1175.0) < 1e-6,
        "netbegrenzing: fase al boven de grens -> laden stopt": vol == 0.0,
        "netbegrenzing: fase onbekend -> zwaarste fase": abs(onbekend - 1175.0) < 1e-6,
        "netbegrenzing: zekering 0 -> uit": uit == 2000.0,
        "netbegrenzing: geen verse fasemeting -> niet begrenzen": oud == 2000.0,
        "netbegrenzing: adapter krijgt het begrensde vermogen": gestuurd[:2] == ("laden", 1175),
        "netbegrenzing: geen ruimte -> rust i.p.v. laden": gestopt[0] == "rust",
        "netbegrenzing: zichtbaar als attribuut": c.grid_cap_w == 0,
    }


def test_realized_opslag():
    """wattson_ems.realized stond van 08-11 20:14 tot de herstart van 10-11
    stil: _realized_tick riep elke minuut async_delay_save(.., 300) aan en
    elke aanroep zette de timer opnieuw. Nu eens per 5 minuten, direct."""
    c = make_coordinator()
    basis(c, soc_pct=50.0)
    set_prices(c, 0.30, [0.30] * 3)
    for _ in range(10):                       # 9 minuten, elke minuut een tick
        run(c._realized_tick(None))
        CLOCK.t += 60.0
    delays = getattr(c._realized_store, "delayed", [])
    return {
        "realized: binnen 10 minuten twee keer weggeschreven": len(delays) == 2,
        "realized: zonder uitsteltimer (direct)": all(d <= 1 for d in delays),
    }


def test_opstart_niet_leren():
    """Eerste tick na de herstart van 10-11 09:42 zag 0 W huislast; de tick
    erna 262 W. De eerste 5 minuten na een start wordt niets geleerd."""
    c = make_coordinator()
    basis(c, soc_pct=50.0, p1_w=400.0)
    set_prices(c, 0.30, [0.30] * 6)
    run(c._tick(None))
    direct = list(c._load_samples)
    CLOCK.t += K.LOAD_WARMUP_S + 1.0
    basis(c, soc_pct=50.0, p1_w=400.0)
    set_prices(c, 0.30, [0.30] * 6)
    run(c._tick(None))
    later = list(c._load_samples)
    return {
        "opstart: eerste tick leert niets": direct == [],
        "opstart: na de opwarmtijd wel": len(later) == 1,
    }


def test_exportprijs_realtime():
    """Na saldering rekende het plan met prijs - (prijs excl. belasting), de
    realtime-laag met de vaste optie 0,10. Beide lezen nu dezelfde prijs."""
    c = make_coordinator()
    nu = _dt.utcnow()
    kwartier = nu.replace(minute=nu.minute // 15 * 15, second=0, microsecond=0)
    fc = [{"start_date": (kwartier + timedelta(minutes=15 * q)).isoformat(),
           "price_tax_included": {"amount": 0.30e7},
           "price_tax_excluded": {"amount": (0.13 + 0.01 * q) * 1e7}} for q in range(-1, 3)]
    set_state(c, c.ent_price, 0.30, {"forecast": fc})
    CLOCK.t += 1.0                            # binnen het lopende kwartier
    excl = c.t.current_price_excl_tax()
    SC = importlib.import_module("wattson_ems.scenario")
    na = c.scenario.export_price(0.30, SC.SALDERING_EINDE, excl)
    return {
        "exportprijs: excl. belasting van het lopende kwartier": excl is not None and abs(excl - 0.13) < 1e-9,
        "exportprijs: na saldering = prijs excl. belasting": abs(na - 0.13) < 1e-9,
    }


def test_w1_options_flow_zendure_socset():
    """W1: CONF_ENT_ZD_SOCSET moet in _adapter_schema(Zendure) zitten zodat
    het opslaan van Opties een geconfigureerde socSet niet wist naar ''."""
    if not hasattr(_ce, "ConfigFlow"):
        _ce.ConfigFlow = type("ConfigFlow", (), {"__init_subclass__": classmethod(lambda cls, **kw: None)})
    if not hasattr(_ce, "OptionsFlow"):
        class _OF:
            def async_show_form(self, **kw):
                return {"type": "form", **kw}
            def async_create_entry(self, **kw):
                return {"type": "create_entry", **kw}
        _ce.OptionsFlow = _OF
    if "homeassistant.helpers.selector" not in sys.modules:
        _sel = _module("homeassistant.helpers.selector")
        for cls_name in (
            "SelectSelector", "SelectSelectorConfig", "SelectOptionDict",
            "EntitySelector", "EntitySelectorConfig",
            "DeviceSelector", "DeviceSelectorConfig",
            "NumberSelector", "NumberSelectorConfig", "NumberSelectorMode",
        ):
            setattr(_sel, cls_name, type(cls_name, (), {
                "__init__": lambda self, *a, **k: None,
                "__call__": lambda self, v: v,
                "DROPDOWN": "dropdown", "BOX": "box",
            }))
        sys.modules["homeassistant.helpers"].selector = _sel
    CF = importlib.import_module("wattson_ems.config_flow")
    opts = {
        K.CONF_ADAPTER: K.ADAPTER_ZENDURE,
        K.CONF_ENT_P1: "sensor.p1",
        K.CONF_ENT_PRICE: "sensor.prijs",
        K.CONF_ENT_SOC: "sensor.soc",
        K.CONF_ENT_ZD_OPERATION: "select.zd_op",
        K.CONF_ENT_ZD_MANUAL: "number.zd_man",
        K.CONF_ENT_ZD_SOCSET: "number.solarflow_2400_ac_soc_set",
        K.CONF_CAPACITY: 5.76,
        K.CONF_P_CHARGE: 2000.0,
        K.CONF_P_DISCHARGE: 2000.0,
        K.CONF_MIN_SOC_PCT: 10.0,
        K.CONF_MAX_SOC_PCT: 90.0,
    }
    schema = CF._adapter_schema(opts)
    schema_keys = {getattr(k, "schema", k) for k in schema.schema.keys()}
    flow = CF.WattsonOptionsFlow()
    flow.config_entry = types.SimpleNamespace(options=dict(opts))
    form = run(flow.async_step_init(None))
    full_keys = {getattr(k, "schema", k) for k in form["data_schema"].schema.keys()}
    # HA frontend stuurt alleen velden terug die daadwerkelijk in data_schema stonden
    submitted = {k: v for k, v in opts.items() if k in full_keys}
    saved = run(flow.async_step_init(submitted))
    return {
        "W1: ent_zd_socset staat in het Zendure-formulierschema": K.CONF_ENT_ZD_SOCSET in schema_keys,
        "W1: options-flow behoudt ent_zd_socset bij opslaan": (
            saved.get("type") == "create_entry"
            and saved["data"].get(K.CONF_ENT_ZD_SOCSET) == "number.solarflow_2400_ac_soc_set"
        ),
    }


def test_w2_charge_controller_geen_ratchet_en_zekering_herstel():
    """W2: ChargeController mag _plan_setpoint_w niet omhoog vastklikken na een
    korte PV-piek en moet na een tijdelijke hoofdzekering-cap terugkeren naar
    het geplande laadvermogen."""
    c = make_coordinator(caps=CAPS_FIXED)
    c.control_enabled = True
    c.ent_bat_chg = "sensor.bat_chg"
    c.ent_bat_dis = "sensor.bat_dis"
    basis(c, soc_pct=30.0, p1_w=200.0)
    set_prices(c, 0.15, [0.35] * 5)
    set_state(c, "sensor.bat_chg", 1000.0)
    set_state(c, "sensor.bat_dis", 0.0)
    # Forceer een planbeslissing van exact 1000 W laden
    c.set_decision(CTRL.Decision(CTRL.AdviceMode.CHARGE, 1000.0, "plan 1000 W"))
    ctx = run(c._build_plan_context())
    run(c._apply_decision(ctx, None))
    floor_init = c.charge_ctl.plan_floor_w()

    # Zonpiek: P1 = -800 W bij 1000 W laden -> ChargeController verhoogt naar ~1800 W
    CLOCK.t += K.DIS_LOOP_LATENCY_S + 2.0
    for _ in range(K.DIS_LOOP_MIN_SAMPLES + 1):
        CLOCK.t += K.DIS_LOOP_WINDOW_S / K.DIS_LOOP_MIN_SAMPLES + 1.0
        set_state(c, c.ent_p1, -800.0)
        set_state(c, "sensor.bat_chg", 1000.0)
        c.charge_ctl.on_p1(None)
        run(drain(c.hass))
    piek_sp = c._last_charge_w
    floor_na_piek = c.charge_ctl.plan_floor_w()

    # Wolk trekt voorbij: P1 = +1000 W bij 1800 W laden -> zakt terug naar planvloer 1000 W
    CLOCK.t += K.DIS_LOOP_LATENCY_S + 2.0
    for _ in range(K.DIS_LOOP_MIN_SAMPLES + 1):
        CLOCK.t += K.DIS_LOOP_WINDOW_S / K.DIS_LOOP_MIN_SAMPLES + 1.0
        set_state(c, c.ent_p1, 1000.0)
        set_state(c, "sensor.bat_chg", piek_sp)
        c.charge_ctl.on_p1(None)
        run(drain(c.hass))
    terug_sp = c._last_charge_w

    # Deel 2: herstel na tijdelijke hoofdzekering-cap (plan = 2000 W, L1 tijdelijk zwaar)
    g = _grid_coordinator()
    g.caps = CAPS_FIXED
    g.adapter_impl.caps = CAPS_FIXED
    g.control_enabled = True
    basis(g, soc_pct=25.0, p1_w=300.0)
    set_prices(g, 0.10, [0.35] * 5)
    set_state(g, "sensor.bat_chg", 0.0)
    set_state(g, "sensor.bat_dis", 0.0)
    _fasen(g, 4500.0, 500.0, 500.0)  # maar 675 W ruimte op L1 (5175 - 4500)
    g.set_decision(CTRL.Decision(CTRL.AdviceMode.CHARGE, 2000.0, "plan 2000 W"))
    g_ctx = run(g._build_plan_context())
    run(g._apply_decision(g_ctx, None))
    gecapt_sp = g.adapter_impl.calls[-1][1]
    # Simuleer dat de zekeringcap ook via ChargeController._apply is geregistreerd
    g._last_charge_w = float(gecapt_sp)
    g.charge_ctl.note_applied("laden", float(gecapt_sp))
    plan_doel_behouden = g.charge_ctl.plan_floor_w()
    # Auto/WP op L1 stopt -> ruimte weer vrij -> on_p1 herstelt naar 2000 W
    CLOCK.t += K.DIS_LOOP_LATENCY_S + 2.0
    _fasen(g, 1200.0, 500.0, 500.0)
    for _ in range(K.DIS_LOOP_MIN_SAMPLES + 1):
        CLOCK.t += K.DIS_LOOP_WINDOW_S / K.DIS_LOOP_MIN_SAMPLES + 1.0
        set_state(g, "sensor.bat_chg", gecapt_sp, {"unit_of_measurement": "W"})
        set_state(g, g.ent_p1, 1200.0)
        g.charge_ctl.on_p1(None)
        run(drain(g.hass))
    hersteld_sp = g.adapter_impl.calls[-1][1]

    return {
        "W2: initiële plan_floor_w volgt plan (1000 W)": abs(floor_init - 1000.0) < 1e-6,
        "W2: zonpiek verhoogt setpoint boven plan": piek_sp > 1600.0,
        "W2: plan_floor_w klikt niet vast op zonpiek": abs(floor_na_piek - 1000.0) < 1e-6,
        "W2: na wolk zakt setpoint terug naar planvloer (1000 W)": abs(terug_sp - 1000.0) < 100.0,
        "W2: zekeringcap verlaagt actief setpoint maar bewaart plandoel 2000 W": (
            gecapt_sp < 800.0 and abs(plan_doel_behouden - 2000.0) < 1e-6
        ),
        "W2: zodra L1 vrijkomt herstelt laden naar 2000 W": abs(hersteld_sp - 2000.0) < 1e-6,
    }


def test_w3_post2027_realized_en_middernacht_exportprijs():
    """W3: na 2027-01-01 rekent _realized_tick zon-geladen en net-geëxporteerde
    energie tegen exportprijs af, gebruikt _build_plan_context per stap de
    juiste datum over de jaarwisseling, en toont decision_from_plan price_exp."""
    SC = importlib.import_module("wattson_ems.scenario")
    PS = importlib.import_module("wattson_ems.planning_service")
    oud_now, oud_utc = _dt.now, _dt.utcnow
    try:
        # 1) _realized_tick op 2027-01-15: prijs = 0.30, excl_tax/export = 0.08
        t_2027 = datetime(2027, 1, 15, 12, 0, tzinfo=timezone.utc)
        _dt.utcnow = lambda: t_2027
        _dt.now = lambda: t_2027
        c = make_coordinator()
        c.ent_bat_chg = "sensor.bat_chg"
        c.ent_bat_dis = "sensor.bat_dis"
        fc = [{"start_date": (t_2027 + timedelta(minutes=15 * q)).isoformat(),
               "price_tax_included": {"amount": 0.30e7},
               "price_tax_excluded": {"amount": 0.08e7}} for q in range(-1, 4)]
        set_state(c, c.ent_price, 0.30, {"forecast": fc})
        set_state(c, c.ent_soc, 50.0)
        # 60 minuten 1500 W laden bij P1 = +500 W -> 1000 W uit zonoverschot (0.08) + 500 W netimport (0.30)
        set_state(c, c.ent_p1, 500.0)
        set_state(c, "sensor.bat_chg", 1500.0)
        set_state(c, "sensor.bat_dis", 0.0)
        for _ in range(60):
            run(c._realized_tick(None))
        dag_chg = c.realized["kosten"]  # 1.0*0.08 + 0.5*0.30 = 0.23

        # Nu 60 minuten 1500 W ontladen bij P1 = -500 W -> 1000 W huisdekking (0.30) + 500 W export (0.08)
        set_state(c, c.ent_p1, -500.0)
        set_state(c, "sensor.bat_chg", 0.0)
        set_state(c, "sensor.bat_dis", 1500.0)
        for _ in range(60):
            run(c._realized_tick(None))
        dag_dis = -c.realized["opbrengst"]  # -(1.0*0.30 + 0.5*0.08) = -0.34

        # 2) Jaarwisseling 2026-12-31 22:00 UTC -> 2027-01-01 01:00 UTC
        t_nye = datetime(2026, 12, 31, 22, 10, tzinfo=timezone.utc)
        _dt.utcnow = lambda: t_nye
        _dt.now = lambda: t_nye
        c2 = make_coordinator()
        fc_nye = [
            {"start_date": (datetime(2026, 12, 31, 22, 0, tzinfo=timezone.utc) + timedelta(hours=h)).isoformat(),
             "price_tax_included": {"amount": 0.30e7},
             "price_tax_excluded": {"amount": 0.09e7}}
            for h in range(4)
        ]
        set_state(c2, c2.ent_price, 0.30, {"forecast": fc_nye})
        basis(c2, soc_pct=50.0, p1_w=300.0)
        ctx = run(c2._build_plan_context())
        # Stap 0 en 1 liggen op 2026-12-31 (saldering -> exp ~ 0.30), stap 2+ op 2027-01-01 (exp = 0.09)
        exp_2026 = ctx.steps[0].price_exp
        exp_2027 = ctx.steps[-1].price_exp

        # 3) decision_from_plan toont daadwerkelijke step.price_exp in reden
        st_sell = P.Step(0.45, 0.11, 200.0, 0.0, sell_ok=True)
        dec_sell = PS.decision_from_plan(-1500.0, st_sell, 0.132, 0.25, [])
    finally:
        _dt.now, _dt.utcnow = oud_now, oud_utc

    return {
        "W3: _realized_tick splitst PV-laden (0.08) en net-laden (0.30)": abs(dag_chg - 0.23) < 1e-6,
        "W3: _realized_tick splitst huis-ontladen (0.30) en net-export (0.08)": abs(dag_dis - (-0.34)) < 1e-6,
        "W3: plancontext over oud & nieuw houdt 2026 op saldering": abs(exp_2026 - 0.30) < 1e-6,
        "W3: plancontext over oud & nieuw zet 2027-stappen op post-saldering (0.09)": abs(exp_2027 - 0.09) < 1e-6,
        "W3: verkoopreden toont werkelijke price_exp (0.110)": "0.110" in dec_sell.reason,
    }


def test_w5_cal_window_en_safety_label():
    """W5: battery_flow_w laat laden boven 90% toe tijdens kalibratievenster;
    safety.command_guard logt 'laden' i.p.v. 'BatteryAction.CHARGE'."""
    c = make_coordinator(caps=CAPS_FIXED)
    c.ent_cal = "switch.cal"
    c._max_soc_pct = 90.0
    c._last_action = C.BatteryAction.CHARGE
    c._last_charge_w = 1500.0
    set_state(c, c.ent_soc, 92.0)
    c.cal_window = False
    chg_normaal, _ = c.battery_flow_w()
    c.cal_window = True
    chg_cal, _ = c.battery_flow_w()

    # Logbook-label check in safety.command_guard
    logged = []
    c.hass.bus.async_fire = lambda ev, data=None: logged.append((ev, data))
    c.control_enabled = True
    c.ent_bat_chg = "sensor.bat_chg"
    c.ent_bat_dis = "sensor.bat_dis"
    set_state(c, c.ent_soc, 50.0)
    set_state(c, "sensor.bat_chg", 0.0)
    set_state(c, "sensor.bat_dis", 0.0)
    c._last_action = C.BatteryAction.CHARGE
    c._last_charge_w = 1500.0
    c._last_command_at = _dt.utcnow() - timedelta(seconds=K.CMD_ACK_S + 5.0)
    run(c.safety.command_guard())
    msgs = [d.get("message", "") for ev, d in logged if ev == "logbook_entry" and d]

    return {
        "W5: buiten kalibratievenster stopt geschatte laadstroom boven 90% SoC": chg_normaal == 0.0,
        "W5: tijdens kalibratievenster blijft laadstroom zichtbaar boven 90% SoC": chg_cal == 1500.0,
        "W5: safety logbook schrijft leesbare Nederlandse actie ('laden')": (
            bool(msgs) and "laden 1500 W" in msgs[0] and "BatteryAction" not in msgs[0]
        ),
    }


def main():
    suites = [
        test_plan_basis, test_geen_data, test_verkopen_switch,
        test_wissel_demping, test_demping_piek_override,
        test_zongedekte_start_volgt_euro_deadband,
        test_demping_stale_stand,
        test_ev_house_share, test_ev_blind_zonder_verse_wallbox,
        test_lastsprong_guard, test_ev_guard_direct, test_overschot_downgrade,
        test_surplus_peakmemory, test_discharge_guard,
        test_assist_start_en_stopgrace, test_export_recovery, test_watchdog,
        test_typed_decision, test_command_arbitrage, test_tick_serialisatie,
        test_lifecycle_listeners, test_aflopend_commando_verversen,
        test_lege_accu_oud_ontlaadcommando, test_pv_nowcast,
        test_pv_daglichtvenster, test_pv_uurforecast_eigen_uur,
        test_pv_terugval_zonder_meting, test_ontlaadgrens_apparaat,
        test_netbegrenzing, test_realized_opslag, test_opstart_niet_leren,
        test_exportprijs_realtime,
        test_w1_options_flow_zendure_socset,
        test_w2_charge_controller_geen_ratchet_en_zekering_herstel,
        test_w3_post2027_realized_en_middernacht_exportprijs,
        test_w5_cal_window_en_safety_label,
    ]
    failed = []
    total = 0
    for suite in suites:
        for name, ok in suite().items():
            total += 1
            print(("PASS " if ok else "FAIL ") + name)
            if not ok:
                failed.append(name)
    print(f"\n{total - len(failed)}/{total} PASS")
    if failed:
        raise AssertionError(", ".join(failed))


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)

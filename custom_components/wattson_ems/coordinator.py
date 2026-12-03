"""Wattson-coordinator: orkestreert plannen, sturen en bewaken.

Schaduwmodus (sturing uit) publiceert alleen het advies; met de master-switch
aan wordt het eerste planuur uitgevoerd:
- laden      -> operation 'manual' + manual_power = -W  (negatief = laden)
- ontladen   -> operation 'manual' + manual_power = +W; Wattson volgt de P1
                event-gedreven en remt direct terug bij export
- verkopen   -> operation 'manual' + manual_power = +W  (vast vermogen,
                exporteert boven de huisvraag; alleen boven de drempelprijs
                en alleen met de verkoop-switch aan)
- rust       -> operation 'off'

De domeinlogica leeft in componenten (adapter-patroon: ref naar deze klasse):
  telemetry.Telemetry       entity-IO (W/kWh/€ lezen en normaliseren)
  ev.EvMonitor              wallboxen + thuis-gates + EV-guard
  forecast.LoadProfile/PvCurve   vraag- en PV-voorspelling
  scenario.PriceScenario    exportprijs incl. saldering-overgang 1-1-2027
  budget.PlanBudgets        reserve / zonbudget / voorzien restant / floors
  safety.Safety             watchdog + stale-guard + trip-status
  realtime.*                volglus, exportbewaking, exportherstel, assist
De coordinator zelf doet alleen: opties/wiring, de plan-tick (DP + advies +
demping + uitvoeren) en het gedeelde stuur-boekhoudinkje (set_battery).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import statistics
import time
from collections import deque
from dataclasses import replace
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from . import adapters as A
from . import planner as P
from . import planning_service as PS
from .const import (
    BAT_TELEMETRY_LAG_S,
    SOC_EDGE_PCT,
    SOC_FLOOR_LEAD_H,
    WATCH_FRESH_S,
    DOMAIN,
    CONF_ADAPTER,
    CONF_CAPACITY,
    CONF_ENT_BAT_CHG,
    CONF_ENT_BAT_DIS,
    CONF_ENT_GEN_CHARGE,
    CONF_ENT_GEN_DISCHARGE,
    CONF_ENT_GEN_POWER,
    CONF_ENT_MS_CHARGE,
    CONF_ENT_MS_DISCHARGE,
    CONF_ENT_MS_RS485,
    CONF_ENT_MS_SOC_TARGET,
    CONF_MS_DEVICE_ID,
    CONF_MS_SERVICE,
    CONF_ENT_MS_MODE,
    CONF_ENT_P1,
    CONF_ENT_PRICE,
    CONF_ENT_CALIBRATION,
    CONF_ENT_PV_HOUR_NEXT,
    CONF_ENT_PV_HOUR_NOW,
    CONF_ENT_PV_NOW,
    CONF_ENT_PV_REMAIN,
    CONF_ENT_PV_TOMORROW,
    CONF_ENT_SOC,
    CONF_ENT_WALLBOX_1,
    CONF_ENT_WALLBOX_1_HOME,
    CONF_ENT_WALLBOX_2,
    CONF_ENT_WALLBOX_2_HOME,
    CONF_ENT_ZD_CHG,
    CONF_ENT_ZD_DIS,
    CONF_ENT_ZD_ACMODE,
    CONF_ENT_ZD_HEMS,
    CONF_ENT_ZD_SOCSET,
    CONF_ENT_ZD_INLIM,
    CONF_ENT_ZD_MANUAL,
    CONF_ENT_ZD_OPERATION,
    CONF_ENT_ZD_OUTLIM,
    CONF_ENT_EXPORT_TOTALS,
    CONF_ENT_IMPORT_TOTALS,
    CAL_LEAD_H,
    CONF_MAX_SOC_PCT,
    CONF_MIN_SOC_PCT,
    CONF_P_CHARGE,
    CONF_P_DISCHARGE,
    CONF_WEDGE_POST,
    CONF_ENT_P1_PHASES,
    CONF_MAIN_FUSE_A,
    CONF_BAT_PHASE,
    FUSE_MARGIN,
    PHASE_VOLTAGE_V,
    LOAD_WARMUP_S,
    REALIZED_SAVE_S,
    DEFAULT_OPTIONS,
    DWELL_OVERRIDE_EUR,
    EV_HOUSE_MIN_W,
    EV_SUSPECT_JUMP_W,
    EV_THRESHOLD_KW,
    PLAN_MIN_DWELL_S,
    BRIDGE_GAP_H,
    BRIDGE_MAX_DPRICE,
    SWITCH_DEADBAND_EUR,
    TRACK_INTERVAL_S,
    UPDATE_MINUTES,
    WATCH_INTERVAL_S,
)
from .ev import EvMonitor
from .forecast import LoadProfile, PvCurve
from .netting import NettingMonitor
from .control import (
    AdviceMode,
    BatteryAction,
    BatteryCommand,
    CommandArbiter,
    CommandSource,
    Decision,
)
from .realtime import (
    AssistController,
    ChargeController,
    DischargeController,
    ExportRecovery,
    SourcePower,
    TrackController,
)
from .safety import Safety
from .scenario import PriceScenario
from .telemetry import Telemetry
from .values import PlanValues

_LOGGER = logging.getLogger(__name__)


def load_params() -> dict:
    """Lees de verpakte plannerparameters vanuit een executor-thread."""
    with open(os.path.join(os.path.dirname(__file__), "params.json"), encoding="utf-8") as params_file:
        return json.load(params_file)


class WattsonCoordinator:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, cfg: dict) -> None:
        self.hass = hass
        self.entry = entry
        opt = entry.options

        def o(key: str) -> str:
            return opt.get(key, DEFAULT_OPTIONS[key])

        self.ent_price = o(CONF_ENT_PRICE)
        self.ent_soc = o(CONF_ENT_SOC)
        self.ent_p1 = o(CONF_ENT_P1)
        self.ent_wallbox_1 = o(CONF_ENT_WALLBOX_1)
        self.ent_wallbox_2 = o(CONF_ENT_WALLBOX_2)
        self.ent_wallbox_1_home = o(CONF_ENT_WALLBOX_1_HOME)
        self.ent_wallbox_2_home = o(CONF_ENT_WALLBOX_2_HOME)
        self.ent_pv_now = o(CONF_ENT_PV_NOW)
        self.ent_pv_remain = o(CONF_ENT_PV_REMAIN)
        self.ent_pv_tomorrow = o(CONF_ENT_PV_TOMORROW)
        self.ent_zd_operation = o(CONF_ENT_ZD_OPERATION)
        self.ent_zd_manual = o(CONF_ENT_ZD_MANUAL)
        self.ent_zd_hems = o(CONF_ENT_ZD_HEMS)
        self.ent_zd_socset = o(CONF_ENT_ZD_SOCSET)
        self.ent_zd_chg = o(CONF_ENT_ZD_CHG)
        self.ent_zd_dis = o(CONF_ENT_ZD_DIS)
        self.ent_zd_inlim = o(CONF_ENT_ZD_INLIM)
        self.ent_zd_outlim = o(CONF_ENT_ZD_OUTLIM)
        self.ent_zd_acmode = o(CONF_ENT_ZD_ACMODE)
        self.adapter = o(CONF_ADAPTER)
        self.ent_gen_power = o(CONF_ENT_GEN_POWER)
        self.ent_gen_charge = o(CONF_ENT_GEN_CHARGE)
        self.ent_gen_discharge = o(CONF_ENT_GEN_DISCHARGE)
        self.ent_ms_mode = o(CONF_ENT_MS_MODE)
        self.ent_ms_charge = o(CONF_ENT_MS_CHARGE)
        self.ent_ms_discharge = o(CONF_ENT_MS_DISCHARGE)
        self.ent_ms_rs485 = o(CONF_ENT_MS_RS485)
        self.ent_ms_soc_target = o(CONF_ENT_MS_SOC_TARGET)
        self.ms_device_id = o(CONF_MS_DEVICE_ID)
        self.ms_service = o(CONF_MS_SERVICE)
        self.ent_bat_chg = o(CONF_ENT_BAT_CHG)
        self.ent_bat_dis = o(CONF_ENT_BAT_DIS)
        # netbegrenzing (hoofdzekering per fase)
        self.ent_p1_phases = [e for e in (o(CONF_ENT_P1_PHASES) or []) if e]
        try:
            self.main_fuse_a = float(o(CONF_MAIN_FUSE_A) or 0.0)
            self.bat_phase = int(o(CONF_BAT_PHASE) or 0)
        except (TypeError, ValueError):
            self.main_fuse_a, self.bat_phase = 0.0, 0
        self.grid_cap_w: float | None = None   # laatst toegepaste fasegrens (attribuut)
        # lastprofiel: pas leren als SourcePower na een start is ingelopen
        self._started_mono = time.monotonic()
        self._realized_saved_mono = 0.0

        # adapter-implementatie + capabilities; alle merk-specifieke kennis
        # leeft in adapters.py — de coordinator stuurt op self.caps
        self.adapter_impl = A.create_adapter(self.adapter, self)
        self.caps = self.adapter_impl.caps

        b = cfg["battery"]
        cap = float(o(CONF_CAPACITY))
        self._min_soc_pct = float(o(CONF_MIN_SOC_PCT))
        min_soc = self._min_soc_pct / 100.0 * cap
        self._max_soc_pct = float(o(CONF_MAX_SOC_PCT) or 100.0)
        max_soc = self._max_soc_pct / 100.0 * cap
        self._soc_max_cfg_kwh = max_soc
        self.cal_window = False
        # actie-niveaus schalen mee met de ingestelde vermogens
        p_chg = float(o(CONF_P_CHARGE))
        p_dis = float(o(CONF_P_DISCHARGE))
        # ingestelde ontlaadgrens; de werkelijke plangrens is het minimum van
        # deze optie en wat het apparaat zelf toelaat (_apply_device_limits)
        self._p_dis_cfg = p_dis
        self._p_dis_low_cfg = float(b.get("p_discharge_low_w", p_dis))
        self._device_dis_limit_w: float | None = None
        self.params = P.Params(
            capacity_kwh=cap, soc_min_kwh=min_soc, soc_max_kwh=max_soc,
            p_charge_max_w=p_chg, p_discharge_max_w=p_dis,
            charge_levels=tuple(p_chg * i / 4 for i in range(5)),
            discharge_levels=tuple(p_dis * i / 4 for i in range(5)),
            # BMS-knik: onder soc_knee_kwh levert het apparaat maar p_discharge_low_w
            soc_knee_kwh=float(b.get("soc_knee_kwh", 0.0)),
            p_discharge_low_w=min(float(b.get("p_discharge_low_w", p_dis)), p_dis),
            eta_nom=b["eta_nom"], p_fix_w=b["p_fix_w"],
            standby_w=b.get("standby_w", 0.0), deg_cost=cfg["deg_cost"],
            risk_k=cfg.get("risk_k", 0.0),
            risk_steps=tuple(cfg.get("risk_shape_steps", ())),
            # 0.08 (de planner-default) maakt een uur huislast (~0,25 kWh)
            # maar ~3 rastervakken; de afrondfout (±0,04 kWh) is dan groter
            # dan de nachtelijke prijsverschillen en de DP verdeelt de
            # ontlaaduren semi-willekeurig (2026-08-09: 04:00 à €0,285
            # gekozen, 23:00/06:00 à €0,32+ overgeslagen). 0,02 kost ~30 ms
            # per planrun en herstelt de juiste uurkeuze.
            soc_step_kwh=cfg.get("soc_step_kwh", 0.02),
        )
        self.pv_bias = cfg["pv_bias"]
        self.trained_at = cfg["trained_at"]

        # ---------- componenten ----------
        self.t = Telemetry(hass, self.ent_price)
        self.ev = EvMonitor(self.t, [
            (self.ent_wallbox_1, self.ent_wallbox_1_home),
            (self.ent_wallbox_2, self.ent_wallbox_2_home),
        ])
        self.load_profile = LoadProfile(
            {tuple(int(x) for x in k.split("|")): v for k, v in cfg["load_profile"].items()})
        # adaptieve laag van het profiel: geleerde slots overleven een herstart
        self._profile_store: Store = Store(hass, 1, f"{DOMAIN}.load_profile")
        self._load_hour = None            # lokaal klokuur dat nu bemeten wordt
        self._load_samples: list[float] = []
        # SoC-filter: het kale percentage jittert rond de vloer (gemeten
        # 2026-08-13: 9->5->10% in 13 min bij stilstand) en lambda rekent erop
        self._soc_hist: deque[float] = deque(maxlen=3)
        # gerealiseerde waarde: wat de accu vandaag echt kost en opbrengt
        self._realized_store: Store = Store(hass, 1, f"{DOMAIN}.realized")
        self.realized: dict = {"datum": None, "kosten": 0.0, "opbrengst": 0.0,
                               "laad_kwh": 0.0, "ontlaad_kwh": 0.0,
                               "soc_start_kwh": None, "dagen": [],
                               "voorraad_prijs": None}
        self.realized_sensor = None
        self.ent_calibration = o(CONF_ENT_CALIBRATION) or ""
        self.pv = PvCurve(self.t, self.ent_pv_now, self.ent_pv_remain,
                          self.ent_pv_tomorrow, self.pv_bias,
                          ent_hour_now=o(CONF_ENT_PV_HOUR_NOW) or "",
                          ent_hour_next=o(CONF_ENT_PV_HOUR_NEXT) or "")
        self.scenario = PriceScenario(
            wedge_saldering=cfg["wedge"],
            wedge_post=float(o(CONF_WEDGE_POST)),
        )
        self.netting = NettingMonitor(
            hass, list(o(CONF_ENT_IMPORT_TOTALS) or []),
            list(o(CONF_ENT_EXPORT_TOTALS) or []))
        self.values = PlanValues(self.params)
        self.safety = Safety(self)
        # bronsignaal eerst: de lagen hieronder lezen er allemaal uit
        self.source = SourcePower(self)
        self.track = TrackController(self)
        self.discharge_ctl = DischargeController(self)
        self.charge_ctl = ChargeController(self)
        self.export_recovery = ExportRecovery(self)
        self.assist = AssistController(self)

        # ---------- gedeelde staat ----------
        self.control_enabled = False   # master-switch (RestoreEntity zet dit terug)
        self._stopped = False          # definitief: een reload krijgt een nieuwe instantie
        self._data_blocked = False     # geen geldig plan mogelijk; ook realtime blokkeren
        self.assist_enabled = False    # dynamisch bijspringen (aparte switch)
        self.sell_enabled = False      # verkopen boven drempelprijs (aparte switch)
        self.sell_top_pct = 0          # 0 = gewoon sell_enabled; >0 = alleen top-N% prijzen
        self.assist_active: str | None = None
        self.aggressiveness = "gebalanceerd"
        self._decision = Decision(AdviceMode.INIT)
        self.plan_hours: list[dict] = []
        self.plan_slots: list[dict] = []
        self.expected_saving = 0.0
        self.inputs: dict = {}
        self.plan_error: str | None = None
        self.last_applied: str | None = None
        self.history: deque = deque(maxlen=50)
        self._had_success = False
        self._retry_cancel = None
        self._last_action: BatteryAction | None = None
        self._plan_setpoint_w = 0.0    # door het DP-plan gevraagd laadvermogen
        self._last_charge_w = 0.0      # laatst werkelijk toegepast laadvermogen
        self._last_discharge_w = 0.0   # laatst werkelijk toegepast ontlaadvermogen
        self._last_command_at = None   # tijdstip laatste fysieke commando (stale-guard)
        self._switch_debt = 0.0        # opgeteld gemist voordeel van gedempte modewissels
        self._last_mode_switch = 0.0
        self._last_load_w: float | None = None  # huisvraag vorige tick (EV-sprong-detectie)
        self.command_arbiter = CommandArbiter()
        self._tick_lock = asyncio.Lock()
        self._replan_pending = False
        self._decision_pending = False  # ruw planbesluit nog niet gestabiliseerd/uitgevoerd
        self.listeners: list = []
        self.sensors: list = []

    # ---------- compat / delegaties ----------
    @property
    def decision(self) -> Decision:
        return self._decision

    @property
    def mode(self) -> AdviceMode:
        return self._decision.mode

    def set_decision(self, decision: Decision) -> None:
        self._decision = decision

    @property
    def advies(self) -> str:
        """Bestaand UI-contract; interne logica gebruikt ``mode``."""
        return self._decision.mode.value

    @advies.setter
    def advies(self, value: AdviceMode | str) -> None:
        self._decision = replace(self._decision, mode=AdviceMode.parse(value))

    @property
    def setpoint_w(self) -> float:
        return self._decision.setpoint_w

    @setpoint_w.setter
    def setpoint_w(self, value: float) -> None:
        self._decision = replace(self._decision, setpoint_w=float(value))

    @property
    def reden(self) -> str:
        return self._decision.reason

    @reden.setter
    def reden(self, value: str) -> None:
        self._decision = replace(self._decision, reason=value)

    @property
    def volgende_actie(self) -> str | None:
        return self._decision.next_action

    @volgende_actie.setter
    def volgende_actie(self, value: str | None) -> None:
        self._decision = replace(self._decision, next_action=value)

    @property
    def last_error(self) -> str | None:
        """Het advies-sensor-attribuut 'fout' toont de ernstigste actuele fout."""
        data_error = (
            "telemetrie stil — sturing geblokkeerd tot verse accudata"
            if self.safety.telemetry_blocked
            else "plandata ontbreekt — sturing geblokkeerd" if self._data_blocked
            else None
        )
        return self.safety.watch_error or self.safety.ack_error or self.plan_error or data_error

    @property
    def watch_error(self) -> str | None:
        return self.safety.watch_error

    # adapters.py en de contract-tests spreken de coordinator aan op deze
    # namen; ze delegeren naar de componenten waar de logica nu leeft
    @property
    def _tripped(self) -> str | None:
        return self.safety.tripped

    @_tripped.setter
    def _tripped(self, value: str | None) -> None:
        self.safety.tripped = value

    def _fresh_power_w(self, entity: str, max_age_s: float | None = None) -> float | None:
        if max_age_s is None:
            return self.t.fresh_power_w(entity)
        return self.t.fresh_power_w(entity, max_age_s)

    def bat_flow_entities(self) -> tuple[str, str]:
        """(laad-, ontlaad-)telemetrie-entiteit voor de actieve adapter."""
        return self.adapter_impl.telemetry_entities()

    def write_entities(self) -> None:
        for s in self.sensors:
            s.async_write_ha_state()

    # ---------- lifecycle ----------
    async def async_start(self) -> None:
        stored = await self._profile_store.async_load()
        if stored:
            self.load_profile.restore(stored.get("learned"))
        realized = await self._realized_store.async_load()
        if realized:
            self.realized.update({k: realized[k] for k in self.realized
                                  if k in realized})
        if self.ent_soc:
            self.listeners.append(async_track_state_change_event(
                self.hass, [self.ent_soc], self._soc_changed))
        # gerealiseerde-waarde-boekhouding: lichte eigen minuutlus
        self.listeners.append(async_track_time_interval(
            self.hass, self._realized_tick, timedelta(seconds=60)))
        self.listeners.append(async_track_time_interval(
            self.hass, self._tick, timedelta(minutes=UPDATE_MINUTES)))
        # veiligheidsbewaking los van de (tragere) plan-tick: runaway- en
        # stilte-detectie mogen niet wachten op het her-plan-interval
        self.listeners.append(async_track_time_interval(
            self.hass, self._safety_tick, timedelta(seconds=WATCH_INTERVAL_S)))
        # snelle volglus: stuurwaarden bijregelen op de gemeten vraag
        self.listeners.append(async_track_time_interval(
            self.hass, self.track.tick, timedelta(seconds=TRACK_INTERVAL_S)))
        # uurgrens-replan: prijzen wisselen op de klok, het 10-min-raster niet.
        # Zodra de prijssensor een nieuwe waarde meldt direct herplannen, zodat
        # een piekontlading om 20:00 start en niet pas op de eerstvolgende tick.
        if self.ent_price:
            self.listeners.append(async_track_state_change_event(
                self.hass, [self.ent_price], self._price_changed))
        ev_entities = self.ev.entities()
        if ev_entities:
            self.listeners.append(async_track_state_change_event(
                self.hass, ev_entities, self._ev_guard))
        if self.ent_p1:
            # Bronsignaal continu bijhouden — onafhankelijk van welke laag er
            # toevallig actief is. Zonder deze listener zou de historie alleen
            # vollopen tijdens assist-ticks en had de exportrem bij een
            # plan-commando nooit genoeg samples om te kunnen blokkeren.
            self.listeners.append(async_track_state_change_event(
                self.hass, [self.ent_p1], self._sample_source))
            ent_chg, ent_dis = self.bat_flow_entities()
            assist_entities = list(dict.fromkeys(filter(None, (
                self.ent_p1, self.ent_soc, ent_chg, ent_dis,
            ))))
            self.listeners.append(async_track_state_change_event(
                self.hass, assist_entities, self.assist.check))
            # snelle volg-laag: ruimte geven zodra de meter een piek toont
            self.listeners.append(async_track_state_change_event(
                self.hass, [self.ent_p1], self.track.fast))
            if not self.caps.p1_matching:
                # vast-setpoint-adapters: één trage ontlaadregelaar (omhoog én
                # omlaag, nooit naar 0) in plaats van fast/guard/recovery
                self.listeners.append(async_track_state_change_event(
                    self.hass, [self.ent_p1], self.discharge_ctl.on_p1))
                self.listeners.append(async_track_state_change_event(
                    self.hass, [self.ent_p1], self.charge_ctl.on_p1))
            if self.caps.surplus_mode:
                # Sterke, bevestigde bronexport tijdens (ook al naar 0 W
                # teruggeregeld) ontladen mag niet tot de volgende plan-/stop-
                # timer in manual blijven hangen: promoveer naar surplusladen.
                self.listeners.append(async_track_state_change_event(
                    self.hass, [self.ent_p1], self.export_recovery.check))
        await self._tick(None)

    async def async_stop(self) -> None:
        """Unload/reload: listeners weg, retry cancelen en de accu naar rust —
        anders blijft de laatste actieve stand ongecontroleerd doorlopen."""
        was_enabled = self.control_enabled
        try:   # 3.5.16: boekhouding direct wegschrijven bij stoppen/herladen
            await self._realized_store.async_save(dict(self.realized))
        except Exception:  # noqa: BLE001 - opslaan mag het stoppen nooit blokkeren
            pass
        self._stopped = True
        self.control_enabled = False
        self.assist_active = None
        self._replan_pending = False
        self.command_arbiter.invalidate_pending()
        for remove in self.listeners:
            remove()
        self.listeners = []
        if self._retry_cancel is not None:
            self._retry_cancel()
            self._retry_cancel = None
        if was_enabled:
            try:
                await self.set_battery(
                    BatteryAction.IDLE,
                    0.0,
                    source=CommandSource.LIFECYCLE,
                )
            except Exception:  # noqa: BLE001 - unload mag nooit blokkeren
                _LOGGER.exception("Wattson: accu naar rust bij unload faalde")

    @callback
    def _sample_source(self, _event) -> None:
        self.source.sample()

    @callback
    def _price_changed(self, event) -> None:
        old = event.data.get("old_state")
        new = event.data.get("new_state")
        if old is None or new is None or old.state == new.state:
            return  # attribuut-updates en herhalingen zijn geen nieuw uur
        self.hass.async_create_task(self._tick(None))

    @callback
    def _ev_guard(self, event) -> None:
        self.ev.guard(self, event)

    async def _safety_tick(self, _now) -> None:
        await self.safety.tick()
        await self._refresh_expiring_command()

    async def _refresh_expiring_command(self) -> None:
        """Herhaal een aflopend apparaatcommando (Marstek passive cd_time).

        Loopt via de arbiter en dezelfde stuurpoort als elk ander commando:
        na een stop, trip of blokkade wordt niets herhaald en verloopt het
        commando op het apparaat vanzelf — de accu wordt dan weer autonoom.
        """
        if self._stopped or not self.control_enabled or self._last_action is None:
            return
        needs_refresh = getattr(self.adapter_impl, "needs_refresh", None)
        if needs_refresh is None or not needs_refresh():
            return
        action = BatteryAction.parse(self._last_action)
        power = self._last_charge_w if action.is_charge else self._last_discharge_w
        command = self.command_arbiter.command(
            action, power, p1_cap=False, source=CommandSource.LIFECYCLE)
        result = await self.command_arbiter.execute(
            command, self._apply_command, allowed=self._command_allowed)
        if not result.skipped:
            _LOGGER.debug("Wattson: aflopend %s-commando ververst (%.0f W)",
                          action.value, result.applied_w)

    # ---------- kern ----------
    async def _tick(self, _now) -> None:
        """Serialiseer replans; een trigger tijdens een run vraagt één rerun."""
        if self._stopped:
            return
        if self._tick_lock.locked():
            self._replan_pending = True
            return
        async with self._tick_lock:
            while not self._stopped:
                self._replan_pending = False
                await self._tick_once()
                if not self._replan_pending:
                    break

    async def _tick_once(self) -> None:
        prev = (self.advies, self.last_applied)
        try:
            await self.safety.watchdog()
            await self.safety.stale_guard()
            if self._stopped:
                return
            await self._apply_soc_ceiling()
            self._apply_device_limits()
            await self._plan_and_apply()
            self.plan_error = None
        except Exception as err:  # noqa: BLE001 - watchdog: nooit crashen, wel loggen
            self.plan_error = str(err)
            _LOGGER.exception("Wattson-tick faalde")
            if self.control_enabled:
                self.command_arbiter.invalidate_pending()
                await self.set_battery(
                    BatteryAction.IDLE, 0.0, source=CommandSource.SAFETY)
        if self._stopped:
            return
        await self.safety.stale_guard()
        # zolang er nog geen geslaagd plan is (bronnen traag na herstart):
        # niet 5 minuten wachten maar elke 45 s opnieuw proberen
        if self.mode is AdviceMode.NO_DATA and not self._had_success:
            if self._retry_cancel is None:
                self._retry_cancel = async_call_later(self.hass, 45, self._retry)
        elif self.mode is not AdviceMode.NO_DATA:
            self._had_success = True
        self.log_decision(prev)
        self.write_entities()

    async def _retry(self, _now) -> None:
        self._retry_cancel = None
        await self._tick(None)

    async def emergency_stop(self, richting: str | None) -> None:
        """Veilige stop, adapter-onafhankelijk.

        Altijd eerst 'rust' via de adapter (dat commando bestaat op elk merk);
        daarna mag de adapter extra maatregelen nemen (bv. apparaat-limieten
        van de foute richting dichtzetten als hij die heeft).
        """
        if self._stopped:
            return
        self.command_arbiter.invalidate_pending()
        try:
            await self.set_battery(
                BatteryAction.IDLE, 0.0, source=CommandSource.SAFETY)
        except Exception:  # noqa: BLE001 - noodstop mag nooit zelf crashen
            _LOGGER.exception("Wattson: noodstop via adapter faalde")
        try:
            command = self.command_arbiter.command(
                BatteryAction.IDLE,
                0.0,
                p1_cap=False,
                source=CommandSource.SAFETY,
            )

            async def apply_emergency(_command: BatteryCommand) -> float:
                await self.adapter_impl.emergency_stop(richting)
                return 0.0

            await self.command_arbiter.execute(
                command, apply_emergency, allowed=self._command_allowed)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Wattson: adapter-noodstopmaatregelen faalden")

    def log_decision(self, prev) -> None:
        """Historie bijhouden en logbook-regel schrijven bij een wijziging.

        Alleen échte modus-wissels tellen: vermogens-bijstellingen binnen
        dezelfde modus (volglus-stapjes elke ~30 s) zouden de 50-regel-
        historie volspammen en de werkelijke beslissingen eruit drukken."""
        now = dt_util.now().strftime("%Y-%m-%d %H:%M")

        def key(state):
            advies, applied = state
            return (advies, (applied or "").split(" (")[0])

        if key((self.advies, self.last_applied)) == key(prev):
            return
        self.history.appendleft({
            "tijd": now,
            "advies": self.advies,
            "setpoint_w": self.setpoint_w,
            "gestuurd": self.last_applied if self.control_enabled else "schaduw",
            "reden": self.reden,
        })
        try:
            self.hass.bus.async_fire("logbook_entry", {
                "name": "Wattson",
                "message": f"{self.advies} ({self.setpoint_w:+.0f} W) — {self.reden}"
                           + ("" if self.control_enabled else " [schaduw]"),
                "entity_id": "sensor.wattson_advies",
                "domain": "wattson_ems",
            })
        except Exception:  # noqa: BLE001 - logbook is nice-to-have
            pass

    async def _plan_and_apply(self) -> None:
        if self._stopped:
            return
        generation = self.command_arbiter.generation
        previous = self.decision
        assist_reason = self.reden if self.assist_active else None
        context = await self._build_plan_context()
        if self._stopped or generation != self.command_arbiter.generation:
            return
        if context is None:
            self._data_blocked = True
            self.assist_active = None
            self.set_decision(Decision(
                AdviceMode.NO_DATA, reason="plandata ontbreekt — sturing geblokkeerd"))
            if self.control_enabled:
                await self.emergency_stop(None)
            return

        # de DP kost bij kwartierstappen ~0,7 s: buiten de event loop draaien
        evaluation = await self.hass.async_add_executor_job(
            PS.evaluate,
            context.steps,
            context.soc_kwh,
            self.params,
            context.terminal_value,
        )
        if self._stopped or generation != self.command_arbiter.generation:
            return
        self._update_plan_outputs(context, evaluation)
        # Het ruwe DP-besluit staat hieronder al in self.mode terwijl de
        # wisseldemping (extra DP-run in de executor) het nog kan terugdraaien
        # en de accu nog de vorige stand uitvoert. Watchdog en bijspringen
        # mogen op dat tussenbesluit niet oordelen (17-09: 'rust' zichtbaar
        # tijdens 'houdt laden vast' -> watchdog-trip -> 22 s off + relaisklik
        # op elke prijsgrens).
        self._decision_pending = True
        try:
            sp0 = evaluation.setpoints[0]
            if (sp0 < 0.0
                    and (context.soc_pct <= self._min_soc_pct + SOC_EDGE_PCT
                         or self.floor_capped_discharge_w(abs(sp0)) < self.caps.min_setpoint_w)):
                sp0 = 0.0
            self.set_decision(PS.decision_from_plan(
                sp0,
                context.steps[0],
                context.wedge,
                self.values.lam_now(context.soc_kwh),
                self.plan_slots,
            ))
            await self._stabilize_decision(previous, context, evaluation)
            if self._stopped or generation != self.command_arbiter.generation:
                return
            self._data_blocked = False
            self._guard_suspect_ev(context)
            await self._apply_decision(context, assist_reason)
        finally:
            self._decision_pending = False

    async def _build_plan_context(self) -> PS.PlanningContext | None:
        """Lees één consistente snapshot en bouw de DP-stappen."""
        prices = self.t.price_forecast()
        soc_pct = self.soc_pct()
        if not prices or soc_pct is None:
            return None
        soc = soc_pct / 100.0 * self.params.capacity_kwh
        hours = [dt for dt, _ in prices]
        dts = PS.slot_hours(prices)
        pv = self.pv.curve(hours, dts)
        today = dt_util.now().date()
        # jaarsaldering-positie verversen (throttled): raakt de netto-
        # importruimte op, dan schuift de wedge richting post-saldering
        await self.netting.refresh()
        self.scenario.netting_headroom_kwh = self.netting.headroom_kwh
        excl_map = self.t.price_excl_tax_map()
        excl0 = excl_map.get(hours[0]) if hours else None
        post_ov = max(prices[0][1] - excl0, 0.0) if excl0 is not None else None
        wedge = self.scenario.wedge(today, post_ov)
        ev_now = self.ev.charging()
        # v1.9: de harde EV-blokkade in de planner (hour_result: p=0) geldt
        # alleen nog als de wallbox-telemetrie NIET vers is — dan kan load_w
        # vervuild zijn met autovermogen en zou de net_home-cap de auto voeden.
        # Met verse wallbox-meting is load_w betrouwbaar EV-gecorrigeerd en mag
        # het plan het huisdeel bedienen (de apply-laag begrenst de
        # output-limiet daarbovenop nogmaals op huislast).
        wb_fresh_w = self.ev.max_w(180)
        ev_blind = ev_now and wb_fresh_w <= EV_THRESHOLD_KW * 1000.0

        steps = []
        p1_now = None
        b_chg_now = 0.0
        b_dis_now = 0.0
        for k, (dt, price) in enumerate(prices):
            load = self.load_profile.expected_w(dt)
            if k == 0:
                p1 = self.t.power_w(self.ent_p1)
                p1_now = p1
                # De twee bronnen kunnen twee laders zijn, maar ook wallbox +
                # voertuigtelemetrie van dezelfde sessie; max voorkomt dubbel tellen.
                wb_w = self.ev.max_w()
                if p1 is not None:
                    # actuele huisvraag excl. EV én excl. het eigen accuvermogen
                    # (anders ziet de planner zijn eigen laden als huislast)
                    ent_chg, ent_dis = self.bat_flow_entities()
                    b_chg = self.t.fresh_power_w(ent_chg, 120)
                    b_dis = self.t.fresh_power_w(ent_dis, 120)
                    # Zonder meettelemetrie kan een exact vast commando alsnog
                    # worden teruggenomen. Native P1-matching gebruikt een
                    # variabel vermogen; daarvoor is geen commando-fallback
                    # mogelijk en blijft verse telemetrie vereist.
                    # write-on-change: een constante meting is 'oud' voor
                    # fresh_power_w maar wel geldig als de bron nog leeft
                    # (06-09: eerste tick na herstart zag P1 ~0 door de nog
                    # leverende accu, telemetrie 'oud' -> fallback 0 -> huislast
                    # 0 -> rust tot het volgende uur)
                    if b_chg is None:
                        b_chg = self.t.live_power_w(ent_chg, 180)
                    if b_dis is None:
                        b_dis = self.t.live_power_w(ent_dis, 180)
                    if b_chg is None:
                        b_chg = self.battery_flow_w()[0] if self._last_action == "laden" else 0.0
                    if b_dis is None:
                        fixed_dis = self._last_action == "verkopen" or not self.caps.p1_matching
                        b_dis = self.battery_flow_w()[1] if fixed_dis else 0.0
                    b_chg_now = b_chg
                    b_dis_now = b_dis
                    # Nooit op één P1-sample plannen: de meter levert losse
                    # uitschieters (06-09 02:00: één sample -1117 W bij ~280 W
                    # huislast -> huislast 0 -> rust -> relaisklik + uur
                    # netstroom). SourcePower.typical() = mediaan van de
                    # accu-gecorrigeerde netflow over het confirmvenster.
                    p1_typ = self.source.typical()
                    bron = (p1_typ if p1_typ is not None
                            else A.p1_without_battery(
                                p1, charge_w=b_chg, discharge_w=b_dis))
                    # P1 heeft de PV al verrekend; de huislast is dus netto +
                    # GEMETEN opbrengst. Zonder meting telde hier de
                    # forecast-PV mee: na zonsondergang (omvormer
                    # unavailable) een verouderde uurwaarde van 2202 W,
                    # waardoor slot 17|0 2022 W leerde bij 1052 W gemeten
                    # (02..09-11-2026).
                    netto = bron - wb_w
                    pv_meting = (self.t.power_w(self.ent_pv_now)
                                 if self.ent_pv_now else None)
                    pv_bekend = True
                    if not self.ent_pv_now:
                        # geen PV-sensor geconfigureerd: de forecast is de
                        # enige bron
                        pv0 = pv.get(dt, 0.0)
                    elif pv_meting is not None:
                        pv0 = pv_meting
                    elif self.pv.is_dark(dt_util.now()):
                        # zon onder: de omvormer slaapt, geen meting = 0 W
                        pv0 = 0.0
                    else:
                        # meting weg bij daglicht: de opbrengst is onbekend.
                        # Alleen het netto is zeker — dat blijft kloppen in
                        # de stap, maar het is geen lastwaarneming.
                        pv0 = max(-netto, 0.0)
                        pv_bekend = False
                    load = max(netto + pv0, 0.0)
                    pv[dt] = pv0
                    # adaptief profiel: dit is een échte waarneming van de
                    # EV/accu-gecorrigeerde huislast. Alleen leren van verse
                    # metingen, niet terwijl de EV-telemetrie blind is (dan
                    # zit er autovermogen in de last) en niet zonder bekende
                    # PV-opbrengst.
                    # Niet in de eerste LOAD_WARMUP_S na een start: de
                    # eerste tick na de herstart van 10-11 09:42 zag 0 W
                    # huislast (P1 4 W, PV 273 W) en de tick erna 262 W;
                    # oorzaak niet vastgesteld, dus die tick niet leren.
                    if (not ev_blind and pv_bekend
                            and time.monotonic() - self._started_mono >= LOAD_WARMUP_S
                            and self.t.fresh_power_w(self.ent_p1, 180)
                            is not None):
                        self._note_load_sample(dt_util.utcnow(), load)
            step_day = dt_util.as_local(dt).date()
            steps.append(P.Step(
                price_imp=price,
                price_exp=self.scenario.export_price(price, step_day, excl_map.get(dt)),
                load_w=load,
                pv_w=pv.get(dt, 0.0),
                ev_charging=ev_blind if k == 0 else False,
                sell_ok=self.sell_enabled,
                dt_h=dts[k],
            ))

        # zelfvoorzienend-profiel: overschrijf sell_ok naar alleen de
        # duurste N% van de zichtbare horizon (dynamische drempel)
        if self.sell_enabled and self.sell_top_pct > 0:
            all_prices = sorted((s.price_imp for s in steps), reverse=True)
            cutoff_idx = max(0, len(all_prices) * self.sell_top_pct // 100)
            threshold = all_prices[cutoff_idx]
            for s in steps:
                s.sell_ok = s.price_imp >= threshold

        tv = P.terminal_value_from_prices(
            [step.price_imp for step in steps], self.params)
        return PS.PlanningContext(
            prices=prices,
            steps=steps,
            soc_kwh=soc,
            soc_pct=soc_pct,
            pv_w=pv,
            today=today,
            wedge=wedge,
            ev_now=ev_now,
            terminal_value=tv,
            p1_now_w=p1_now,
            battery_charge_w=b_chg_now,
            battery_discharge_w=b_dis_now,
        )

    def _update_plan_outputs(
        self,
        context: PS.PlanningContext,
        evaluation: PS.PlanEvaluation,
    ) -> None:
        """Publiceer rekenuitkomsten; verandert nog geen fysieke sturing."""
        steps = context.steps
        self.inputs = {
            "soc_kwh": round(context.soc_kwh, 2),
            "soc_pct": round(context.soc_pct, 1),
            "prijs_nu": round(steps[0].price_imp, 4),
            "p1_nu_w": (None if context.p1_now_w is None
                         else round(context.p1_now_w)),
            "huislast_nu_w": round(steps[0].load_w),
            "pv_nu_w": round(steps[0].pv_w),
            "accu_laden_w": round(context.battery_charge_w),
            "accu_ontladen_w": round(context.battery_discharge_w),
            "ontlaad_max_w": round(self.params.p_discharge_max_w),
            "netbegrenzing_w": self.grid_cap_w,
            "pv_rest_vandaag_kwh": round(self.pv.remain_kwh(), 1),
            "pv_morgen_kwh": round(self.pv.tomorrow_kwh(), 1),
            "ev_laadt": context.ev_now,
            "horizon_uren": round(sum(s.dt_h for s in steps), 1),
            "eindwaarde_restlading": round(context.terminal_value, 3),
            "verkopen_actief": self.sell_enabled,
            "voorkeur_zelfvoorziening_eur_kwh": self.params.alpha,
            "scenario": self.scenario.label(context.today),
            "profiel": (f"adaptief: {len(self.load_profile.learned)}/48 slots "
                        f"geleerd (baseline {self.trained_at})"),
            **self._calibration_note(),
            "wedge_effectief": round(context.wedge, 3),
        }
        if self.netting.configured and self.netting.headroom_kwh is not None:
            self.inputs["salderingsruimte_kwh"] = round(self.netting.headroom_kwh)
        warning = self.scenario.transition_warning(context.today)
        if warning:
            self.inputs["scenario_waarschuwing"] = warning
        self.values.compute(
            steps,
            evaluation.setpoints,
            context.soc_kwh,
            context.terminal_value,
            evaluation.lambda_table,
        )
        self.inputs.update(self.values.as_inputs(context.soc_kwh))
        self.expected_saving = evaluation.expected_saving
        self.plan_hours = PS.plan_hours(
            context.prices,
            steps,
            evaluation.setpoints,
            context.soc_kwh,
            self.params,
            lambda when: dt_util.as_local(when).strftime("%H:%M"),
        )
        self.plan_slots = PS.plan_slots(
            context.prices,
            steps,
            evaluation.setpoints,
            context.soc_kwh,
            self.params,
            lambda when: dt_util.as_local(when).strftime("%H:%M"),
        )

    async def _stabilize_decision(
        self,
        previous: Decision,
        context: PS.PlanningContext,
        evaluation: PS.PlanEvaluation,
    ) -> None:
        """Pas economische wisseldemping toe op een vers DP-besluit."""
        # wissel-demping: een marginale modewissel gaat pas door als het
        # cumulatieve voordeel de drempel overschrijdt. Het voordeel wordt
        # exact bepaald met een extra DP-run waarin het eerste uur wordt
        # vastgezet op de huidige stand; zo stopt het pendelen rond
        # break-even zonder echte marge weg te geven. verkopen telt mee:
        # het is een gewone DP-uitkomst en pendelt anders net zo hard.
        steps = context.steps
        stickable = {
            AdviceMode.IDLE,
            AdviceMode.CHARGE,
            AdviceMode.DISCHARGE,
            AdviceMode.SELL,
        }
        if (previous.mode in stickable and self.mode in stickable
                and self.mode is not previous.mode
                and not context.ev_now and len(steps) > 1):
            forced = 0.0 if previous.mode is AdviceMode.IDLE else previous.setpoint_w
            # Bij kwartierprijzen (dt_h < 1.0) vanuit rust zou het vastzetten van
            # slechts één kwartier (steps[0]) de DP in staat stellen dezelfde
            # laad-/ontlaadactie 15 min op te schuiven naar een volgend dal-kwartier
            # tegen €0,001-€0,004 verschil, waardoor laden het hele dal lang wordt
            # uitgesteld (07-11: 09:45 -> 13:30 overgeslagen). Een wissel vanuit
            # rust bespaart alleen een relaisklik als het hele geplande fase-blok
            # vóór de eerste tegenovergestelde actie in rust blijft.
            n_freeze = 1
            if (previous.mode is AdviceMode.IDLE
                    and steps[0].dt_h < 1.0
                    and evaluation.setpoints
                    and abs(evaluation.setpoints[0]) > 50.0):
                sign0 = 1.0 if evaluation.setpoints[0] > 0 else -1.0
                opp_idx = next(
                    (i for i in range(1, len(evaluation.setpoints))
                     if evaluation.setpoints[i] * sign0 < -50.0),
                    None,
                )
                last_same = max(
                    (i for i in range(0, opp_idx or len(evaluation.setpoints))
                     if evaluation.setpoints[i] * sign0 > 50.0),
                    default=0,
                )
                target_end = opp_idx if opp_idx is not None else (last_same + 1)
                n_freeze = max(1, min(target_end, len(steps) - 1))
            c0 = 0.0
            soc1 = context.soc_kwh
            for k_f in range(n_freeze):
                step_c, soc1, _, _ = P.hour_result(
                    steps[k_f], forced, soc1, self.params)
                c0 += step_c
            _, rest = await self.hass.async_add_executor_job(
                P.plan, steps[n_freeze:], soc1, self.params, context.terminal_value)
            voordeel = max((c0 + rest) - evaluation.cost, 0.0)
            # Een oude laad/ontlaadstand die door SoC-, PV- of lastgrenzen
            # fysiek niets meer kan doen, mag nooit door de euro-demping blijven
            # hangen. Rust (of de nieuwe uitvoerbare richting) volgt direct.
            soc_pct = getattr(context, "soc_pct", None)
            at_floor_edge = (
                previous.mode in (AdviceMode.DISCHARGE, AdviceMode.SELL)
                and (
                    (soc_pct is not None and soc_pct <= self._min_soc_pct + SOC_EDGE_PCT)
                    or self.floor_capped_discharge_w(abs(forced)) < self.caps.min_setpoint_w
                )
            )
            at_ceil_edge = (
                previous.mode is AdviceMode.CHARGE
                and soc_pct is not None
                and soc_pct >= self._effective_max_soc_pct() - SOC_EDGE_PCT
            )
            stale_active_mode = (
                previous.mode is not AdviceMode.IDLE
                and (
                    not P.action_is_effective(
                        steps[0], forced, context.soc_kwh, self.params)
                    or at_floor_edge
                    or at_ceil_edge
                )
            )
            if stale_active_mode:
                self._switch_debt = 0.0
                self._last_mode_switch = time.monotonic()
            else:
                self._switch_debt += voordeel
            dwelling = time.monotonic() - self._last_mode_switch < PLAN_MIN_DWELL_S
            # overbrugging van een korte pauze: zelfde actie hervat binnen
            # BRIDGE_GAP_H uur tegen (vrijwel) dezelfde prijs -> doorgaan
            bridge = None
            if (not stale_active_mode and self.mode is AdviceMode.IDLE
                    and previous.mode in (AdviceMode.CHARGE, AdviceMode.DISCHARGE)):
                sign = 1.0 if previous.mode is AdviceMode.CHARGE else -1.0
                elapsed_h = 0.0
                for k in range(1, len(evaluation.setpoints)):
                    elapsed_h += steps[k - 1].dt_h
                    if elapsed_h > BRIDGE_GAP_H + 1e-9:
                        break
                    sp_k = evaluation.setpoints[k]
                    if sp_k * sign > 50.0 and abs(steps[k].price_imp - steps[0].price_imp) <= BRIDGE_MAX_DPRICE:
                        bridge = (k, sp_k)
                        break
            _LOGGER.info(
                "Wattson wisseldemping: %s -> %s | voordeel €%.4f/tick, schuld €%.4f, dwell %s, overbrugging %s",
                previous.mode.value, self.mode.value, voordeel, self._switch_debt, dwelling, bridge)
            if stale_active_mode:
                pass
            elif bridge is not None:
                k, sp_k = bridge
                hold_w = max(abs(previous.setpoint_w), abs(sp_k)) if previous.mode is AdviceMode.CHARGE else previous.setpoint_w
                self._switch_debt = 0.0
                self.set_decision(replace(
                    self.decision,
                    mode=previous.mode,
                    setpoint_w=(abs(hold_w) if previous.mode is AdviceMode.CHARGE else -abs(hold_w)),
                    reason=(f"houdt {previous.mode.value} vast — hervat toch om "
                            f"{self.plan_slots[k]['tijd']} "
                            f"(€{steps[k].price_imp:.3f} vs nu €{steps[0].price_imp:.3f}); "
                            "pauze zou alleen een relaisklik kosten"),
                ))
            elif self._switch_debt < SWITCH_DEADBAND_EUR:
                self.set_decision(replace(
                    self.decision,
                    mode=previous.mode,
                    setpoint_w=(0.0 if previous.mode is AdviceMode.IDLE
                                else previous.setpoint_w),
                    reason=(f"houdt {previous.mode.value} vast — wissel naar "
                            f"{self.mode.value} levert cumulatief "
                            f"€{self._switch_debt:.3f} op "
                            f"(drempel €{SWITCH_DEADBAND_EUR:.2f})"),
                ))
            elif dwelling and voordeel < DWELL_OVERRIDE_EUR:
                # vlakke prijzen laten de DP elke tick van gedachten wisselen;
                # net gewisseld + klein voordeel per tick = relais met rust
                # laten. Een echte piek (voordeel >= override) gaat wél door.
                self.set_decision(replace(
                    self.decision,
                    mode=previous.mode,
                    setpoint_w=(0.0 if previous.mode is AdviceMode.IDLE
                                else previous.setpoint_w),
                    reason=(f"houdt {previous.mode.value} vast — wisselde "
                            f"<{PLAN_MIN_DWELL_S // 60} min geleden en "
                            f"€{voordeel:.3f}/tick blijft onder de "
                            f"override €{DWELL_OVERRIDE_EUR:.2f}"),
                ))
            else:
                self._switch_debt = 0.0
                self._last_mode_switch = time.monotonic()
        else:
            # In rust blijven voor één tussenkwartier terwijl binnen BRIDGE_GAP_H
            # weer een actie gepland staat mag opgebouwde wisselschuld niet wissen.
            keep_debt = False
            if (previous.mode is AdviceMode.IDLE
                    and self.mode is AdviceMode.IDLE
                    and evaluation.setpoints):
                elapsed_h = 0.0
                for k in range(1, len(evaluation.setpoints)):
                    elapsed_h += steps[k - 1].dt_h
                    if elapsed_h > BRIDGE_GAP_H + 1e-9:
                        break
                    if abs(evaluation.setpoints[k]) > 50.0:
                        keep_debt = True
                        break
            if not keep_debt:
                self._switch_debt = 0.0

    def _guard_suspect_ev(self, context: PS.PlanningContext) -> None:
        """Parkeer één tick bij een onbevestigde, EV-achtige lastsprong."""
        # verdachte lastsprong: huisvraag springt hard omhoog zonder dat een
        # wallbox het bevestigt -> mogelijk een EV-start met achterlopende
        # vermogenstelemetrie; één tick niet ontladen tot er duidelijkheid is
        vorige_last = self._last_load_w
        load_w = context.steps[0].load_w
        self._last_load_w = load_w
        if (self.mode in (AdviceMode.DISCHARGE, AdviceMode.SELL)
                and not context.ev_now
                and vorige_last is not None
                and load_w - vorige_last > EV_SUSPECT_JUMP_W):
            self.set_decision(Decision(
                AdviceMode.EV_CHECK,
                reason=f"lastsprong +{load_w - vorige_last:.0f} W zonder "
                "wallbox-bevestiging — één tick wachten op EV-telemetrie",
            ))

    async def _apply_decision(
        self,
        context: PS.PlanningContext,
        assist_reason: str | None,
    ) -> None:
        """Voer één gestabiliseerd besluit uit via de command-arbiter."""
        if (self._stopped or not self.control_enabled or self._data_blocked
                or self.safety.tripped or self.safety.telemetry_blocked):
            return
        if self.ent_zd_hems:
            hems = self.hass.states.get(self.ent_zd_hems)
            if hems is not None and hems.state == "on":
                # de eigen AI-modus is nog de baas: niet dubbel sturen
                self.last_applied = "geblokkeerd: accu-AI (HEMS) staat nog aan"
                return
        self.ev.house_share_active = False
        self._plan_setpoint_w = (abs(self.setpoint_w)
                                 if self.mode is AdviceMode.CHARGE else 0.0)
        if self.mode is AdviceMode.CHARGE:
            self.assist_active = None
            plan_w = self._plan_setpoint_w
            # is er nú meer PV-overschot dan het geplande laadvermogen, gebruik
            # dan native surplus-matching: die pakt het hele overschot i.p.v.
            # een vast setpoint dat de rest laat wegexporteren. Demotie terug
            # naar vast netladen alleen op aangehouden bewijs over een heel
            # venster (track.surplus_carried) — anti-flapping bij wolkgaten.
            first_step = context.steps[0]
            surplus_w = max(first_step.pv_w - first_step.load_w, 0.0)
            blijf_overschot = (self._last_action == "laden_overschot"
                               and self.track.surplus_carried(plan_w))
            if self.caps.surplus_mode and (
                    surplus_w >= plan_w or blijf_overschot):
                await self.set_battery(
                    BatteryAction.SURPLUS_CHARGE, plan_w)
            elif (not self.caps.p1_matching and self._last_action == "laden"
                    and self._last_charge_w >= plan_w):
                # al aan het laden op een vaste adapter: de laadregelaar volgt
                # het overschot boven het plan; niet elke tick terugzetten
                # (ongewijzigde waarde = geen write)
                await self.set_battery(BatteryAction.CHARGE, self._last_charge_w)
            else:
                await self.set_battery(
                    BatteryAction.CHARGE, plan_w)
        elif self.mode is AdviceMode.SELL and not context.ev_now:
            self.assist_active = None
            await self.set_battery(BatteryAction.SELL, abs(self.setpoint_w))
        elif self.mode is AdviceMode.DISCHARGE and not context.ev_now:
            self.assist_active = None
            if (not self.caps.p1_matching and self._last_action == "ontladen"
                    and self._last_discharge_w > 0):
                # al aan het ontladen op een vaste adapter: de ontlaadregelaar
                # volgt de gemeten huislast; het plan-setpoint is een
                # verwachting en mag dat niet elke tick overschrijven
                # (ongewijzigde waarde = geen write, geen herstart)
                await self.set_battery(
                    BatteryAction.DISCHARGE, self._last_discharge_w, p1_cap=False)
            else:
                await self.set_battery(BatteryAction.DISCHARGE, abs(self.setpoint_w))
        elif self.mode is AdviceMode.DISCHARGE and context.ev_now:
            # v1.9: EV laadt — de accu dekt alléén het huisdeel. De wallbox
            # meet zijn eigen vermogen, dus de EV-gecorrigeerde huislast
            # (steps[0].load_w) is betrouwbaar. Een vast manual-setpoint op
            # die huislast levert precies dat deel zonder de auto mee te
            # voeden. Voorwaarde: verse wallbox-telemetrie — anders het oude
            # veilige gedrag (rust).
            # advies 'ontladen' tijdens EV kan alleen met verse wallbox-
            # telemetrie ontstaan (anders zet ev_blind de planner op rust),
            # dus load_w is hier betrouwbaar EV-gecorrigeerd
            self.assist_active = None
            huis_w = min(
                max(context.steps[0].load_w, 0.0),
                self.params.p_discharge_max_w,
            )
            if huis_w >= EV_HOUSE_MIN_W:
                # BEWUST het "verkopen"-pad: dat omzeilt de normale P1-cap,
                # zodat exact de EV-gecorrigeerde huislast als vast vermogen
                # wordt gezet. Hertaxatie volgt iedere plantick.
                applied = await self.set_battery(BatteryAction.SELL, huis_w)
                if applied is None:
                    return
                self.ev.house_share_active = True
                self.set_decision(replace(
                    self.decision,
                    setpoint_w=-round(huis_w),
                    reason=(f"EV laadt — accu dekt alleen het huisdeel "
                            f"({huis_w:.0f} W, vast)"),
                ))
            else:
                await self.set_battery(BatteryAction.IDLE, 0.0)
                self.set_decision(Decision(
                    AdviceMode.IDLE,
                    reason=f"EV laadt — huislast te klein ({huis_w:.0f} W), accu rust",
                ))
        elif self.assist_active:
            # Het uurplan adviseert rust, maar de realtime-laag loopt nog. Houd
            # advies/setpoint daarmee in lijn: anders kan de volgende watchdog
            # de door Wattson zelf gestuurde activiteit als runaway beoordelen.
            if self.assist_active == "laden":
                mode = AdviceMode.ASSIST_CHARGE
                setpoint = round(self._last_charge_w)
            else:
                mode = AdviceMode.ASSIST_DISCHARGE
                setpoint = -round(self._last_discharge_w)
            self.set_decision(Decision(
                mode,
                setpoint,
                assist_reason or self.reden,
            ))
        else:
            await self.set_battery(BatteryAction.IDLE, 0.0)

    async def set_battery(
        self,
        action: BatteryAction | str,
        power_w: float,
        *,
        p1_cap: bool = True,
        source: CommandSource = CommandSource.PLANNER,
    ) -> float | None:
        """Stuur de accu via de adapter (laden/ontladen/verkopen/rust).

        p1_cap=False slaat de momentane P1-begrenzing over — voor de
        discharge-guard, die zelf al een lager (delta-gebaseerd) vermogen
        heeft berekend en niet nogmaals gecapt moet worden.
        """
        action = BatteryAction.parse(action)
        if action is BatteryAction.SURPLUS_CHARGE and not self.caps.surplus_mode:
            action = BatteryAction.CHARGE
        command = self.command_arbiter.command(
            action, power_w, p1_cap=p1_cap, source=source)
        result = await self.command_arbiter.execute(
            command, self._apply_command, allowed=self._command_allowed)
        if result.skipped:
            _LOGGER.debug(
                "Wattson: geblokkeerd of verouderd %s-commando overgeslagen (%s)",
                action.value, source.value,
            )
            return None
        applied = result.applied_w
        # eigen stop geregistreerd: het apparaat loopt (cloud-latentie) nog even
        # uit in de oude richting — de watchdog mag dat geen runaway noemen
        if action is BatteryAction.IDLE and self._last_action is not None:
            previous_action = BatteryAction.parse(self._last_action)
            self.safety.note_own_stop(
                "laden" if previous_action.is_charge else "ontladen")
        self._last_action = action
        self._last_command_at = dt_util.utcnow()
        self._last_charge_w = applied if action.is_charge else 0.0
        self._last_discharge_w = applied if action.is_discharge else 0.0
        self.export_recovery.note_action(action.value)
        self.track.note_applied(action.value, applied)
        self.discharge_ctl.note_applied(action.value, applied)
        self.charge_ctl.note_applied(action.value, applied)
        return applied

    @callback
    def _soc_changed(self, event) -> None:
        new = event.data.get("new_state")
        if new is None:
            return
        try:
            self._soc_hist.append(float(new.state))
        except (ValueError, TypeError):
            pass

    def soc_pct(self) -> float | None:
        """SoC-percentage voor waardering: mediaan van de laatste metingen.

        De kale sensor dithert ±5% rond de vloer terwijl de accu stilstaat;
        lambda en de vloer/plafond-prijzen rekenen hierop, dus die jitter werd
        rechtstreeks waarde-ruis. Mediaan-van-3 laat echte laad/ontlaad-trends
        (1%/~2 min bij vol vermogen) vrijwel ongemoeid en dooft de dither.
        """
        cur = self.t.f(self.ent_soc)
        if cur is None:
            return None
        vals = list(self._soc_hist) + [cur]
        return statistics.median(vals)

    def battery_flow_w(self) -> tuple[float, float]:
        """(laad-, ontlaadvermogen) van de eigen accu zoals de huislast-
        correctie het moet aannemen.

        Vlak na een commando loopt de telemetrie 20-30 s achter: dan geldt het
        ongunstigste geval max(commando, meting). Daarna is de meting leidend
        zodra het apparaat aantoonbaar leeft, ook als de waarde al uren
        constant is (Zendure schrijft alleen bij wijziging). Een accu op de
        SoC-vloer (of het plafond) levert in die richting niets, wat het
        commando ook zegt.

        09-10: een ontlaadcommando van 2400 W bleef na het leeglopen (10 %,
        gemeten 0 W sinds 08:07) als accuvermogen in de huislast staan. Het
        huis 'vroeg' daardoor 2,6-3,7 kW, elk kwartier volgde 'duur kwartier
        -> ontladen', en het geplande laden van 13-17 u kwam nooit door de
        wisseldemping.
        """
        ent_chg, ent_dis = self.bat_flow_entities()
        cmd_chg = max(self._last_charge_w, 0.0)
        cmd_dis = max(self._last_discharge_w, 0.0)
        soc = self.soc_pct()
        if soc is not None:
            if soc <= self._min_soc_pct + SOC_EDGE_PCT:
                cmd_dis = 0.0
            if soc >= self._effective_max_soc_pct() - SOC_EDGE_PCT:
                cmd_chg = 0.0
        settled = (self._last_command_at is None
                   or (dt_util.utcnow() - self._last_command_at).total_seconds()
                   > BAT_TELEMETRY_LAG_S)

        def pick(cmd: float, ent: str) -> float:
            measured = self.t.power_w(ent) if ent else None
            if measured is None:
                return cmd
            if not cmd or not settled:
                return max(cmd, measured, 0.0)
            if (self.t.live_power_w(ent, WATCH_FRESH_S) is not None
                    or self.t.device_alive(ent, WATCH_FRESH_S) is True):
                return max(measured, 0.0)
            return max(cmd, measured, 0.0)

        return pick(cmd_chg, ent_chg), pick(cmd_dis, ent_dis)

    def _soc_kwh_now(self) -> float | None:
        pct = self.soc_pct()
        return None if pct is None else pct / 100.0 * self.params.capacity_kwh

    def realized_stock_eur(self) -> float:
        """Voorraadmutatie (2026-10-15): lading die vandaag in de accu bijkwam
        of eruit ging telt mee, gewaardeerd tegen de gemiddelde laadprijs van
        vandaag (anders de actuele prijs) x ontlaadrendement. Zonder deze term
        boekte een dag die laadt voor morgen een schijnverlies (7 okt: -0,85)."""
        r = self.realized
        start, now = r.get("soc_start_kwh"), self._soc_kwh_now()
        if start is None or now is None:
            return 0.0
        return (now - start) * self._stock_price() * self.params.eta_nom

    def _stock_price(self) -> float:
        """Inkoopprijs (EUR/kWh) van de stroom die nu in de accu zit (3.5.16).

        Voorheen: de laadprijs van vandaag, en op een dag zonder laden de prijs
        van het moment. Daardoor ging dezelfde kWh er tegen een andere prijs uit
        dan hij erin kwam (18/19 nov: +0,95 en -1,39). Nu een lopend gewogen
        gemiddelde over de dagen heen, bijgewerkt bij elke geladen kWh."""
        r = self.realized
        p = r.get("voorraad_prijs")
        if p is not None:
            return p
        if r["laad_kwh"] > 0.1:
            return r["kosten"] / r["laad_kwh"]
        for d in r.get("dagen", []):
            if d.get("laad_kwh", 0) > 0.1:
                return d["kosten"] / d["laad_kwh"]
        return self.t.current_price() or 0.0

    async def _realized_tick(self, _now) -> None:
        """Boekhouding: integreer gemeten accuvermogen x actuele prijs.

        Onder saldering is vermeden import en export beide de uurprijs waard,
        dus ontladen telt als opbrengst tegen de actuele prijs, laden als
        kosten. Dagwissel schuift het totaal in de historie (14 dagen).
        """
        r = self.realized
        now_loc = dt_util.now()
        today = now_loc.date().isoformat()
        if r["datum"] != today:
            if r["datum"] is not None and (r["laad_kwh"] + r["ontlaad_kwh"]) > 0.01:
                voorraad = self.realized_stock_eur()
                r["dagen"] = ([{
                    "datum": r["datum"],
                    "netto": round(r["opbrengst"] - r["kosten"] + voorraad, 2),
                    "kosten": round(r["kosten"], 2),
                    "opbrengst": round(r["opbrengst"], 2),
                    "voorraad": round(voorraad, 2),
                    "laad_kwh": round(r["laad_kwh"], 2),
                    "ontlaad_kwh": round(r["ontlaad_kwh"], 2),
                }] + r["dagen"])[:14]
            r.update({"datum": today, "kosten": 0.0, "opbrengst": 0.0,
                      "laad_kwh": 0.0, "ontlaad_kwh": 0.0,
                      "soc_start_kwh": self._soc_kwh_now()})
        elif r.get("soc_start_kwh") is None:
            # eerste tick na de update: nulpunt vanaf nu (geen terugwerkende kracht)
            r["soc_start_kwh"] = self._soc_kwh_now()
        prijs = self.t.current_price()
        chg = dis = 0.0
        if prijs is not None:
            exp_prijs = self.scenario.export_price(
                prijs, now_loc.date(), self.t.current_price_excl_tax())
            ent_chg, ent_dis = self.bat_flow_entities()
            chg = self.t.fresh_power_w(ent_chg) or 0.0
            dis = self.t.fresh_power_w(ent_dis) or 0.0
            p1 = self.t.fresh_power_w(self.ent_p1) if self.ent_p1 else None
            p1_zonder = (p1 - chg + dis) if p1 is not None else None
            if chg > 0.0:
                kwh = chg / 60000.0
                # voorraadprijs: gewogen gemiddelde van wat er al in zat en wat erbij komt
                stock = max(self._soc_kwh_now() or 0.0, 0.0)
                if p1_zonder is not None and exp_prijs != prijs:
                    # zonder saldering kost laden uit eigen overschot de gemiste
                    # exportprijs, de rest de importprijs
                    uit_pv_w = min(chg, max(-p1_zonder, 0.0))
                    kost = (uit_pv_w * exp_prijs + (chg - uit_pv_w) * prijs) / 60000.0
                else:
                    kost = kwh * prijs
                r["voorraad_prijs"] = (self._stock_price() * stock + kost) / (stock + kwh)
                r["laad_kwh"] += kwh
                r["kosten"] += kost
            if dis > 0.0:
                kwh = dis / 60000.0
                r["ontlaad_kwh"] += kwh
                if p1_zonder is not None and exp_prijs != prijs:
                    naar_huis_w = min(dis, max(p1_zonder, 0.0))
                    r["opbrengst"] += (naar_huis_w * prijs
                                       + (dis - naar_huis_w) * exp_prijs) / 60000.0
                else:
                    r["opbrengst"] += kwh * prijs
        # Niet elke minuut async_delay_save(.., 300): elke aanroep zet de
        # timer opnieuw, dus hij liep nooit af en de boekhouding werd alleen
        # bij afsluiten weggeschreven (wattson_ems.realized stond van 08-11
        # 20:14 tot de herstart van 10-11 09:42 stil). Nu eens per
        # REALIZED_SAVE_S, direct.
        now_m = time.monotonic()
        # 3.5.16: terwijl de accu laadt of ontlaadt elke minuut wegschrijven; een herstart
        # gooide anders tot 5 minuten boekhouding weg (02-12: 0,20 kWh ontladen kwijt)
        actief = prijs is not None and (chg > 0.0 or dis > 0.0)
        if now_m - self._realized_saved_mono >= (55 if actief else REALIZED_SAVE_S):
            self._realized_saved_mono = now_m
            self._realized_store.async_delay_save(lambda: dict(self.realized), 1)
        if self.realized_sensor is not None:
            self.realized_sensor.async_write_ha_state()

    def _next_calibration(self):
        if not self.ent_calibration:
            return None
        st = self.hass.states.get(self.ent_calibration)
        if st is None or st.state in ("unknown", "unavailable"):
            return None
        try:
            return dt_util.parse_datetime(st.state)
        except (ValueError, TypeError):
            return None

    def _effective_max_soc_pct(self) -> float:
        """Actueel planplafond in %: 100% in het kalibratievenster, anders max_soc_pct."""
        return 100.0 if self.cal_window else self._max_soc_pct

    async def _apply_soc_ceiling(self) -> None:
        """Planplafond + apparaatplafond: max_soc_pct, of 100% in het
        kalibratievenster (CAL_LEAD_H vóór next_calibration tot de accu vol
        is geweest — dan schuift next_calibration zelf 30 dagen op)."""
        when = self._next_calibration()
        self.cal_window = (
            when is not None
            and when - dt_util.utcnow() <= timedelta(hours=CAL_LEAD_H)
            and self._max_soc_pct < 100.0)
        self.params.soc_max_kwh = (
            self.params.capacity_kwh if self.cal_window else self._soc_max_cfg_kwh)
        if self.ent_zd_socset and self.control_enabled:
            # ongewijzigd = geen write (set_number vergelijkt)
            await A.set_number(
                self.hass, self.ent_zd_socset,
                100.0 if self.cal_window else self._max_soc_pct)

    def _apply_device_limits(self) -> None:
        """Plan nooit boven wat het apparaat werkelijk ontlaadt.

        De optie 'max ontlaadvermogen' is een wens; de adapter leest de echte
        grens af (Zendure: zekeringgroep). 09-11-2026 plande Wattson -2400 W
        terwijl het apparaat op group2000 maximaal 2000 W leverde, zodat de
        geplande SoC en opbrengst na elk verkoopuur niet klopten. Een
        onleesbare grens (herstart, entity even weg) laat de laatst bekende
        staan.
        """
        read = getattr(self.adapter_impl, "discharge_limit_w", None)
        limit = read() if callable(read) else None
        if limit is not None and limit > 0.0:
            self._device_dis_limit_w = float(limit)
        p_dis = self._p_dis_cfg
        if self._device_dis_limit_w is not None:
            p_dis = min(p_dis, self._device_dis_limit_w)
        if p_dis == self.params.p_discharge_max_w:
            return
        _LOGGER.info("Wattson: ontlaadgrens %.0f W (optie %.0f W, apparaat %s W)",
                     p_dis, self._p_dis_cfg, self._device_dis_limit_w)
        self.params.p_discharge_max_w = p_dis
        self.params.discharge_levels = tuple(p_dis * i / 4 for i in range(5))
        self.params.p_discharge_low_w = min(self._p_dis_low_cfg, p_dis)

    def _calibration_note(self) -> dict:
        """Kalibratie-informatie voor de attributen: venster actief (plafond
        tijdelijk 100%) of binnen 24 u verwacht (SoC-meting kan drijven)."""
        when = self._next_calibration()
        if when is None:
            return {}
        delta = when - dt_util.utcnow()
        if self.cal_window:
            return {"kalibratie": (
                f"kalibratievenster: plafond tijdelijk 100% (i.p.v. "
                f"{self._max_soc_pct:.0f}%) tot de accu vol is geweest")}
        if timedelta(0) <= delta <= timedelta(hours=24):
            uren = int(delta.total_seconds() // 3600)
            return {"kalibratie": (
                f"accu kalibreert over ~{uren} u — SoC-meting kan drijven")}
        return {}

    def _note_load_sample(self, now, load_w: float) -> None:
        """Verzamel lastmetingen per lokaal klokuur; rond een vol uur af.

        De plan-tick draait elke 10 min (plus prijs-events), dus een vol uur
        levert >= 6 metingen. Pas bij de overgang naar een nieuw uur wordt het
        gemiddelde als waarneming aan het profiel gevoerd — een half bemeten
        uur (herstart, telemetrie-uitval) haalt de drempel niet en leert niets.
        """
        hour = dt_util.as_local(now).replace(minute=0, second=0, microsecond=0)
        if self._load_hour is not None and hour != self._load_hour:
            if len(self._load_samples) >= 4:
                self.load_profile.observe(
                    self._load_hour,
                    sum(self._load_samples) / len(self._load_samples))
                self._profile_store.async_delay_save(
                    lambda: {"learned": self.load_profile.as_stored()}, 60)
            self._load_samples = []
        self._load_hour = hour
        self._load_samples.append(load_w)

    def _command_allowed(self, command: BatteryCommand) -> bool:
        """Laatste stuurpoort, onder het adapter-lock voor ieder schrijfpad.

        Een stop blijft altijd mogelijk; na unload mag uitsluitend de eigen
        lifecycle-stop nog schrijven. Afgewezen opdrachten veranderen ook de
        geregistreerde accutoestand niet.
        """
        if self._stopped:
            return (command.action is BatteryAction.IDLE
                    and command.source is CommandSource.LIFECYCLE)
        if command.action is BatteryAction.IDLE:
            return True
        return (self.control_enabled and not self._data_blocked
                and not self.safety.telemetry_blocked and not self.safety.tripped)

    def floor_capped_discharge_w(self, power_w: float) -> float:
        """Ontlaadvermogen begrensd op wat de SoC-vloer toelaat.

        De SoC-sensor loopt achter en de volgende plan-tick komt pas na
        UPDATE_MINUTES; op vol vermogen zakt de accu intussen ~6 %. Boven
        de vloer mag hoogstens het vermogen dat de resterende lading in
        SOC_FLOOR_LEAD_H leegtrekt, zodat het ontladen uitdooft op de vloer
        in plaats van er doorheen te schieten (29-10-2026: 16 % -> 7,4 %,
        daarna BMS-bijlading op de piekprijs en een watchdog-trip).
        """
        soc = self.soc_pct()
        if soc is None or power_w <= 0.0:
            return power_w
        headroom_kwh = max(soc - self._min_soc_pct, 0.0) / 100.0 * self.params.capacity_kwh
        cap_w = headroom_kwh * self.params.eta_nom * 1000.0 / SOC_FLOOR_LEAD_H
        if cap_w < self.caps.min_setpoint_w:
            return 0.0
        return min(power_w, cap_w)

    def _phase_powers_w(self) -> list[float] | None:
        """Actueel vermogen per fase (W, + = import), of None zonder verse meting."""
        if not self.ent_p1_phases:
            return None
        out = []
        for ent in self.ent_p1_phases:
            p = self.t.fresh_power_w(ent, 60)
            if p is None:
                return None
            out.append(p)
        return out

    def grid_capped_charge_w(self, power_w: float) -> float:
        """Laadvermogen begrensd op de hoofdzekering.

        Hoofdzekering 3x25 A; 10-11-2026 04:22 stapelden warmtepomp, accu
        (2 kW) en auto (7 kW) tot 12,66 kW en fase 1 (de accufase) haalde
        5196 W, fase 2 5817 W (25,3 A). Laden mag de accufase hoogstens tot
        FUSE_MARGIN x zekering brengen. Fase onbekend: de zwaarst belaste
        fase telt (conservatief). Geen verse fasemeting: niet begrenzen —
        dit is een netbeschermingsgrens, geen veiligheidsstop.
        """
        self.grid_cap_w = None
        if self.main_fuse_a <= 0.0 or power_w <= 0.0:
            return power_w
        phases = self._phase_powers_w()
        if phases is None:
            return power_w
        limit_w = self.main_fuse_a * PHASE_VOLTAGE_V * FUSE_MARGIN
        if 1 <= self.bat_phase <= len(phases):
            load_w = phases[self.bat_phase - 1]
        else:
            load_w = max(phases)
        # het eigen laadvermogen zit al in die fase; dat mag blijven
        own = 0.0
        if self._last_action in (BatteryAction.CHARGE, BatteryAction.SURPLUS_CHARGE):
            measured = self.t.live_power_w(self.bat_flow_entities()[0], 180)
            own = measured if measured is not None else self._last_charge_w
        cap = max(own + (limit_w - load_w), 0.0)
        if cap >= power_w:
            return power_w
        self.grid_cap_w = round(cap)
        return 0.0 if cap < self.caps.min_setpoint_w else cap

    async def _apply_command(self, command: BatteryCommand) -> float:
        """Enige ongearbitreerde doorgang naar een merkadapter."""
        power_w = command.power_w
        if command.action is BatteryAction.CHARGE:
            capped = self.grid_capped_charge_w(power_w)
            if capped < power_w:
                _LOGGER.debug("Wattson netbegrenzing: laden %.0f -> %.0f W (fasegrens)",
                              power_w, capped)
                if capped <= 0.0:
                    return await self.adapter_impl.apply(
                        BatteryAction.IDLE.value, 0.0, p1_cap=False)
                power_w = capped
        if command.action.is_discharge:
            power_w = self.floor_capped_discharge_w(power_w)
            if power_w <= 0.0:
                return await self.adapter_impl.apply(
                    BatteryAction.IDLE.value, 0.0, p1_cap=False)
        return await self.adapter_impl.apply(
            command.action.value,
            power_w,
            p1_cap=command.p1_cap,
        )

    async def set_discharge_limit(
        self,
        power_w: float,
        *,
        source: CommandSource = CommandSource.REALTIME,
    ) -> float | None:
        """Serialiseer een snelle adapter-specifieke matching-limietwrite."""
        command = self.command_arbiter.command(
            BatteryAction.DISCHARGE,
            power_w,
            p1_cap=False,
            source=source,
        )
        result = await self.command_arbiter.execute(
            command, self._apply_limit_command, allowed=self._command_allowed)
        return None if result.skipped else result.applied_w

    async def _apply_limit_command(self, command: BatteryCommand) -> float:
        return await self.adapter_impl.adjust_discharge_limit(
            self.floor_capped_discharge_w(command.power_w))

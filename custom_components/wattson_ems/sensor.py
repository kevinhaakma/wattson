"""Sensoren: Wattson-advies (+plan), verwachte besparing en gerealiseerde waarde."""
from __future__ import annotations

from datetime import timedelta

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .entity import wattson_device_info


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        WattsonAdviesSensor(coordinator),
        WattsonBesparingSensor(coordinator),
        WattsonGerealiseerdSensor(coordinator),
    ])


class WattsonAdviesSensor(SensorEntity):
    _attr_name = "Wattson advies"
    _attr_unique_id = "wattson_advies"
    _attr_icon = "mdi:battery-clock"
    _attr_should_poll = False

    def __init__(self, coordinator):
        self.coordinator = coordinator
        self._attr_device_info = wattson_device_info(coordinator)
        coordinator.sensors.append(self)

    @property
    def native_value(self):
        return self.coordinator.advies

    @property
    def extra_state_attributes(self):
        c = self.coordinator
        return {
            "setpoint_w": c.setpoint_w,
            "plan": c.plan_hours,
            "plan_kwartier": c.plan_slots[:16],
            "berekend_met": c.inputs,
            "reden": c.reden,
            "volgende_actie": c.volgende_actie,
            "bijspringen": c.assist_active or ("stand-by" if c.assist_enabled else "uit"),
            "verkopen": (
                "actief" if c.advies == "verkopen"
                else "gewapend (DP beslist per uur)" if c.sell_enabled
                else "uit"
            ),
            "marginale_waarde_eur_kwh": c.inputs.get("marginale_waarde_eur_kwh"),
            "zelfvoorziening_horizon_pct": c.inputs.get("zelfvoorziening_horizon_pct"),
            "historie": list(c.history),
            "agressiviteit": c.aggressiveness,
            "adapter": c.adapter,
            "watchdog_telemetrie": "actief" if any(c.bat_flow_entities()) else "niet geconfigureerd",
            "export_guard": "apparaat-P1-matching" if c.caps.p1_matching else "Wattson P1-guard",
            "sturing_actief": c.control_enabled,
            "laatst_gestuurd": c.last_applied,
            "fout": c.last_error,
            "getraind_tot": c.trained_at,
            "pv_bias": c.pv_bias,
        }


class WattsonBesparingSensor(SensorEntity):
    """Verwacht planvoordeel: kosten van niets-doen minus plan-kosten over de
    horizon, symmetrisch verrekend (zelfde start-SoC, zelfde eindwaarde voor
    restlading). Dit is het voordeel van het plán, geen kasstroom-garantie."""

    _attr_name = "Wattson verwacht planvoordeel"
    _attr_unique_id = "wattson_verwachte_besparing"  # ongewijzigd: entity-id blijft stabiel
    _attr_icon = "mdi:currency-eur"
    _attr_native_unit_of_measurement = "EUR"
    _attr_should_poll = False

    def __init__(self, coordinator):
        self.coordinator = coordinator
        self._attr_device_info = wattson_device_info(coordinator)
        coordinator.sensors.append(self)

    @property
    def native_value(self):
        return self.coordinator.expected_saving


class WattsonGerealiseerdSensor(SensorEntity):
    """Gerealiseerde accu-waarde vandaag: opbrengst van ontladen minus kosten
    van laden, geïntegreerd op de gemeten vermogens x de actuele uurprijs.
    Dit is de kasstroom-kant van het verhaal: het planvoordeel-sensor zegt wat
    Wattson vandaag dénkt te winnen, deze sensor wat er echt geboekt is."""

    _attr_name = "Wattson gerealiseerd"
    _attr_unique_id = "wattson_gerealiseerd"
    _attr_icon = "mdi:cash-check"
    _attr_native_unit_of_measurement = "EUR"
    _attr_should_poll = False
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator):
        self.coordinator = coordinator
        self._attr_device_info = wattson_device_info(coordinator)
        coordinator.realized_sensor = self

    @property
    def native_value(self):
        r = self.coordinator.realized
        return round(r["opbrengst"] - r["kosten"]
                     + self.coordinator.realized_stock_eur(), 2)

    @property
    def extra_state_attributes(self):
        r = self.coordinator.realized
        dagen = r.get("dagen", [])
        # 3.5.16: "deze week" = maandag t/m nu, inclusief vandaag (was: laatste 7 geboekte dagen zonder vandaag)
        vandaag = dt_util.now().date()
        maandag = (vandaag - timedelta(days=vandaag.weekday())).isoformat()
        week = [d for d in dagen if d.get("datum", "") >= maandag]
        return {
            "vandaag_kosten": round(r["kosten"], 2),
            "vandaag_opbrengst": round(r["opbrengst"], 2),
            "vandaag_voorraad": round(self.coordinator.realized_stock_eur(), 2),
            "vandaag_laad_kwh": round(r["laad_kwh"], 2),
            "vandaag_ontlaad_kwh": round(r["ontlaad_kwh"], 2),
            "gisteren": dagen[0] if dagen else None,
            "week_netto": round(sum(d["netto"] for d in week) + self.native_value, 2),
            "dagen": dagen,
            "verwacht_vandaag": self.coordinator.expected_saving,
        }

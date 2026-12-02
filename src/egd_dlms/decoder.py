import json
from pathlib import Path
from typing import Any

from egd_dlms.config import CONFIG, METER, OBIS_CONFIG
from egd_dlms.models import CosemObject, MeterState

# Heuristický byte-scan parser (DlmsPushParser/CosemParser) nerespektuje
# skutečnou DLMS/AXDR rámcovou strukturu - ojediněle narazí na falešnou shodu
# bytového vzoru jinde v poškozeném/neúplném rámci a přečte nesmyslnou
# hodnotu (viz memory project_egd_dlms_power_field_bug.md). Tahle vrstva má
# sémantickou znalost (OBIS -> device_class/scale/historie), takže je to
# správné místo pro obecný plausibility-check nad rámec `assume_no_export`.
ANOMALY_FILTER = CONFIG.get("anomaly_filter", {})

# Perzistence poslední platné hodnoty přes restart add-onu. Bez tohohle
# cold-start (prázdné _previous_values) slepě přijme PRVNÍ čtení po
# startu jako kotvu bez ověření - pokud je zrovna tahle první hodnota
# poškozená (viz 2026-12-02 recidiva, kontejner restartován uprostřed
# běhu), filtr se "otráví" a od tý chvíle naopak zahazuje VŠECHNY
# budoucí SPRÁVNÉ hodnoty (liší se od špatné kotvy o víc než max_jump).
_RUNTIME_DIR = Path(CONFIG.get("runtime", {}).get("directory", "runtime"))
_STATE_FILE = _RUNTIME_DIR / "anomaly_filter_state.json"


class ObisDecoder:
    def __init__(self, logger):
        self.logger = logger
        # Instalace bez fotovoltaiky/baterie nikdy nemůže reálně dodávat
        # proud do sítě - jakékoliv nenulové čtení "dodávka"/export pole
        # (OBIS s `is_export: true` v obis.yaml) je proto jistě chybné
        # čtení (heuristický parser občas false-positive matchne vzor na
        # poškozeném rámci, viz memory project_egd_dlms_power_field_bug.md),
        # ne reálná hodnota - takový záznam raději zahodíme, než abychom ho
        # nechali "viset" jako aktuální stav (MQTT payload posílá jen
        # přítomná pole, chybějící pole = HA podrží poslední platnou
        # hodnotu). Default False, ať se chování nezmění pro instalace,
        # co export skutečně mají (FVE/baterie) - je to opt-in přes
        # `meter.assume_no_export: true` v configu.
        self.assume_no_export = bool(METER.get("assume_no_export", False))
        self._previous_values: dict[str, float] = self._load_previous_values()

    def _load_previous_values(self) -> dict[str, float]:
        try:
            if _STATE_FILE.exists():
                data = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return {k: float(v) for k, v in data.items()}
        except Exception as e:
            self.logger.warning("Nelze načíst uložený stav anomaly_filter (%s), startuji s prázdným", e)
        return {}

    def _save_previous_values(self) -> None:
        try:
            _RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            _STATE_FILE.write_text(json.dumps(self._previous_values), encoding="utf-8")
        except Exception as e:
            self.logger.warning("Nelze uložit stav anomaly_filter: %s", e)

    def decode(
        self,
        objects: list[CosemObject],
        serial: str | None = None,
        tariff: str | None = None,
    ) -> MeterState:
        values: dict[str, Any] = {}

        if serial:
            values["meter_serial"] = serial

        if tariff:
            values["tariff"] = tariff

        for obj in objects:
            mapping = OBIS_CONFIG.get(obj.full_obis) or OBIS_CONFIG.get(obj.logical_name)

            if not mapping:
                continue

            attribute = getattr(obj, "attribute", None)
            if attribute is None:
                attribute = getattr(obj, "attribute_index", None)

            if attribute not in (2, 3):
                continue

            key = mapping["key"]

            enum_map = mapping.get("enum_map")
            if enum_map:
                values[key] = enum_map.get(obj.value, str(obj.value))
                continue

            scale = float(mapping.get("scale", 1))
            value = round(obj.value * scale, 3)

            if self.assume_no_export and mapping.get("is_export") and value != 0:
                self.logger.warning(
                    "Zahozeno nesmyslné čtení '%s'=%s (dodávka do sítě, ale "
                    "assume_no_export=true) - podezření na poškozený rámec",
                    key, value,
                )
                continue

            if not self._is_plausible(key, mapping, value):
                self.logger.warning(
                    "Zahozena neplausibilní hodnota '%s'=%s (obis=%s, "
                    "předchozí=%s) - podezření na poškozený rámec",
                    key, value, obj.full_obis, self._previous_values.get(key),
                )
                continue

            values[key] = value

            if mapping.get("device_class") in ("power", "energy"):
                self._previous_values[key] = value
                self._save_previous_values()

        return MeterState(values=values)

    def _is_plausible(self, key: str, mapping: dict, value: float) -> bool:
        if not ANOMALY_FILTER.get("enabled", True):
            return True

        device_class = mapping.get("device_class")

        if device_class == "power":
            max_power_w = float(ANOMALY_FILTER.get("max_power_w", 8_000))
            return abs(value) <= max_power_w

        if device_class == "energy" and mapping.get("state_class") == "total_increasing":
            max_jump = float(ANOMALY_FILTER.get("max_energy_jump_kwh", 50))
            previous = self._previous_values.get(key)
            if previous is None:
                return True
            if value < previous:
                return False
            if value - previous > max_jump:
                return False
            return True

        return True

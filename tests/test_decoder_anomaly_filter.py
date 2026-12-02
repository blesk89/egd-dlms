from pathlib import Path

import pytest

from egd_dlms.decoder import ObisDecoder
from egd_dlms.dlms.parser import DlmsPushParser
from egd_dlms.models import CosemObject


@pytest.fixture(autouse=True)
def isolated_runtime_state(tmp_path, monkeypatch):
    """Kazdy test musi startovat s prazdnym perzistovanym stavem filtru,
    jinak si testy navzajem znecisti _previous_values pres STATE_FILE."""
    import egd_dlms.decoder as decoder_mod

    monkeypatch.setattr(decoder_mod, "_RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(decoder_mod, "_STATE_FILE", tmp_path / "anomaly_filter_state.json")


class DummyLogger:
    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass


def test_anomaly_filter_rejects_real_false_positive_power_match():
    """
    Reálný zachycený rámec (2026-12-01, Stará BV), kde heuristický byte-scan
    narazil na falešnou shodu vzoru a přečetl power_l2_w jako 16512 W -
    fyzicky nemožná hodnota pro jednu fázi v domácí instalaci (load-balancer
    limituje na 25A/fázi, tj. ~5750W). Decoder musí tuhle hodnotu zahodit.
    """
    frame_path = Path("tests/data/anomalous_power_l2_frame.hex")
    assert frame_path.exists()

    frame = bytes.fromhex(frame_path.read_text(encoding="utf-8").strip())

    logger = DummyLogger()
    parser = DlmsPushParser(logger)
    decoder = ObisDecoder(logger)

    objects = parser.extract_capture_objects_heuristic(frame)
    state = decoder.decode(objects=objects, serial=None, tariff=None)

    assert "power_l2_w" not in state.values


def test_anomaly_filter_disabled_lets_everything_through(monkeypatch):
    import egd_dlms.decoder as decoder_mod

    monkeypatch.setitem(decoder_mod.ANOMALY_FILTER, "enabled", False)

    decoder = ObisDecoder(DummyLogger())
    objects = [
        CosemObject(class_id=3, logical_name="41.7.0", full_obis="1-0:41.7.0.255", attribute=2, value=16512),
    ]
    state = decoder.decode(objects, serial=None, tariff=None)
    assert state.values["power_l2_w"] == 16512.0


def test_power_above_threshold_dropped_below_passes():
    decoder = ObisDecoder(DummyLogger())

    too_high = [
        CosemObject(class_id=3, logical_name="21.7.0", full_obis="1-0:21.7.0.255", attribute=2, value=16512),
    ]
    state = decoder.decode(too_high, serial=None, tariff=None)
    assert "power_l1_w" not in state.values

    sane = [
        CosemObject(class_id=3, logical_name="21.7.0", full_obis="1-0:21.7.0.255", attribute=2, value=397),
    ]
    state = decoder.decode(sane, serial=None, tariff=None)
    assert state.values["power_l1_w"] == 397.0


def test_energy_counter_cannot_go_backwards_or_jump():
    decoder = ObisDecoder(DummyLogger())

    def energy_t3(raw_value):
        return [CosemObject(class_id=3, logical_name="1.8.3", full_obis="1-0:1.8.3.255", attribute=2, value=raw_value)]

    first = decoder.decode(energy_t3(4_083_661), serial=None, tariff=None)
    assert first.values["energy_import_t3_kwh"] == 4083.661

    # falesny skok o desitky tisic kWh v jednom push (60s) - musi byt zahozen
    jumped = decoder.decode(energy_t3(16_581_636), serial=None, tariff=None)
    assert "energy_import_t3_kwh" not in jumped.values

    # pokles (energie nikdy neklesa) - musi byt zahozen
    decreased = decoder.decode(energy_t3(4_000_000), serial=None, tariff=None)
    assert "energy_import_t3_kwh" not in decreased.values

    # mala rozumna zmena musi projit normalne
    normal = decoder.decode(energy_t3(4_083_700), serial=None, tariff=None)
    assert normal.values["energy_import_t3_kwh"] == 4083.7


def test_previous_value_survives_restart_simulated_by_new_decoder_instance():
    """
    Regrese 2026-12-02: cold-start (prazdne _previous_values) slepe prijme
    PRVNI cteni po restartu add-onu jako kotvu. Pokud je zrovna poskozene,
    filtr se "otravi" a od ty chvile zahazuje VSECHNY budouci SPRAVNE
    hodnoty. Oprava: perzistovat _previous_values na disk a nahrat je
    znovu pri (re)startu - tenhle test simuluje restart druhou instanci
    ObisDecoder, ktera musi zdedit stav z te prvni.
    """
    def energy_t3(raw_value):
        return [CosemObject(class_id=3, logical_name="1.8.3", full_obis="1-0:1.8.3.255", attribute=2, value=raw_value)]

    decoder1 = ObisDecoder(DummyLogger())
    decoder1.decode(energy_t3(4_083_661), serial=None, tariff=None)

    # "restart" - nova instance, ale STATE_FILE zustava stejny (monkeypatchnuty
    # na stejny tmp_path pro cely test)
    decoder2 = ObisDecoder(DummyLogger())
    assert decoder2._previous_values.get("energy_import_t3_kwh") == 4083.661

    # falesna kotva by TADY prosla bez kontroly na prazdnem stavu - s
    # perzistenci musi byt spravne zahozena
    poisoned = decoder2.decode(energy_t3(16_748_560), serial=None, tariff=None)
    assert "energy_import_t3_kwh" not in poisoned.values

    # a nasledujici SPRAVNA hodnota musi normalne projit (kotva neni otravena)
    normal = decoder2.decode(energy_t3(4_083_700), serial=None, tariff=None)
    assert normal.values["energy_import_t3_kwh"] == 4083.7

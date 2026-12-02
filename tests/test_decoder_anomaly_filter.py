from pathlib import Path

from egd_dlms.decoder import ObisDecoder
from egd_dlms.dlms.parser import DlmsPushParser
from egd_dlms.models import CosemObject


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

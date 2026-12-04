import pytest

from app.safety import normalize_material, validate_change


@pytest.mark.parametrize("raw,expected", [
    ("PETG", "PETG"), ("PETG-CF", "PETG"), ("pctg", "PETG"), ("PLA+", "PLA"),
    ("PA12-CF", "PA"), ("ASA", "ASA"), ("PETG,PLA", "PETG"), ("", None), ("Mystery", None),
])
def test_normalize_material(raw, expected):
    assert normalize_material(raw) == expected


def test_small_temperature_step_allowed():
    v = validate_change("temperature", "250", "240", "PETG")
    assert v.ok and v.value == "250"


def test_temperature_outside_material_range_rejected():
    v = validate_change("nozzle_temperature", "280", "260", "PETG")
    assert not v.ok and "safe range" in v.note


def test_temperature_step_too_large_rejected():
    v = validate_change("temperature", "260", "240", "PETG")
    assert not v.ok and "too large a step" in v.note


def test_hardware_ceiling_applies(monkeypatch):
    from app import config
    monkeypatch.setattr(config, "MAX_HOTEND_TEMP", 250)
    assert not validate_change("temperature", "255", "245", "PETG").ok


def test_bed_off_allowed_for_pla_only():
    assert validate_change("bed_temperature", "0", None, "PLA").ok
    assert not validate_change("bed_temperature", "0", None, "ABS").ok


def test_protected_settings_blocked():
    for key in ("start_gcode", "machine_start_gcode", "machine_max_acceleration_x", "bed_shape", "nozzle_diameter"):
        v = validate_change(key, "1", None, "PLA")
        assert not v.ok and "protected" in v.note, key


def test_flow_ratio_limits():
    assert validate_change("filament_flow_ratio", "0.97", "0.98", "PETG").ok
    assert not validate_change("extrusion_multiplier", "1.2", "1.0", "PETG").ok
    assert not validate_change("extrusion_multiplier", "0.9", "1.0", "PETG").ok  # step > 0.05


def test_speed_ratio_and_percent():
    assert validate_change("perimeter_speed", "40", "60", "PLA").ok
    assert not validate_change("perimeter_speed", "20", "60", "PLA").ok
    v = validate_change("external_perimeter_speed", "50%", "100%", "PLA")
    assert v.ok and v.value == "50%"
    assert not validate_change("first_layer_temperature", "50%", "240", "PETG").ok


def test_fan_disable_sentinel():
    assert validate_change("external_perimeter_fan_speed", "-1", "30", "PETG").ok
    assert not validate_change("max_fan_speed", "-1", "30", "PETG").ok
    assert not validate_change("max_fan_speed", "150", "30", "PETG").ok


def test_unknown_key_allowed_with_note():
    v = validate_change("wipe_tower_x", "170", "180", "PLA")
    assert v.ok and "No built-in safety rule" in v.note


def test_garbage_rejected():
    assert not validate_change("temperature", "hot", "240", "PETG").ok
    assert not validate_change("bad key!", "1", None, "PLA").ok
    assert not validate_change("notes", "a\nb", None, "PLA").ok

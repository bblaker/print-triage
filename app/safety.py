"""Guard rails for slicer setting suggestions.

Every change the assistant proposes passes through `validate_change` before
the user even sees it. Rules are deliberately conservative: hard ranges per
material and per hardware, a maximum step size per change so troubleshooting
moves in small attributable increments, and a block list for settings that
can damage a printer (custom G-code, firmware limits, bed geometry).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from . import config


@dataclass(frozen=True)
class Rule:
    kind: str
    lo: float
    hi: float
    max_delta: float | None = None  # largest allowed step from the current value
    max_ratio: float | None = None  # largest allowed relative step (0.5 = +/-50%)
    integer: bool = False
    allow_percent: bool = False
    special: tuple[float, ...] = ()  # sentinel values allowed outside lo..hi


@dataclass
class Validation:
    ok: bool
    value: str = ""
    note: str = ""


# --- material limits (nozzle lo, nozzle hi, bed lo, bed hi) -------------------

MATERIALS: dict[str, tuple[int, int, int, int]] = {
    "PLA": (180, 235, 0, 70),
    "PETG": (210, 260, 50, 95),
    "ABS": (220, 270, 80, 115),
    "ASA": (220, 275, 80, 115),
    "TPU": (195, 245, 0, 70),
    "PA": (240, 300, 40, 110),
    "PC": (250, 310, 80, 120),
    "PVA": (180, 225, 35, 65),
    "HIPS": (215, 250, 80, 110),
}
DEFAULT_LIMITS = (170, 300, 0, 120)

_ALIASES = [
    ("PCTG", "PETG"), ("PET", "PETG"), ("NYLON", "PA"), ("PA", "PA"), ("PPA", "PA"),
    ("PC", "PC"), ("ASA", "ASA"), ("ABS", "ABS"), ("TPU", "TPU"), ("TPE", "TPU"),
    ("FLEX", "TPU"), ("PLA", "PLA"), ("PVA", "PVA"), ("BVOH", "PVA"), ("HIPS", "HIPS"),
]


def normalize_material(material: str) -> str | None:
    m = (material or "").split(",")[0].strip().upper()
    if not m:
        return None
    if m in MATERIALS:
        return m
    for prefix, canonical in _ALIASES:
        if m.startswith(prefix):
            return canonical
    return None


def material_limits(material: str) -> tuple[int, int, int, int]:
    lo_n, hi_n, lo_b, hi_b = MATERIALS.get(normalize_material(material) or "", DEFAULT_LIMITS)
    return lo_n, min(hi_n, config.MAX_HOTEND_TEMP), lo_b, min(hi_b, config.MAX_BED_TEMP)


# --- setting classification ----------------------------------------------------

NOZZLE_KEYS = {
    "temperature", "first_layer_temperature",  # PrusaSlicer
    "nozzle_temperature", "nozzle_temperature_initial_layer",  # OrcaSlicer
}
BED_KEYS = {
    "bed_temperature", "first_layer_bed_temperature",
    *(f"{p}_plate_temp{s}" for p in ("hot", "cool", "textured", "eng", "supertack", "textured_cool")
      for s in ("", "_initial_layer")),
}
CHAMBER_KEYS = {"chamber_temperature", "chamber_temperatures"}
FAN_KEYS = {
    "min_fan_speed", "max_fan_speed", "bridge_fan_speed", "top_solid_infill_fan_speed",
    "fan_min_speed", "fan_max_speed", "overhang_fan_speed", "additional_cooling_fan_speed",
    "internal_bridge_fan_speed", "support_material_interface_fan_speed", "ironing_fan_speed",
    "during_print_exhaust_fan_speed", "complete_print_exhaust_fan_speed",
}
FAN_KEYS_WITH_DISABLE = {"external_perimeter_fan_speed", "first_layer_fan_speed"}  # -1 = off/default
FAN_LAYER_KEYS = {"disable_fan_first_layers", "close_fan_the_first_x_layers", "full_fan_speed_layer"}
FLOW_KEYS = {"extrusion_multiplier", "filament_flow_ratio", "print_flow_ratio"}
RETRACT_LEN_KEYS = {"retract_length", "retraction_length", "filament_retraction_length",
                    "retract_length_toolchange", "retract_before_wipe"}
RETRACT_SPEED_KEYS = {"retract_speed", "deretract_speed", "retraction_speed", "filament_retraction_speed"}
FIRST_LAYER_HEIGHT_KEYS = {"first_layer_height", "initial_layer_print_height"}
Z_OFFSET_KEYS = {"z_offset"}
BRIM_KEYS = {"brim_width"}
SPEED_SUFFIXES = ("_speed",)
SPEED_KEYS_EXTRA = {"first_layer_speed", "initial_layer_speed", "initial_layer_infill_speed"}

BLOCKED_EXACT = {
    "bed_shape", "printable_area", "printable_height", "max_print_height", "bed_custom_texture",
    "bed_custom_model", "nozzle_diameter", "printer_model", "printer_variant", "printer_technology",
    "gcode_flavor", "post_process", "host_type", "print_host", "printhost_apikey", "printhost_cafile",
    "thumbnails", "use_firmware_retraction", "use_relative_e_distances", "extruder_offset",
    "inherits", "name", "type", "from", "setting_id", "filament_id", "compatible_printers",
    "compatible_printers_condition", "compatible_prints", "compatible_prints_condition",
}
BLOCKED_PREFIXES = ("machine_max_", "machine_min_", "printhost_", "print_host")
BLOCKED_SUFFIXES = ("_gcode",)


def classify(key: str, material: str) -> Rule | str | None:
    """Return a Rule, the string 'blocked', or None (no rule known)."""
    if key in BLOCKED_EXACT or key.startswith(BLOCKED_PREFIXES) or key.endswith(BLOCKED_SUFFIXES):
        return "blocked"
    lo_n, hi_n, lo_b, hi_b = material_limits(material)
    if key in NOZZLE_KEYS:
        return Rule("nozzle temperature", lo_n, hi_n, max_delta=15, integer=True)
    if key in BED_KEYS:
        return Rule("bed temperature", lo_b, hi_b, max_delta=15, integer=True, special=(0,) if lo_b == 0 else ())
    if key in CHAMBER_KEYS:
        return Rule("chamber temperature", 0, 65, max_delta=20, integer=True)
    if key in FAN_KEYS:
        return Rule("fan speed %", 0, 100, integer=True)
    if key in FAN_KEYS_WITH_DISABLE:
        return Rule("fan speed %", 0, 100, integer=True, special=(-1,))
    if key in FAN_LAYER_KEYS:
        return Rule("fan layer count", 0, 20, integer=True)
    if key in FLOW_KEYS:
        return Rule("flow ratio", 0.85, 1.15, max_delta=0.05)
    if key in RETRACT_LEN_KEYS:
        return Rule("retraction length mm", 0, 8, max_delta=1.5)
    if key in RETRACT_SPEED_KEYS:
        return Rule("retraction speed mm/s", 5, 100, max_ratio=0.5)
    if key in FIRST_LAYER_HEIGHT_KEYS:
        return Rule("first layer height mm", 0.08, 0.4, max_delta=0.1)
    if key in Z_OFFSET_KEYS:
        return Rule("z offset mm", -0.5, 0.5, max_delta=0.1)
    if key in BRIM_KEYS:
        return Rule("brim width mm", 0, 20)
    if key in SPEED_KEYS_EXTRA or (key.endswith(SPEED_SUFFIXES) and "fan" not in key):
        return Rule("print speed", 1, 1000, max_ratio=0.5, allow_percent=True)
    return None


# --- validation --------------------------------------------------------------

_NUM = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*(%?)\s*$")


def _first_number(value: str | None) -> tuple[float, bool] | None:
    if value is None:
        return None
    m = _NUM.match(str(value).split(",")[0])
    if not m:
        return None
    return float(m.group(1)), bool(m.group(2))


def _fmt(n: float, integer: bool) -> str:
    if integer or n == int(n):
        return str(int(round(n)))
    return f"{n:.3f}".rstrip("0").rstrip(".")


def validate_change(key: str, new_value: str, current_value: str | None, material: str) -> Validation:
    key = key.strip()
    new_value = str(new_value).strip()
    if not re.fullmatch(r"[A-Za-z0-9_]+", key):
        return Validation(False, note=f"'{key}' is not a valid slicer setting key.")
    if "\n" in new_value or len(new_value) > 200:
        return Validation(False, note="Multi-line or very long values are not allowed.")

    rule = classify(key, material)
    if rule == "blocked":
        return Validation(
            False,
            note=f"'{key}' is on the protected list (custom G-code, firmware limits, bed geometry, "
                 "or preset identity). Describe the change for the user to make by hand instead.",
        )
    if rule is None:
        return Validation(True, new_value, "No built-in safety rule for this setting; review it carefully.")

    parsed = _first_number(new_value)
    if parsed is None:
        return Validation(False, note=f"{rule.kind} must be a number, got '{new_value}'.")
    n, is_percent = parsed

    if is_percent:
        if not rule.allow_percent:
            return Validation(False, note=f"{rule.kind} cannot be a percentage.")
        if not 10 <= n <= 200:
            return Validation(False, note="Percentage speeds must be between 10% and 200%.")
        return Validation(True, f"{_fmt(n, True)}%")

    if n in rule.special:
        return Validation(True, _fmt(n, rule.integer))
    if not rule.lo <= n <= rule.hi:
        mat = normalize_material(material) or "unknown material"
        return Validation(
            False,
            note=f"{rule.kind} {n:g} is outside the safe range {rule.lo:g}-{rule.hi:g} for {mat}"
                 " (hardware ceilings: hotend "
                 f"{config.MAX_HOTEND_TEMP}°C, bed {config.MAX_BED_TEMP}°C).",
        )

    current = _first_number(current_value)
    if current and not current[1]:
        cur = current[0]
        if rule.max_delta is not None and abs(n - cur) > rule.max_delta + 1e-9:
            return Validation(
                False,
                note=f"Change from {cur:g} to {n:g} is too large a step; change {rule.kind} by at most "
                     f"{rule.max_delta:g} per suggestion so the effect can be attributed.",
            )
        if rule.max_ratio is not None and cur > 0 and abs(n - cur) / cur > rule.max_ratio + 1e-9:
            return Validation(
                False,
                note=f"Change from {cur:g} to {n:g} exceeds ±{rule.max_ratio:.0%} for {rule.kind}.",
            )
    return Validation(True, _fmt(n, rule.integer))

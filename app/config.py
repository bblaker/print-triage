"""Runtime configuration, read from environment variables."""

import os
from pathlib import Path


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


DATA_DIR = Path(os.environ.get("TRIAGE_DATA_DIR", "./data")).resolve()
DB_PATH = DATA_DIR / "triage.db"
IMAGE_DIR = DATA_DIR / "images"

MODEL = os.environ.get("TRIAGE_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("TRIAGE_EFFORT", "medium")  # low | medium | high | xhigh | max
MAX_TOOL_ITERATIONS = _int_env("TRIAGE_MAX_TOOL_ITERATIONS", 10)

# Hardware ceilings: the safety layer never lets a suggestion exceed these,
# whatever the material table allows.
MAX_HOTEND_TEMP = _int_env("TRIAGE_MAX_HOTEND_TEMP", 300)
MAX_BED_TEMP = _int_env("TRIAGE_MAX_BED_TEMP", 120)

# Colon-separated directories (mounted read-only in the container) holding
# PrusaSlicer / OrcaSlicer user presets, e.g. ~/.config/PrusaSlicer.
SLICER_PROFILE_DIRS = [
    Path(p).resolve()
    for p in os.environ.get("TRIAGE_SLICER_PROFILE_DIRS", "").split(":")
    if p.strip()
]

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
CAMERA_TIMEOUT_SECONDS = 10.0


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)

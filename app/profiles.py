"""Parse and re-export PrusaSlicer / OrcaSlicer profiles.

Supported inputs:
  * PrusaSlicer .ini  - a single exported config or a config bundle
                        (bundles import the active presets named in [presets],
                        or every print/filament/printer section if absent)
  * OrcaSlicer .json  - a user preset (filament / process / machine)
  * OrcaSlicer bundle - .orca_printer / .orca_filament / .orca_bundle (zip of
                        preset .json files; each preset is imported separately)
  * .3mf project      - PrusaSlicer (Metadata/Slic3r_PE.config) or
                        OrcaSlicer (Metadata/project_settings.config)

Export edits the original bytes in place so every setting we did not touch
round-trips unchanged.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from typing import Any

PRUSA_INI = "prusa_ini"
ORCA_JSON = "orca_json"
PRUSA_3MF = "prusa_3mf"
ORCA_3MF = "orca_3mf"

PRUSA_FORMATS = {PRUSA_INI, PRUSA_3MF}
ORCA_FORMATS = {ORCA_JSON, ORCA_3MF}

PRUSA_3MF_CONFIG = "Metadata/Slic3r_PE.config"
ORCA_3MF_CONFIG = "Metadata/project_settings.config"

MAX_BUNDLE_SECTIONS = 30

Value = str | list[str]


class ProfileError(ValueError):
    pass


@dataclass
class ParsedProfile:
    name: str
    fmt: str
    kind: str  # print | filament | printer | config | project
    settings: dict[str, Value]
    raw: bytes
    extra: dict[str, Any] = field(default_factory=dict)


# --- value helpers -----------------------------------------------------------


def display_value(value: Value | None) -> str | None:
    """Collapse a stored value to one string (lists of identical values to one)."""
    if value is None:
        return None
    if isinstance(value, list):
        if value and all(v == value[0] for v in value):
            return str(value[0])
        return ",".join(str(v) for v in value)
    return str(value)


_NUMERIC = re.compile(r"^-?\d+(\.\d+)?%?$")


def _is_numeric_list(text: str) -> bool:
    parts = [p.strip() for p in text.split(",")]
    return len(parts) > 1 and all(_NUMERIC.match(p) for p in parts)


def encode_value(fmt: str, kind: str, old: Value | None, new: str) -> Value:
    """Shape a new scalar value like the old one (per-extruder lists etc.)."""
    if fmt in ORCA_FORMATS:
        if isinstance(old, list):
            return [new] * max(len(old), 1)
        if old is None and kind in ("filament", "project"):
            return [new]
        return new
    # PrusaSlicer stores per-extruder values comma-separated.
    if isinstance(old, str) and _is_numeric_list(old) and "," not in new:
        return ",".join([new] * len(old.split(",")))
    return new


def apply_changes(settings: dict[str, Value], fmt: str, kind: str, changes: list[dict]) -> dict[str, Value]:
    out = dict(settings)
    for ch in changes:
        out[ch["key"]] = encode_value(fmt, kind, out.get(ch["key"]), ch["new_value"])
    return out


# --- PrusaSlicer INI ---------------------------------------------------------

_SECTION = re.compile(r"^\[(.+)\]\s*$")
_KV = re.compile(r"^([A-Za-z0-9_]+)\s*=\s?(.*)$")


def _parse_ini_lines(lines: list[str], prefix: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    for line in lines:
        s = line.rstrip("\r\n")
        if prefix:
            if not s.startswith(prefix):
                continue
            s = s[len(prefix):]
        if not s.strip() or s.lstrip().startswith(("#", ";")):
            continue
        m = _KV.match(s.strip())
        if m:
            out[m.group(1)] = m.group(2)
    return out


def _guess_prusa_kind(settings: dict[str, str]) -> str:
    has_print = "perimeters" in settings
    has_filament = "filament_type" in settings
    has_printer = "bed_shape" in settings
    if sum((has_print, has_filament, has_printer)) > 1:
        return "config"
    if has_print:
        return "print"
    if has_filament:
        return "filament"
    if has_printer:
        return "printer"
    return "config"


def parse_prusa_ini(filename: str, data: bytes) -> list[ParsedProfile]:
    text = data.decode("utf-8-sig", errors="replace")
    lines = text.splitlines()
    sections: dict[str, list[str]] = {}
    current = None
    flat: list[str] = []
    for line in lines:
        m = _SECTION.match(line.strip())
        if m:
            current = m.group(1)
            sections.setdefault(current, [])
            continue
        (sections[current] if current else flat).append(line)

    preset_sections = {k: v for k, v in sections.items() if ":" in k}
    if not preset_sections:
        settings = _parse_ini_lines(lines)
        if not settings:
            raise ProfileError("No 'key = value' settings found in INI file.")
        return [ParsedProfile(_stem(filename), PRUSA_INI, _guess_prusa_kind(settings), settings, data)]

    # Config bundle: pick the active presets if the bundle names them.
    active = _parse_ini_lines(sections.get("presets", []))
    wanted: list[str] = []
    for kind in ("print", "filament", "printer"):
        name = active.get(kind)
        if name and f"{kind}:{name}" in preset_sections:
            wanted.append(f"{kind}:{name}")
    if not wanted:
        wanted = [k for k in preset_sections if k.split(":", 1)[0] in ("print", "filament", "printer")]
    if not wanted:
        raise ProfileError("Config bundle has no print/filament/printer sections.")
    if len(wanted) > MAX_BUNDLE_SECTIONS:
        raise ProfileError(
            f"Bundle has {len(wanted)} presets and no [presets] section naming the active ones. "
            "Export just the presets you are using instead."
        )

    out = []
    for section in wanted:
        kind, name = section.split(":", 1)
        body = [l for l in preset_sections[section] if l.strip()]
        raw = (f"# Extracted from bundle {filename} [{section}]\n" + "\n".join(body) + "\n").encode()
        out.append(ParsedProfile(name, PRUSA_INI, kind, _parse_ini_lines(body), raw))
    return out


def _edit_ini_text(text: str, updates: dict[str, str], prefix: str = "") -> str:
    """Replace `key = value` lines in place; append keys that were missing."""
    seen: set[str] = set()
    out_lines = []
    newline = "\r\n" if "\r\n" in text else "\n"
    for line in text.splitlines():
        body = line[len(prefix):] if prefix and line.startswith(prefix) else (None if prefix else line)
        if body is not None:
            m = _KV.match(body.strip())
            if m and m.group(1) in updates:
                key = m.group(1)
                seen.add(key)
                out_lines.append(f"{prefix}{key} = {updates[key]}")
                continue
        out_lines.append(line)
    for key, value in updates.items():
        if key not in seen:
            out_lines.append(f"{prefix}{key} = {value}")
    return newline.join(out_lines) + newline


# --- OrcaSlicer JSON ---------------------------------------------------------

_ORCA_KIND = {"filament": "filament", "process": "print", "machine": "printer"}


def parse_orca_json(filename: str, data: bytes) -> list[ParsedProfile]:
    try:
        obj = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ProfileError(f"Not valid JSON: {e}") from e
    if not isinstance(obj, dict):
        raise ProfileError("Expected a JSON object (an OrcaSlicer preset).")
    settings = {k: v for k, v in obj.items() if isinstance(v, (str, list))}
    kind = _ORCA_KIND.get(str(obj.get("type", "")), "config")
    if kind == "config" and "filament_type" in obj:
        kind = "filament"
    name = str(obj.get("name") or _stem(filename))
    return [ParsedProfile(name, ORCA_JSON, kind, settings, data, {"inherits": obj.get("inherits", "")})]


# --- OrcaSlicer preset bundles -------------------------------------------------

ORCA_BUNDLE_EXTS = (".orca_printer", ".orca_filament", ".orca_bundle")
ORCA_BUNDLE_INDEX = "bundle_structure.json"
MAX_ORCA_BUNDLE_PRESETS = 60
_FOLDER_KIND = {"machine": "printer", "printer": "printer", "filament": "filament",
                "process": "print", "print": "print"}


def parse_orca_bundle(filename: str, data: bytes) -> list[ParsedProfile]:
    """Import each preset in an OrcaSlicer bundle (a zip of preset .json files).

    The archive layout isn't documented, so this doesn't depend on it: every
    .json member that is a preset object is imported, and its kind comes from
    the preset's own "type" field, falling back to the folder it sits in. Each
    preset is stored as a standalone OrcaSlicer .json, so export produces a
    file that can be imported with File > Import > Import Configs.
    """
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise ProfileError("Not a valid OrcaSlicer preset bundle (expected a zip archive).") from e

    out: list[ParsedProfile] = []
    for info in zf.infolist():
        member = info.filename
        base = member.rsplit("/", 1)[-1]
        if info.is_dir() or not base.lower().endswith(".json") or base == ORCA_BUNDLE_INDEX:
            continue
        if info.file_size > 5 * 1024 * 1024:
            continue
        raw = zf.read(member)
        try:
            obj = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(obj, dict):
            continue
        folders = [p.lower() for p in member.split("/")[:-1]]
        kind = _ORCA_KIND.get(str(obj.get("type", "")))
        if kind is None:
            kind = next((_FOLDER_KIND[f] for f in reversed(folders) if f in _FOLDER_KIND), None)
        if kind is None:
            continue  # metadata or something else that isn't a preset
        settings = {k: v for k, v in obj.items() if isinstance(v, (str, list))}
        name = str(obj.get("name") or _stem(base))
        out.append(ParsedProfile(name, ORCA_JSON, kind, settings, raw,
                                 {"inherits": obj.get("inherits", ""), "bundle_member": member}))

    if not out:
        raise ProfileError("No OrcaSlicer presets found in this bundle.")
    if len(out) > MAX_ORCA_BUNDLE_PRESETS:
        raise ProfileError(
            f"This bundle has {len(out)} presets. Export a bundle with only the printer, filament and "
            "process you used, or save the project as a .3mf and upload that instead."
        )
    order = {"printer": 0, "filament": 1, "print": 2}
    out.sort(key=lambda p: (order.get(p.kind, 3), p.name.lower()))
    return out


# --- 3MF projects ------------------------------------------------------------


def parse_3mf(filename: str, data: bytes) -> list[ParsedProfile]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise ProfileError("Not a valid .3mf (zip) file.") from e
    names = set(zf.namelist())
    if PRUSA_3MF_CONFIG in names:
        text = zf.read(PRUSA_3MF_CONFIG).decode("utf-8", errors="replace")
        settings = _parse_ini_lines(text.splitlines(), prefix="; ")
        return [ParsedProfile(_stem(filename), PRUSA_3MF, "project", settings, data)]
    if ORCA_3MF_CONFIG in names:
        try:
            obj = json.loads(zf.read(ORCA_3MF_CONFIG).decode("utf-8"))
        except json.JSONDecodeError as e:
            raise ProfileError(f"Project settings in .3mf are not valid JSON: {e}") from e
        settings = {k: v for k, v in obj.items() if isinstance(v, (str, list))}
        return [ParsedProfile(_stem(filename), ORCA_3MF, "project", settings, data)]
    raise ProfileError("This .3mf has no PrusaSlicer or OrcaSlicer settings (was it exported by another tool?).")


def _rewrite_zip_entry(data: bytes, entry: str, content: bytes) -> bytes:
    src = zipfile.ZipFile(io.BytesIO(data))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            payload = content if info.filename == entry else src.read(info.filename)
            dst.writestr(info, payload)
    return buf.getvalue()


# --- public API --------------------------------------------------------------


def _stem(filename: str) -> str:
    base = filename.rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[0] if "." in base else base


def parse_upload(filename: str, data: bytes) -> list[ParsedProfile]:
    lower = filename.lower()
    if lower.endswith(".ini"):
        return parse_prusa_ini(filename, data)
    if lower.endswith(".json"):
        return parse_orca_json(filename, data)
    if lower.endswith(".3mf"):
        return parse_3mf(filename, data)
    if lower.endswith(ORCA_BUNDLE_EXTS):
        return parse_orca_bundle(filename, data)
    raise ProfileError(
        "Unsupported file type. Upload a PrusaSlicer .ini, an OrcaSlicer .json or preset bundle "
        "(.orca_printer / .orca_filament), or a .3mf project."
    )


def export_profile(profile: dict, changes: list[dict]) -> tuple[str, bytes, str]:
    """Return (filename, bytes, media_type) with accepted changes applied."""
    fmt, kind, raw = profile["fmt"], profile["kind"], profile["raw"]
    merged = apply_changes(profile["settings"], fmt, kind, changes)
    updates = {ch["key"]: merged[ch["key"]] for ch in changes}
    stem = _safe_filename(profile["name"]) + "-triage"

    if fmt == PRUSA_INI:
        text = raw.decode("utf-8-sig", errors="replace")
        header = "".join(
            f"# Print Triage: {c['key']} {c['old_value'] or '(unset)'} -> {c['new_value']}\n" for c in changes
        )
        body = _edit_ini_text(text, {k: display_value(v) or "" for k, v in updates.items()})
        return f"{stem}.ini", (header + body).encode(), "text/plain"

    if fmt == ORCA_JSON:
        obj = json.loads(raw.decode("utf-8-sig"))
        obj.update(updates)
        if "name" in obj:
            obj["name"] = f"{obj['name']} (triage)"
        return f"{stem}.json", (json.dumps(obj, indent=4) + "\n").encode(), "application/json"

    if fmt == PRUSA_3MF:
        zf = zipfile.ZipFile(io.BytesIO(raw))
        text = zf.read(PRUSA_3MF_CONFIG).decode("utf-8", errors="replace")
        edited = _edit_ini_text(text, {k: display_value(v) or "" for k, v in updates.items()}, prefix="; ")
        return f"{stem}.3mf", _rewrite_zip_entry(raw, PRUSA_3MF_CONFIG, edited.encode()), "model/3mf"

    if fmt == ORCA_3MF:
        zf = zipfile.ZipFile(io.BytesIO(raw))
        obj = json.loads(zf.read(ORCA_3MF_CONFIG).decode("utf-8"))
        obj.update(updates)
        content = (json.dumps(obj, indent=4) + "\n").encode()
        return f"{stem}.3mf", _rewrite_zip_entry(raw, ORCA_3MF_CONFIG, content), "model/3mf"

    raise ProfileError(f"Unknown profile format {fmt!r}")


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip(" .")
    return cleaned[:80] or "profile"


_SECRET_KEY = re.compile(r"apikey|api_key|password|passwd|token|secret|printhost_user|printhost_cafile|print_host", re.I)
REDACTED = "[hidden by Print Triage]"


def is_secret_key(key: str) -> bool:
    return bool(_SECRET_KEY.search(key))


def redact(settings: dict[str, str | None]) -> dict[str, str | None]:
    """Hide printer-host credentials/addresses before showing or sending settings."""
    return {k: (REDACTED if v and is_secret_key(k) else v) for k, v in settings.items()}


def dialect(fmt: str) -> str:
    return "PrusaSlicer" if fmt in PRUSA_FORMATS else "OrcaSlicer"


def material_of(settings: dict[str, Value]) -> str:
    return display_value(settings.get("filament_type")) or ""

"""Chat-based troubleshooting with Claude.

Conversation history is stored append-only in `messages` and replayed
verbatim on every turn (thinking blocks included), which keeps prompt caching
effective. Case context (material, attached profiles, step log, change
statuses) is injected as a mid-conversation system message only when it has
changed since the model last saw it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import defaultdict
from typing import Any, AsyncIterator

import anthropic

from . import config, db, images, profiles, safety

SYSTEM_PROMPT = """\
You are Print Triage, a 3D-printing troubleshooting assistant that works alongside PrusaSlicer and \
OrcaSlicer. You help the user diagnose print failures (warping, stringing, layer shifts, under/over-\
extrusion, poor adhesion, elephant's foot, bridging and overhang problems, clogs, ringing, and so on) \
and arrive at safe, specific fixes.

How to work:
- Diagnose before prescribing. If key facts are missing (printer, nozzle, material and brand, bed \
surface, enclosure, ambient conditions, where on the part and at which layer the defect appears, \
whether it is new), ask, at most two or three questions at a time.
- When images are attached, describe concretely what you see that matters for the diagnosis and say \
how confident you are. Camera snapshots are often low resolution or poorly lit; say so if that limits \
what you can tell.
- Work from the most likely, cheapest, and safest checks toward more invasive ones (e.g. for warping: \
bed cleanliness and surface, first-layer squish, bed and nozzle temperature, part-cooling fan, drafts \
and enclosure, brim or mouse ears, part orientation and geometry). Change one or two variables per \
iteration so the outcome can be attributed.
- Read the step log and past cases before suggesting anything. Do not repeat a step that already \
failed unless you explain what is different this time.
- Record every concrete action you recommend with log_troubleshooting_step, and record the result \
with update_troubleshooting_step when the user reports back.
- Slicer setting changes go through propose_setting_change only. Read the current value with \
get_profile_settings first and use the exact key name of that profile's dialect (PrusaSlicer and \
OrcaSlicer name settings differently). A proposal is pending until the user accepts it in the side \
panel; never say a change has been applied. If no profile is attached, tell the user which setting \
to change and where to find it in their slicer, or ask them to upload the profile.
- If a proposal is rejected by the safety check, do not try to get around it. Explain the limit or \
suggest a smaller step.
- Raise safety concerns when relevant: PTFE-lined hotends above about 240°C, fumes from ABS/ASA/PC/PA, \
enclosure heat causing PLA heat creep, wiring, heater cartridge and thermistor faults. Never suggest \
disabling thermal runaway protection or other firmware safety features, and never suggest editing \
custom G-code or firmware limits through this tool.
- When the problem is solved, call update_case with status "resolved" and a short resolution summary \
so future cases can learn from it.

Style: concise and practical. Use short lists for steps. Give concrete numbers with units. Plain \
markdown only (no tables wider than four columns)."""

# --- tools -------------------------------------------------------------------


def _tool(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    return {
        "name": name,
        "description": description,
        "eager_input_streaming": True,
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": required if required is not None else list(properties),
            "additionalProperties": False,
        },
    }


NULLABLE_STR = {"type": ["string", "null"]}
STEP_OUTCOMES = ["suggested", "in_progress", "helped", "partially_helped", "no_effect", "made_worse", "skipped"]
STEP_CATEGORIES = ["inspection", "mechanical", "bed_surface", "temperature", "cooling", "adhesion_aid",
                   "speed", "retraction", "flow", "filament", "environment", "slicer_other", "firmware", "other"]

TOOLS = [
    _tool(
        "get_profile_settings",
        "Read settings from a slicer profile attached to this case. Values reflect changes the user "
        "has already accepted. Pass exact keys, a substring search, or neither for a curated "
        "troubleshooting summary.",
        {
            "profile_id": {"type": "integer", "description": "Profile id from the case context."},
            "keys": {"type": ["array", "null"], "items": {"type": "string"}, "description": "Exact setting keys."},
            "search": {**NULLABLE_STR, "description": "Case-insensitive substring to match against keys."},
        },
    ),
    _tool(
        "propose_setting_change",
        "Propose one setting change for an attached profile. Safety-checked against material and "
        "hardware limits and maximum step sizes, then shown to the user, who must accept it before it "
        "is included in the exported profile.",
        {
            "profile_id": {"type": "integer"},
            "key": {"type": "string", "description": "Exact setting key in the profile's dialect."},
            "new_value": {"type": "string", "description": "New value as a plain string, e.g. '245' or '0.96'."},
            "reason": {"type": "string", "description": "One or two sentences: why, and the expected effect."},
        },
    ),
    _tool(
        "log_troubleshooting_step",
        "Record a troubleshooting action in the case log (something to try or check).",
        {
            "category": {"type": "string", "enum": STEP_CATEGORIES},
            "action": {"type": "string", "description": "Specific action, e.g. 'Clean PEI sheet with dish soap and water'."},
            "outcome": {"type": "string", "enum": STEP_OUTCOMES},
            "notes": NULLABLE_STR,
        },
    ),
    _tool(
        "update_troubleshooting_step",
        "Record the result of a logged step once the user reports back.",
        {
            "step_id": {"type": "integer"},
            "outcome": {"type": "string", "enum": STEP_OUTCOMES},
            "notes": NULLABLE_STR,
        },
    ),
    _tool(
        "search_past_cases",
        "Search previous troubleshooting cases (other than this one) with their steps and resolutions.",
        {
            "query": {**NULLABLE_STR, "description": "Words to match in title, symptom, or resolution."},
            "material": {**NULLABLE_STR, "description": "Filter by material, e.g. PETG."},
        },
    ),
    _tool(
        "update_case",
        "Update case details as they become known, or mark the case resolved with a resolution summary.",
        {
            "title": NULLABLE_STR,
            "material": NULLABLE_STR,
            "printer": NULLABLE_STR,
            "symptom": NULLABLE_STR,
            # Strict schemas reject `enum` combined with a type list; use anyOf for nullable enums.
            "status": {"anyOf": [{"type": "string", "enum": ["open", "resolved"]}, {"type": "null"}]},
            "resolution": NULLABLE_STR,
        },
    ),
]

SUMMARY_KEYS = [
    # PrusaSlicer
    "filament_type", "filament_settings_id", "print_settings_id", "printer_settings_id", "printer_model",
    "nozzle_diameter", "temperature", "first_layer_temperature", "bed_temperature",
    "first_layer_bed_temperature", "min_fan_speed", "max_fan_speed", "bridge_fan_speed",
    "disable_fan_first_layers", "fan_always_on", "cooling", "extrusion_multiplier",
    "filament_max_volumetric_speed", "first_layer_height", "layer_height", "first_layer_speed",
    "perimeter_speed", "external_perimeter_speed", "infill_speed", "travel_speed", "brim_width",
    "brim_type", "skirts", "retract_length", "retract_speed", "retract_lift", "z_offset",
    "perimeters", "fill_density", "support_material", "elefant_foot_compensation",
    # OrcaSlicer
    "nozzle_temperature", "nozzle_temperature_initial_layer", "hot_plate_temp",
    "hot_plate_temp_initial_layer", "textured_plate_temp", "textured_plate_temp_initial_layer",
    "cool_plate_temp", "eng_plate_temp", "curr_bed_type", "fan_min_speed", "fan_max_speed",
    "overhang_fan_speed", "close_fan_the_first_x_layers", "reduce_fan_stop_start_freq",
    "filament_flow_ratio", "initial_layer_print_height", "initial_layer_speed", "outer_wall_speed",
    "inner_wall_speed", "sparse_infill_speed", "travel_speed", "wall_loops", "sparse_infill_density",
    "enable_support", "retraction_length", "retraction_speed", "z_hop", "filament_retraction_length",
    "elefant_foot_compensation", "chamber_temperatures", "activate_chamber_temp_control",
]


def _effective_settings(profile: dict) -> dict:
    return profiles.apply_changes(profile["settings"], profile["fmt"], profile["kind"],
                                  db.accepted_changes(profile["id"]))


def _case_material(case: dict) -> str:
    if case["material"]:
        return case["material"]
    for p in db.list_profiles(case["id"]):
        mat = profiles.material_of(p["settings"])
        if mat:
            return mat
    return ""


def _err(message: str) -> tuple[str, bool]:
    return json.dumps({"error": message}), True


def _check(inp: Any, spec: dict[str, type | tuple]) -> str | None:
    """Validate tool input shape (eager streaming means the server does not)."""
    if not isinstance(inp, dict):
        return "INVALID_JSON: tool input was not an object"
    for key, typ in spec.items():
        if key not in inp:
            return f"INVALID_JSON: missing field '{key}'"
        if not isinstance(inp[key], typ):
            return f"INVALID_JSON: field '{key}' has the wrong type"
    return None


def run_tool(case_id: int, name: str, inp: Any) -> tuple[str, bool]:
    """Execute a tool call. Returns (result_json, is_error)."""
    case = db.get_case(case_id)
    if case is None:
        return _err("case no longer exists")

    if name == "get_profile_settings":
        if problem := _check(inp, {"profile_id": int, "keys": (list, type(None)), "search": (str, type(None))}):
            return _err(problem)
        p = db.get_profile(inp["profile_id"])
        if not p or p["case_id"] != case_id:
            return _err(f"No profile {inp['profile_id']} on this case.")
        settings = _effective_settings(p)
        if inp["keys"]:
            picked = {k: profiles.display_value(settings.get(k)) for k in inp["keys"] if isinstance(k, str)}
        elif inp["search"]:
            needle = inp["search"].lower()
            picked = {k: profiles.display_value(v) for k, v in settings.items() if needle in k.lower()}
        else:
            picked = {k: profiles.display_value(settings[k]) for k in SUMMARY_KEYS if k in settings}
        if len(picked) > 120:
            picked = dict(list(picked.items())[:120])
            picked["_truncated"] = "more keys matched; narrow the search"
        picked = profiles.redact(picked)
        result = {"profile_id": p["id"], "dialect": profiles.dialect(p["fmt"]), "kind": p["kind"], "settings": picked}
        if p["fmt"] == profiles.ORCA_JSON:
            result["note"] = "OrcaSlicer user presets store only overrides; keys missing here come from the parent preset."
        return json.dumps(result), False

    if name == "propose_setting_change":
        if problem := _check(inp, {"profile_id": int, "key": str, "new_value": str, "reason": str}):
            return _err(problem)
        p = db.get_profile(inp["profile_id"])
        if not p or p["case_id"] != case_id:
            return _err(f"No profile {inp['profile_id']} on this case.")
        current = profiles.display_value(_effective_settings(p).get(inp["key"]))
        material = _case_material(case)
        v = safety.validate_change(inp["key"], inp["new_value"], current, material)
        if not v.ok:
            return _err(f"Rejected by safety check: {v.note}")
        if current is not None and current == v.value:
            return _err(f"{inp['key']} is already {current}.")
        db.execute(
            "UPDATE changes SET status = 'superseded' WHERE profile_id = ? AND key = ? AND status = 'pending'",
            (p["id"], inp["key"]),
        )
        change_id = db.execute(
            "INSERT INTO changes (case_id, profile_id, key, old_value, new_value, reason, note, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (case_id, p["id"], inp["key"], current, v.value, inp["reason"], v.note, db.now()),
        )
        out = {"change_id": change_id, "status": "pending user approval", "key": inp["key"],
               "old_value": current, "new_value": v.value}
        if current is None:
            out["warning"] = "Key not present in this profile; it will be added. Double-check the key name."
        if v.note:
            out["note"] = v.note
        return json.dumps(out), False

    if name == "log_troubleshooting_step":
        if problem := _check(inp, {"category": str, "action": str, "outcome": str, "notes": (str, type(None))}):
            return _err(problem)
        ts = db.now()
        step_id = db.execute(
            "INSERT INTO steps (case_id, category, action, outcome, notes, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (case_id, inp["category"], inp["action"], inp["outcome"], inp["notes"] or "", ts, ts),
        )
        return json.dumps({"step_id": step_id}), False

    if name == "update_troubleshooting_step":
        if problem := _check(inp, {"step_id": int, "outcome": str, "notes": (str, type(None))}):
            return _err(problem)
        step = db.row("SELECT * FROM steps WHERE id = ? AND case_id = ?", (inp["step_id"], case_id))
        if not step:
            return _err(f"No step {inp['step_id']} on this case.")
        notes = inp["notes"] if inp["notes"] is not None else step["notes"]
        db.execute("UPDATE steps SET outcome = ?, notes = ?, updated_at = ? WHERE id = ?",
                   (inp["outcome"], notes, db.now(), step["id"]))
        return json.dumps({"step_id": step["id"], "outcome": inp["outcome"]}), False

    if name == "search_past_cases":
        if problem := _check(inp, {"query": (str, type(None)), "material": (str, type(None))}):
            return _err(problem)
        return json.dumps(search_cases(case_id, inp["query"], inp["material"])), False

    if name == "update_case":
        spec = {k: (str, type(None)) for k in ("title", "material", "printer", "symptom", "status", "resolution")}
        if problem := _check(inp, spec):
            return _err(problem)
        if inp["status"] not in (None, "open", "resolved"):
            return _err("status must be 'open' or 'resolved'")
        db.update_case(case_id, **{k: inp[k] for k in spec})
        return json.dumps({"ok": True}), False

    return _err(f"Unknown tool {name}")


def search_cases(exclude_id: int, query: str | None, material: str | None) -> list[dict]:
    sql = "SELECT * FROM cases WHERE id != ?"
    params: list[Any] = [exclude_id]
    if material:
        sql += " AND material LIKE ?"
        params.append(f"%{material}%")
    found = db.rows(sql + " ORDER BY updated_at DESC LIMIT 200", tuple(params))
    if query:
        words = [w.lower() for w in query.split() if len(w) > 2]
        def score(c: dict) -> int:
            hay = f"{c['title']} {c['symptom']} {c['resolution']}".lower()
            return sum(w in hay for w in words)
        found = [c for c in found if score(c) > 0]
        found.sort(key=score, reverse=True)
    out = []
    for c in found[:8]:
        steps = db.rows("SELECT category, action, outcome, notes FROM steps WHERE case_id = ? ORDER BY id", (c["id"],))
        changes = db.rows("SELECT key, old_value, new_value, status FROM changes WHERE case_id = ?"
                          " AND status IN ('accepted', 'rejected') ORDER BY id", (c["id"],))
        out.append({k: c[k] for k in ("id", "title", "material", "printer", "symptom", "status", "resolution")}
                   | {"steps": steps, "setting_changes": changes})
    return out


# --- case context ------------------------------------------------------------


def build_context(case_id: int) -> str:
    case = db.get_case(case_id)
    assert case is not None
    lines = [
        "Case context (updated):",
        f"- Case #{case['id']}: {case['title']} [{case['status']}]",
        f"- Material: {_case_material(case) or 'unknown'} | Printer: {case['printer'] or 'unknown'}",
    ]
    if case["symptom"]:
        lines.append(f"- Symptom: {case['symptom']}")
    profs = db.list_profiles(case_id)
    if profs:
        lines.append("Attached slicer profiles:")
        for p in profs:
            mat = profiles.material_of(p["settings"])
            extra = f", filament_type={mat}" if mat else ""
            lines.append(f"- profile_id={p['id']}: \"{p['name']}\" ({profiles.dialect(p['fmt'])} {p['kind']}, "
                         f"{len(p['settings'])} keys{extra})")
    else:
        lines.append("No slicer profiles attached.")
    changes = db.rows("SELECT * FROM changes WHERE case_id = ? AND status != 'superseded' ORDER BY id", (case_id,))
    if changes:
        lines.append("Proposed setting changes:")
        for c in changes:
            lines.append(f"- change {c['id']}: profile {c['profile_id']} {c['key']} "
                         f"{c['old_value']} -> {c['new_value']} [{c['status']}]")
    steps = db.rows("SELECT * FROM steps WHERE case_id = ? ORDER BY id", (case_id,))
    if steps:
        lines.append("Troubleshooting log:")
        for s in steps:
            note = f" ({s['notes']})" if s["notes"] else ""
            lines.append(f"- step {s['id']} [{s['category']}] {s['action']}: {s['outcome']}{note}")
    return "\n".join(lines)


# --- conversation --------------------------------------------------------------


def to_api_messages(stored: list[dict]) -> list[dict]:
    """Expand stored history into API messages (image placeholders -> base64).

    A mid-conversation system message must directly precede an assistant turn
    or end the array. A turn that failed (API error, refusal) leaves its
    context message followed by the next user message, so system messages are
    held back until the next assistant turn or the end. Each one is a full case
    snapshot, so only the newest pending one is kept. This only affects messages
    after the last assistant turn and is deterministic, so replayed history
    stays byte-identical across requests.
    """
    out: list[dict] = []
    pending_system: Any = None
    for m in stored:
        role, content = m["role"], m["content"]
        if role == "system":
            pending_system = content
            continue
        if role == "assistant" and pending_system is not None:
            out.append({"role": "system", "content": pending_system})
            pending_system = None
        if isinstance(content, list):
            content = [
                images.image_block(b["image_id"]) if b.get("type") == "triage_image" else b
                for b in content
            ]
        out.append({"role": role, "content": content})
    if pending_system is not None:
        out.append({"role": "system", "content": pending_system})
    return out


_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
_client: anthropic.AsyncAnthropic | None = None


def get_client() -> anthropic.AsyncAnthropic:
    global _client
    if _client is None:
        _client = anthropic.AsyncAnthropic()
    return _client


def _api_error_message(e: Exception) -> str:
    if isinstance(e, anthropic.AuthenticationError):
        return "Anthropic authentication failed. Set ANTHROPIC_API_KEY for the container."
    if isinstance(e, anthropic.RateLimitError):
        return "Rate limited by the Anthropic API. Wait a moment and try again."
    if isinstance(e, anthropic.APIStatusError):
        return f"Anthropic API error ({e.status_code}): {e.message}"
    if isinstance(e, anthropic.APIConnectionError):
        return "Could not reach the Anthropic API. Check the container's network access."
    return f"{e.__class__.__name__}: {e}"


async def chat_turn(case_id: int, text: str, image_ids: list[int]) -> AsyncIterator[dict]:
    """Run one user turn (including any tool calls) and yield UI events."""
    lock = _locks[case_id]
    if lock.locked():
        yield {"type": "error", "message": "This case is already answering a message."}
        return
    async with lock:
        user_content: list[dict] = [{"type": "triage_image", "image_id": i} for i in image_ids]
        user_content.append({"type": "text", "text": text or "(see attached image)"})
        entries: list[tuple[str, Any]] = [("user", user_content)]

        context = build_context(case_id)
        digest = hashlib.sha256(context.encode()).hexdigest()
        case = db.get_case(case_id)
        if case and case["context_hash"] != digest:
            entries.append(("system", context))
            db.update_case(case_id, context_hash=digest)
        db.append_messages(case_id, entries)

        json_retries = 0
        for _ in range(config.MAX_TOOL_ITERATIONS):
            messages = to_api_messages(db.get_messages(case_id))
            try:
                async with get_client().beta.messages.stream(
                    model=config.MODEL,
                    max_tokens=64000,
                    system=SYSTEM_PROMPT,
                    tools=TOOLS,
                    messages=messages,
                    thinking={"type": "adaptive", "display": "summarized"},
                    output_config={"effort": config.EFFORT},
                    cache_control={"type": "ephemeral"},
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks="default",
                ) as stream:
                    async for event in stream:
                        if event.type == "content_block_delta":
                            if event.delta.type == "text_delta":
                                yield {"type": "text", "text": event.delta.text}
                            elif event.delta.type == "thinking_delta":
                                yield {"type": "thinking", "text": event.delta.thinking}
                        elif event.type == "content_block_start" and event.content_block.type == "text":
                            yield {"type": "text_start"}
                    final = await stream.get_final_message()
                json_retries = 0
            except ValueError:
                # Tool input JSON the SDK could not parse; re-issue the turn (bounded).
                json_retries += 1
                if json_retries > 2:
                    yield {"type": "error", "message": "The assistant produced malformed tool input repeatedly."}
                    return
                continue
            except anthropic.APIError as e:
                yield {"type": "error", "message": _api_error_message(e)}
                return
            except TypeError as e:
                if "authentication" not in str(e):
                    raise
                yield {"type": "error", "message": "No Anthropic credentials configured. "
                       "Set ANTHROPIC_API_KEY for the container and restart it."}
                return

            content = [b.to_dict(exclude_none=True) for b in final.content]

            if final.stop_reason == "refusal":
                yield {"type": "error", "message": "The assistant declined to continue this request."}
                return
            if final.stop_reason == "pause_turn":
                db.append_messages(case_id, [("assistant", content)])
                continue

            tool_uses = [b for b in final.content if b.type == "tool_use"]
            if not tool_uses:
                db.append_messages(case_id, [("assistant", content)])
                break
            if final.stop_reason == "max_tokens":
                yield {"type": "error", "message": "Response was cut off mid tool call; please retry."}
                return

            results = []
            for block in tool_uses:
                result, is_error = run_tool(case_id, block.name, block.input)
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": result,
                                "is_error": is_error})
                yield {"type": "tool", "name": block.name, "input": block.input,
                       "result": json.loads(result), "is_error": is_error}
            db.append_messages(case_id, [("assistant", content), ("user", results)])
            # The model just changed state itself; it already knows, so don't re-announce it.
            db.update_case(case_id, context_hash=hashlib.sha256(build_context(case_id).encode()).hexdigest())
        else:
            yield {"type": "error", "message": "Stopped after too many tool calls in one turn."}
        yield {"type": "done"}


def transcript(case_id: int) -> list[dict]:
    """Flatten stored history into display items for the UI."""
    items: list[dict] = []
    tool_inputs: dict[str, dict] = {}
    for m in db.get_messages(case_id):
        role, content = m["role"], m["content"]
        if role == "system":
            continue
        if isinstance(content, str):
            items.append({"role": role, "kind": "text", "text": content})
            continue
        for b in content:
            t = b.get("type")
            if t == "triage_image":
                items.append({"role": role, "kind": "image", "image_id": b["image_id"]})
            elif t == "text":
                items.append({"role": role, "kind": "text", "text": b["text"]})
            elif t == "tool_use":
                tool_inputs[b["id"]] = b
            elif t == "tool_result":
                use = tool_inputs.get(b["tool_use_id"], {})
                try:
                    result = json.loads(b.get("content") or "{}")
                except (TypeError, json.JSONDecodeError):
                    result = {}
                items.append({"role": "assistant", "kind": "tool", "name": use.get("name"),
                              "input": use.get("input"), "result": result, "is_error": b.get("is_error", False)})
    return items

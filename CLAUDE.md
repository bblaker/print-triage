# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt   # setup
.venv/bin/python -m pytest                                               # all tests
.venv/bin/python -m pytest tests/test_safety.py::test_flow_ratio_limits  # single test
TRIAGE_DATA_DIR=./data .venv/bin/uvicorn app.main:app --reload           # dev server :8000
docker compose up -d --build                                             # container (needs ANTHROPIC_API_KEY)
```

The tests never call the real API. `tests/test_api.py` swaps `assistant.get_client` for a
`FakeClient` that replays scripted responses and records each request's `messages`.
`tests/conftest.py::app_env` points `TRIAGE_DATA_DIR` at a temp dir and reloads `app.config`.
Modules must therefore read settings as `config.X` at call time and never use
`from config import X`.

## Architecture

Python FastAPI backend (`app/`) and a vanilla-JS single-page frontend (`app/static/`, no build
step). Data lives in SQLite (`app/db.py`, raw SQL, one connection per operation). Images are JPEG
files under `$TRIAGE_DATA_DIR/images`.

How a chat turn flows, in `app/assistant.py::chat_turn`:
1. The user turn is stored with image placeholders, `{"type": "triage_image", "image_id": N}`.
   `to_api_messages` turns them into base64 blocks on every request.
2. `build_context()` renders the case state: material, attached profiles with their ids, change
   statuses and the step log. The text is hashed. If the hash differs from
   `cases.context_hash`, the context is appended as a **mid-conversation `role: "system"`
   message**. Edits the user makes in the UI (accepting a change, updating a step's outcome)
   reach the model this way. After tool calls the hash is refreshed so the model isn't told
   about its own changes again.
3. A manual streaming tool loop runs on `client.beta.messages.stream`. It uses adaptive
   thinking with a summarized display, prompt caching, and the server-side refusal fallback
   (`fallbacks="default"`). Tools are `strict` and use `eager_input_streaming`, so `run_tool`
   validates input shapes itself with `_check`.
4. The `messages` table is an **append-only** record of the API history and is replayed
   verbatim, thinking blocks included. Store blocks with `to_dict(exclude_none=True)`. Never
   edit or delete earlier rows: that breaks prompt caching and preserved-thinking validation.
   An assistant turn and its tool results are appended together in one transaction.

Setting changes are gated twice:
- `safety.validate_change` checks material and hardware ranges, the largest step allowed per
  suggestion, and the block list (`*_gcode`, `machine_max_*`, bed geometry, preset identity).
  A rejection goes back to the model as an `is_error` tool result.
- Changes that pass are stored as `pending`. Only changes the user marks `accepted` are applied
  by `get_profile_settings` and the export. A new proposal for the same key marks the older
  pending one `superseded`.

`app/profiles.py` covers two slicer dialects and four storage formats:
- PrusaSlicer `.ini` files and `.3mf` files containing `Metadata/Slic3r_PE.config`
  (`; key = value` lines).
- OrcaSlicer `.json` presets and `.3mf` files containing `Metadata/project_settings.config`
  (JSON).
- OrcaSlicer preset bundles (`.orca_printer` / `.orca_filament` / `.orca_bundle`, zip archives).
  The archive layout isn't documented, so `parse_orca_bundle` doesn't rely on it. It imports every
  `.json` member that is a preset, classifies it by its `type` field (falling back to the folder
  name), and skips `bundle_structure.json`. Each preset becomes a separate `orca_json` profile,
  so export produces a standalone `.json`, not a rebuilt bundle.

Export edits the original `raw` bytes in place, so keys nobody touched round-trip unchanged.
`encode_value` keeps each value's shape: Orca values are often lists of strings, and Prusa
per-extruder values are comma-separated.

Setting key names differ between dialects (Prusa `temperature` vs Orca `nozzle_temperature`).
When adding a safety rule, add both spellings to the key sets in `safety.py`.

Slicer folder import is limited to `TRIAGE_SLICER_PROFILE_DIRS`. Paths are resolved and checked
with `is_relative_to`.

## Dependency note

`opentelemetry-api` is pinned `<1.46`. FastAPI 0.165.1's built-in telemetry calls the older
`get_logger` signature and crashes every request on 1.46.

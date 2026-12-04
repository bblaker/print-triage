# Contributing

Thanks for helping improve Print Triage.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
TRIAGE_DATA_DIR=./data .venv/bin/uvicorn app.main:app --reload   # http://localhost:8000
```

The tests use a scripted stand-in for the Claude client, so they need no API key. To try the chat
for real, copy `.env.example` to `.env` and set `ANTHROPIC_API_KEY`.

## Guidelines

- **Keep the conversation history append-only.** The `messages` table is replayed to the API
  verbatim on every turn. Editing or deleting earlier rows breaks prompt caching and the API's
  checks on replayed thinking blocks. See `CLAUDE.md` for how a turn flows.
- **Safety rules cover both slicers.** PrusaSlicer and OrcaSlicer name the same setting
  differently, for example `temperature` and `nozzle_temperature`. When you add or change a
  rule in `app/safety.py`, add both names and a test in `tests/test_safety.py`.
- **New profile formats need round-trip tests.** Export must write every setting that wasn't
  changed back exactly as it was. Add a test in `tests/test_profiles.py` that imports a sample,
  applies a change, and checks the output.
- **Never commit real profiles without redacting them first.** Printer profiles can contain API
  keys and network addresses (`printhost_apikey`, `print_host`).
- **The frontend has no build step.** Keep it plain HTML, CSS and JavaScript in `app/static/`.

## Pull requests

- Keep each change focused, and describe what you tested.
- Make sure `pytest` passes and `docker build .` succeeds.
- Add an entry under **Unreleased** in `CHANGELOG.md` for any change a user would notice.

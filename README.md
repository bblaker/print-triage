# Print Triage

A self-hosted companion app for **PrusaSlicer** and **OrcaSlicer** that helps diagnose 3D-print
problems through chat. You describe the problem, attach photos or a printer-camera snapshot, and
upload your slicer profile. The assistant (Claude) works through the problem step by step,
keeps a troubleshooting log, and proposes safety-checked setting changes. You accept or reject
each one, then export an updated profile to import back into your slicer.

## Features

- **Chat-based debugging.** A conversation per case, such as "PETG keeps warping". The assistant
  works through the likely causes in order: bed surface and cleanliness, first layer,
  temperatures, cooling, drafts and enclosure, brims, and geometry. It changes one or two
  variables at a time.
- **Photos and cameras.** Upload, paste, or drag photos, or save camera URLs and attach a live
  snapshot. JPEG snapshot URLs and MJPEG streams both work, so OctoPrint, Mainsail, Fluidd,
  PrusaLink and most IP cameras are supported.
- **Profile import.**
  - PrusaSlicer `.ini` files: a single exported config, or a config bundle. For a bundle, the
    active presets named in `[presets]` are imported.
  - OrcaSlicer `.json` user presets (filament, process, machine) and preset bundles
    (`.orca_printer`, `.orca_filament`).
  - `.3mf` projects from either slicer.
  - Presets read directly from your slicer's config folder when it is mounted into the
    container.
- **Safe suggestions.** Every proposed change goes through `app/safety.py`:
  - Temperature ranges per material (PLA, PETG, ABS, ASA, TPU, PA, PC, …).
  - Hotend and bed ceilings for your hardware.
  - Limits on how far one suggestion can move a setting: ±15 °C, ±0.05 flow, ±50 % speed, and
    so on.
  - A block list for custom G-code, firmware limits and bed geometry.

  Nothing is applied until you accept it.
- **Troubleshooting log.** Each step is recorded with its outcome (helped, no effect, made
  worse, …). You can update the log yourself too. The assistant reads it, along with past cases,
  so it doesn't repeat fixes that already failed. Each case can be downloaded as a Markdown
  report.
- **Export.** Download a profile with the accepted changes applied, in its original format
  (`.ini`, `.json` or `.3mf`), or download every profile on a case as a zip. All untouched
  settings are written back byte-for-byte. Exported OrcaSlicer presets are renamed
  `… (triage)` so they don't overwrite your original.

## Getting your profiles to share

Upload the print, filament and printer settings you actually printed with. The same
instructions are in the app under **How do I get my profile?**

### PrusaSlicer

1. **Best:** select the printer, filament and print presets you used, then choose
   **File → Export → Export Config…** (Ctrl+E). This writes one `.ini` with all three, including
   unsaved changes.
2. **For a problem with one model:** **File → Save Project As…**, then upload the `.3mf`.
3. **Saved presets:** **Help → Show Configuration Folder**, then look in `print/`, `filament/`
   and `printer/` for `.ini` files.
4. **Config bundle:** **File → Export → Export Config Bundle…** also works. Print Triage imports
   the presets that were selected when you exported.

### OrcaSlicer

1. **Best:** **File → Save Project As…**, then upload the `.3mf`. It holds the complete printer,
   filament and process settings.
2. **Saved presets:** **Help → Show Configuration Folder**, then
   `user/<id>/filament`, `process` or `machine` for `.json` files. These only hold the settings
   you changed from the built-in preset they're based on, so the assistant sees less than it
   would from a project file.
3. **Preset bundle:** **File → Export → Export Preset Bundle**, then upload the
   `.orca_printer` or `.orca_filament` file. Each preset in the bundle is imported separately.
   Bundles with many presets are hard to work with, so export only the printer, filament and
   process you used. Exported changes come back as standalone `.json` presets, which you can
   load with **File → Import → Import Configs**.

Printer profiles can contain your printer's network address and API key. Print Triage hides
these from the assistant and from the profile viewer. Exported files keep them, because they go
back into your own slicer.

## Run with Docker

```bash
cp .env.example .env    # then set ANTHROPIC_API_KEY in .env
docker compose up -d --build
# open http://localhost:8000
```

`.env` is gitignored. Exporting `ANTHROPIC_API_KEY` in your shell works too.

Data (the SQLite database and photos) is stored in the `triage-data` volume.

If a slicer is installed on the same machine as the container, you can mount its config folder
**read-only** so presets can be imported with one click. To do that, uncomment
`TRIAGE_SLICER_PROFILE_DIRS` and the matching volume lines in `docker-compose.yml`. Only mount
folders that already exist. If a source folder is missing, Docker creates it empty and owned by
root, and the slicer can't save its settings there later. The folder locations are below; the
slicer's **Help → Show Configuration Folder** shows the exact one, including for Flatpak
installs.

| OS      | PrusaSlicer                                  | OrcaSlicer                                  |
|---------|----------------------------------------------|---------------------------------------------|
| Linux   | `~/.config/PrusaSlicer`                      | `~/.config/OrcaSlicer`                      |
| macOS   | `~/Library/Application Support/PrusaSlicer`  | `~/Library/Application Support/OrcaSlicer`  |
| Windows | `%APPDATA%\PrusaSlicer`                      | `%APPDATA%\OrcaSlicer`                      |

Without compose:

```bash
docker build -t print-triage .
docker run -d -p 8000:8000 -e ANTHROPIC_API_KEY -v triage-data:/data print-triage
```

### Configuration

| Variable | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | *(required)* | Claude API key |
| `TRIAGE_MODEL` | `claude-opus-5-5` | Model used for chat |
| `TRIAGE_EFFORT` | `medium` | Reasoning effort: `low`, `medium`, `high`, `xhigh` or `max` |
| `TRIAGE_MAX_HOTEND_TEMP` | `300` | Hard ceiling for any nozzle-temperature suggestion (°C) |
| `TRIAGE_MAX_BED_TEMP` | `120` | Hard ceiling for any bed-temperature suggestion (°C) |
| `TRIAGE_SLICER_PROFILE_DIRS` | *(empty)* | Colon-separated folders to browse for presets |
| `TRIAGE_DATA_DIR` | `/data` in the container | Where the database and images are stored |

Set the two temperature ceilings to match your hardware. For example, a hotend with a PTFE liner
should be capped around 240 °C.

### Security

The app has **no login**. Run it on a trusted LAN, or put it behind a reverse proxy with
authentication. It fetches camera URLs from the server side, so anyone who can reach the app can
make it send requests to addresses on your network.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
TRIAGE_DATA_DIR=./data .venv/bin/uvicorn app.main:app --reload
```

The tests use a scripted stand-in for the Claude client, so they don't need an API key and make
no network calls.

See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines, [SECURITY.md](SECURITY.md) for the
security model and how to report issues, and [CHANGELOG.md](CHANGELOG.md) for release notes.

## License

[MIT](LICENSE)

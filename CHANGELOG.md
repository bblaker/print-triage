# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.1.0] - 2026-12-04

### Added
- Chat-based troubleshooting per case, with streaming replies from Claude.
- Photo upload, paste and drag-and-drop, plus camera snapshots from JPEG snapshot URLs and MJPEG
  streams.
- Profile import: PrusaSlicer `.ini` (single configs and config bundles), OrcaSlicer `.json`
  presets and preset bundles (`.orca_printer`, `.orca_filament`), and `.3mf` projects from either
  slicer. Optional read-only browsing of mounted slicer config folders.
- Safety checks on every proposed setting change: temperature ranges per material, hardware
  ceilings, maximum step sizes, and a block list for custom G-code, firmware limits and bed
  geometry. Each change needs the user's approval.
- Troubleshooting log with outcomes, search across past cases, and Markdown case reports.
- Export of updated profiles in their original format, with untouched settings preserved, singly
  or as a zip per case.
- Printer host credentials hidden from the assistant and the profile viewer.
- Dockerfile and docker-compose setup.
- In-app and README instructions for getting profiles out of each slicer.

[Unreleased]: https://github.com/bblaker/print-triage/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/bblaker/print-triage/releases/tag/v0.1.0

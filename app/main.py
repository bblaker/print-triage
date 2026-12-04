"""Print Triage web app: FastAPI routes and static frontend."""

from __future__ import annotations

import io
import json
import logging
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import assistant, config, db, images, profiles

STATIC_DIR = Path(__file__).parent / "static"
log = logging.getLogger("triage")



@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init()
    yield


app = FastAPI(title="Print Triage", lifespan=lifespan)


# --- helpers -------------------------------------------------------------------


def _case_or_404(case_id: int) -> dict:
    case = db.get_case(case_id)
    if not case:
        raise HTTPException(404, "Case not found")
    return case


async def _read_upload(file: UploadFile) -> bytes:
    data = await file.read(config.MAX_UPLOAD_BYTES + 1)
    if len(data) > config.MAX_UPLOAD_BYTES:
        raise HTTPException(413, "File too large")
    return data


def _profile_summary(p: dict) -> dict:
    accepted = db.accepted_changes(p["id"])
    return {
        "id": p["id"], "name": p["name"], "fmt": p["fmt"], "kind": p["kind"],
        "dialect": profiles.dialect(p["fmt"]), "original_filename": p["original_filename"],
        "key_count": len(p["settings"]), "material": profiles.material_of(p["settings"]),
        "accepted_changes": len(accepted), "created_at": p["created_at"],
    }


def _store_profiles(case_id: int, filename: str, data: bytes) -> list[dict]:
    try:
        parsed = profiles.parse_upload(filename, data)
    except profiles.ProfileError as e:
        raise HTTPException(400, str(e)) from e
    created = []
    for pp in parsed:
        pid = db.execute(
            "INSERT INTO profiles (case_id, name, fmt, kind, original_filename, raw, settings, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (case_id, pp.name, pp.fmt, pp.kind, filename, pp.raw, json.dumps(pp.settings), db.now()),
        )
        created.append(_profile_summary(db.get_profile(pid)))
    case = db.get_case(case_id)
    if case and not case["material"]:
        for pp in parsed:
            if mat := profiles.material_of(pp.settings):
                db.update_case(case_id, material=mat.split(",")[0])
                break
    db.touch_case(case_id)
    return created


# --- health --------------------------------------------------------------------


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "model": config.MODEL, "slicer_dirs": [str(p) for p in config.SLICER_PROFILE_DIRS]}


# --- cases ---------------------------------------------------------------------


class CaseIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    material: str = ""
    printer: str = ""
    symptom: str = ""


class CasePatch(BaseModel):
    title: str | None = None
    material: str | None = None
    printer: str | None = None
    symptom: str | None = None
    status: str | None = Field(default=None, pattern="^(open|resolved)$")
    resolution: str | None = None


@app.get("/api/cases")
def list_cases() -> list[dict]:
    return db.rows(
        "SELECT id, title, material, printer, symptom, status, resolution, created_at, updated_at"
        " FROM cases ORDER BY updated_at DESC"
    )


@app.post("/api/cases", status_code=201)
def create_case(body: CaseIn) -> dict:
    case_id = db.create_case(body.title, body.material, body.printer, body.symptom)
    return db.get_case(case_id)


@app.get("/api/cases/{case_id}")
def get_case(case_id: int) -> dict:
    case = _case_or_404(case_id)
    return {
        **case,
        "profiles": [_profile_summary(p) for p in db.list_profiles(case_id)],
        "changes": db.rows("SELECT * FROM changes WHERE case_id = ? AND status != 'superseded' ORDER BY id",
                           (case_id,)),
        "steps": db.rows("SELECT * FROM steps WHERE case_id = ? ORDER BY id", (case_id,)),
    }


@app.patch("/api/cases/{case_id}")
def patch_case(case_id: int, body: CasePatch) -> dict:
    _case_or_404(case_id)
    db.update_case(case_id, **body.model_dump(exclude_none=True))
    return db.get_case(case_id)


@app.delete("/api/cases/{case_id}", status_code=204)
def delete_case(case_id: int) -> Response:
    _case_or_404(case_id)
    for img in db.rows("SELECT filename FROM images WHERE case_id = ?", (case_id,)):
        (config.IMAGE_DIR / img["filename"]).unlink(missing_ok=True)
    db.execute("DELETE FROM cases WHERE id = ?", (case_id,))
    return Response(status_code=204)


@app.get("/api/cases/{case_id}/messages")
def get_messages(case_id: int) -> list[dict]:
    _case_or_404(case_id)
    return assistant.transcript(case_id)


class ChatIn(BaseModel):
    text: str = Field(default="", max_length=20000)
    image_ids: list[int] = Field(default_factory=list, max_length=10)


@app.post("/api/cases/{case_id}/chat")
async def chat(case_id: int, body: ChatIn) -> StreamingResponse:
    _case_or_404(case_id)
    if not body.text.strip() and not body.image_ids:
        raise HTTPException(400, "Message is empty")
    for image_id in body.image_ids:
        img = db.row("SELECT case_id FROM images WHERE id = ?", (image_id,))
        if not img or img["case_id"] != case_id:
            raise HTTPException(400, f"Image {image_id} does not belong to this case")

    async def events():
        try:
            async for event in assistant.chat_turn(case_id, body.text.strip(), body.image_ids):
                yield f"data: {json.dumps(event)}\n\n"
        except Exception:
            log.exception("chat turn failed for case %s", case_id)
            yield f"data: {json.dumps({'type': 'error', 'message': 'Internal error; see server logs.'})}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/cases/{case_id}/report")
def case_report(case_id: int) -> Response:
    """Markdown summary of the case: details, step log, setting changes."""
    case = get_case(case_id)
    lines = [f"# {case['title']}", "",
             f"- Status: {case['status']}", f"- Material: {case['material'] or 'unknown'}",
             f"- Printer: {case['printer'] or 'unknown'}", f"- Opened: {case['created_at']}"]
    if case["symptom"]:
        lines.append(f"- Symptom: {case['symptom']}")
    if case["resolution"]:
        lines += ["", "## Resolution", "", case["resolution"]]
    lines += ["", "## Troubleshooting log", ""]
    lines += [f"{i}. [{s['category']}] {s['action']} — **{s['outcome']}**" + (f" ({s['notes']})" if s["notes"] else "")
              for i, s in enumerate(case["steps"], 1)] or ["(none)"]
    lines += ["", "## Setting changes", ""]
    lines += [f"- `{c['key']}`: {c['old_value'] or '(unset)'} → {c['new_value']} — {c['status']}. {c['reason']}"
              for c in case["changes"]] or ["(none)"]
    return Response("\n".join(lines) + "\n", media_type="text/markdown",
                    headers={"Content-Disposition": f'attachment; filename="case-{case_id}.md"'})


# --- images & cameras ----------------------------------------------------------


@app.post("/api/cases/{case_id}/images", status_code=201)
async def upload_image(case_id: int, file: UploadFile = File(...)) -> dict:
    _case_or_404(case_id)
    try:
        image_id = images.save_image(case_id, await _read_upload(file), "upload")
    except images.ImageError as e:
        raise HTTPException(400, str(e)) from e
    return {"id": image_id}


@app.get("/api/images/{image_id}")
def get_image(image_id: int) -> FileResponse:
    path = images.image_path(image_id)
    if path is None or not path.exists():
        raise HTTPException(404, "Image not found")
    return FileResponse(path, media_type="image/jpeg")


class SnapshotIn(BaseModel):
    camera_id: int | None = None
    url: str | None = None


@app.post("/api/cases/{case_id}/camera-snapshot", status_code=201)
async def camera_snapshot(case_id: int, body: SnapshotIn) -> dict:
    _case_or_404(case_id)
    url = body.url
    if body.camera_id is not None:
        cam = db.row("SELECT * FROM cameras WHERE id = ?", (body.camera_id,))
        if not cam:
            raise HTTPException(404, "Camera not found")
        url = cam["url"]
    if not url:
        raise HTTPException(400, "Provide camera_id or url")
    try:
        frame = await images.fetch_camera_snapshot(url)
        image_id = images.save_image(case_id, frame, "camera")
    except images.ImageError as e:
        raise HTTPException(502, str(e)) from e
    return {"id": image_id}


class CameraIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    url: str = Field(pattern=r"^https?://")


@app.get("/api/cameras")
def list_cameras() -> list[dict]:
    return db.rows("SELECT * FROM cameras ORDER BY name")


@app.post("/api/cameras", status_code=201)
def add_camera(body: CameraIn) -> dict:
    cam_id = db.execute("INSERT INTO cameras (name, url, created_at) VALUES (?, ?, ?)",
                        (body.name, body.url, db.now()))
    return db.row("SELECT * FROM cameras WHERE id = ?", (cam_id,))


@app.delete("/api/cameras/{camera_id}", status_code=204)
def delete_camera(camera_id: int) -> Response:
    db.execute("DELETE FROM cameras WHERE id = ?", (camera_id,))
    return Response(status_code=204)


# --- profiles ------------------------------------------------------------------


@app.post("/api/cases/{case_id}/profiles", status_code=201)
async def upload_profile(case_id: int, file: UploadFile = File(...)) -> list[dict]:
    _case_or_404(case_id)
    return _store_profiles(case_id, file.filename or "profile", await _read_upload(file))


def _slicer_files() -> list[tuple[Path, Path]]:
    found = []
    for root in config.SLICER_PROFILE_DIRS:
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            if path.suffix.lower() in (".ini", ".json") and path.is_file():
                found.append((root, path))
                if len(found) >= 1000:
                    return found
    return found


@app.get("/api/slicer-profiles")
def list_slicer_profiles() -> list[dict]:
    """Presets found in the slicer config directories mounted into the container."""
    out = []
    for root, path in _slicer_files():
        rel = path.relative_to(root)
        # Skip slicer-internal state: vendor caches, snapshots, app config.
        if any(part.lower() in ("vendor", "cache", "snapshots", "system", "log", "shapes") for part in rel.parts[:-1]):
            continue
        if path.name in ("PrusaSlicer.ini", "OrcaSlicer.conf", "PrusaSlicer_gcodeviewer.ini"):
            continue
        out.append({"path": str(path), "root": str(root), "relative": str(rel),
                    "mtime": path.stat().st_mtime})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


class SlicerImportIn(BaseModel):
    path: str


@app.post("/api/cases/{case_id}/profiles/from-slicer", status_code=201)
def import_slicer_profile(case_id: int, body: SlicerImportIn) -> list[dict]:
    _case_or_404(case_id)
    path = Path(body.path).resolve()
    if not any(path.is_relative_to(root) for root in config.SLICER_PROFILE_DIRS) or not path.is_file():
        raise HTTPException(400, "Path is not inside a configured slicer profile directory")
    if path.stat().st_size > config.MAX_UPLOAD_BYTES:
        raise HTTPException(413, "File too large")
    return _store_profiles(case_id, path.name, path.read_bytes())


@app.get("/api/profiles/{profile_id}")
def get_profile(profile_id: int) -> dict:
    p = db.get_profile(profile_id)
    if not p:
        raise HTTPException(404, "Profile not found")
    merged = profiles.apply_changes(p["settings"], p["fmt"], p["kind"], db.accepted_changes(profile_id))
    return {**_profile_summary(p),
            "settings": profiles.redact({k: profiles.display_value(v) for k, v in sorted(merged.items())})}


@app.delete("/api/profiles/{profile_id}", status_code=204)
def delete_profile(profile_id: int) -> Response:
    db.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
    return Response(status_code=204)


def _export(profile_id: int) -> tuple[str, bytes, str]:
    p = db.get_profile(profile_id)
    if not p:
        raise HTTPException(404, "Profile not found")
    try:
        return profiles.export_profile(p, db.accepted_changes(profile_id))
    except (profiles.ProfileError, zipfile.BadZipFile, json.JSONDecodeError) as e:
        raise HTTPException(500, f"Export failed: {e}") from e


@app.get("/api/profiles/{profile_id}/export")
def export_profile(profile_id: int) -> Response:
    filename, data, media_type = _export(profile_id)
    return Response(data, media_type=media_type,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/cases/{case_id}/export")
def export_case_profiles(case_id: int) -> Response:
    """All of a case's profiles with accepted changes applied, as a zip."""
    _case_or_404(case_id)
    profs = db.list_profiles(case_id)
    if not profs:
        raise HTTPException(404, "No profiles on this case")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        used: set[str] = set()
        for p in profs:
            filename, data, _ = _export(p["id"])
            if filename in used:
                filename = f"{p['id']}-{filename}"
            used.add(filename)
            zf.writestr(filename, data)
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="case-{case_id}-profiles.zip"'})


# --- changes & steps -----------------------------------------------------------


class ChangeDecision(BaseModel):
    status: str = Field(pattern="^(accepted|rejected|pending)$")


@app.post("/api/changes/{change_id}")
def decide_change(change_id: int, body: ChangeDecision) -> dict:
    change = db.row("SELECT * FROM changes WHERE id = ?", (change_id,))
    if not change:
        raise HTTPException(404, "Change not found")
    if change["status"] == "superseded":
        raise HTTPException(409, "This change was replaced by a newer proposal")
    db.execute("UPDATE changes SET status = ? WHERE id = ?", (body.status, change_id))
    db.touch_case(change["case_id"])
    return db.row("SELECT * FROM changes WHERE id = ?", (change_id,))


class StepIn(BaseModel):
    category: str = "other"
    action: str = Field(min_length=1, max_length=500)
    outcome: str = "in_progress"
    notes: str = ""


class StepPatch(BaseModel):
    outcome: str | None = None
    notes: str | None = None


def _check_step_enums(category: str | None, outcome: str | None) -> None:
    if category is not None and category not in assistant.STEP_CATEGORIES:
        raise HTTPException(400, f"category must be one of {assistant.STEP_CATEGORIES}")
    if outcome is not None and outcome not in assistant.STEP_OUTCOMES:
        raise HTTPException(400, f"outcome must be one of {assistant.STEP_OUTCOMES}")


@app.post("/api/cases/{case_id}/steps", status_code=201)
def add_step(case_id: int, body: StepIn) -> dict:
    _case_or_404(case_id)
    _check_step_enums(body.category, body.outcome)
    ts = db.now()
    step_id = db.execute(
        "INSERT INTO steps (case_id, category, action, outcome, notes, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (case_id, body.category, body.action, body.outcome, body.notes, ts, ts),
    )
    db.touch_case(case_id)
    return db.row("SELECT * FROM steps WHERE id = ?", (step_id,))


@app.patch("/api/steps/{step_id}")
def patch_step(step_id: int, body: StepPatch) -> dict:
    step = db.row("SELECT * FROM steps WHERE id = ?", (step_id,))
    if not step:
        raise HTTPException(404, "Step not found")
    _check_step_enums(None, body.outcome)
    db.execute("UPDATE steps SET outcome = ?, notes = ?, updated_at = ? WHERE id = ?",
               (body.outcome or step["outcome"], step["notes"] if body.notes is None else body.notes,
                db.now(), step_id))
    db.touch_case(step["case_id"])
    return db.row("SELECT * FROM steps WHERE id = ?", (step_id,))


@app.delete("/api/steps/{step_id}", status_code=204)
def delete_step(step_id: int) -> Response:
    db.execute("DELETE FROM steps WHERE id = ?", (step_id,))
    return Response(status_code=204)


# --- frontend ------------------------------------------------------------------

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")

"""Web API + static UI for Checkreel."""

from __future__ import annotations

import base64
import os
import re
import secrets
import shutil

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel

from . import checksums, dcp
from .engine import Engine, new_job

SOURCE_DIR = os.path.abspath(os.environ.get("SOURCE_DIR", "/sources"))
DEST_DIR = os.path.abspath(os.environ.get("DEST_DIR", "/dest"))
CONFIG_DIR = os.path.abspath(os.environ.get("CONFIG_DIR", "/config"))
APP_USER = os.environ.get("APP_USER", "")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
STATIC = os.path.join(os.path.dirname(__file__), "static")

ROOTS = {"source": SOURCE_DIR, "dest": DEST_DIR}

os.makedirs(CONFIG_DIR, exist_ok=True)
engine = Engine(CONFIG_DIR)
app = FastAPI(title="Checkreel", docs_url=None, redoc_url=None)


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    if APP_PASSWORD and request.url.path not in ("/health", "/icon.png"):
        ok = False
        hdr = request.headers.get("authorization", "")
        if hdr.startswith("Basic "):
            try:
                user, _, pw = base64.b64decode(hdr[6:]).decode().partition(":")
                ok = secrets.compare_digest(pw, APP_PASSWORD) and (not APP_USER or secrets.compare_digest(user, APP_USER))
            except Exception:  # noqa: BLE001
                ok = False
        if not ok:
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Checkreel"'})
    return await call_next(request)


def resolve(root: str, rel: str) -> str:
    if root not in ROOTS:
        raise HTTPException(400, "Unknown root")
    base = ROOTS[root]
    rel = (rel or "").strip().lstrip("/")
    full = os.path.realpath(os.path.join(base, rel))
    if os.path.commonpath([full, os.path.realpath(base)]) != os.path.realpath(base):
        raise HTTPException(400, "Path outside allowed folder")
    return full


def rel_of(root: str, full: str) -> str:
    r = os.path.relpath(full, os.path.realpath(ROOTS[root]))
    return "" if r == "." else r


def dir_size(path: str, limit_files: int = 20000) -> int:
    total, n = 0, 0
    for d, dirs, files in os.walk(path):
        dirs[:] = [x for x in dirs if not x.startswith((".", "@eaDir", "#recycle"))]
        for f in files:
            try:
                total += os.path.getsize(os.path.join(d, f))
            except OSError:
                pass
            n += 1
            if n > limit_files:
                return total
    return total


VIDEO_EXT = {".mov", ".mp4", ".m4v", ".mxf", ".mkv", ".avi", ".mpg", ".mpeg", ".ts", ".m2ts", ".prores", ".webm", ".wmv"}
AUDIO_EXT = {".wav", ".aif", ".aiff", ".flac", ".mp3", ".m4a"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".dpx", ".exr", ".psd", ".pdf"}


def file_kind(name: str) -> str:
    low = name.lower()
    ext = os.path.splitext(low)[1]
    if ext == ".zip":
        return "zip"
    if checksums.is_sidecar(name):
        return "checksum"
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    if ext in IMAGE_EXT:
        return "image"
    return "file"


SAFE_NAME = re.compile(r"[^\w .,()+\-\[\]&']", re.UNICODE)


def clean_name(name: str) -> str:
    name = SAFE_NAME.sub("_", name).strip(" .")
    return name[:200] or "ingest"


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


@app.get("/icon.png")
def icon():
    return FileResponse(os.path.join(STATIC, "icon.png"), media_type="image/png")


@app.get("/api/info")
def info():
    def space(p):
        try:
            u = shutil.disk_usage(p)
            return {"total": u.total, "free": u.free}
        except OSError:
            return None
    return {"source_dir": SOURCE_DIR, "dest_dir": DEST_DIR, "dest_space": space(DEST_DIR)}


@app.get("/api/browse")
def browse(root: str, path: str = ""):
    full = resolve(root, path)
    if not os.path.isdir(full):
        raise HTTPException(404, "Folder not found (drive unplugged?)")
    entries = []
    try:
        names = sorted(os.listdir(full), key=str.lower)
    except OSError as e:
        raise HTTPException(500, f"Cannot read folder: {e}")
    for n in names:
        if n.startswith(".") or n in ("@eaDir", "#recycle", "#snapshot") or n.endswith(".checkreel-partial"):
            continue
        p = os.path.join(full, n)
        try:
            if os.path.isdir(p):
                pkg = dcp.parse_package(p) if dcp.is_package(p) else None
                entries.append({"name": n, "type": "dir", "dcp": bool(pkg),
                                "titles": pkg.titles if pkg else [],
                                "standard": pkg.standard if pkg else None})
            elif os.path.isfile(p):
                e = {"name": n, "type": "file", "size": os.path.getsize(p), "kind": file_kind(n)}
                if e["kind"] == "zip":
                    e["zip"] = dcp.zip_info(p)
                entries.append(e)
        except OSError:
            continue
    here = dcp.parse_package(full) if dcp.is_package(full) else None
    entries.sort(key=lambda e: (e["type"] != "dir", not e.get("dcp"), e["name"].lower()))
    return {
        "root": root,
        "path": rel_of(root, full),
        "entries": entries,
        "here_is_dcp": bool(here),
        "here": here.to_dict() if here else None,
    }


@app.get("/api/size")
def size(root: str, path: str):
    full = resolve(root, path)
    if os.path.isfile(full):
        return {"size": os.path.getsize(full)}
    return {"size": dir_size(full)}


class JobRequest(BaseModel):
    kind: str                 # copy | extract | verify
    root: str = "source"
    path: str
    dest_folder: str = ""     # folder inside DEST_DIR
    dest_name: str = ""       # name of the new folder/file
    overwrite: bool = False


@app.post("/api/jobs")
def create_job(req: JobRequest):
    src_full = resolve(req.root, req.path)
    if not os.path.exists(src_full):
        raise HTTPException(404, "Source not found")
    if req.kind == "verify":
        job = new_job("verify", f"{req.root}:/{rel_of(req.root, src_full)}", src_full, ROOTS[req.root])
        return engine.submit(job).public()
    if req.kind not in ("copy", "extract") or req.root != "source":
        raise HTTPException(400, "Copy jobs must start from the source drives")
    if req.kind == "extract" and not (os.path.isfile(src_full) and src_full.lower().endswith(".zip")):
        raise HTTPException(400, "Extract works on .zip files only")
    if src_full == os.path.realpath(SOURCE_DIR):
        raise HTTPException(400, "Pick a drive or folder, not the top level")
    default = os.path.basename(src_full)
    if req.kind == "extract":
        default = os.path.splitext(default)[0]
    name = clean_name(req.dest_name or default)
    dest_parent = resolve("dest", req.dest_folder)
    dest_full = os.path.join(dest_parent, name)
    if os.path.commonpath([dest_full, os.path.realpath(DEST_DIR)]) != os.path.realpath(DEST_DIR):
        raise HTTPException(400, "Bad destination")
    for j in engine.list():
        if j["status"] in ("queued", "running") and j.get("dest") == f"/{rel_of('dest', dest_full)}":
            raise HTTPException(409, "Another job is already writing to that destination")
    job = new_job(req.kind, f"/{rel_of('source', src_full)}", src_full, SOURCE_DIR,
                  dest=f"/{rel_of('dest', dest_full)}", dest_abs=dest_full, overwrite=req.overwrite)
    return engine.submit(job).public()


@app.get("/api/jobs")
def list_jobs():
    return engine.list()


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    j = engine.get(job_id)
    if not j:
        raise HTTPException(404, "No such job")
    return j.public(with_files=True)


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    if not engine.cancel(job_id):
        raise HTTPException(400, "Job is not running")
    return {"ok": True}


@app.get("/api/jobs/{job_id}/report")
def report(job_id: str):
    p = engine.report_path(job_id)
    if not os.path.isfile(p) or not re.fullmatch(r"[\w\-]+", job_id):
        raise HTTPException(404, "No report yet")
    with open(p) as f:
        return PlainTextResponse(f.read(), headers={
            "Content-Disposition": f'inline; filename="checkreel-report-{job_id}.txt"'})


@app.exception_handler(HTTPException)
async def http_exc(_req, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

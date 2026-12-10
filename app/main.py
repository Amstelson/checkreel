"""Web API + static UI for Checkreel."""

from __future__ import annotations

import base64
import glob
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
# Optional: find drives by pattern instead of using SOURCE_DIR's subfolders.
# On Synology mount the NAS root read-only at /host and use
#   SOURCE_GLOB=/host/volumeUSB*/usbshare*,/host/volumeSATA*/satashare*
SOURCE_GLOB = os.environ.get("SOURCE_GLOB", "").strip()
DEST_DIR = os.path.abspath(os.environ.get("DEST_DIR", "/dest"))
CONFIG_DIR = os.path.abspath(os.environ.get("CONFIG_DIR", "/config"))
APP_USER = os.environ.get("APP_USER", "")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
STATIC = os.path.join(os.path.dirname(__file__), "static")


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


def _drive_name(path: str) -> str:
    parent = os.path.basename(os.path.dirname(path))     # volumeUSB1
    share = os.path.basename(path)                       # usbshare / usbshare1-2
    base = parent[6:] if parent.lower().startswith("volume") else parent
    return base if share in ("usbshare", "satashare") else f"{base}-{share}"


def _has_content(path: str) -> bool:
    try:
        with os.scandir(path) as it:
            return any(True for _ in it)
    except OSError:
        return False


def drives() -> dict[str, str]:
    """Drive name -> absolute path of every drive that is currently plugged in."""
    out: dict[str, str] = {}
    if SOURCE_GLOB:
        for pat in SOURCE_GLOB.split(","):
            for p in sorted(glob.glob(pat.strip())):
                # DSM can leave an empty folder behind after a drive is ejected
                if os.path.isdir(p) and (os.path.ismount(p) or _has_content(p)):
                    out[_drive_name(p)] = p
    elif os.path.isdir(SOURCE_DIR):
        for n in sorted(os.listdir(SOURCE_DIR)):
            p = os.path.join(SOURCE_DIR, n)
            if not n.startswith(".") and os.path.isdir(p):
                out[n] = p
    return out


def _inside(full: str, base: str) -> bool:
    return os.path.commonpath([full, base]) == base


def resolve(root: str, rel: str) -> str:
    rel = (rel or "").strip().strip("/")
    if root == "source":
        if not rel:
            raise HTTPException(400, "Pick a drive or folder, not the top level")
        name, _, rest = rel.partition("/")
        d = drives().get(name)
        if not d:
            raise HTTPException(404, f"Drive '{name}' not found - was it unplugged?")
        base = os.path.realpath(d)
    elif root == "dest":
        base, rest = os.path.realpath(DEST_DIR), rel
    else:
        raise HTTPException(400, "Unknown root")
    full = os.path.realpath(os.path.join(base, rest))
    if not _inside(full, base):
        raise HTTPException(400, "Path outside allowed folder")
    return full


def drive_root_of(full: str) -> str:
    for d in drives().values():
        rd = os.path.realpath(d)
        if _inside(full, rd):
            return rd
    return os.path.dirname(full)


def rel_of(root: str, full: str) -> str:
    if root == "source":
        for name, d in drives().items():
            rd = os.path.realpath(d)
            if _inside(full, rd):
                r = os.path.relpath(full, rd)
                return name if r == "." else f"{name}/{r}"
        return os.path.basename(full)
    r = os.path.relpath(full, os.path.realpath(DEST_DIR))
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


@app.get("/api/diagnostics", response_class=PlainTextResponse)
def diagnostics():
    """What the container can see of the drives - for troubleshooting."""
    out = [f"SOURCE_GLOB = {SOURCE_GLOB or '(not set)'}", f"SOURCE_DIR  = {SOURCE_DIR}", ""]
    if SOURCE_GLOB:
        roots = sorted({os.path.dirname(os.path.dirname(pat.strip())) for pat in SOURCE_GLOB.split(",")})
        for r in roots:
            try:
                names = sorted(os.listdir(r))
                vols = [n for n in names if n.lower().startswith("volume")]
                out.append(f"{r}: volume* entries = {vols}")
            except OSError as e:
                out.append(f"{r}: cannot list ({e})")
        out.append("")
        for pat in SOURCE_GLOB.split(","):
            pat = pat.strip()
            parent_pat = os.path.dirname(pat)
            for parent in sorted(glob.glob(parent_pat)):
                try:
                    kids = sorted(os.listdir(parent))
                except OSError as e:
                    kids = f"cannot list ({e})"
                out.append(f"{parent}: {kids}")
            for p in sorted(glob.glob(pat)):
                line = f"  {p}: isdir={os.path.isdir(p)} ismount={os.path.ismount(p)}"
                try:
                    with os.scandir(p) as it:
                        n = sum(1 for _ in it)
                    line += f" entries={n}"
                except OSError as e:
                    line += f" LIST ERROR: {e}"
                try:
                    line += f" writable={os.access(p, os.W_OK)}"
                except OSError:
                    pass
                out.append(line)
    out += ["", "Drives Checkreel shows:", f"  {list(drives().keys())}", "", "Mounts (container view):"]
    try:
        with open("/proc/self/mountinfo") as f:
            for ln in f:
                parts = ln.split()
                mp = parts[4]
                if mp in ("/host", "/") or "volumeUSB" in mp or "volumeSATA" in mp or "usbshare" in mp:
                    fstype = parts[parts.index("-") + 1] if "-" in parts else "?"
                    opt = " ".join(x for x in parts[6:parts.index("-")] if ":" in x) if "-" in parts else ""
                    out.append(f"  {mp}  type={fstype}  {opt or 'private'}")
    except OSError as e:
        out.append(f"  cannot read mountinfo: {e}")
    return "\n".join(out) + "\n"


@app.get("/api/browse")
def browse(root: str, path: str = ""):
    if root == "source" and not path.strip("/"):
        entries = []
        for name, d in drives().items():
            pkg = dcp.parse_package(d) if dcp.is_package(d) else None
            entries.append({"name": name, "type": "dir", "drive": True, "dcp": bool(pkg),
                            "titles": pkg.titles if pkg else [], "standard": pkg.standard if pkg else None})
        return {"root": root, "path": "", "entries": entries, "here_is_dcp": False, "here": None}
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
    root: str = "source"      # where `path` is: source (drives) | dest (NAS)
    path: str
    target: str = "dest"      # where to copy to: dest (NAS) | source (a drive)
    dest_folder: str = ""     # folder inside the target
    dest_name: str = ""       # name of the new folder/file
    overwrite: bool = False


def label(root: str, full: str) -> str:
    return ("NAS:/" if root == "dest" else "Drive:/") + rel_of(root, full)


def stop_root(root: str, full: str) -> str:
    return drive_root_of(full) if root == "source" else os.path.realpath(DEST_DIR)


@app.post("/api/jobs")
def create_job(req: JobRequest):
    src_full = resolve(req.root, req.path)
    if not os.path.exists(src_full):
        raise HTTPException(404, "Source not found")
    if req.kind == "verify":
        job = new_job("verify", label(req.root, src_full), src_full, stop_root(req.root, src_full))
        return engine.submit(job).public()
    if req.kind not in ("copy", "extract"):
        raise HTTPException(400, "Unknown job type")
    if req.target not in ("dest", "source") or req.target == req.root:
        raise HTTPException(400, "Copy from a drive to the NAS, or from the NAS to a drive")
    if req.kind == "extract" and not (os.path.isfile(src_full) and src_full.lower().endswith(".zip")):
        raise HTTPException(400, "Extract works on .zip files only")
    default = os.path.basename(src_full) or "NAS"
    if req.kind == "extract":
        default = os.path.splitext(default)[0]
    name = clean_name(req.dest_name or default)
    if req.target == "source" and not req.dest_folder.strip("/"):
        raise HTTPException(400, "Choose a drive to copy to: open it in the USB drives tab and click 'Copy NAS files here'")
    dest_parent = resolve(req.target, req.dest_folder)
    if not os.path.isdir(dest_parent):
        raise HTTPException(404, "Destination folder not found")
    if not os.access(dest_parent, os.W_OK):
        raise HTTPException(400, "Cannot write there. If it is a USB drive: the drives are mounted read-only - "
                                 "set read_only: false on the / mount in docker-compose.yml (see README)")
    dest_full = os.path.join(dest_parent, name)
    dest_label = label(req.target, dest_full)
    if os.path.realpath(dest_full) == src_full or os.path.commonpath([dest_full, src_full]) == src_full:
        raise HTTPException(400, "Cannot copy a folder into itself")
    for j in engine.list():
        if j["status"] in ("queued", "running") and j.get("dest") == dest_label:
            raise HTTPException(409, "Another job is already writing to that destination")
    job = new_job(req.kind, label(req.root, src_full), src_full, stop_root(req.root, src_full),
                  dest=dest_label, dest_abs=dest_full, overwrite=req.overwrite)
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

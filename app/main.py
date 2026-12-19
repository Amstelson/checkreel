"""Web API + static UI for Checkreel."""

from __future__ import annotations

import base64
import csv
import io
import time
import glob
import os
import re
import secrets
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel

from . import archive, checksums, dcp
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
    if archive.is_archive(name):
        return "archive"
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
    return {"source_dir": SOURCE_DIR, "dest_dir": DEST_DIR, "dest_space": space(DEST_DIR),
            "version": os.environ.get("CHECKREEL_VERSION", "dev")[:7]}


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


_POOL = ThreadPoolExecutor(max_workers=8)
_pkg_cache: dict = {}
_pkg_lock = threading.Lock()


def pkg_summary(folder: str) -> dict | None:
    """Title and standard of a DCP folder, cached until its ASSETMAP changes."""
    am = dcp.find_assetmap(folder)
    if not am:
        return None
    try:
        st = os.stat(am)
    except OSError:
        return None
    key = (folder, st.st_mtime_ns, st.st_size)
    with _pkg_lock:
        if key in _pkg_cache:
            return _pkg_cache[key]
    pkg = dcp.parse_package(folder)
    res = {"standard": pkg.standard, "titles": pkg.titles} if pkg else None
    with _pkg_lock:
        if len(_pkg_cache) > 5000:
            _pkg_cache.clear()
        _pkg_cache[key] = res
    return res


def _inspect_entry(full: str, n: str) -> dict | None:
    p = os.path.join(full, n)
    try:
        if os.path.isdir(p):
            pkg = pkg_summary(p)
            return {"name": n, "type": "dir", "dcp": bool(pkg),
                    "titles": pkg["titles"] if pkg else [], "standard": pkg["standard"] if pkg else None}
        if os.path.isfile(p):
            e = {"name": n, "type": "file", "size": os.path.getsize(p), "kind": file_kind(n)}
            if e["kind"] == "archive":
                e["arc"] = archive.info(p)
            return e
    except (OSError, subprocess.SubprocessError):
        return None
    return None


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
    names = [n for n in names if not (n.startswith(".") or n in ("@eaDir", "#recycle", "#snapshot")
                                      or n.endswith(".checkreel-partial"))]
    # DCP titles and archive contents are read in parallel (and cached), so big folders open faster
    entries = [e for e in _POOL.map(lambda n: _inspect_entry(full, n), names) if e]
    here = pkg_summary(full)
    entries.sort(key=lambda e: (e["type"] != "dir", not e.get("dcp"), e["name"].lower()))
    return {
        "root": root,
        "path": rel_of(root, full),
        "entries": entries,
        "here_is_dcp": bool(here),
        "here": here,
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
    dest_name: str = ""       # name of the new folder/file (single jobs only)
    overwrite: bool = False


class BatchRequest(BaseModel):
    action: str               # copy | verify
    root: str                 # where the items are
    paths: list[str]
    target: str = "dest"      # copy: where to
    dest_folder: str = ""
    zip_mode: str = "auto"    # auto (extract archives with a DCP inside, keep others) | extract | keep
    overwrite: bool = False
    password: str = ""        # for password-protected archives; kept in memory only


def label(root: str, full: str) -> str:
    return ("NAS:/" if root == "dest" else "Drive:/") + rel_of(root, full)


def stop_root(root: str, full: str) -> str:
    return drive_root_of(full) if root == "source" else os.path.realpath(DEST_DIR)


def archive_stem(name: str) -> str:
    for pat in (r"\.part0*1\.rar$", r"\.(7z|zip)\.0*1$", r"\.(zip|rar|7z)$"):
        new = re.sub(pat, "", name, flags=re.I)
        if new != name:
            return new
    return name


def make_job(kind: str, root: str, path: str, target: str = "dest", dest_folder: str = "",
             dest_name: str = "", overwrite: bool = False, pending_dests: set | None = None,
             password: str | None = None):
    src_full = resolve(root, path)
    if not os.path.exists(src_full):
        raise HTTPException(404, "Source not found")
    if kind == "verify":
        return new_job("verify", label(root, src_full), src_full, stop_root(root, src_full), password=password)
    if kind not in ("copy", "extract"):
        raise HTTPException(400, "Unknown job type")
    if target not in ("dest", "source"):
        raise HTTPException(400, "Unknown destination")
    if kind == "extract":
        k = archive.kind_of(os.path.basename(src_full)) if os.path.isfile(src_full) else None
        if not k:
            raise HTTPException(400, "Extract works on zip, rar and 7z archives only")
        if k[1] == "part":
            raise HTTPException(400, "This is a later part of a multi-part archive - tick the first part (.part1.rar / .001) instead")
    if root == "dest" and src_full == os.path.realpath(DEST_DIR):
        raise HTTPException(400, "Pick a folder or file, not the whole NAS folder")
    default = os.path.basename(src_full)
    if kind == "extract":
        info = archive.info(src_full, password) or {}
        default = info.get("top_folder") or archive_stem(default)
    name = clean_name(dest_name or default)
    if target == "source" and not dest_folder.strip("/"):
        raise HTTPException(400, "Open a drive (or a folder on it) in the To pane first")
    dest_parent = resolve(target, dest_folder)
    if not os.path.isdir(dest_parent):
        raise HTTPException(404, "Destination folder not found")
    if not os.access(dest_parent, os.W_OK):
        raise HTTPException(400, "Cannot write to the destination. For USB drives: the drives are mounted "
                                 "read-only - set read_only: false on the / mount in docker-compose.yml")
    dest_full = os.path.join(dest_parent, name)
    if os.path.realpath(dest_full) == src_full or _inside(os.path.realpath(dest_parent), src_full):
        raise HTTPException(400, "Cannot copy a folder into itself")
    dest_label = label(target, dest_full)
    busy = {j["dest"] for j in engine.list() if j["status"] in ("queued", "running")} | (pending_dests or set())
    if dest_label in busy:
        raise HTTPException(409, "Another job is already writing to that destination")
    if os.path.exists(dest_full) and not overwrite:
        raise HTTPException(409, f"'{name}' already exists at the destination (tick overwrite to replace it)")
    return new_job(kind, label(root, src_full), src_full, stop_root(root, src_full),
                   dest=dest_label, dest_abs=dest_full, overwrite=overwrite, password=password)


@app.post("/api/jobs")
def create_job(req: JobRequest):
    job = make_job(req.kind, req.root, req.path, req.target, req.dest_folder, req.dest_name, req.overwrite)
    return engine.submit(job).public()


@app.post("/api/batch")
def create_batch(req: BatchRequest):
    """Queue one job per selected item. Items that can't be queued are reported, the rest still go."""
    created, errors, pending = [], [], set()
    for path in req.paths:
        try:
            kind = "verify" if req.action == "verify" else "copy"
            k = archive.kind_of(os.path.basename(path))
            if kind == "copy" and k and k[1] == "main" and req.zip_mode != "keep":
                full = resolve(req.root, path)
                if os.path.isfile(full):
                    info = archive.info(full) or {}
                    if info.get("names_hidden") and req.password:
                        info = archive.info(full, req.password) or info   # look inside with the password
                    if req.zip_mode == "extract" or info.get("dcp"):
                        needs_pw = info.get("encrypted") or info.get("names_hidden")
                        if needs_pw and not req.password:
                            raise HTTPException(400, "Password-protected archive - type the password next to the buttons")
                        if info.get("needs_7z") and not archive.available():
                            raise HTTPException(400, "7-Zip is not installed in this container")
                        kind = "extract"
            job = make_job(kind, req.root, path, req.target, req.dest_folder, "", req.overwrite, pending,
                           password=req.password or None)
            pending.add(job.dest)
            created.append(engine.submit(job).public())
        except HTTPException as e:
            errors.append({"path": path, "error": e.detail})
    return {"created": created, "errors": errors}


class MkdirRequest(BaseModel):
    root: str
    path: str = ""
    name: str


@app.post("/api/mkdir")
def mkdir(req: MkdirRequest):
    parent = os.path.realpath(DEST_DIR) if req.root == "dest" and not req.path.strip("/") else resolve(req.root, req.path)
    name = clean_name(req.name)
    full = os.path.join(parent, name)
    if os.path.exists(full):
        raise HTTPException(409, "A folder with that name already exists")
    try:
        os.mkdir(full)
    except OSError as e:
        raise HTTPException(400, f"Could not create folder: {e.strerror or e}")
    return {"path": rel_of(req.root, full)}


class ClearRequest(BaseModel):
    statuses: list[str] = ["passed"]


@app.post("/api/queue/clear")
def clear_queue(req: ClearRequest):
    return {"cleared": engine.dismiss(statuses=set(req.statuses))}


@app.post("/api/queue/cancel-queued")
def cancel_queued():
    return {"cancelled": engine.cancel_queued()}


@app.post("/api/jobs/{job_id}/dismiss")
def dismiss_job(job_id: str):
    return {"cleared": engine.dismiss(job_id=job_id)}


@app.get("/api/history")
def history(q: str = "", status: str = "", kind: str = "", limit: int = 100, offset: int = 0):
    return engine.history(q.strip(), status, kind, max(1, min(limit, 500)), max(0, offset))


@app.get("/api/history.csv")
def history_csv(q: str = "", status: str = "", kind: str = ""):
    rows = engine.history(q.strip(), status, kind, limit=100000)["items"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "type", "title", "from", "to", "size_bytes", "files", "errors", "duration_s", "result", "summary", "job_id"])
    for r in rows:
        dur = round(r["finished"] - r["started"]) if r["finished"] and r["started"] else ""
        w.writerow([time.strftime("%Y-%m-%d %H:%M", time.localtime(r["created"])), r["kind"], r["title"],
                    r["source"], r["dest"] or "", r["size"], r["file_count"], r["error_count"], dur,
                    r["status"], r["summary"], r["id"]])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="checkreel-history-{time.strftime("%Y%m%d")}.csv"'})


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

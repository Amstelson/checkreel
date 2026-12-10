"""Copy + verify engine. One worker thread processes jobs in order.

Copy job:
  1. copy every file to a temporary ".dcpingest-partial" name while hashing the
     source (SHA-1), fsync it, drop it from the page cache, rename into place
  2. read every copied file back from disk and hash it again
  3. compare: source hash == NAS hash, and (for DCP assets) both == PKL hash

Verify job: hash files in place and compare against the PKL.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict

from . import dcp

CHUNK = 8 * 1024 * 1024
PARTIAL = ".dcpingest-partial"


class Cancelled(Exception):
    pass


def _drop_cache(fd: int) -> None:
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except (AttributeError, OSError):
        pass


def b64(digest: bytes) -> str:
    return base64.b64encode(digest).decode()


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


@dataclass
class FileResult:
    path: str
    size: int
    source_sha1: str | None = None
    dest_sha1: str | None = None
    pkl_sha1: str | None = None
    status: str = "pending"      # ok | error | pending | unchecked
    note: str = ""


@dataclass
class Job:
    id: str
    kind: str                    # copy | verify
    source: str                  # display path (relative to its root)
    source_abs: str
    dest: str = ""
    dest_abs: str = ""
    overwrite: bool = False
    status: str = "queued"       # queued | running | passed | failed | cancelled | error
    phase: str = ""
    current_file: str = ""
    bytes_total: int = 0
    bytes_done: int = 0
    speed: float = 0.0
    created: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None
    package: dict | None = None
    files: list[FileResult] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    summary: str = ""
    cancel_requested: bool = False

    def public(self, with_files: bool = False) -> dict:
        d = asdict(self)
        d.pop("source_abs", None)
        d.pop("dest_abs", None)
        d.pop("cancel_requested", None)
        if not with_files:
            d.pop("files", None)
            d["file_count"] = len(self.files)
            d["error_count"] = sum(1 for f in self.files if f.status == "error")
        return d


class Engine:
    def __init__(self, config_dir: str):
        self.config_dir = config_dir
        self.reports_dir = os.path.join(config_dir, "reports")
        os.makedirs(self.reports_dir, exist_ok=True)
        self.history_path = os.path.join(config_dir, "history.json")
        self.lock = threading.Lock()
        self.jobs: dict[str, Job] = {}
        self.order: list[str] = []
        self.q: queue.Queue[str] = queue.Queue()
        self._load_history()
        threading.Thread(target=self._worker, daemon=True).start()

    # ---------------------------------------------------------------- history
    def _load_history(self):
        try:
            with open(self.history_path) as f:
                for d in json.load(f):
                    d["files"] = [FileResult(**x) for x in d.get("files", [])]
                    d.setdefault("source_abs", "")
                    d.setdefault("dest_abs", "")
                    job = Job(**{k: v for k, v in d.items() if k in Job.__dataclass_fields__})
                    self.jobs[job.id] = job
                    self.order.append(job.id)
        except (OSError, ValueError, TypeError):
            pass

    def _save_history(self):
        done = [self.jobs[i] for i in self.order
                if self.jobs[i].status not in ("queued", "running")][-200:]
        data = []
        for j in done:
            d = asdict(j)
            d.pop("cancel_requested", None)
            data.append(d)
        tmp = self.history_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, self.history_path)

    # ------------------------------------------------------------------- API
    def submit(self, job: Job) -> Job:
        with self.lock:
            self.jobs[job.id] = job
            self.order.append(job.id)
        self.q.put(job.id)
        return job

    def list(self) -> list[dict]:
        with self.lock:
            return [self.jobs[i].public() for i in reversed(self.order)][:100]

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def cancel(self, job_id: str) -> bool:
        j = self.jobs.get(job_id)
        if not j or j.status not in ("queued", "running"):
            return False
        j.cancel_requested = True
        if j.status == "queued":
            j.status = "cancelled"
            j.finished = time.time()
        return True

    def report_path(self, job_id: str) -> str:
        return os.path.join(self.reports_dir, f"{job_id}.txt")

    # ---------------------------------------------------------------- worker
    def _worker(self):
        while True:
            jid = self.q.get()
            job = self.jobs.get(jid)
            if not job or job.status != "queued":
                continue
            job.status = "running"
            job.started = time.time()
            try:
                if job.kind == "copy":
                    self._run_copy(job)
                else:
                    self._run_verify(job)
            except Cancelled:
                job.status = "cancelled"
                job.summary = "Cancelled by user"
            except Exception as e:  # noqa: BLE001 - report anything to the UI
                job.status = "error"
                job.summary = f"Error: {e}"
                job.messages.append(f"Error: {e!r}")
            finally:
                job.finished = time.time()
                job.phase = ""
                job.current_file = ""
                try:
                    self._write_report(job)
                except OSError as e:
                    job.messages.append(f"Could not write report: {e}")
                with self.lock:
                    self._save_history()

    # ----------------------------------------------------------- helpers
    def _progress(self, job: Job, n: int):
        if job.cancel_requested:
            raise Cancelled()
        job.bytes_done += n
        elapsed = time.time() - (job._phase_start or time.time())
        if elapsed > 0.5:
            job.speed = (job.bytes_done - job._phase_start_bytes) / elapsed

    def _start_phase(self, job: Job, phase: str):
        job.phase = phase
        job._phase_start = time.time()
        job._phase_start_bytes = job.bytes_done

    def _hash_file(self, job: Job, path: str) -> bytes:
        h = hashlib.sha1()
        buf = bytearray(CHUNK)
        mv = memoryview(buf)
        with open(path, "rb", buffering=0) as f:
            _drop_cache(f.fileno())   # force a real read from disk
            while True:
                n = f.readinto(buf)
                if not n:
                    break
                h.update(mv[:n])
                self._progress(job, n)
            _drop_cache(f.fileno())
        return h.digest()

    def _copy_file(self, job: Job, src: str, dst: str) -> bytes:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = dst + PARTIAL
        h = hashlib.sha1()
        buf = bytearray(CHUNK)
        mv = memoryview(buf)
        try:
            with open(src, "rb", buffering=0) as fi, open(tmp, "wb", buffering=0) as fo:
                while True:
                    n = fi.readinto(buf)
                    if not n:
                        break
                    h.update(mv[:n])
                    view = mv[:n]
                    while view:
                        w = fo.write(view)
                        view = view[w:]
                    self._progress(job, n)
                os.fsync(fo.fileno())
                _drop_cache(fo.fileno())
                _drop_cache(fi.fileno())
            os.replace(tmp, dst)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        try:
            st = os.stat(src)
            os.utime(dst, (st.st_atime, st.st_mtime))
        except OSError:
            pass
        return h.digest()

    @staticmethod
    def _list_files(root: str) -> list[str]:
        if os.path.isfile(root):
            return [os.path.basename(root)]
        out = []
        for d, dirs, files in os.walk(root):
            dirs[:] = sorted(x for x in dirs if not x.startswith((".", "@eaDir", "#recycle")))
            for fn in sorted(files):
                if fn.startswith(".") or fn.endswith(PARTIAL):
                    continue
                full = os.path.join(d, fn)
                if os.path.isfile(full) and not os.path.islink(full):
                    out.append(os.path.relpath(full, root))
        return out

    def _expectations(self, job: Job, folder: str, stop_at: str):
        """relpath (relative to folder) -> (pkl hash, size) and missing PKL assets."""
        pkg = dcp.find_enclosing_package(folder if os.path.isdir(folder) else os.path.dirname(folder), stop_at)
        if not pkg:
            return {}, [], None
        base = folder if os.path.isdir(folder) else os.path.dirname(folder)
        exp, missing = {}, []
        for rel_pkg, (h, size) in pkg.expected_hashes().items():
            full = os.path.normpath(os.path.join(pkg.folder, rel_pkg))
            if os.path.commonpath([full, base]) != base:
                continue  # asset outside the folder we are handling
            rel = os.path.relpath(full, base)
            if os.path.isfile(folder) and rel != os.path.basename(folder):
                continue
            if os.path.exists(full):
                exp[rel] = (h, size)
            else:
                missing.append(rel)
        if os.path.abspath(pkg.folder) != os.path.abspath(base):
            job.messages.append(
                f"Hashes taken from the ASSETMAP/PKL in parent folder "
                f"'{os.path.basename(pkg.folder) or '/'}' - that ASSETMAP is not part of this copy.")
        return exp, missing, pkg

    # ------------------------------------------------------------- copy job
    def _run_copy(self, job: Job):
        src, dst = job.source_abs, job.dest_abs
        src_is_file = os.path.isfile(src)
        if not os.path.exists(src):
            raise RuntimeError("Source no longer exists (drive unplugged?)")

        rels = self._list_files(src)
        if not rels:
            raise RuntimeError("Source folder is empty")
        sizes = {r: os.path.getsize(os.path.join(src, r) if not src_is_file else src) for r in rels}
        total = sum(sizes.values())

        if os.path.exists(dst) and not job.overwrite:
            raise RuntimeError(f"Destination '{job.dest}' already exists. Tick 'overwrite' to replace it.")
        parent = os.path.dirname(dst)
        os.makedirs(parent, exist_ok=True)
        free = shutil.disk_usage(parent).free
        if free < total + 512 * 1024 * 1024:
            raise RuntimeError(f"Not enough space: need {human(total)}, {human(free)} free")

        exp, missing, pkg = self._expectations(job, src, job._source_root)
        job.package = pkg.to_dict() if pkg else None
        if pkg:
            job.messages.extend(pkg.warnings)
        job.bytes_total = total * 2
        job.files = [FileResult(path=r, size=sizes[r],
                                pkl_sha1=exp.get(r, (None,))[0]) for r in rels]
        for m in missing:
            job.files.append(FileResult(path=m, size=0, status="error",
                                        note="Listed in the PKL but missing on the source"))

        # Phase 1: copy
        self._start_phase(job, "copying")
        for fr in job.files:
            if fr.status == "error":
                continue
            job.current_file = fr.path
            s = src if src_is_file else os.path.join(src, fr.path)
            d = dst if src_is_file else os.path.join(dst, fr.path)
            fr.source_sha1 = b64(self._copy_file(job, s, d))

        # Phase 2: read back from the NAS disk and verify
        self._start_phase(job, "verifying")
        for fr in job.files:
            if fr.status == "error":
                continue
            job.current_file = fr.path
            d = dst if src_is_file else os.path.join(dst, fr.path)
            fr.dest_sha1 = b64(self._hash_file(job, d))
            self._judge(fr, copy=True)

        self._finish(job)

    # ----------------------------------------------------------- verify job
    def _run_verify(self, job: Job):
        target = job.source_abs
        if not os.path.exists(target):
            raise RuntimeError("Path no longer exists")
        rels = self._list_files(target)
        is_file = os.path.isfile(target)
        exp, missing, pkg = self._expectations(job, target, job._source_root)
        job.package = pkg.to_dict() if pkg else None
        if not pkg:
            raise RuntimeError("No DCP (ASSETMAP) found here or in a parent folder - nothing to verify against")
        job.messages.extend(pkg.warnings)
        job.files = []
        for r in rels:
            if r in exp:
                job.files.append(FileResult(path=r, size=os.path.getsize(target if is_file else os.path.join(target, r)),
                                            pkl_sha1=exp[r][0]))
        for m in missing:
            job.files.append(FileResult(path=m, size=0, status="error", note="Listed in the PKL but missing"))
        if not exp:
            raise RuntimeError("The PKL contains no hashes for files in this folder")
        job.bytes_total = sum(f.size for f in job.files)
        self._start_phase(job, "verifying")
        for fr in job.files:
            if fr.status == "error":
                continue
            job.current_file = fr.path
            p = target if is_file else os.path.join(target, fr.path)
            fr.dest_sha1 = b64(self._hash_file(job, p))
            self._judge(fr, copy=False)
        unchecked = len(rels) - len(exp)
        if unchecked:
            job.messages.append(f"{unchecked} file(s) are not in a PKL (ASSETMAP, PKL itself, VOLINDEX...) and were not checked")
        self._finish(job)

    # --------------------------------------------------------------- verdict
    @staticmethod
    def _judge(fr: FileResult, copy: bool):
        notes = []
        ok = True
        if copy and fr.source_sha1 != fr.dest_sha1:
            ok = False
            notes.append("NAS copy differs from the source - copy is corrupt")
        if fr.pkl_sha1:
            check = fr.dest_sha1
            if check != fr.pkl_sha1:
                ok = False
                if copy and fr.source_sha1 != fr.pkl_sha1:
                    notes.append("Source file does not match the PKL hash - the DCP on the drive is damaged")
                else:
                    notes.append("Does not match the PKL hash")
        fr.status = "ok" if ok else "error"
        if ok:
            notes.append("matches PKL hash" if fr.pkl_sha1 else ("copy identical to source" if copy else ""))
        fr.note = "; ".join(n for n in notes if n)

    def _finish(self, job: Job):
        errors = [f for f in job.files if f.status == "error"]
        pkl_checked = sum(1 for f in job.files if f.pkl_sha1 and f.status == "ok")
        dur = time.time() - (job.started or time.time())
        if errors:
            job.status = "failed"
            job.summary = f"FAILED - {len(errors)} of {len(job.files)} file(s) have problems"
        else:
            job.status = "passed"
            if job.kind == "copy":
                job.summary = (f"PASSED - {len(job.files)} file(s), {human(job.bytes_total / 2)} copied and verified"
                               + (f"; {pkl_checked} checked against the PKL" if pkl_checked else "; no PKL hashes, verified against source"))
            else:
                job.summary = f"PASSED - {pkl_checked} asset(s) match the PKL"
        job.summary += f" in {int(dur // 60)} min {int(dur % 60)} s"

    def _write_report(self, job: Job):
        lines = [
            "DCP Ingest report",
            "=" * 60,
            f"Job:        {job.id}",
            f"Type:       {'Copy + verify' if job.kind == 'copy' else 'Verify only'}",
            f"Source:     {job.source}",
        ]
        if job.kind == "copy":
            lines.append(f"Destination: {job.dest}")
        if job.package and job.package.get("titles"):
            lines.append(f"Titles:     {', '.join(job.package['titles'])}")
            lines.append(f"Standard:   {job.package.get('standard')}")
        lines += [
            f"Started:    {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(job.started or job.created))}",
            f"Finished:   {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(job.finished or time.time()))}",
            f"Result:     {job.status.upper()}",
            f"            {job.summary}",
            "",
        ]
        if job.messages:
            lines.append("Notes:")
            lines += [f"  - {m}" for m in job.messages]
            lines.append("")
        lines.append("Files (SHA-1, base64):")
        for f in job.files:
            lines.append(f"[{f.status.upper():5}] {f.path}  ({human(f.size)})")
            if f.pkl_sha1:
                lines.append(f"         PKL:    {f.pkl_sha1}")
            if f.source_sha1:
                lines.append(f"         source: {f.source_sha1}")
            if f.dest_sha1:
                lines.append(f"         {'NAS:   ' if job.kind == 'copy' else 'disk:  '} {f.dest_sha1}")
            if f.note:
                lines.append(f"         {f.note}")
        text = "\n".join(lines) + "\n"
        with open(self.report_path(job.id), "w") as fh:
            fh.write(text)
        # Also put a copy next to (not inside) the copied folder on the NAS.
        if job.kind == "copy" and job.dest_abs and job.status in ("passed", "failed"):
            try:
                with open(job.dest_abs.rstrip("/") + ".ingest-report.txt", "w") as fh:
                    fh.write(text)
            except OSError:
                pass


def new_job(kind: str, source: str, source_abs: str, source_root: str,
            dest: str = "", dest_abs: str = "", overwrite: bool = False) -> Job:
    j = Job(id=time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6], kind=kind,
            source=source, source_abs=source_abs, dest=dest, dest_abs=dest_abs, overwrite=overwrite)
    j._source_root = source_root
    j._phase_start = None
    j._phase_start_bytes = 0
    return j

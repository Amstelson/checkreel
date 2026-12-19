"""Copy / extract / verify engine. One worker thread processes jobs in order.

copy:    copy files to the NAS while hashing the source, read every copy back
         from disk and compare. Zips that were copied get a CRC test.
extract: unpack a zip from the drive straight to the NAS (the zip's CRCs are
         checked while reading), read every file back and compare.
verify:  check files in place.

On top of "copy == source", every file is checked against any reference that
exists for it: the SHA-1 in a DCP packing list (PKL), a checksum file that came
with the delivery (.md5 / .sha1 / .sha256 / MD5SUMS / .mhl), and for zip files
the zip's own CRC-32 values.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import shutil
import sqlite3
import threading
import time
import uuid
import zipfile
import zlib
from dataclasses import asdict, dataclass, field

from . import archive, checksums, dcp

CHUNK = 8 * 1024 * 1024
PARTIAL = ".checkreel-partial"
SKIP_DIRS = (".", "@eaDir", "#recycle", "#snapshot", "__MACOSX")
SKIP_FILES = (".DS_Store", "Thumbs.db")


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
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def is_zip_name(name: str) -> bool:
    return name.lower().endswith(".zip")


def is_archive_main(name: str) -> bool:
    """Archives that can be tested/extracted: zip, rar, 7z (first volume of a multi-part set)."""
    k = archive.kind_of(os.path.basename(name))
    return bool(k) and k[1] == "main"


PY_ZIP_METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA)


def python_can_read_zip(path: str) -> bool:
    """Plain zips that Python unpacks itself (fast, file-by-file hashing)."""
    if not path.lower().endswith(".zip"):
        return False
    try:
        with zipfile.ZipFile(path) as z:
            infos = [i for i in z.infolist() if not i.is_dir()]
            return all(not (i.flag_bits & 0x1) and i.compress_type in PY_ZIP_METHODS for i in infos)
    except (zipfile.BadZipFile, OSError, ValueError):
        return False


@dataclass
class FileResult:
    path: str
    size: int
    source_sha1: str | None = None    # hash while copying / extracting
    dest_sha1: str | None = None      # hash when read back from disk
    pkl_sha1: str | None = None       # expected, from a DCP PKL
    ref_algo: str | None = None       # expected, from a checksum file
    ref_hash: str | None = None
    ref_file: str | None = None
    ref_actual: str | None = None
    zip_status: str | None = None     # ok | bad | skipped
    zip_note: str = ""
    status: str = "pending"           # ok | error | unchecked | pending
    note: str = ""


@dataclass
class Job:
    id: str
    kind: str                    # copy | extract | verify
    source: str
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
    dismissed: bool = False      # hidden from the queue, still in history
    cancel_requested: bool = False

    def title(self) -> str:
        if self.package and self.package.get("titles"):
            return " \u00b7 ".join(self.package["titles"][:3])
        return self.source.rstrip("/").rsplit("/", 1)[-1]

    def size(self) -> int:
        return sum(f.size for f in self.files)

    def public(self, with_files: bool = False) -> dict:
        d = asdict(self)
        for k in ("source_abs", "dest_abs", "cancel_requested"):
            d.pop(k, None)
        if not with_files:
            d.pop("files", None)
            d["file_count"] = len(self.files)
            d["error_count"] = sum(1 for f in self.files if f.status == "error")
        d["title"] = self.title()
        d["size"] = self.size()
        return d


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    created REAL, started REAL, finished REAL,
    kind TEXT, status TEXT, source TEXT, dest TEXT, title TEXT,
    size INTEGER, file_count INTEGER, error_count INTEGER,
    summary TEXT, dismissed INTEGER DEFAULT 0,
    data TEXT
);
CREATE INDEX IF NOT EXISTS jobs_created ON jobs(created);
"""
SUMMARY_COLS = ("id", "created", "started", "finished", "kind", "status", "source", "dest", "title",
                "size", "file_count", "error_count", "summary", "dismissed")
ACTIVE = ("queued", "running")


def _job_from_dict(d: dict) -> Job:
    d = dict(d)
    d["files"] = [FileResult(**{k: v for k, v in x.items() if k in FileResult.__dataclass_fields__})
                  for x in d.get("files", [])]
    d.setdefault("source_abs", "")
    return Job(**{k: v for k, v in d.items() if k in Job.__dataclass_fields__ and k != "cancel_requested"})


class Engine:
    def __init__(self, config_dir: str):
        self.config_dir = config_dir
        self.reports_dir = os.path.join(config_dir, "reports")
        os.makedirs(self.reports_dir, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(os.path.join(config_dir, "checkreel.db"), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.jobs: dict[str, Job] = {}       # jobs shown in the queue (not dismissed)
        self.order: list[str] = []
        self.q: queue.Queue[str] = queue.Queue()
        self._migrate_json()
        self._load_queue()
        threading.Thread(target=self._worker, daemon=True).start()

    # ------------------------------------------------------------- storage
    def _store(self, job: Job):
        d = asdict(job)
        d.pop("cancel_requested", None)
        row = (job.id, job.created, job.started, job.finished, job.kind, job.status, job.source, job.dest,
               job.title(), job.size(), len(job.files), sum(1 for f in job.files if f.status == "error"),
               job.summary, int(job.dismissed), json.dumps(d))
        with self.lock:
            self.db.execute(f"INSERT OR REPLACE INTO jobs ({','.join(SUMMARY_COLS)}, data) "
                            f"VALUES ({','.join('?' * (len(SUMMARY_COLS) + 1))})", row)
            self.db.commit()

    def _migrate_json(self):
        """Import the old history.json once."""
        path = os.path.join(self.config_dir, "history.json")
        if not os.path.isfile(path):
            return
        try:
            with open(path) as f:
                for d in json.load(f):
                    self._store(_job_from_dict(d))
            os.replace(path, path + ".migrated")
        except (OSError, ValueError, TypeError):
            pass

    def _load_queue(self):
        with self.lock:
            # jobs that were queued/running when the container stopped
            for r in self.db.execute("SELECT data FROM jobs WHERE status IN ('queued','running')").fetchall():
                j = _job_from_dict(json.loads(r["data"]))
                j.status, j.finished = "error", j.finished or time.time()
                j.summary = "Error: interrupted - Checkreel was restarted while this job was waiting or running"
                self._store(j)
            rows = self.db.execute("SELECT data FROM jobs WHERE dismissed = 0 ORDER BY created DESC LIMIT 200").fetchall()
        for r in reversed(rows):
            j = _job_from_dict(json.loads(r["data"]))
            self.jobs[j.id] = j
            self.order.append(j.id)

    # ------------------------------------------------------------------- API
    def submit(self, job: Job) -> Job:
        with self.lock:
            self.jobs[job.id] = job
            self.order.append(job.id)
        self._store(job)
        self.q.put(job.id)
        return job

    def list(self) -> list[dict]:
        with self.lock:
            return [self.jobs[i].public() for i in reversed(self.order)][:200]

    def get(self, job_id: str) -> Job | None:
        j = self.jobs.get(job_id)
        if j:
            return j
        with self.lock:
            r = self.db.execute("SELECT data FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return _job_from_dict(json.loads(r["data"])) if r else None

    def cancel(self, job_id: str) -> bool:
        j = self.jobs.get(job_id)
        if not j or j.status not in ACTIVE:
            return False
        j.cancel_requested = True
        if j.status == "queued":
            j.status = "cancelled"
            j.summary = "Cancelled before it started"
            j.finished = time.time()
            self._store(j)
        return True

    def cancel_queued(self) -> int:
        n = 0
        for j in list(self.jobs.values()):
            if j.status == "queued" and self.cancel(j.id):
                n += 1
        return n

    def dismiss(self, statuses: set[str] | None = None, job_id: str | None = None) -> int:
        """Hide finished jobs from the queue. They stay in the history."""
        n = 0
        with self.lock:
            for jid in list(self.order):
                j = self.jobs[jid]
                if j.status in ACTIVE:
                    continue
                if (job_id and jid == job_id) or (not job_id and statuses and j.status in statuses):
                    j.dismissed = True
                    self.order.remove(jid)
                    del self.jobs[jid]
                    self.db.execute("UPDATE jobs SET dismissed = 1 WHERE id = ?", (jid,))
                    n += 1
            self.db.commit()
        return n

    def history(self, q: str = "", status: str = "", kind: str = "", limit: int = 100, offset: int = 0):
        where, args = [], []
        if q:
            where.append("(title LIKE ? OR source LIKE ? OR dest LIKE ? OR summary LIKE ?)")
            args += [f"%{q}%"] * 4
        if status:
            where.append("status = ?")
            args.append(status)
        if kind:
            where.append("kind = ?")
            args.append(kind)
        sql_where = f"WHERE {' AND '.join(where)}" if where else ""
        with self.lock:
            total = self.db.execute(f"SELECT COUNT(*) FROM jobs {sql_where}", args).fetchone()[0]
            rows = self.db.execute(f"SELECT {','.join(SUMMARY_COLS)} FROM jobs {sql_where} "
                                   f"ORDER BY created DESC LIMIT ? OFFSET ?", args + [limit, offset]).fetchall()
            stats = {r[0]: r[1] for r in self.db.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status")}
        items = []
        for r in rows:
            d = dict(r)
            live = self.jobs.get(d["id"])
            if live and live.status in ACTIVE:   # show live state for running jobs
                d.update(status=live.status, summary=live.summary)
            items.append(d)
        return {"total": total, "items": items, "stats": stats}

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
                {"copy": self._run_copy, "extract": self._run_extract, "verify": self._run_verify}[job.kind](job)
            except Cancelled:
                job.status = "cancelled"
                job.summary = "Cancelled by user"
            except Exception as e:  # noqa: BLE001 - report anything to the UI
                job.status = "error"
                job.summary = f"Error: {e}"
                for f in job.files:
                    if f.status == "pending":
                        f.status, f.note = "unchecked", "not processed - the job stopped"
            finally:
                job.finished = time.time()
                job.phase = ""
                job.current_file = ""
                try:
                    self._write_report(job)
                except OSError as e:
                    job.messages.append(f"Could not write report: {e}")
                self._store(job)

    # ------------------------------------------------------------ low level
    def _progress(self, job: Job, n: int):
        if job.cancel_requested:
            raise Cancelled()
        job.bytes_done += n
        elapsed = time.time() - job._phase_start
        if elapsed > 0.5:
            job.speed = (job.bytes_done - job._phase_start_bytes) / elapsed

    def _start_phase(self, job: Job, phase: str):
        job.phase = phase
        job._phase_start = time.time()
        job._phase_start_bytes = job.bytes_done
        job.speed = 0.0

    def _pump(self, job: Job, reader, writer, algos) -> dict[str, bytes]:
        want_crc = "crc32" in algos
        hs = {a: hashlib.new(a) for a in algos if a != "crc32"}
        crc = 0
        buf = bytearray(CHUNK)
        mv = memoryview(buf)
        while True:
            n = reader.readinto(buf)
            if not n:
                break
            chunk = mv[:n]
            for h in hs.values():
                h.update(chunk)
            if want_crc:
                crc = zlib.crc32(chunk, crc)
            if writer is not None:
                view = chunk
                while view:
                    w = writer.write(view)
                    view = view[w:]
            self._progress(job, n)
        out = {a: h.digest() for a, h in hs.items()}
        if want_crc:
            out["crc32"] = crc.to_bytes(4, "big")
        return out

    def _hash_file(self, job: Job, path: str, algos) -> dict[str, bytes]:
        with open(path, "rb", buffering=0) as f:
            _drop_cache(f.fileno())   # force a real read from disk, not from RAM
            d = self._pump(job, f, None, algos)
            _drop_cache(f.fileno())
        return d

    def _write_via_tmp(self, job: Job, reader, dst: str, algos) -> dict[str, bytes]:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = dst + PARTIAL
        try:
            with open(tmp, "wb", buffering=0) as fo:
                d = self._pump(job, reader, fo, algos)
                os.fsync(fo.fileno())
                _drop_cache(fo.fileno())
            os.replace(tmp, dst)
            return d
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

    def _copy_file(self, job: Job, src: str, dst: str, algos) -> dict[str, bytes]:
        with open(src, "rb", buffering=0) as fi:
            d = self._write_via_tmp(job, fi, dst, algos)
            _drop_cache(fi.fileno())
        try:
            st = os.stat(src)
            os.utime(dst, (st.st_atime, st.st_mtime))
        except OSError:
            pass
        return d

    def _zip_test(self, job: Job, path: str) -> tuple[str, str]:
        """Decompress every member and let zipfile check its CRC-32."""
        try:
            with open(path, "rb") as fh:
                _drop_cache(fh.fileno())
                with zipfile.ZipFile(fh) as z:
                    infos = [i for i in z.infolist() if not i.is_dir()]
                    if any(i.flag_bits & 0x1 for i in infos):
                        return "skipped", "password-protected zip - CRC test skipped"
                    for i in infos:
                        with z.open(i) as m:
                            while True:
                                chunk = m.read(CHUNK)
                                if not chunk:
                                    break
                                self._progress(job, len(chunk))
                return "ok", f"zip test passed ({len(infos)} file(s) inside)"
        except NotImplementedError as e:
            return "skipped", f"zip uses a compression method this app cannot read ({e}) - CRC test skipped"
        except (zipfile.BadZipFile, zlib.error, EOFError, OSError) as e:
            return "bad", f"zip is damaged: {e}"

    @staticmethod
    def _zip_size(path: str, password: str | None = None) -> int:
        if python_can_read_zip(path):
            try:
                with zipfile.ZipFile(path) as z:
                    return sum(i.file_size for i in z.infolist() if not i.is_dir())
            except (zipfile.BadZipFile, OSError, ValueError):
                return 0
        if archive.available():
            return sum(e["size"] for e in archive.list_archive(path, password)["entries"] if not e["dir"])
        return 0

    def _archive_test(self, job: Job, path: str, size: int) -> tuple[str, str]:
        """Test an archive: Python for plain zips, 7-Zip for everything else."""
        if python_can_read_zip(path):
            return self._zip_test(job, path)
        if not archive.available():
            return "skipped", "7-Zip is not installed - archive test skipped"
        pw = getattr(job, "_password", None)
        lst = archive.list_archive(path, pw)
        if lst["names_hidden"] and not pw:
            return "skipped", "password-protected archive - enter the password to test it"
        if lst["encrypted"] and not pw:
            return "skipped", "password-protected archive - enter the password to test it"
        run = archive.Run(["t", "-y", archive._pw(pw), path])
        base = job.bytes_done
        run.follow(lambda f: self._progress(job, max(0, int(base + f * size) - job.bytes_done)),
                   lambda: job.cancel_requested)
        if job.cancel_requested:
            raise Cancelled()
        self._progress(job, max(0, base + size - job.bytes_done))
        r = run.result()
        n = sum(1 for e in lst["entries"] if not e["dir"])
        if r["ok"]:
            return "ok", f"archive test passed ({n} file(s) inside)"
        if r["wrong_password"]:
            return "bad", "wrong password - the archive could not be tested"
        if r["missing_volume"]:
            return "bad", f"archive part missing: {r['missing_volume']}"
        if r["errors"]:
            what = archive.explain(next(iter(r["errors"].values())))
            return "bad", f"archive is damaged: {what} ({len(r['errors'])} file(s) affected)"
        return "bad", "archive test failed - the archive is damaged or unreadable"

    @staticmethod
    def _list_files(root: str) -> list[str]:
        if os.path.isfile(root):
            return [os.path.basename(root)]
        out = []
        for d, dirs, files in os.walk(root):
            dirs[:] = sorted(x for x in dirs if not x.startswith(SKIP_DIRS))
            for fn in sorted(files):
                if fn.startswith((".", "._")) or fn in SKIP_FILES or fn.endswith(PARTIAL):
                    continue
                full = os.path.join(d, fn)
                if os.path.isfile(full) and not os.path.islink(full):
                    out.append(os.path.relpath(full, root))
        return out

    # -------------------------------------------------------- references
    def _attach_refs(self, job: Job, base: str, files: list[FileResult], stop_at: str):
        """Fill in PKL hashes, checksum-file hashes and zip flags for `files`.

        `base` is the folder (or single file) the FileResult paths are relative to.
        Returns the number of PKL assets that are missing.
        """
        is_file = os.path.isfile(base)
        base_dir = os.path.dirname(base) if is_file else base

        def absp(fr):
            return base if is_file else os.path.normpath(os.path.join(base, fr.path))

        by_abs = {absp(fr): fr for fr in files}

        # DCP packing lists: the enclosing package (e.g. ASSETMAP at the drive
        # root) plus any packages inside the folder.
        pkgs = []
        enc = dcp.find_enclosing_package(base_dir, stop_at)
        if enc:
            pkgs.append(enc)
        if not is_file:
            pkgs += [p for p in dcp.find_packages(base) if not enc or os.path.abspath(p.folder) != os.path.abspath(enc.folder)]
        missing = 0
        for pkg in pkgs:
            job.messages.extend(w for w in pkg.warnings if "PKL" in w or "parsed" in w)
            for rel, (h, _size) in pkg.expected_hashes().items():
                full = os.path.normpath(os.path.join(pkg.folder, rel))
                inside = full == base if is_file else os.path.commonpath([full, base]) == base
                if not inside:
                    continue
                if full in by_abs:
                    by_abs[full].pkl_sha1 = h
                elif not os.path.exists(full):
                    missing += 1
                    files.append(FileResult(path=os.path.relpath(full, base_dir if is_file else base), size=0,
                                            status="error", note="Listed in the DCP packing list (PKL) but missing"))
        if enc and os.path.abspath(enc.folder) != os.path.abspath(base_dir) and any(f.pkl_sha1 for f in files):
            job.messages.append(f"DCP hashes taken from the ASSETMAP/PKL in parent folder "
                                f"'{os.path.basename(enc.folder) or '/'}' - that ASSETMAP is not part of this job.")
        if pkgs:
            titles = [t for p in pkgs for t in p.titles]
            job.package = {"titles": titles, "standard": pkgs[0].standard, "packages": len(pkgs)}

        # Checksum files (.md5, .sha1, .sha256, MD5SUMS, .mhl ...)
        refs = checksums.collect(base_dir, recursive=not is_file)
        used = set()
        for full, (algo, h, sc) in refs.items():
            fr = by_abs.get(full)
            if fr:
                fr.ref_algo, fr.ref_hash, fr.ref_file = algo, h, sc
                used.add(sc)
        if used:
            job.messages.append(f"Checksum file(s) used: {', '.join(sorted(used))}")
        return missing

    # ------------------------------------------------------------- copy job
    def _run_copy(self, job: Job):
        src, dst = job.source_abs, job.dest_abs
        if not os.path.exists(src):
            raise RuntimeError("Source no longer exists (drive unplugged?)")
        is_file = os.path.isfile(src)
        rels = self._list_files(src)
        if not rels:
            raise RuntimeError("Source folder is empty")

        def s_abs(r): return src if is_file else os.path.join(src, r)
        def d_abs(r): return dst if is_file else os.path.join(dst, r)

        files = [FileResult(path=r, size=os.path.getsize(s_abs(r))) for r in rels]
        total = sum(f.size for f in files)
        self._check_dest(job, dst, total)
        self._attach_refs(job, src, files, job._source_root)
        zips = [f for f in files if is_archive_main(f.path) and f.status != "error"]
        zip_sizes = {f.path: self._zip_size(s_abs(f.path), getattr(job, "_password", None)) for f in zips}
        zip_total = sum(zip_sizes.values())
        job.files = files
        job.bytes_total = 2 * total + zip_total

        self._start_phase(job, "copying")
        for fr in files:
            if fr.status == "error":
                continue
            job.current_file = fr.path
            algos = {"sha1"} | ({fr.ref_algo} if fr.ref_algo else set())
            d = self._copy_file(job, s_abs(fr.path), d_abs(fr.path), algos)
            fr.source_sha1 = b64(d["sha1"])
            if fr.ref_algo:
                fr.ref_actual = d[fr.ref_algo].hex()

        self._start_phase(job, "verifying")
        for fr in files:
            if fr.status == "error":
                continue
            job.current_file = fr.path
            fr.dest_sha1 = b64(self._hash_file(job, d_abs(fr.path), {"sha1"})["sha1"])

        if zips:
            self._start_phase(job, "testing archive")
            for fr in zips:
                job.current_file = fr.path
                fr.zip_status, fr.zip_note = self._archive_test(job, d_abs(fr.path), zip_sizes[fr.path])

        for fr in files:
            self._judge(fr, copy=True)
        self._finish(job)

    # ---------------------------------------------------------- extract job
    def _run_extract(self, job: Job):
        src, dst = job.source_abs, job.dest_abs
        if not os.path.isfile(src):
            raise RuntimeError("Archive no longer exists (drive unplugged?)")
        if not python_can_read_zip(src):
            if not archive.available():
                raise RuntimeError("7-Zip is not installed in this container - cannot unpack this archive")
            return self._run_extract_7z(job)
        with open(src, "rb") as fh, zipfile.ZipFile(fh) as z:
            members, top, unsafe = dcp.zip_layout(z)
            if not members:
                raise RuntimeError("The zip is empty")
            if any(i.flag_bits & 0x1 for i, _ in members):
                raise RuntimeError("The zip is password-protected - extract it on a computer instead")
            if unsafe:
                job.messages.append(f"{unsafe} entr(y/ies) with unsafe paths (../ or absolute) were skipped")
            if top:
                job.messages.append(f"Zip contains a single folder '{top}' - its contents were extracted directly into the destination")
            plan = []
            for info, parts in members:
                rel = "/".join(parts[1:] if top else parts)
                plan.append((info, rel))
            total = sum(i.file_size for i, _ in plan)
            self._check_dest(job, dst, total)
            job.files = [FileResult(path=rel, size=info.file_size) for info, rel in plan]
            job.bytes_total = 2 * total

            self._start_phase(job, "extracting")
            for (info, rel), fr in zip(plan, job.files):
                job.current_file = rel
                try:
                    with z.open(info) as m:
                        d = self._write_via_tmp(job, m, os.path.join(dst, rel), {"sha1"})
                    fr.source_sha1 = b64(d["sha1"])
                    try:
                        mtime = time.mktime(info.date_time + (0, 0, -1))
                        os.utime(os.path.join(dst, rel), (mtime, mtime))
                    except (OverflowError, ValueError, OSError):
                        pass
                except NotImplementedError as e:
                    fr.status, fr.note = "error", f"Compression method not supported ({e}) - extract on a computer"
                except (zipfile.BadZipFile, zlib.error, EOFError) as e:
                    fr.status, fr.note = "error", f"Damaged inside the zip (CRC/read error: {e}) - the zip on the drive is bad"
            _drop_cache(fh.fileno())

        # PKLs and checksum files that were inside the zip
        self._attach_refs(job, dst, job.files, dst)

        self._start_phase(job, "verifying")
        for fr in job.files:
            if fr.status == "error":
                continue
            job.current_file = fr.path
            algos = {"sha1"} | ({fr.ref_algo} if fr.ref_algo else set())
            d = self._hash_file(job, os.path.join(dst, fr.path), algos)
            fr.dest_sha1 = b64(d["sha1"])
            if fr.ref_algo:
                fr.ref_actual = d[fr.ref_algo].hex()
        for fr in job.files:
            self._judge(fr, copy=True, extracted=True)
        self._finish(job)

    def _run_extract_7z(self, job: Job):
        src, dst = job.source_abs, job.dest_abs
        pw = getattr(job, "_password", None)
        name = os.path.basename(src)
        lst = archive.list_archive(src, pw)
        if lst["names_hidden"]:
            raise RuntimeError("Wrong password" if pw else "This archive is password-protected - enter the password")
        if lst["error"]:
            raise RuntimeError(lst["error"])
        if lst["encrypted"] and not pw:
            raise RuntimeError("This archive is password-protected - enter the password")
        files, top, unsafe = archive.layout(lst["entries"])
        if not files:
            raise RuntimeError("The archive is empty")
        if unsafe:
            job.messages.append(f"{unsafe} entr(y/ies) with unsafe paths (../ or absolute) were skipped")
        if top:
            job.messages.append(f"Archive contains a single folder '{top}' - its contents were extracted directly into the destination")
        all_size = sum(e["size"] for e in lst["entries"] if not e["dir"])
        total = sum(e["size"] for e, _ in files)
        self._check_dest(job, dst, all_size)
        job.files = [FileResult(path="/".join(p[1:] if top else p), size=e["size"]) for e, p in files]
        by_arc_path = {e["path"].replace("\\", "/"): fr for (e, _), fr in zip(files, job.files)}
        crc_of = {fr.path: e["crc"] for (e, _), fr in zip(files, job.files)}
        job.bytes_total = all_size + total

        staging = os.path.join(os.path.dirname(dst), f".checkreel-unpack-{job.id}")
        os.makedirs(staging, exist_ok=True)
        try:
            # 1) unpack with 7-Zip: it checks the archive's CRCs / authentication as it goes
            self._start_phase(job, "extracting")
            run = archive.Run(["x", "-y", "-scrcSHA1", "-o" + staging, archive._pw(pw), src])
            run.follow(lambda f: self._progress(job, max(0, int(f * all_size) - job.bytes_done)),
                       lambda: job.cancel_requested)
            if job.cancel_requested:
                raise Cancelled()
            self._progress(job, max(0, all_size - job.bytes_done))
            r = run.result()
            if r["wrong_password"] and (not r["errors"] or all("password" in w.lower() for w in r["errors"].values())):
                raise RuntimeError("Wrong password")
            if r["missing_volume"]:
                raise RuntimeError(f"A part of the archive is missing: {r['missing_volume']} - "
                                   f"all parts must be in the same folder")
            if r["not_archive"]:
                raise RuntimeError("Not a readable archive (damaged, or an unsupported format)")
            for apath, what in r["errors"].items():
                fr = by_arc_path.get(apath.replace("\\", "/"))
                if fr:
                    fr.status, fr.note = "error", archive.explain(what)
                else:
                    job.messages.append(f"7-Zip: {what} : {apath}")
            if r["rc"] not in (0, 1) and not r["errors"]:
                raise RuntimeError("7-Zip could not unpack the archive:\n" + r["text"][-600:])

            # 2) read every unpacked file back from disk
            self._start_phase(job, "verifying")
            digests = []
            for d, _dirs, fs in os.walk(staging):
                for fn in fs:
                    full = os.path.join(d, fn)
                    if os.path.islink(full):
                        continue
                    rel_arc = os.path.relpath(full, staging).replace(os.sep, "/")
                    fr = by_arc_path.get(rel_arc)
                    if fr is not None:
                        job.current_file = fr.path
                    dg = self._hash_file(job, full, {"sha1"} | ({"crc32"} if fr is not None and crc_of.get(fr.path) else set())) \
                        if fr is not None else self._hash_file(job, full, {"sha1"})
                    digests.append(dg["sha1"])
                    if fr is None:
                        continue
                    fr.dest_sha1 = b64(dg["sha1"])
                    if crc_of.get(fr.path) and "crc32" in dg:
                        fr.ref_algo, fr.ref_hash, fr.ref_file = "crc32", crc_of[fr.path], name
                        fr.ref_actual = dg["crc32"].hex()
            # 7-Zip's combined SHA-1 of everything it unpacked vs. what is on disk now
            if r["sum"] and not r["errors"]:
                mine = archive.combined_sha1(digests)
                if mine == r["sum"]:
                    for fr in job.files:
                        if fr.status != "error":
                            fr.zip_status, fr.zip_note = "ok", "matches the archive content"
                else:
                    job.messages.append("The files on disk do not match what 7-Zip unpacked (combined SHA-1 differs)")
                    for fr in job.files:
                        if fr.status != "error" and not fr.ref_hash:
                            fr.zip_status, fr.zip_note = "bad", "does not match the archive content"
            for fr in job.files:
                if fr.status != "error" and fr.dest_sha1 is None:
                    fr.status, fr.note = "error", "Not found after unpacking"

            # 3) move into place (dropping macOS junk) and check PKLs / checksum files inside
            src_root = os.path.join(staging, top) if top else staging
            for d, _dirs, fs in os.walk(src_root):
                for fn in fs:
                    full = os.path.join(d, fn)
                    rel = os.path.relpath(full, src_root)
                    if dcp.zip_member_parts(rel.replace(os.sep, "/")) is None:
                        continue
                    target = os.path.join(dst, rel)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    os.replace(full, target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        self._attach_refs(job, dst, job.files, dst)
        for fr in job.files:
            if fr.status == "error" and fr.dest_sha1 is None:
                continue
            self._judge_archive(fr)
        self._finish(job)

    @staticmethod
    def _judge_archive(fr: FileResult):
        bad, good = [], []
        if fr.status == "error":
            bad.append(fr.note)
        if fr.ref_hash:
            if fr.ref_actual == fr.ref_hash:
                good.append(f"matches CRC32 in {fr.ref_file}")
            elif not bad:   # 7-Zip already reported this file's error
                bad.append(f"Does not match the CRC32 stored in {fr.ref_file}")
        if fr.pkl_sha1:
            if fr.dest_sha1 == fr.pkl_sha1:
                good.append("matches DCP PKL hash")
            else:
                bad.append("Does not match the DCP PKL hash - the DCP inside the archive is damaged")
        if fr.zip_status == "bad":
            bad.append(fr.zip_note)
        elif fr.zip_status == "ok" and not good:
            good.append(fr.zip_note)
        if not bad and not good:
            good.append("unpacked and read back OK")
        fr.status = "error" if bad else "ok"
        fr.note = "; ".join(bad or good)

    # ----------------------------------------------------------- verify job
    def _run_verify(self, job: Job):
        target = job.source_abs
        if not os.path.exists(target):
            raise RuntimeError("Path no longer exists")
        is_file = os.path.isfile(target)
        rels = self._list_files(target)
        files = [FileResult(path=r, size=os.path.getsize(target if is_file else os.path.join(target, r))) for r in rels]
        self._attach_refs(job, target, files, job._source_root)
        for f in files:
            if f.status != "error" and is_archive_main(f.path):
                f.zip_status = "pending"
        checkable = [f for f in files if f.status != "error" and (f.pkl_sha1 or f.ref_hash or f.zip_status)]
        if not checkable and not any(f.status == "error" for f in files):
            raise RuntimeError("Nothing to verify here: no DCP packing list, no checksum file "
                               "(.md5 / .sha1 / .sha256 / .mhl) and no zip files. "
                               "Use 'Copy + verify' - it checks the copy against the drive.")
        job.files = files
        p = (lambda r: target) if is_file else (lambda r: os.path.join(target, r))
        zsize: dict[str, int] = {}
        job.bytes_total = sum(f.size for f in checkable if f.pkl_sha1 or f.ref_hash) + \
            sum(zsize.setdefault(f.path, self._zip_size(p(f.path), getattr(job, "_password", None))) for f in checkable if f.zip_status)

        self._start_phase(job, "verifying")
        for fr in checkable:
            job.current_file = fr.path
            algos = ({"sha1"} if fr.pkl_sha1 else set()) | ({fr.ref_algo} if fr.ref_algo else set())
            if algos:
                d = self._hash_file(job, p(fr.path), algos)
                if "sha1" in d:
                    fr.dest_sha1 = b64(d["sha1"])
                if fr.ref_algo:
                    fr.ref_actual = d[fr.ref_algo].hex()
            if fr.zip_status:
                fr.zip_status, fr.zip_note = self._archive_test(job, p(fr.path), zsize.get(fr.path, 0))
        for fr in files:
            if fr in checkable or fr.status == "error":
                self._judge(fr, copy=False)
            else:
                fr.status, fr.note = "unchecked", "no reference hash for this file"
        self._finish(job)

    # --------------------------------------------------------------- shared
    def _check_dest(self, job: Job, dst: str, total: int):
        if os.path.exists(dst) and not job.overwrite:
            raise RuntimeError(f"Destination '{job.dest}' already exists. Tick 'overwrite' to replace it.")
        parent = os.path.dirname(dst)
        os.makedirs(parent, exist_ok=True)
        free = shutil.disk_usage(parent).free
        if free < total + 512 * 1024 * 1024:
            raise RuntimeError(f"Not enough space at the destination: need {human(total)}, {human(free)} free")

    @staticmethod
    def _judge(fr: FileResult, copy: bool, extracted: bool = False):
        if fr.status == "error" and fr.dest_sha1 is None and fr.source_sha1 is None and not fr.zip_status:
            return  # already failed earlier (missing file, damaged zip entry)
        bad, good = [], []
        if copy and fr.source_sha1 and fr.dest_sha1 and fr.source_sha1 != fr.dest_sha1:
            bad.append("Copy differs from what was read from the source - copy again")
        if fr.pkl_sha1:
            actual = fr.dest_sha1 or fr.source_sha1
            if actual == fr.pkl_sha1:
                good.append("matches DCP PKL hash")
            elif copy and fr.source_sha1 != fr.pkl_sha1:
                bad.append("Does not match the DCP PKL hash - the source DCP is damaged"
                           + (" (zip was made from a bad DCP)" if extracted else ""))
            else:
                bad.append("Does not match the DCP PKL hash")
        if fr.ref_hash:
            name = f"{fr.ref_algo.upper()} in {fr.ref_file}"
            if fr.ref_actual == fr.ref_hash:
                good.append(f"matches {name}")
            elif copy:
                bad.append(f"Does not match {name} - the source file is damaged (or the checksum file is wrong)")
            else:
                bad.append(f"Does not match {name}")
        if fr.zip_status == "bad":
            bad.append(fr.zip_note)
        elif fr.zip_status in ("ok", "skipped"):
            good.append(fr.zip_note)
        if copy and not bad and not good:
            good.append("extracted and read back OK" if extracted else "copy identical to source")
        fr.status = "error" if bad else "ok"
        fr.note = "; ".join(bad or good)

    def _finish(self, job: Job):
        files = job.files
        errors = [f for f in files if f.status == "error"]
        n_pkl = sum(1 for f in files if f.status == "ok" and f.pkl_sha1)
        n_ref = sum(1 for f in files if f.status == "ok" and f.ref_hash and f.ref_algo != "crc32")
        n_crc = sum(1 for f in files if f.status == "ok" and f.ref_algo == "crc32")
        n_zip = sum(1 for f in files if f.status == "ok" and f.zip_status == "ok")
        unchecked = sum(1 for f in files if f.status == "unchecked")
        extras = []
        if n_pkl:
            extras.append(f"{n_pkl} vs DCP PKL")
        if n_ref:
            extras.append(f"{n_ref} vs checksum files")
        if n_crc:
            extras.append(f"{n_crc} vs archive CRC")
        if n_zip and job.kind == "extract":
            extras.append(f"{n_zip} vs archive content")
        elif n_zip:
            extras.append(f"{n_zip} archive test{'s' if n_zip > 1 else ''}")
        extra = f" ({', '.join(extras)})" if extras else ""
        dur = time.time() - (job.started or time.time())
        if errors:
            job.status = "failed"
            job.summary = f"FAILED - {len(errors)} of {len(files)} file(s) have problems"
        else:
            job.status = "passed"
            size = human(sum(f.size for f in files))
            if job.kind == "copy":
                job.summary = f"PASSED - {len(files)} file(s), {size} copied and verified{extra}"
            elif job.kind == "extract":
                job.summary = f"PASSED - {len(files)} file(s), {size} extracted and verified{extra}"
            else:
                job.summary = f"PASSED - {len(files) - unchecked} file(s) verified{extra}"
                if unchecked:
                    job.summary += f"; {unchecked} without a reference hash not checked"
        job.summary += f" in {int(dur // 60)} min {int(dur % 60)} s"

    def _write_report(self, job: Job):
        kind = {"copy": "Copy + verify", "extract": "Extract zip + verify", "verify": "Verify only"}[job.kind]
        lines = [
            "Checkreel report", "=" * 60,
            f"Job:         {job.id}",
            f"Type:        {kind}",
            f"Source:      {job.source}",
        ]
        if job.dest:
            lines.append(f"Destination: {job.dest}")
        if job.package and job.package.get("titles"):
            lines.append(f"DCP titles:  {', '.join(job.package['titles'])}")
        lines += [
            f"Started:     {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(job.started or job.created))}",
            f"Finished:    {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(job.finished or time.time()))}",
            f"Result:      {job.status.upper()}",
            f"             {job.summary}", "",
        ]
        if job.messages:
            lines.append("Notes:")
            lines += [f"  - {m}" for m in job.messages]
            lines.append("")
        lines.append("Files (SHA-1 in base64, checksum-file hashes in hex):")
        for f in job.files:
            lines.append(f"[{f.status.upper():9}] {f.path}  ({human(f.size)})")
            if f.pkl_sha1:
                lines.append(f"            PKL SHA-1:   {f.pkl_sha1}")
            if f.ref_hash:
                lines.append(f"            {f.ref_algo.upper():6} ref:  {f.ref_hash}  ({f.ref_file})")
                lines.append(f"            {f.ref_algo.upper():6} got:  {f.ref_actual}")
            if f.source_sha1:
                lines.append(f"            {'from zip' if job.kind == 'extract' else 'source'}:     {f.source_sha1}")
            if f.dest_sha1:
                lines.append(f"            {'on disk' if job.kind == 'verify' else 'copy'}:       {f.dest_sha1}")
            if f.note:
                lines.append(f"            {f.note}")
        text = "\n".join(lines) + "\n"
        with open(self.report_path(job.id), "w") as fh:
            fh.write(text)
        if job.kind in ("copy", "extract") and job.dest_abs and job.status in ("passed", "failed"):
            try:
                with open(job.dest_abs.rstrip("/") + ".checkreel-report.txt", "w") as fh:
                    fh.write(text)
            except OSError:
                pass


def new_job(kind: str, source: str, source_abs: str, source_root: str,
            dest: str = "", dest_abs: str = "", overwrite: bool = False, password: str | None = None) -> Job:
    j = Job(id=time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6], kind=kind,
            source=source, source_abs=source_abs, dest=dest, dest_abs=dest_abs, overwrite=overwrite)
    j._source_root = source_root
    j._password = password or None   # kept in memory only, never written to history or reports
    j._phase_start = time.time()
    j._phase_start_bytes = 0
    return j

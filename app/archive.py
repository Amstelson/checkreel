"""RAR / 7z / encrypted-zip support through the 7-Zip command line program (7zz).

Plain zips are still handled in Python (engine.py). Everything else goes through 7-Zip:
listing, testing and extracting.

Verification of an extraction:
  * 7-Zip checks the archive's own CRC / authentication data while unpacking,
  * with -scrcSHA1 it prints a combined SHA-1 of everything it unpacked
    (the per-file SHA-1 digests added up as little-endian numbers, plus a carry
    count), which Checkreel reproduces from the files read back from disk,
  * where the archive stores a usable CRC-32 per file, each file is also
    compared individually.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import xml.etree.ElementTree as ET

from . import dcp

SEVENZIP = os.environ.get("SEVENZIP_BIN") or shutil.which("7zz") or shutil.which("7z")
NO_PASSWORD = "checkreel-no-password"   # passed when the user gave none, so 7-Zip never waits for input
ENV = dict(os.environ, LANG="C.UTF-8", LC_ALL="C.UTF-8")

RAR_PART = re.compile(r"^(?P<base>.+)\.part(?P<n>\d+)\.rar$", re.I)
OLD_RAR_PART = re.compile(r"^.+\.r\d\d$", re.I)
SPLIT = re.compile(r"^(?P<base>.+\.(?P<fmt>7z|zip))\.(?P<n>\d{3})$", re.I)
ZIP_PART = re.compile(r"^.+\.z\d\d$", re.I)

ERR_LINE = re.compile(r"ERROR: (?P<what>[^:]+?) : (?P<path>.+)$")   # may follow progress output on the same line
SUM_LINE = re.compile(r"SHA1\s+for data:\s+(?P<h>[0-9a-fA-F]{40})(?:-(?P<c>[0-9a-fA-F]+))?")
PCT = re.compile(rb"(\d{1,3})%")


def available() -> bool:
    return bool(SEVENZIP)


def kind_of(name: str) -> tuple[str, str] | None:
    """-> (format, role) for archive files. role: main | part (a later volume)."""
    low = name.lower()
    m = RAR_PART.match(low)
    if m:
        return "rar", "main" if int(m.group("n")) == 1 else "part"
    if low.endswith(".rar"):
        return "rar", "main"
    if OLD_RAR_PART.match(low):
        return "rar", "part"
    m = SPLIT.match(low)
    if m:
        return m.group("fmt"), "main" if int(m.group("n")) == 1 else "part"
    if low.endswith(".7z"):
        return "7z", "main"
    if low.endswith(".zip"):
        return "zip", "main"
    if ZIP_PART.match(low):
        return "zip", "part"
    return None


def is_archive(name: str) -> bool:
    return kind_of(name) is not None


def _pw(password: str | None) -> str:
    return "-p" + (password or NO_PASSWORD)


def _run(args, timeout=60) -> tuple[int, str]:
    p = subprocess.run([SEVENZIP, *args], capture_output=True, timeout=timeout, env=ENV, stdin=subprocess.DEVNULL)
    return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")


def list_archive(path: str, password: str | None = None, timeout: int = 60) -> dict:
    """Entries of an archive. Never raises: problems come back in 'error'."""
    out = {"ok": False, "entries": [], "encrypted": False, "names_hidden": False, "error": None, "solid": False}
    if not SEVENZIP:
        out["error"] = "7-Zip is not installed in this container"
        return out
    try:
        rc, text = _run(["l", "-slt", "-ba", "-sccUTF-8", _pw(password), path], timeout)
    except subprocess.TimeoutExpired:
        out["error"] = "Reading the archive took too long"
        return out
    if "Cannot open encrypted archive" in text:
        out.update(names_hidden=True, encrypted=True,
                   error="Wrong password" if password else "Password needed to open this archive")
        return out
    if "Can not open the file as archive" in text or "Is not archive" in text:
        out["error"] = "Not a readable archive (damaged, or an unsupported format)"
        return out
    m = re.search(r"Missing volume : (.+)", text)
    if m:
        out["error"] = f"Missing part: {m.group(1).strip()}"
    fmt = (kind_of(os.path.basename(path)) or ("", ""))[0]
    for block in re.split(r"\n\s*\n", text):
        kv = {}
        for line in block.splitlines():
            k, sep, v = line.partition(" = ")
            if sep:
                kv[k.strip()] = v.strip()
        if "Path" not in kv:
            continue
        is_dir = kv.get("Folder") == "+" or "D" in kv.get("Attributes", "")[:1]
        enc = kv.get("Encrypted") == "+"
        crc = kv.get("CRC") or None
        # Encrypted RAR5 stores a keyed checksum instead of the plain CRC; AES zips store none.
        if crc and enc and fmt == "rar":
            crc = None
        out["entries"].append({
            "path": kv["Path"], "dir": is_dir, "size": int(kv.get("Size") or 0),
            "crc": crc.lower() if crc else None, "encrypted": enc,
        })
        out["encrypted"] |= enc
        out["solid"] |= kv.get("Solid") == "+"
    out["ok"] = out["error"] is None
    return out


def layout(entries: list[dict]):
    """-> (files [(entry, parts)], common top folder or None, unsafe count)."""
    files, unsafe = [], 0
    for e in entries:
        if e["dir"]:
            continue
        parts = dcp.zip_member_parts(e["path"])
        if parts is None:
            n = e["path"].replace("\\", "/")
            if ".." in n.split("/") or n.startswith("/"):
                unsafe += 1
            continue
        files.append((e, parts))
    tops = {p[0] for _, p in files}
    top = next(iter(tops)) if len(tops) == 1 and files and all(len(p) > 1 for _, p in files) else None
    return files, top, unsafe


_cache: dict = {}
_cache_lock = threading.Lock()


def info(path: str, password: str | None = None) -> dict | None:
    """What the browser shows for an archive (cached by path, size and date)."""
    fmt_role = kind_of(os.path.basename(path))
    if not fmt_role:
        return None
    fmt, role = fmt_role
    if role == "part":
        return {"fmt": fmt, "part": True}
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_size, st.st_mtime, password)
    with _cache_lock:
        if key in _cache:
            return _cache[key]

    res = None
    if fmt == "zip" and not SPLIT.match(path.lower()):
        z = dcp.zip_info(path)
        if z and not z["encrypted"]:
            res = dict(z, fmt="zip", names_hidden=False, error=None, needs_7z=False)
    if res is None:
        lst = list_archive(path, password)
        files, top, _ = layout(lst["entries"])
        has_am = any(p[-1] in dcp.ASSETMAP_NAMES for _, p in files)
        titles = []
        if has_am and not lst["solid"] and (not lst["encrypted"] or password):
            titles = _cpl_titles(path, [e["path"] for e, p in files
                                        if p[-1].lower().endswith(".xml") and e["size"] < 2 * 1024 * 1024][:30], password)
        res = {"fmt": fmt, "files": len(files), "size": sum(e["size"] for e, _ in files), "top_folder": top,
               "dcp": has_am, "titles": titles, "encrypted": lst["encrypted"], "names_hidden": lst["names_hidden"],
               "error": None if lst["names_hidden"] else lst["error"], "needs_7z": True, "unsafe": 0}
    with _cache_lock:
        if len(_cache) > 500:
            _cache.clear()
        _cache[key] = res
    return res


def _cpl_titles(path: str, xml_paths: list[str], password: str | None) -> list[str]:
    titles = []
    for xp in xml_paths:
        try:
            p = subprocess.run([SEVENZIP, "e", "-so", "-sccUTF-8", _pw(password), path, xp],
                               capture_output=True, timeout=15, env=ENV, stdin=subprocess.DEVNULL)
            root = ET.fromstring(p.stdout)
        except (subprocess.TimeoutExpired, ET.ParseError, OSError):
            continue
        if root.tag.rsplit("}", 1)[-1] == "CompositionPlaylist":
            for c in root:
                if c.tag.rsplit("}", 1)[-1] == "ContentTitleText" and c.text:
                    titles.append(c.text.strip())
    return titles


def combined_sha1(digests: list[bytes]) -> tuple[str, int]:
    """7-Zip's 'SHA1 for data': SHA-1 digests summed as little-endian 160-bit numbers."""
    total = sum(int.from_bytes(d, "little") for d in digests)
    return (total % (1 << 160)).to_bytes(20, "little").hex(), total >> 160


class Run:
    """A running 7-Zip extract/test with progress (0..1) and parsed results."""

    def __init__(self, args: list[str]):
        self.proc = subprocess.Popen([SEVENZIP, *args, "-bsp1", "-bso1", "-bse1", "-sccUTF-8"],
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, env=ENV)
        self.raw = bytearray()

    def follow(self, on_fraction, should_stop):
        """Read output until 7-Zip exits, calling on_fraction(0..1) as it reports progress."""
        fd = self.proc.stdout.fileno()
        while True:
            if should_stop():
                self.kill()
                return
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            self.raw += chunk
            pcts = PCT.findall(chunk)
            if pcts:
                on_fraction(min(100, int(pcts[-1])) / 100)
        self.proc.wait()

    def kill(self):
        try:
            self.proc.kill()
            self.proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def result(self) -> dict:
        text = self.raw.decode("utf-8", "replace").replace("\b", "")
        errors: dict[str, str] = {}
        for line in text.splitlines():
            m = ERR_LINE.search(line.strip())
            if m:
                errors[m.group("path").strip()] = m.group("what").strip()
        s = SUM_LINE.search(text)
        missing = re.search(r"Missing volume : (.+)", text)
        return {
            "rc": self.proc.returncode,
            "errors": errors,
            "sum": (s.group("h").lower(), int(s.group("c") or "0", 16)) if s else None,
            "wrong_password": "Wrong password" in text or "Cannot open encrypted archive" in text,
            "missing_volume": missing.group(1).strip() if missing else None,
            "not_archive": "Can not open the file as archive" in text,
            "ok": "Everything is Ok" in text and self.proc.returncode == 0,
            "text": text[-4000:],
        }


def explain(what: str) -> str:
    w = what.lower()
    if "wrong password" in w:
        return "Wrong password"
    if "crc failed" in w:
        return "CRC error inside the archive - the archive on the source is damaged"
    if "data error" in w:
        return "Data error inside the archive - the archive is damaged or a part is missing"
    if "unexpected end" in w:
        return "The archive ends too early - it is incomplete"
    if "unsupported" in w:
        return "Unsupported compression method"
    return what

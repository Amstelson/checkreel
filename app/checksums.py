"""Checksum files that often travel with deliveries.

Supported:
  * GNU style  (md5sum / sha1sum / sha256sum):   <hash>  <file>   or  <hash> *<file>
  * BSD style:                                    MD5 (<file>) = <hash>
  * single-hash files next to a file:            movie.mov.md5 containing only the hash
  * MHL v1 (.mhl, ASC Media Hash List) with md5 / sha1 / sha256 entries
"""

from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET

ALGO_BY_EXT = {
    ".md5": "md5", ".md5sum": "md5",
    ".sha1": "sha1", ".sha1sum": "sha1",
    ".sha256": "sha256", ".sha256sum": "sha256",
    ".mhl": None,
}
ALGO_BY_NAME = {
    "md5sums": "md5", "md5sums.txt": "md5", "md5sum.txt": "md5", "checksums.md5": "md5",
    "sha1sums": "sha1", "sha1sums.txt": "sha1",
    "sha256sums": "sha256", "sha256sums.txt": "sha256", "checksums.sha256": "sha256",
}
LEN_TO_ALGO = {32: "md5", 40: "sha1", 64: "sha256"}
MAX_SIDECAR_BYTES = 10 * 1024 * 1024

GNU = re.compile(r"^\s*([0-9a-fA-F]{32}|[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\s+[ *]?(.+?)\s*$")
BSD = re.compile(r"^\s*(MD5|SHA1|SHA-1|SHA256|SHA-256)\s*\((.+)\)\s*=\s*([0-9a-fA-F]+)\s*$", re.I)
BARE = re.compile(r"^\s*([0-9a-fA-F]{32}|[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\s*$")


def is_sidecar(name: str) -> bool:
    low = name.lower()
    return low in ALGO_BY_NAME or os.path.splitext(low)[1] in ALGO_BY_EXT


def _norm_algo(a: str) -> str:
    return a.lower().replace("-", "")


def _parse_text(path: str, default_algo: str | None) -> list[tuple[str, str, str]]:
    """-> list of (relative filename, algo, hex)."""
    out = []
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    for line in lines:
        if not line.strip() or line.lstrip().startswith(("#", ";")):
            continue
        m = BSD.match(line)
        if m:
            out.append((m.group(2), _norm_algo(m.group(1)), m.group(3).lower()))
            continue
        m = GNU.match(line)
        if m:
            h = m.group(1).lower()
            out.append((m.group(2), default_algo or LEN_TO_ALGO[len(h)], h))
            continue
    if not out and len(lines) >= 1:
        m = BARE.match(lines[0])
        if m:  # movie.mov.md5 containing only the hash
            target = os.path.splitext(os.path.basename(path))[0]
            h = m.group(1).lower()
            out.append((target, LEN_TO_ALGO[len(h)], h))
    return out


def _parse_mhl(path: str) -> list[tuple[str, str, str]]:
    out = []
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return out
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] != "hash":
            continue
        fname, best = None, None
        for c in el:
            t = c.tag.rsplit("}", 1)[-1].lower()
            if t == "file" and c.text:
                fname = c.text.strip()
            elif t in ("md5", "sha1", "sha256") and c.text and best is None:
                best = (t, c.text.strip().lower())
        if fname and best:
            out.append((fname, best[0], best[1]))
    return out


def parse_sidecar(path: str) -> list[tuple[str, str, str]]:
    try:
        if os.path.getsize(path) > MAX_SIDECAR_BYTES:
            return []
    except OSError:
        return []
    low = os.path.basename(path).lower()
    ext = os.path.splitext(low)[1]
    if ext == ".mhl":
        return _parse_mhl(path)
    return _parse_text(path, ALGO_BY_NAME.get(low) or ALGO_BY_EXT.get(ext))


def collect(folder: str, recursive: bool = True) -> dict[str, tuple[str, str, str]]:
    """abs file path -> (algo, hex, sidecar file name) for every checksum file in folder."""
    refs: dict[str, tuple[str, str, str]] = {}
    walker = os.walk(folder) if recursive else [(folder, [], os.listdir(folder))]
    for d, dirs, files in walker:
        dirs[:] = [x for x in dirs if not x.startswith((".", "@eaDir", "#recycle"))]
        for fn in files:
            if not is_sidecar(fn):
                continue
            sc = os.path.join(d, fn)
            if not os.path.isfile(sc):
                continue
            for rel, algo, h in parse_sidecar(sc):
                rel = rel.replace("\\", "/")
                while rel.startswith("./"):
                    rel = rel[2:]
                full = os.path.normpath(os.path.join(d, rel))
                prev = refs.get(full)
                # prefer the strongest hash if several checksum files mention the same file
                if prev is None or ["md5", "sha1", "sha256"].index(algo) > ["md5", "sha1", "sha256"].index(prev[0]):
                    refs[full] = (algo, h, fn)
    return refs

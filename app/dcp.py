"""DCP parsing: ASSETMAP, PKL and CPL (SMPTE and Interop).

A "package" is any folder that contains an ASSETMAP (Interop) or
ASSETMAP.xml (SMPTE). The ASSETMAP maps asset UUIDs to file paths, the
PKL (packing list) holds the SHA-1 hash (base64) and size of every asset,
and the CPL holds the human-readable title.
"""

from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from urllib.parse import unquote

ASSETMAP_NAMES = ("ASSETMAP.xml", "ASSETMAP")
MAX_XML_BYTES = 20 * 1024 * 1024  # never parse huge files as XML


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el, name):
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _children(el, name):
    return [c for c in el if _local(c.tag) == name]


def _text(el, name, default=""):
    c = _child(el, name)
    return (c.text or "").strip() if c is not None and c.text else default


def _uuid(s: str) -> str:
    s = (s or "").strip().lower()
    return s[9:] if s.startswith("urn:uuid:") else s


def find_assetmap(folder: str) -> str | None:
    for n in ASSETMAP_NAMES:
        p = os.path.join(folder, n)
        if os.path.isfile(p):
            return p
    return None


def is_package(folder: str) -> bool:
    return find_assetmap(folder) is not None


def _safe_parse(path: str):
    try:
        if os.path.getsize(path) > MAX_XML_BYTES:
            return None
        return ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return None


@dataclass
class Asset:
    id: str
    relpath: str               # relative to the package folder
    hash_b64: str | None = None
    size: int | None = None
    type: str = ""
    in_pkl: bool = False


@dataclass
class Package:
    folder: str
    standard: str                       # "SMPTE" or "Interop"
    assetmap: str
    titles: list[str] = field(default_factory=list)
    assets: dict[str, Asset] = field(default_factory=dict)   # relpath -> Asset
    pkl_files: list[str] = field(default_factory=list)
    cpl_files: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def expected_hashes(self) -> dict[str, tuple[str, int | None]]:
        """relpath -> (sha1 base64, size) for every asset listed in a PKL."""
        return {a.relpath: (a.hash_b64, a.size) for a in self.assets.values()
                if a.in_pkl and a.hash_b64}

    def to_dict(self) -> dict:
        return {
            "folder": self.folder,
            "standard": self.standard,
            "titles": self.titles,
            "pkl_count": len(self.pkl_files),
            "cpl_count": len(self.cpl_files),
            "asset_count": len(self.assets),
            "hashed_assets": len(self.expected_hashes()),
            "warnings": self.warnings,
        }


def _norm_path(p: str) -> str:
    p = unquote(p.strip())
    if p.startswith("file://"):
        p = p[7:]
    p = p.replace("\\", "/").lstrip("/")
    while p.startswith("./"):
        p = p[2:]
    return os.path.normpath(p)


def parse_package(folder: str) -> Package | None:
    am_path = find_assetmap(folder)
    if not am_path:
        return None
    standard = "SMPTE" if am_path.endswith(".xml") else "Interop"
    pkg = Package(folder=folder, standard=standard, assetmap=am_path)

    root = _safe_parse(am_path)
    if root is None:
        pkg.warnings.append("ASSETMAP could not be parsed")
        return pkg

    pkl_ids: set[str] = set()
    asset_list = _child(root, "AssetList")
    for a in (_children(asset_list, "Asset") if asset_list is not None else []):
        aid = _uuid(_text(a, "Id"))
        if _text(a, "PackingList").lower() == "true":
            pkl_ids.add(aid)
        chunks = _child(a, "ChunkList")
        for ch in (_children(chunks, "Chunk") if chunks is not None else []):
            rel = _norm_path(_text(ch, "Path"))
            if rel and not rel.startswith(".."):
                pkg.assets[rel] = Asset(id=aid, relpath=rel)

    by_id = {a.id: a for a in pkg.assets.values()}

    # Find PKLs: flagged in the ASSETMAP, plus any XML whose root is a PackingList.
    candidates = [a.relpath for a in pkg.assets.values()
                  if a.id in pkl_ids or a.relpath.lower().endswith(".xml")]
    for rel in candidates:
        full = os.path.join(folder, rel)
        if not os.path.isfile(full):
            continue
        x = _safe_parse(full)
        if x is None:
            continue
        kind = _local(x.tag)
        if kind == "PackingList":
            pkg.pkl_files.append(rel)
            al = _child(x, "AssetList")
            for pa in (_children(al, "Asset") if al is not None else []):
                pid = _uuid(_text(pa, "Id"))
                asset = by_id.get(pid)
                if asset is None:
                    pkg.warnings.append(f"PKL asset {pid} is not in the ASSETMAP")
                    continue
                asset.in_pkl = True
                asset.hash_b64 = _text(pa, "Hash") or None
                sz = _text(pa, "Size")
                asset.size = int(sz) if sz.isdigit() else None
                asset.type = _text(pa, "Type")
        elif kind == "CompositionPlaylist":
            pkg.cpl_files.append(rel)
            title = _text(x, "ContentTitleText")
            if title:
                pkg.titles.append(title)

    if not pkg.pkl_files:
        pkg.warnings.append("No packing list (PKL) found - only copy-vs-source verification is possible")
    if not pkg.cpl_files:
        pkg.warnings.append("No composition playlist (CPL) found")
    return pkg


def find_enclosing_package(path: str, stop_at: str) -> Package | None:
    """Nearest package at `path` or any ancestor up to (and including) stop_at."""
    path = os.path.abspath(path)
    stop_at = os.path.abspath(stop_at)
    cur = path
    while True:
        if is_package(cur):
            return parse_package(cur)
        if cur == stop_at or os.path.dirname(cur) == cur:
            return None
        cur = os.path.dirname(cur)


def quick_titles(folder: str) -> list[str]:
    """Cheap title lookup for directory listings."""
    pkg = parse_package(folder)
    return pkg.titles if pkg else []


# ---------------------------------------------------------------- ZIP files
import zipfile  # noqa: E402

JUNK_PARTS = ("__MACOSX",)


def zip_member_parts(name: str) -> list[str] | None:
    """Safe path parts for a zip member, or None for junk / unsafe entries."""
    name = name.replace("\\", "/")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts) or name.startswith("/") or ":" in parts[0]:
        return None
    if parts[0] in JUNK_PARTS or parts[-1].startswith("._") or parts[-1] == ".DS_Store" or parts[-1] == "Thumbs.db":
        return None
    return parts


def zip_layout(z: zipfile.ZipFile):
    """-> (members [(ZipInfo, parts)], common top folder or None, skipped unsafe count)."""
    members, unsafe = [], 0
    for info in z.infolist():
        if info.is_dir():
            continue
        parts = zip_member_parts(info.filename)
        if parts is None:
            n = info.filename.replace("\\", "/")
            if ".." in n.split("/") or n.startswith("/"):
                unsafe += 1
            continue
        members.append((info, parts))
    tops = {p[0] for _, p in members}
    top = None
    if len(tops) == 1 and all(len(p) > 1 for _, p in members):
        top = next(iter(tops))
    return members, top, unsafe


def zip_info(path: str) -> dict | None:
    """Cheap look inside a zip (reads only the central directory and small XML files)."""
    try:
        with zipfile.ZipFile(path) as z:
            members, top, unsafe = zip_layout(z)
            names = {"/".join(p).lower(): (i, p) for i, p in members}
            has_am = any(p[-1] in ASSETMAP_NAMES for _, p in members)
            titles: list[str] = []
            if has_am:
                xmls = [i for i, p in members if p[-1].lower().endswith(".xml") and i.file_size < 2 * 1024 * 1024][:60]
                for i in xmls:
                    if i.flag_bits & 0x1:
                        break
                    try:
                        root = ET.fromstring(z.read(i))
                    except (ET.ParseError, zipfile.BadZipFile, RuntimeError, OSError):
                        continue
                    if _local(root.tag) == "CompositionPlaylist":
                        t = _text(root, "ContentTitleText")
                        if t:
                            titles.append(t)
            return {
                "files": len(members),
                "size": sum(i.file_size for i, _ in members),
                "top_folder": top,
                "dcp": has_am,
                "titles": titles,
                "encrypted": any(i.flag_bits & 0x1 for i, _ in members),
                "unsafe": unsafe,
            }
    except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError):
        return None


def find_packages(folder: str) -> list[Package]:
    out = []
    for d, dirs, _files in os.walk(folder):
        dirs[:] = [x for x in dirs if not x.startswith((".", "@eaDir"))]
        if is_package(d):
            p = parse_package(d)
            if p:
                out.append(p)
    return out

"""Create fake DCPs for testing (random MXF payloads, real ASSETMAP/PKL/CPL structure)."""
import base64, hashlib, os, sys, uuid

def sha(p):
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return base64.b64encode(h.digest()).decode()

def make(folder, title, smpte=True, sizes=(30, 12), root_assetmap_dir=None):
    os.makedirs(folder, exist_ok=True)
    ns_am = "http://www.smpte-ra.org/schemas/429-9/2007/AM" if smpte else "http://www.digicine.com/PROTO-ASDCP-AM-20040311#"
    ns_pkl = "http://www.smpte-ra.org/schemas/429-8/2007/PKL" if smpte else "http://www.digicine.com/PROTO-ASDCP-PKL-20040311#"
    ns_cpl = "http://www.smpte-ra.org/schemas/429-7/2006/CPL" if smpte else "http://www.digicine.com/PROTO-ASDCP-CPL-20040511#"
    assets = []
    for i, mb in enumerate(sizes):
        name = f"{'j2c' if i == 0 else 'wav'}_{uuid.uuid4().hex[:8]}.mxf"
        with open(os.path.join(folder, name), "wb") as f:
            f.write(os.urandom(mb * 1024 * 1024))
        assets.append((str(uuid.uuid4()), name, "application/mxf"))
    cpl_id = str(uuid.uuid4())
    cpl = f"CPL_{cpl_id}.xml"
    with open(os.path.join(folder, cpl), "w") as f:
        f.write(f'<?xml version="1.0"?><CompositionPlaylist xmlns="{ns_cpl}"><Id>urn:uuid:{cpl_id}</Id>'
                f'<ContentTitleText>{title}</ContentTitleText></CompositionPlaylist>')
    assets.append((cpl_id, cpl, "text/xml"))
    pkl_id = str(uuid.uuid4())
    pkl = f"PKL_{pkl_id}.xml"
    items = "".join(f"<Asset><Id>urn:uuid:{a}</Id><Hash>{sha(os.path.join(folder, n))}</Hash>"
                    f"<Size>{os.path.getsize(os.path.join(folder, n))}</Size><Type>{t}</Type>"
                    f"<OriginalFileName>{n}</OriginalFileName></Asset>" for a, n, t in assets)
    with open(os.path.join(folder, pkl), "w") as f:
        f.write(f'<?xml version="1.0"?><PackingList xmlns="{ns_pkl}"><Id>urn:uuid:{pkl_id}</Id>'
                f'<AssetList>{items}</AssetList></PackingList>')
    am_dir = root_assetmap_dir or folder
    prefix = os.path.relpath(folder, am_dir)
    prefix = "" if prefix == "." else prefix + "/"
    chunks = [(pkl_id, pkl, True)] + [(a, n, False) for a, n, _ in assets]
    am_items = "".join(f"<Asset><Id>urn:uuid:{a}</Id>{'<PackingList>true</PackingList>' if p else ''}"
                       f"<ChunkList><Chunk><Path>{prefix}{n}</Path></Chunk></ChunkList></Asset>" for a, n, p in chunks)
    am_name = "ASSETMAP.xml" if smpte else "ASSETMAP"
    with open(os.path.join(am_dir, am_name), "w") as f:
        f.write(f'<?xml version="1.0"?><AssetMap xmlns="{ns_am}"><Id>urn:uuid:{uuid.uuid4()}</Id>'
                f'<AssetList>{am_items}</AssetList></AssetMap>')
    if not smpte:
        open(os.path.join(am_dir, "VOLINDEX"), "w").write("<VolumeIndex/>")
    return [n for _, n, _ in assets]

if __name__ == "__main__":
    make(sys.argv[1], sys.argv[2])

import os, sys, time, json
os.environ.update(SOURCE_DIR="/tmp/t/sources", DEST_DIR="/tmp/t/dest", CONFIG_DIR="/tmp/t/config")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastapi.testclient import TestClient
from app.main import app

c = TestClient(app)
def wait(jid):
    while True:
        j = c.get(f"/api/jobs/{jid}").json()
        if j["status"] not in ("queued", "running"):
            return j
        time.sleep(0.2)

b = c.get("/api/browse", params={"root": "source", "path": "usb1"}).json()
print("BROWSE:", [(e["name"], e["dcp"], e["titles"], e["standard"]) for e in b["entries"]])

results = {}
for name in ["MOVIE_FTR_F_EN-XX_51_2K_20261201_SMPTE_OV", "TRAILER_TLR_F_SK", "BAD_DCP"]:
    r = c.post("/api/jobs", json={"kind": "copy", "path": f"usb1/{name}", "dest_folder": "", "dest_name": name})
    assert r.status_code == 200, r.text
    j = wait(r.json()["id"])
    results[name] = j
    print(f"\n== COPY {name}: {j['status']} | {j['summary']}")
    for f in j["files"]:
        print(f"   [{f['status']}] {f['path']}: {f['note']}")
    for m in j["messages"]:
        print("   note:", m)

# duplicate destination without overwrite -> error
r = c.post("/api/jobs", json={"kind": "copy", "path": "usb1/TRAILER_TLR_F_SK", "dest_name": "TRAILER_TLR_F_SK"})
j = wait(r.json()["id"]); print("\n== DUPLICATE:", j["status"], j["summary"])

# corrupt NAS copy, then verify on NAS
f = [x for x in os.listdir("/tmp/t/dest/MOVIE_FTR_F_EN-XX_51_2K_20261201_SMPTE_OV") if x.startswith("wav")][0]
p = f"/tmp/t/dest/MOVIE_FTR_F_EN-XX_51_2K_20261201_SMPTE_OV/{f}"
with open(p, "r+b") as fh: fh.seek(100); b0 = fh.read(1); fh.seek(100); fh.write(bytes([b0[0] ^ 1]))
r = c.post("/api/jobs", json={"kind": "verify", "root": "dest", "path": "MOVIE_FTR_F_EN-XX_51_2K_20261201_SMPTE_OV"})
j = wait(r.json()["id"]); print("\n== VERIFY corrupted NAS copy:", j["status"], j["summary"])
for f in j["files"]: print(f"   [{f['status']}] {f['path']}: {f['note']}")

# verify the interop one on NAS (should pass)
r = c.post("/api/jobs", json={"kind": "verify", "root": "dest", "path": "TRAILER_TLR_F_SK"})
j = wait(r.json()["id"]); print("\n== VERIFY interop on NAS:", j["status"], j["summary"])

# path traversal
print("\n== TRAVERSAL:", c.get("/api/browse", params={"root": "source", "path": "../../etc"}).status_code)
print("== REPORT head:\n" + c.get(f"/api/jobs/{results['BAD_DCP']['id']}/report").text[:900])
print("dest listing:", sorted(os.listdir("/tmp/t/dest")))

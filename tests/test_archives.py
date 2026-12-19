"""RAR / 7z / encrypted archives through 7-Zip. Needs 7-Zip (7zz or 7z with RAR support) and the
archives from /tmp/arc copied to /tmp/h/volumeUSB1/usbshare/ARCH (see the commit that added this file)."""
import os, sys, time
os.environ.update(SOURCE_GLOB="/tmp/h/volumeUSB*/usbshare*", DEST_DIR="/tmp/t/dest", CONFIG_DIR="/tmp/t/config")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastapi.testclient import TestClient
from app.main import app
c = TestClient(app)

def wait_all():
    while any(j["status"] in ("queued", "running") for j in c.get("/api/jobs").json()):
        time.sleep(0.2)

def batch(label, paths, **kw):
    body = dict(action="copy", root="source", target="dest", dest_folder="", zip_mode="auto", overwrite=True)
    body.update(kw); body["paths"] = [f"USB1/ARCH/{p}" for p in paths]
    r = c.post("/api/batch", json=body).json()
    wait_all()
    for e in r["errors"]:
        print(f"{label:34} NOT QUEUED: {e['error']}")
    for j in r["created"]:
        d = c.get(f"/api/jobs/{j['id']}").json()
        print(f"{label:34} {d['kind']:7} {d['status']:7} {d['summary'][:95]}")
        for f in d["files"]:
            if f["status"] != "ok" or label.startswith("SHOW"):
                print(f"{'':36}[{f['status']}] {f['path']}: {f['note'][:110]}")
        for m in d["messages"]:
            if "single folder" not in m:
                print(f"{'':36}note: {m[:110]}")

b = c.get("/api/browse", params={"root": "source", "path": "USB1/ARCH"}).json()
for e in b["entries"]:
    if e.get("arc") is not None:
        a = e["arc"]
        print("BROWSE", e["name"].ljust(18), {k: a.get(k) for k in ("fmt", "part", "dcp", "titles", "encrypted", "names_hidden", "error") if k in a})

batch("SHOW plain rar", ["plain.rar"])
batch("plain 7z", ["plain.7z"])
batch("SHOW encrypted rar + password", ["enc.rar"], password="Secret")
batch("encrypted rar, no password", ["enc.rar"])
batch("encrypted rar, wrong password", ["enc.rar"], password="nope")
batch("rar with hidden names + password", ["hidden.rar"], password="Secret")
batch("7z with hidden names + password", ["hidden.7z"], password="Secret")
batch("AES zip + password", ["aes.zip"], password="Secret")
batch("plain zip (python path)", ["plainpy.zip"])
batch("multi-part rar", ["multi.part1.rar"])
batch("multi-part rar, part 2 ticked", ["multi.part2.rar"], zip_mode="extract")
batch("split 7z", ["split.7z.001"])
batch("damaged 7z", ["bad.7z"])
batch("damaged rar", ["bad.rar"])
batch("rar with a part missing", ["miss/multi.part1.rar"])
batch("keep enc.rar as archive + pw", ["enc.rar"], zip_mode="keep", password="Secret")
batch("keep enc.rar as archive, no pw", ["enc.rar"], zip_mode="keep")
batch("keep damaged rar as archive", ["bad.rar"], zip_mode="keep")
r = c.post("/api/batch", json={"action": "verify", "root": "source", "paths": ["USB1/ARCH/bad.7z", "USB1/ARCH/split.7z.001"]}).json()
wait_all()
for j in r["created"]:
    d = c.get(f"/api/jobs/{j['id']}").json(); print(f"{'verify ' + d['source'].split('/')[-1]:34} {d['status']:7} {d['summary'][:90]}")
print("leftover staging dirs:", [x for x in os.listdir("/tmp/t/dest") if x.startswith(".checkreel")])
print("password in history db:", "Secret" in open("/tmp/t/config/checkreel.db", "rb").read().decode("latin1"))
print("password in reports:", any("Secret" in open(os.path.join("/tmp/t/config/reports", f)).read() for f in os.listdir("/tmp/t/config/reports")))

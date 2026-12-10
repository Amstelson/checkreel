import os, sys, time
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

def run(label, **body):
    r = c.post("/api/jobs", json=body)
    if r.status_code != 200:
        print(f"\n== {label}: HTTP {r.status_code} {r.json()}"); return None
    j = wait(r.json()["id"])
    print(f"\n== {label}: {j['status']} | {j['summary']}")
    for f in j["files"]:
        if f["status"] != "ok" or label.startswith("SHOW"):
            print(f"   [{f['status']}] {f['path']}: {f['note']}")
    for m in j["messages"]:
        print("   note:", m)
    return j

b = c.get("/api/browse", params={"root": "source", "path": "usb4"}).json()
for e in b["entries"]:
    print("BROWSE", e["name"], e.get("kind"), {k: e["zip"][k] for k in ("dcp", "titles", "top_folder", "files")} if e.get("zip") else "")

run("SHOW extract good DCP zip", kind="extract", path="usb4/Zipped_Feature_FTR_SMPTE.zip", dest_name="Zipped_Feature_FTR_SMPTE")
print("   extracted:", sorted(os.listdir("/tmp/t/dest/Zipped_Feature_FTR_SMPTE")))
run("extract zip with bad DCP inside", kind="extract", path="usb4/Bad_Inside.zip")
run("extract zip damaged in transit", kind="extract", path="usb4/Crc_Broken.zip")
run("copy damaged zip as .zip", kind="copy", path="usb4/Crc_Broken.zip")
run("SHOW copy good zip as .zip", kind="copy", path="usb4/Zipped_Feature_FTR_SMPTE.zip")
run("extract zip-slip", kind="extract", path="usb4/evil.zip")
print("   escaped file exists?", os.path.exists("/tmp/t/escape.txt") or os.path.exists("/tmp/escape.txt"))
run("SHOW copy Trailers folder", kind="copy", path="usb4/Trailers")
run("SHOW copy single file with MHL", kind="copy", path="usb4/Camera/A001.mov")
run("SHOW verify Trailers on drive", kind="verify", root="source", path="usb4/Trailers")
run("verify zips on drive", kind="verify", root="source", path="usb4")
os.makedirs("/tmp/t/sources/usb4/plain", exist_ok=True); open("/tmp/t/sources/usb4/plain/x.bin", "wb").write(b"123")
run("verify folder with no references", kind="verify", root="source", path="usb4/plain")
run("extract a non-zip", kind="extract", path="usb4/Trailers/trailer_B.mp4")

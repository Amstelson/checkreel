"""Batch queueing, queue clearing and history (uses /tmp/h as a fake NAS root with USB drives)."""
import os, shutil, sys, time
os.environ.update(SOURCE_GLOB="/tmp/h/volumeUSB*/usbshare*", DEST_DIR="/tmp/t/dest", CONFIG_DIR="/tmp/t/config")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastapi.testclient import TestClient
from app.main import app
c = TestClient(app)

def wait_all():
    while any(j["status"] in ("queued", "running") for j in c.get("/api/jobs").json()):
        time.sleep(0.2)

r = c.post("/api/batch", json={"action": "copy", "root": "source", "target": "dest", "dest_folder": "",
                               "paths": ["USB1/TRAILER_TLR_F_SK", "USB1/BAD_DCP", "USB1/missing"]}).json()
assert len(r["created"]) == 2 and len(r["errors"]) == 1, r
wait_all()
assert c.post("/api/queue/clear", json={"statuses": ["passed"]}).json()["cleared"] == 1
assert [j["status"] for j in c.get("/api/jobs").json()] == ["failed"]
h = c.get("/api/history").json()
assert h["total"] == 2 and h["stats"] == {"passed": 1, "failed": 1}, h
assert c.get("/api/history", params={"status": "failed"}).json()["total"] == 1
assert "TRAILER" in c.get("/api/history.csv").text
print("batch/history OK")

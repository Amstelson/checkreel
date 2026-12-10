"""Test data for zips, movie files and checksum files."""
import hashlib, os, shutil, sys, zipfile
sys.path.insert(0, os.path.dirname(__file__))
from make_test_dcp import make

R = "/tmp/t/sources/usb4"
shutil.rmtree(R, ignore_errors=True); os.makedirs(R)
tmp = "/tmp/t/build"; shutil.rmtree(tmp, ignore_errors=True)

def zipdir(folder, out, arc_top, junk=True, method=zipfile.ZIP_STORED):
    with zipfile.ZipFile(out, "w", method, allowZip64=True) as z:
        for d, _, files in os.walk(folder):
            for f in files:
                full = os.path.join(d, f)
                z.write(full, os.path.join(arc_top, os.path.relpath(full, folder)))
        if junk:
            z.writestr("__MACOSX/._junk", b"x")
            z.writestr(f"{arc_top}/.DS_Store", b"x")

# 1) good zipped DCP with a single top folder + mac junk (stored, like most DCP zips)
make(f"{tmp}/GOOD", "Zipped_Feature_FTR", sizes=(40, 6))
zipdir(f"{tmp}/GOOD", f"{R}/Zipped_Feature_FTR_SMPTE.zip", "Zipped_Feature_FTR_SMPTE")

# 2) DCP zip whose contents are fine for zip CRC, but the DCP inside was already bad (PKL mismatch)
make(f"{tmp}/BADDCP", "Bad_Inside_FTR", sizes=(8, 2))
f = [x for x in os.listdir(f"{tmp}/BADDCP") if x.startswith("j2c")][0]
with open(f"{tmp}/BADDCP/{f}", "r+b") as fh: fh.seek(10); fh.write(b"\xff\xff")
zipdir(f"{tmp}/BADDCP", f"{R}/Bad_Inside.zip", "Bad_Inside", junk=False, method=zipfile.ZIP_DEFLATED)

# 3) good DCP zip, then the ZIP itself gets damaged in transit (CRC error)
make(f"{tmp}/CRC", "Crc_Broken_FTR", sizes=(8, 2))
zipdir(f"{tmp}/CRC", f"{R}/Crc_Broken.zip", "Crc_Broken", junk=False)
with open(f"{R}/Crc_Broken.zip", "r+b") as fh: fh.seek(3 * 1024 * 1024); b = fh.read(1); fh.seek(3 * 1024 * 1024); fh.write(bytes([b[0] ^ 0x55]))

# 4) movie files with checksum files of different styles
os.makedirs(f"{R}/Trailers")
def mk(name, mb):
    p = f"{R}/Trailers/{name}"; open(p, "wb").write(os.urandom(mb << 20)); return p
a = mk("trailer_A_ProRes.mov", 12); b_ = mk("trailer_B.mp4", 5); c = mk("poster.tif", 1); d = mk("teaser.mov", 3)
md5 = lambda p: hashlib.md5(open(p, "rb").read()).hexdigest()
sha256 = lambda p: hashlib.sha256(open(p, "rb").read()).hexdigest()
open(f"{R}/Trailers/trailer_A_ProRes.mov.md5", "w").write(md5(a) + "\n")                       # bare hash
open(f"{R}/Trailers/MD5SUMS", "w").write(f"{'0'*32}  trailer_B.mp4\n{md5(c)} *poster.tif\n")      # wrong hash for B
open(f"{R}/Trailers/teaser.sha256", "w").write(f"SHA256 (teaser.mov) = {sha256(d)}\n")             # BSD style

# 5) zip-slip attempt
with zipfile.ZipFile(f"{R}/evil.zip", "w") as z:
    z.writestr("../../escape.txt", b"bad"); z.writestr("ok.txt", b"fine")

# 6) single movie file with MHL in a folder
os.makedirs(f"{R}/Camera"); e = f"{R}/Camera/A001.mov"; open(e, "wb").write(os.urandom(2 << 20))
open(f"{R}/Camera/A001.mhl", "w").write(f'<?xml version="1.0"?><hashlist version="1.1"><hash><file>A001.mov</file><size>{2<<20}</size><md5>{md5(e)}</md5></hash></hashlist>')
print(sorted(os.listdir(R)))

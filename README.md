# DCP Ingest

A small web app for a Synology NAS (or any Docker host) that copies DCPs and other files from USB drives to the NAS and **verifies every copy**.

![](https://img.shields.io/badge/platform-amd64%20%7C%20arm64-blue)

## What it does

- Lists the USB drives plugged into the NAS and shows which folders are DCPs (SMPTE or Interop), with their titles taken from the CPL.
- **Ingest + verify**: copies a DCP (or any folder) to the NAS:
  1. Copies every file while computing its SHA-1. Each file is written under a temporary `.dcpingest-partial` name, flushed to disk and renamed only when complete.
  2. Reads every copied file **back from the NAS disk**, bypassing the cache, and hashes it again.
  3. Checks that the NAS copy matches the source **and** that each asset matches the SHA-1 hash in the DCP's packing list (PKL).
- Tells the two kinds of failure apart:
  - *"Source file does not match the PKL hash - the DCP on the drive is damaged"*: ask the distributor for a new drive or download.
  - *"NAS copy differs from the source"*: the copy went wrong, so run it again.
- **Verify only**: checks a DCP against its PKL, either on the USB drive before copying or on the NAS later (for example a periodic library check).
- Writes a text report for every job. Reports are kept in the app, and a copy is saved next to the ingested folder as `<name>.ingest-report.txt`.
- Mounts the USB drives **read-only**, so the app can never change a delivery drive.
- Optional login (HTTP basic auth).

Drives that have the ASSETMAP at the drive root, with DCPs in subfolders, are handled as well. When you ingest only a subfolder, the hashes are taken from the ASSETMAP and PKL at the drive root.

## Install on Synology (Container Manager)

1. In **File Station**, create:
   - a shared folder for DCPs, e.g. `DCP` (→ `/volume1/DCP`)
   - a folder for the app, e.g. `/volume1/docker/dcp-ingest`
2. In **Container Manager → Project → Create**:
   - Name: `dcp-ingest`
   - Path: `/volume1/docker/dcp-ingest`
   - Source: *Create docker-compose.yml*, and paste the contents of [`docker-compose.yml`](docker-compose.yml)
3. Edit the compose file before starting it:
   - `APP_PASSWORD`: set a password, or leave it empty for no login
   - `/volume1/DCP`: your DCP shared folder
   - add or remove `/volumeUSB*` entries to match the number of USB ports on your NAS
4. Start the project and open `http://<nas-ip>:8580`.

### USB drives

DSM mounts USB drives at `/volumeUSB1/usbshare`, `/volumeUSB2/usbshare` and so on. The compose file mounts those folders with `rslave` propagation, so a drive plugged in after the container started should appear after a **Refresh** in the app.

**Test this once on your NAS.** If a newly plugged-in drive does not appear, restart the container (Container Manager → Project → Action → Restart) after plugging the drive in.

DCP drives are usually ext2/ext3. DSM can read ext3/ext4, NTFS, FAT32 and exFAT.

### Without GitHub

Instead of pulling the image, you can build it on the NAS. Copy this whole folder to `/volume1/docker/dcp-ingest`, then in `docker-compose.yml` replace the `image:` line with `build: .`.

## Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `APP_USER` | *(empty)* | Login user name; empty means any user name is accepted |
| `APP_PASSWORD` | *(empty)* | Login password; empty disables the login |
| `PORT` | `8580` | Web port inside the container |
| `SOURCE_DIR` | `/sources` | Each subfolder is shown as a drive |
| `DEST_DIR` | `/dest` | Where ingests go |
| `CONFIG_DIR` | `/config` | Job history and reports |
| `TZ` | | Time zone for the reports |

## Notes

- Jobs run one at a time, in order, to avoid two copies fighting over the same USB drive. You can queue several jobs.
- The copy runs at USB speed (roughly 100-200 MB/s for a USB 3 hard drive). The verify pass runs at NAS disk speed. Plan for about 2× the copy time in total.
- Cancelling removes the file that was in progress. Files that were already complete stay on the NAS; delete the folder or re-run the job with *overwrite* ticked.
- Files that are not listed in a PKL (ASSETMAP, the PKL itself, VOLINDEX) are verified against the source, not against the PKL.
- KDMs are not part of the DCP and are not handled here.

## Development

```bash
pip install -r requirements.txt httpx
python tests/make_test_dcp.py /tmp/t/sources/usb1/TEST "Test_FTR"
SOURCE_DIR=/tmp/t/sources DEST_DIR=/tmp/t/dest CONFIG_DIR=/tmp/t/config uvicorn app.main:app --port 8580
```

`tests/test_flow.py` runs an end-to-end test with good, damaged and Interop DCPs.

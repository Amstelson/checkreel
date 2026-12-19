# Checkreel

A small web app for a Synology NAS (or any Docker host) that copies DCPs, archived DCPs (zip, rar, 7z) and other delivery files between USB drives and the NAS, in either direction, and **verifies every copy**.

## What it does

- Lists the USB drives plugged into the NAS. DCP folders (SMPTE or Interop) and **zipped DCPs** are shown with their titles, taken from the CPL. Video files, zips and checksum files get their own icons.
- **Copy + verify** (any folder or file):
  1. Copies every file while computing its hashes. Each file is written under a temporary `.checkreel-partial` name, flushed to disk and renamed only when complete.
  2. Reads every copied file **back from the NAS disk**, bypassing the cache, and compares it with the drive.
  3. Checks each file against every reference hash that exists for it (see below).
- **Extract + verify** (zip files): unpacks a zip from the drive straight onto the NAS. The zip's CRC-32 values are checked while it unpacks. Every extracted file is then read back, and a DCP inside the zip is checked against its PKL. If the zip holds a single top folder, its contents go directly into the destination folder, so you don't end up with `Movie/Movie/`.
- **Copy to drive + verify**: the same in the other direction, NAS → external drive. In the *USB drives* tab, open the drive folder and click **Copy NAS files here**, then pick the DCP or file in the *NAS* tab. The copy is read back from the drive and checked, and the report is saved on the drive next to the copied folder.
- **Verify only**: checks files where they are, either on the drive before copying or on the NAS later (for example a periodic library check).
- A text report for every job. Reports are kept in the app, and a copy is saved next to the copied folder as `<name>.checkreel-report.txt`.
- Checkreel never writes to the drive it is copying from, and only writes to a drive when you choose *Copy to drive*.
- Optional login (HTTP basic auth).

### Using it

- **Transfers page** has two panes: **From** on the left and **To** on the right. Each pane switches between **Drives** (USB/eSATA) and the **NAS**, so you can copy drive → NAS, NAS → drive, or drive → drive.
- Tick any number of DCPs, folders, zips or files on the left, open the target folder on the right (or make one with **+ New folder**), then press **Copy + verify**. **Each ticked item becomes its own job** in the queue, so one bad DCP doesn't hold up the rest.
- **⇄** swaps From and To.
- Zips: by default, zipped DCPs are extracted and other zips are kept as `.zip`. You can choose *extract all* or *keep all* instead.
- **Verify only** checks the ticked items in place.
- **Queue**: *Clear successful* removes passed jobs, *Clear all finished* removes everything that's done, and ✕ removes a single job. Cleared jobs stay in the history.
- **History page**: every transfer ever made, with search, filter by result or type, file details, reports and **Export CSV**.

### Archives (zip, rar, 7z)

- Supported: **zip** (including AES and classic password protection), **rar** (RAR4 and RAR5), **7z**, and multi-part sets (`.part1.rar`, `.7z.001`). Checkreel includes the official 7-Zip program for everything except plain zips, which it unpacks itself.
- **Passwords**: when a ticked archive is password-protected, a password field appears next to the buttons. The password is used only for that job and kept in memory; it is never written to the history, reports or logs. Archives whose file names are hidden show "contents hidden until the password is entered".
- **Extracting** checks the archive's own CRCs while unpacking. Every file is then read back from disk and compared, either per file against the CRC-32 stored in the archive, or as a set against 7-Zip's combined SHA-1 of everything it unpacked (for encrypted RAR5 and AES zips, which store no usable per-file CRC). A DCP inside is also checked against its PKL.
- **Multi-part archives**: tick the first part (`.part1.rar` or `.001`); all parts must be in the same folder. A missing part is reported by name.
- **Keep as archive**: the archive is copied and then tested with its own checksums. This needs the password if it is encrypted; otherwise the test is skipped and noted.
- Not supported: self-extracting `.exe` archives, `.tar.gz` and other formats.

### Reference hashes it checks against

| Reference | Where it comes from |
|---|---|
| DCP packing list (PKL) | SHA-1 of every DCP asset. Also works when the ASSETMAP is at the drive root and the DCPs are in subfolders. |
| Checksum files | `file.mov.md5`, `.sha1`, `.sha256`, `MD5SUMS` / `SHA1SUMS` / `SHA256SUMS`, BSD style (`MD5 (file) = ...`), and MHL v1 (`.mhl`, md5/sha1/sha256 entries) |
| Zip CRC-32 | Built into every zip file. Checked when extracting, and after copying a `.zip` as-is. |

Files with no reference are still verified copy against drive. In *Verify only* they are listed as "n/a".

### Which kind of failure it is

| Message | Meaning | What to do |
|---|---|---|
| *Does not match the DCP PKL hash - the DCP on the drive is damaged* | The delivery itself is bad | Ask the distributor for a new drive or download |
| *Damaged inside the zip (CRC error)* / *zip is damaged* | The zip on the drive is bad | Same as above |
| *Does not match MD5 in X - the file on the drive is damaged (or the checksum file is wrong)* | The file doesn't match the checksum that was delivered with it | Check with the sender |
| *NAS copy differs from what was read from the drive* | The copy itself went wrong | Run the job again |

## Install on Synology (Container Manager)

1. In **File Station**, create:
   - a shared folder for deliveries, e.g. `DCP` (→ `/volume1/DCP`)
   - a folder for the app, e.g. `/volume1/docker/checkreel`
2. In **Container Manager → Project → Create**:
   - Name: `checkreel`
   - Path: `/volume1/docker/checkreel`
   - Source: *Create docker-compose.yml*, and paste the contents of [`docker-compose.yml`](docker-compose.yml)
3. Edit the compose file before starting it:
   - `APP_PASSWORD`: set a password, or leave it empty for no login
   - `/volume1/DCP`: your destination shared folder
4. Start the project and open `http://<nas-ip>:8580`.

### USB drives

DSM mounts USB drives at `/volumeUSB1/usbshare`, eSATA drives at `/volumeSATA1/satashare`, and so on. Those folders only exist while a drive is plugged in, so they can't be mounted into the container directly: the container would refuse to start with no drive present.

Instead, the compose file mounts the NAS root at `/host` with `rslave` propagation, and Checkreel finds the drives itself using `SOURCE_GLOB`. The app only ever lists and opens folders that match that pattern, and paths or links that try to leave a drive are blocked. A drive plugged in while the container is running appears after **Refresh**.

The mount is read-write so that *Copy to drive* works. If you only ever copy drives → NAS, set `read_only: true` on that mount. The drives then can't be written to at all, and Checkreel tells you so if you try *Copy to drive*.

If your DSM refuses `propagation: rslave` (error *"not a shared or slave mount"*), delete the two `bind:` / `propagation:` lines. Drives will then appear only after you restart the container.

DCP drives are usually ext2/ext3. DSM can read ext3/ext4, NTFS, FAT32 and exFAT.

### Without GitHub

Instead of pulling the image, you can build it on the NAS. Copy this whole folder to `/volume1/docker/checkreel`, then in `docker-compose.yml` replace the `image:` line with `build: .`.

## Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `APP_USER` | *(empty)* | Login user name; empty means any user name is accepted |
| `APP_PASSWORD` | *(empty)* | Login password; empty disables the login |
| `PORT` | `8580` | Web port inside the container |
| `SOURCE_GLOB` | *(empty)* | Comma-separated patterns that find drives, e.g. `/host/volumeUSB*/usbshare*` |
| `SOURCE_DIR` | `/sources` | Used when `SOURCE_GLOB` is empty: each subfolder is shown as a drive |
| `DEST_DIR` | `/dest` | Where copies go |
| `CONFIG_DIR` | `/config` | Job history (`checkreel.db`) and reports |
| `TZ` | | Time zone for the reports |

## Notes and limits

- Jobs run one at a time, in order, to avoid two copies fighting over the same USB drive. You can queue several jobs.
- The copy runs at USB speed (roughly 100-200 MB/s for a USB 3 hard drive). The verify pass runs at NAS disk speed. Plan for about 2× the copy time in total, plus a zip test when copying a `.zip` as-is.
- Cancelling removes the file that was in progress. Files that were already complete stay on the NAS; delete the folder or re-run the job with *overwrite* ticked.
- macOS junk inside zips and on drives (`__MACOSX`, `._*`, `.DS_Store`) is skipped.
- KDMs are not part of the DCP and are not handled here.

## Development

```bash
pip install -r requirements.txt httpx
python tests/make_test_dcp.py /tmp/t/sources/usb1/TEST "Test_FTR"
python tests/make_zip_tests.py
SOURCE_DIR=/tmp/t/sources DEST_DIR=/tmp/t/dest CONFIG_DIR=/tmp/t/config uvicorn app.main:app --port 8580
```

`tests/test_flow.py` and `tests/test_zip_flow.py` run end-to-end tests with good, damaged and Interop DCPs, zips and checksum files.

<p align="left">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/zs-logo-horizontal-dark-bg.svg">
    <img alt="ZS Tech | Zachary Spalding Technology Services" src="assets/brand/zs-logo-horizontal-light-bg.svg" height="64">
  </picture>
</p>

# Momentwave

A self-hosted home photo and video library. Point it at years of messy folders and it imports them,
removes the duplicates, works out dates for undated photos, sorts everything into event albums, and
gives the family a fast web app with face tagging, maps, search, share links and a full-screen viewer.
Everything runs on your own computer, and no photo ever goes to the cloud.

![An album, demo library](docs/screenshots/album.jpg)

## Why

Most families don't have *a* photo library. They have twenty years of camera cards, old phones,
Picasa and iPhoto exports, cloud-service downloads and scanned prints, copied onto drives several
times over. The same picture turns up in four places under four names. A camera's clock was
twelve hours off for a whole year. Half the folders are called `DCIM` or `AmazonPhotos(26)`, and
nobody can find the beach trip.

Cloud photo services can sort that out, but only after you hand over every family photo, location
and face. Momentwave was built to do the same job at home. It was written for one family's archive
of about 150,000 photos and videos, and it now runs as their everyday photo app on a small Linux
box on the home network.

## What it does

- **Imports messy folders.** Scans your source folders, reads EXIF / QuickTime / XMP metadata with
  exiftool, skips junk (thumbnail caches, `.ini`, documents), and moves media into
  `Photos/<album>/` and `Videos/<album>/`. Every stage can be stopped and rerun.
- **Removes duplicates.** Byte-identical and pixel-identical copies are grouped automatically, and
  near-duplicates (resized, re-saved, cropped) are found with perceptual hashes. It keeps the camera
  original and moves the rest to the Trash, after you review them or in one click for exact copies.
- **Dates undated photos.** Capture dates come from EXIF, video metadata, file names, folder names
  and neighbouring photos, in that order. You can re-date a whole album, or a camera whose clock was
  off, and it keeps the spacing between shots.
- **Sorts into event albums.** Photos are grouped by time gaps and GPS jumps, and named from the
  folder name when it looks human-made ("Beach trip 06") or from the date otherwise. Scanned prints
  under `historical/<family>/` keep their own albums.
- **Faces.** Imports names already tagged by Picasa / Windows Photo Gallery / Lightroom. It finds
  new faces locally (insightface, CPU) and groups similar ones, so naming one group names hundreds.
  Names are written back to the files (MWG regions), so other apps see them too. Live Photo clips
  (3 s or less) are matched to their photo and take its names; people in longer videos are tagged
  by hand in the viewer.
- **GPS and maps.** Shows where each album was taken. You can set the location for a selection of
  photos or videos by address or saved place, and fill in missing GPS from the same album. Live
  Photo clips with no GPS take their photo's. Files without a location are marked on their
  thumbnails, and there are No GPS filters on Browse, album pages and Search.
- **Search.** Search by person (several at once means "together"), place, album, or a plain
  description ("snow", "birthday cake"), using a local CLIP model. Videos are searched by their
  poster frame. Filters for photos or videos only, short clips, and files with no GPS.
- **Viewer.** A full-screen lightbox with zoom, video playback, rotate, delete, face boxes,
  "On this day" and permalinks.
- **Share links.** One photo or video can be shared with someone who has no account. They get a
  cleaned copy with GPS, names and camera details stripped. Links expire after 1 day, 1 week, 30 days
  (the default) or never, and you can stop one at any time.
- **Converts every video to MP4.** Each video becomes H.264 + AAC MP4 so it plays on any phone or
  browser. A copy-only remux is used when the streams already fit, and HDR iPhone clips are tone-mapped
  so they don't come out grey and washed out. A new MP4 has to play end to end at the original's length
  before the original is touched.
- **Converts iPhone HEIC photos to JPEG.** Most browsers can't show HEIC, so each real HEIC photo becomes
  an upright JPEG (quality 95) with its dates, GPS, camera details and color profile, and the HEIC goes
  to Trash. Files named `.heic` that are really JPEGs are left alone.
- **Settings page.** Admins choose how newly imported files are handled: video quality (CRF, encoder
  speed, audio bitrate, HDR correction), what happens to originals after conversion (trash identical
  copies, keep all, or trash all), album sorting (time gap, GPS jump, when to use the folder name) and
  naming (album name source, date style, file name pattern). Changes apply to the next import and are
  written to the Activity log.
- **Accounts.** Family logins, with admins and members. Every change is written to an Activity log,
  and deleted files go to a Trash you can restore from.

<table>
  <tr>
    <td><img src="docs/screenshots/viewer.jpg" alt="Viewer with map"></td>
    <td><img src="docs/screenshots/search.jpg" alt="Description search"></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/dashboard.jpg" alt="Dashboard"></td>
    <td><img src="docs/screenshots/duplicates.jpg" alt="Duplicates"></td>
  </tr>
</table>

Screenshots use a demo library of scenery photos with made-up dates and public-landmark locations.

**New to Momentwave?** The [user manual](docs/Momentwave-User-Manual.docx) (Word) walks through every
task with screenshots: browsing, fixing dates and places, search, faces, duplicates, sharing, the
weekly file check, and how scanned prints of old family photos are handled.

## Privacy and security

- It runs on your own computer. The only outside requests are the optional OpenStreetMap address
  lookup when you type an address, and a one-time model download for faces and search.
- Everyone has to log in. Every change request has to come from the app's own pages, which blocks
  other websites from triggering actions (CSRF). Logins are throttled per address and per username.
  Passwords are salted hashes with at least 10 characters, and changing a password signs out
  your other devices.
- Only admins can empty the Trash (permanent delete), start a rescan, or resolve every duplicate at
  once.
- **View-only accounts** (say, for children) can browse, search and watch everything but can't change,
  delete or share anything. The server refuses their changes; the buttons are hidden too.
- Share links serve a metadata-stripped copy, never the original, and expire (after 30 days unless
  you pick otherwise). If a copy can't be cleaned, the link shows nothing.
- See [docs/SECURITY.md](docs/SECURITY.md) for the security review and how to put Momentwave on the
  internet safely.

## Install (Linux)

Developed and run on Ubuntu 26.04 with Python 3.14 (it needs Python 3.10 or later). Any Linux
box with enough disk for your library should work.

```bash
sudo apt install python3 python3-pip python3-venv libimage-exiftool-perl ffmpeg sqlite3
git clone https://github.com/zspalding12083/Momentwave.git
cd Momentwave
git checkout v0.1.0        # the newest release (see CHANGELOG.md); skip to run the latest code
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
# optional: faces, description search and junk-content review (large: PyTorch, CPU-only is fine)
pip install -r requirements-ml.txt
```

Tell it where things are. Copy the example settings and edit the paths:

```bash
cp settings.env.example settings.env
```

```ini
MOMENTWAVE_SOURCE_PICS=/mnt/photos/to-import/pics
MOMENTWAVE_SOURCE_VIDEOS=/mnt/photos/to-import/videos
MOMENTWAVE_LIBRARY=/mnt/photos/library
```

> **Momentwave moves files.** It moves media out of the source folders into the library (same
> disk: a rename, nothing is copied or re-encoded except videos, which get an MP4 next to the
> original). Try it on a copy of a few folders first, and keep a backup.

Create the first (admin) account, build the library, then start the web app:

```bash
python3 manage_users.py add yourname --admin
python3 run_pipeline.py          # first run over a big archive takes hours; safe to stop and rerun
python3 -m webapp.serve          # production server (waitress); or: python3 -m webapp.app
```

Open <http://127.0.0.1:8420>. To use it from phones and tablets on your home network, set
`MOMENTWAVE_BIND=0.0.0.0` and open `http://<this computer's address>:8420`.

New photos later: drop new folders into the source folders and press **Rescan** on the dashboard
(admin), or run `python3 run_pipeline.py` again. Only new files are processed.

### Updating

Momentwave comes in numbered releases; your version is at the bottom of the Settings page, and what changed is in
[CHANGELOG.md](CHANGELOG.md). To update: wait until no import is running, back up the database, then
`git fetch --tags && git checkout v<new version>`, `pip install -r requirements.txt`, restart the web app and run
`python3 run_pipeline.py` once. Your library,
accounts and settings stay as they are, and the database upgrades itself when the web app starts. Step by step,
including how to go back: [UPDATING.md](UPDATING.md). Making a release: [RELEASING.md](RELEASING.md).

### Settings

| Variable | Default | |
|---|---|---|
| `MOMENTWAVE_HOME` | `~/Momentwave` | base for the defaults below |
| `MOMENTWAVE_SOURCE_PICS` / `_VIDEOS` | `<home>/import/pics`, `<home>/import/videos` | folders to import from |
| `MOMENTWAVE_LIBRARY` | `<home>/library` | the organized library, database, thumbnails, trash |
| `MOMENTWAVE_BIND` / `MOMENTWAVE_PORT` | `127.0.0.1` / `8420` | where the web app listens |
| `MOMENTWAVE_SERVICE` | empty | systemd user unit running the web app; lets Settings → Data location move the library |
| `MOMENTWAVE_LOG` | `<library>/webapp.log` | web app log; rotates at 5 MB, keeps 3 old copies |
| `MOMENTWAVE_CHECKSUM_DB` | `<library>/file_checksums.db` | checksum record of every file (File checks) |
| `MOMENTWAVE_ALERTS` | `~/.config/momentwave/alerts.env` | email alert settings (SMTP login), also on the Settings page |
| `MOMENTWAVE_BEHIND_PROXY` | off | trust one reverse proxy's `X-Forwarded-*`; turns on Secure cookies |
| `MOMENTWAVE_SECURE_COOKIES` | = behind proxy | send the login cookie over HTTPS only |
| `MOMENTWAVE_FAMILIES` | empty | optional names of `historical/<family>/` scan archives |
| `MOMENTWAVE_KEEP_ALL_FOLDERS` | empty | extra folder-name regexes never treated as duplicates |
| `MOMENTWAVE_GEOCODER_UA` | `Momentwave/<version> ...` | User-Agent for OpenStreetMap address lookups |

To move the library to another folder or disk, or to a new computer, don't edit the paths above by hand
(the database stores full paths): use Settings → Data location or `tools/library_location.py`, as described in
[MIGRATING.md](MIGRATING.md).

These are install settings. Choices about how files are converted, sorted and named are made in
the web app instead (top menu, then Settings) and stored in the database.

Saved places (one-tap locations in the Set location dialog) go in
`<library>/saved_places.json`. See `saved_places.example.json`.

### File checks (bit rot)

Most Linux filesystems (ext4, for one) don't checksum file contents, so a photo that silently goes
bad on disk goes unnoticed until you open it, and by then your backup may hold the bad copy too.
`tools/checksums.py` keeps a SHA-256 of every file in the library and re-checks them:

```bash
python3 tools/checksums.py                  # first run hashes everything (~3 min per 500 GB on an SSD)
python3 tools/checksums.py --report         # open problems, changes nothing
python3 tools/checksums.py --accept FILE_ID # a flagged file was changed on purpose: take its new hash
```

Problems it reports: **CORRUPT** (the bytes changed but nothing wrote to the file: restore it from
backup), **SUSPICIOUS** (the bytes changed but the file kept its dates: look, then accept or
restore), **MISSING** and **UNREADABLE**. Edits made by Momentwave itself (GPS, face tags, rotation)
are recognised as edits, not rot. Open problems show as a banner on the dashboard.

Run it weekly from cron, and add `--email` to be emailed when it finds something. Set up the mail
account on the Settings page (admins) and use its test button. A home server usually can't send mail
directly, so it signs in to a real mail account (iCloud, Gmail...) with an app-specific password.

```
30 3 * * 0 cd /path/to/momentwave && flock -n /tmp/momentwave-checksums.lock python3 tools/checksums.py --email >> /path/to/library/_checksum_reports/cron.log 2>&1
```

Run a full check before copying the library to a new disk, not after: a copy gives every file a new
inode, so the next run treats everything as edited.

### Reaching it from outside your home

Don't open port 8420 on your router. Put an HTTPS reverse proxy in front instead (Caddy is the
simplest, or nginx, or a tunnel such as Tailscale or Cloudflare Tunnel) and set
`MOMENTWAVE_BEHIND_PROXY=1`. A Caddyfile:

```
photos.example.com {
    reverse_proxy 127.0.0.1:8420
}
```

## How it works

`run_pipeline.py` runs numbered stages over a SQLite database (`<library>/media_library.db`):

```
scan -> junk files -> metadata -> exact hashes -> junk report -> event albums -> organize photos
-> HEIC to JPEG -> organize videos -> convert videos (MP4/H.264) -> renumber -> near-duplicates -> regroup exact
-> content review (CLIP) -> import face tags -> detect faces -> group faces -> search index
-> remove empty folders -> recount albums
```

Each stage only touches rows that still need work, so a rescan is cheap. The web app is Flask +
Jinja templates + plain JavaScript, with no build step.

```
config.py          settings (env / settings.env)
run_pipeline.py    runs all stages; --only / --up-to for one stage
manage_users.py    list / add / passwd / admin / delete accounts from the command line
pipeline/          the stages and shared helpers (db schema, dates, moves, naming)
webapp/            the web app: app.py (routes), auth, share links, trash, faces, GPS, moves
tests/             pytest
```

Run the tests with `pip install pytest && python3 -m pytest tests`.

## Models and their licenses

Face detection uses insightface's **buffalo_l** model pack, which is downloaded once on first use.
Its weights are released by the insightface project **for non-commercial research use only**.
Check its license before using Momentwave's face features commercially, or swap in another
detector. Description search and content review use OpenCLIP `ViT-B-32` / `laion2b_s34b_b79k` (MIT).

## Disclaimer

This software is provided **as is**, without warranty of any kind. It moves, renames, rewrites
metadata in and (from the Trash, when you empty it) permanently deletes files. Keep backups. The
author is not liable for any loss of photos, videos or data, or for any disclosure of personal
information, arising from its use. The [License](LICENSE) has the full warranty disclaimer.

## License

[GNU Affero General Public License v3.0](LICENSE). You can use, change and share Momentwave. If you
run a modified version for other people over a network, you must offer them its source code.
The ZS Tech mark files in `assets/brand/` are not covered by the AGPL: they are all rights reserved
and may be used only to identify ZS Tech (Zachary Spalding Technology Services) and its projects.

---

<img src="assets/brand/zs-mark.svg" alt="" height="20" align="top"> A **ZS Tech** project · Zachary Spalding Technology Services · [zspalding12083](https://github.com/zspalding12083). Systems · Networks · Cloud · Open source.

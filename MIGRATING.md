# Moving the library

Momentwave's data is three folders, set in `settings.env` (see the README's Settings table):

| Setting | What's in it |
|---|---|
| `MOMENTWAVE_LIBRARY` | Photos/, Videos/, Historical/, the database, the checksum record, thumbnails, Trash |
| `MOMENTWAVE_SOURCE_PICS` | photo folders waiting to be imported |
| `MOMENTWAVE_SOURCE_VIDEOS` | video folders waiting to be imported |

The database stores the full path of every file, so **don't move the folders or edit their paths in
`settings.env` by hand**. `tools/library_location.py` moves the folders and rewrites the paths together.
Every command that changes something is a dry run until you add `--apply`, and each one backs up the
databases first (`*.bak-<date>-before-move` / `-before-rewrite`). Path settings that point inside the
library (`MOMENTWAVE_DB`, `MOMENTWAVE_CHECKSUM_DB`, `MOMENTWAVE_LOG`) follow it; other lines in
`settings.env` are kept as they are.

See where things are now:

```bash
python3 tools/library_location.py show
```

## 1. Move to another folder on the same computer

### From the web app (Settings → Data location)

Admins see a **Data location** section at the bottom of the Settings page. It shows the three folders and
how much disk space is free.

1. Type the new folder (a full path, e.g. `/mnt/photos/momentwave`) and click **Check this folder**. This runs
   the same dry run as the command below and shows the plan; nothing changes. It refuses a folder that
   already holds folders with the same names, or one inside the current library.
2. Tick **Stop the web app during the move** and click **Move now**.
3. The app stops, the folders move, every stored path is rewritten, `settings.env` is updated and the app
   starts again. On the same disk that takes seconds; on another disk the app stays off while everything is
   copied. Reload the page after a minute.

The move runs as its own background job (`momentwave-move`, via `systemd-run --user`), so it survives the app
stopping. Its output goes to `library-move.log` in the code folder, and the last lines show under
**Last move log**. The Activity page records who started the move and when it finished. If the move fails,
the app is started again on the old location.

The **Move now** button needs the web app to run as a systemd *user* service, named in `settings.env`:

```ini
MOMENTWAVE_SERVICE=momentwave.service
```

Without that (e.g. when you start `python3 -m webapp.serve` by hand), the page shows the plan and sends you to
the command line. The move also refuses to start while an import (rescan) or the file check is running.

### From the command line

```bash
python3 tools/library_location.py move /mnt/photos/momentwave
```

Stop the web app, then:

```bash
python3 tools/library_location.py move /mnt/photos/momentwave --apply
```

Start the web app again and check every file is where the database says:

```bash
python3 tools/library_location.py check --all
```

(`--restart-service` stops and starts the `MOMENTWAVE_SERVICE` unit for you.) The three folders keep their
names inside the new folder. On the same disk it's a rename. On a different disk it copies with rsync, checks
the file count and bytes match, then switches over and **leaves the old copy** for you to delete once
`check --all` passes.

Afterwards, point your backups at the new folder, and update the cron line for `tools/checksums.py` if its
log path was inside the old location.

## 2. Move to a new computer

### What has to come along

| What | Where | How it moves |
|---|---|---|
| The library (everything under `MOMENTWAVE_LIBRARY`) | your library folder | external drive or network copy |
| Import folders | `MOMENTWAVE_SOURCE_PICS` / `_VIDEOS` | same copy |
| The code and `settings.env` | the Momentwave folder (not `.venv/`) | same copy, or `git clone` + copy `settings.env` |
| Email alert login | `MOMENTWAVE_ALERTS` (default `~/.config/momentwave/alerts.env`) | `save-setup --include-password`, or retype it on Settings |
| Web app service | `~/.config/systemd/user/<MOMENTWAVE_SERVICE>` | `save-setup` / `restore-setup` |
| Weekly file check | your crontab | `save-setup` saves the line; you paste it back |
| Python packages | `.venv/` | rebuilt on the new computer |
| Face and search models | `~/.insightface`, `~/.cache/huggingface` (~1.2 GB) | copy them, or they download on first use |

Accounts, passwords, albums, people, shares, settings and the Activity history all live in the database, so
they come along with the library.

### On the old computer

1. Check the files are good before copying them:
   ```bash
   python3 tools/checksums.py
   ```
2. Save this computer's settings into the library so they travel with it:
   ```bash
   python3 tools/library_location.py save-setup
   ```
   This writes `<library>/_setup/`: `settings.env`, the service unit, the cron lines, `pip freeze` of the
   venv and the Python version. Add `--include-password` to carry the email password too, and delete
   `_setup/alerts.env` once the new computer is set up.
3. Stop the web app so nothing changes during the copy.
4. Copy the library (with its import folders) and the code folder to an ext4-formatted drive or straight to
   the new computer, e.g.:
   ```bash
   rsync -aH --info=progress2 /mnt/photos/momentwave newpc:/mnt/photos/
   ```
   Leave out `.venv/`. Thumbnails (`_thumbs/`) and `_trash/` can be left out too; thumbnails are rebuilt as
   pages are opened.

### On the new computer

1. Install the programs and rebuild the venv (see Install in the README):
   ```bash
   sudo apt install python3 python3-pip python3-venv libimage-exiftool-perl ffmpeg sqlite3 rsync
   ```
   ```bash
   python3 -m venv .venv && .venv/bin/pip install -r <library>/_setup/pip-freeze.txt
   ```
   If a pinned version isn't available for the new Python, use `requirements.txt` (and `requirements-ml.txt`)
   instead.
2. If the data landed at a different path, rewrite the stored paths (dry run first, then `--apply`):
   ```bash
   python3 tools/library_location.py rewrite /old/path/to/momentwave /new/path/to/momentwave
   ```
3. Put the settings back (service unit pointing at wherever the code is now, email settings if saved):
   ```bash
   python3 tools/library_location.py restore-setup --apply
   ```
   It prints the last commands to run yourself: enabling the service, `loginctl enable-linger` so it runs
   when nobody is logged in, and the cron line for the file check.
4. Check everything:
   ```bash
   python3 tools/library_location.py check --all
   ```
   Then run `python3 tools/checksums.py` once: on a new disk every file has a new inode, so this run re-reads
   them all and confirms each still matches the hash recorded on the old computer.
5. Phones and tablets reach the app at the new computer's address; bookmarks and share links that used the
   old address need updating. If a firewall is on, allow the port on your home network.
6. Keep the old copy until the new computer has run a file check and a backup.

### If the old computer is gone

Restore the library folder and the code from your backup, rename a database snapshot to the
`MOMENTWAVE_DB` name if your backup keeps one, then follow "On the new computer". Thumbnails are rebuilt as
pages are opened.

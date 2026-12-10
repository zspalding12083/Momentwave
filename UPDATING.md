# Updating Momentwave

Updating means switching to a newer release from GitHub, installing any new Python packages and restarting the web
app. Your photos, videos, accounts, albums and settings are not touched: they live in the library folder and in
`settings.env`, and git ignores both.

It takes a few minutes. Run the commands below in the folder you cloned Momentwave into.

## 1. Wait until nothing is running

Don't update while an import (Rescan) or a move is in progress. Each import stage loads the code when it
starts, so an update in the middle can mix old and new stages. Check:

```bash
pgrep -af "run_pipeline.py|tools/library_location.py|tools/checksums.py" || echo "nothing running"
```

If something is listed, wait for it to finish (the dashboard shows import progress).

## 2. Back up the database

New versions sometimes add columns to the database. That happens automatically (step 6), but keep a copy so you
can go back. The database is `media_library.db` in your library folder (`MOMENTWAVE_LIBRARY`), unless you set
`MOMENTWAVE_DB`:

```bash
sqlite3 /path/to/library/media_library.db ".backup '/path/to/library/media_library.db.bak-$(date +%Y%m%d)-before-update'"
```

`.backup` makes a consistent copy even while the web app is running. The copy is about the size of the database;
delete old ones when you no longer need them.

## 3. Pick the release

Momentwave comes in numbered releases (v0.1.0, v0.2.0, ...). The version you have is at the bottom of the
Settings page, or in the `VERSION` file. List the releases, newest first:

```bash
git fetch --tags
git tag --sort=-v:refname | head -5
```

What changed in each one is in [CHANGELOG.md](CHANGELOG.md) and on the
[Releases page](https://github.com/zspalding12083/Momentwave/releases). Read the notes of every release between
yours and the new one: if a release needs something beyond these steps (a new system program, a setting to add),
its notes say so.

## 4. Get the new code

Switch to the release you picked, for example:

```bash
git checkout v0.2.0
```

Git says you are in "detached HEAD" state. That's normal: you are on a release, not on a branch, and nothing
is wrong. Nothing to do about it.

If git refuses because you edited files in the repository yourself, either keep your edits with `git stash`,
`git checkout v0.2.0`, `git stash pop`, or throw them away with `git checkout -- .` and try again.
`settings.env`, `saved_places.json` and the library are never part of this.

**Want the very latest instead?** `git switch main && git pull --ff-only` gets everything committed so far,
including changes that aren't in a release yet. It's newer but less tested; releases are the safer choice.

## 5. Install new packages

With the same Python environment you installed with (the `.venv` from the README):

```bash
. .venv/bin/activate
pip install -r requirements.txt
pip install -r requirements-ml.txt     # only if you installed it before (faces, description search)
```

This only downloads what's new or changed; if nothing is, it says "Requirement already satisfied".
Occasionally a version also needs a new system program; the README's `sudo apt install` line always lists
everything, so running it again is harmless.

New optional settings may appear in `settings.env.example`. Your `settings.env` keeps working without them; to see
what was added:

```bash
git diff v0.1.0 v0.2.0 -- settings.env.example     # your old release, then the new one
```

## 6. Restart the web app

If it runs as a systemd user service (the `MOMENTWAVE_SERVICE` setting, e.g. `momentwave.service`):

```bash
systemctl --user restart momentwave.service
systemctl --user status momentwave.service     # should say "active (running)"
```

Otherwise stop it (Ctrl+C in its terminal) and start it again with `python3 -m webapp.serve`.

On start, the web app brings the database up to date by itself (it adds any new columns; nothing is removed or
rewritten), so there is no separate upgrade command.

## 7. Let new import steps catch up

Some updates add or improve an import step, for example converting iPhone HEIC photos to JPEG. Those steps only
look at files that still need them, so run the import once and they catch up on files you already have:

```bash
python3 run_pipeline.py
```

or press **Rescan** on the dashboard (admins). With nothing new to import this is usually quick, but a step
that touches many existing files can take a while on a big library. It's safe to stop and run again.

## 8. Check it worked

- Open the web app and look at an album or two and the dashboard.
- If a page shows an error, the details are in the log, `webapp.log` in the library folder (or `MOMENTWAVE_LOG`):

  ```bash
  tail -50 /path/to/library/webapp.log
  ```

## Going back to the previous version

Check out the release you had before and restart the web app:

```bash
git checkout v0.1.0
systemctl --user restart momentwave.service
```

Columns a newer version added to the database are ignored by older versions, so you usually don't need the
backup. If something in the library looks wrong, stop the web app, copy the backup from step 2 back over
`media_library.db`, and start it again. Changes made since the backup (new imports, edits, tags) are lost that way.

## In short

```bash
pgrep -af "run_pipeline.py|tools/library_location.py|tools/checksums.py" || echo "nothing running"
sqlite3 /path/to/library/media_library.db ".backup '/path/to/library/media_library.db.bak-$(date +%Y%m%d)-before-update'"
git fetch --tags && git checkout v0.2.0      # the newest release from `git tag --sort=-v:refname`
. .venv/bin/activate && pip install -r requirements.txt
systemctl --user restart momentwave.service
python3 run_pipeline.py
```

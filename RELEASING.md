# Making a release

For the maintainer. A release is a git tag (`v0.2.0`) with a GitHub Release holding the notes. People who
follow [UPDATING.md](UPDATING.md) move from one release to the next, so only tag code that has been tested.

## 1. Pick the number

The current version is in the `VERSION` file. From `0.1.0`:

| What changed | Next version |
|---|---|
| Fixes only | `0.1.1` |
| New features (or anything that changes how things work, while still on 0.x) | `0.2.0` |
| Ready for other people to rely on | `1.0.0` |

## 2. Check

```bash
git switch main && git pull --ff-only
python3 -m pytest -q            # pip install pytest, once
python3 tools/leak_check.py
```

Both must pass. Run the new code against a real (or demo) library once: start the web app, run
`python3 run_pipeline.py`, open a few pages.

## 3. Write the notes and set the number

- Add a section at the top of `CHANGELOG.md`: `## v0.2.0 (YYYY-MM-DD)`, then a few plain-language lines on what's
  new or fixed. Say clearly if people must do something beyond the usual update steps (a new system package, a
  setting to add, a long catch-up run).
- Put the new number in `VERSION` (no `v`: `0.2.0`).
- Change the `git checkout v...` line under Install in `README.md` to the new tag.

```bash
git commit -am "Release v0.2.0"
```

## 4. Tag and publish

```bash
git tag -a v0.2.0 -m "Momentwave v0.2.0"
git push origin main v0.2.0
```

Then create the GitHub Release from the same notes (`gh` is the GitHub CLI; `gh auth login` once):

```bash
gh release create v0.2.0 --title "Momentwave v0.2.0" --notes "<the CHANGELOG section, without its heading>"
```

Or on GitHub: Releases → Draft a new release → choose the tag → paste the notes → Publish.

## Between releases

Commits keep landing on `main` as usual; `VERSION` keeps the last release's number until the next release.
People who want the newest code can follow `main` (see UPDATING.md); everyone else waits for the next tag.

If a release turns out broken, don't move or delete its tag (people may already have it). Fix it and release
the next patch number (`0.2.1`).

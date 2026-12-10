"""Orchestrates all pipeline stages in dependency order. Prints a summary
after each stage.

Dependency order (note stage *numbers* reflect the design doc's grouping, not
execution order): scan -> remove .ini/.aae/.info/Thumbs.db -> metadata -> hash -> junk/sidecars -> cluster events
-> organize photos -> HEIC to JPEG -> organize videos -> convert videos -> renumber ->
dedup -> classify -> import embedded face tags -> detect faces -> cluster
faces -> description-search index -> remove empty folders.

Every stage always runs on every invocation (this is what "rescan" means):
each stage's own query only touches rows that still need work, so rerunning
a fully-caught-up stage is cheap and correctly picks up anything new (new
files from a rescan, gaps left by deletions, etc.) instead of silently
no-op'ing forever after its first "completed" run. Use --only/--up-to to
scope a manual run instead of the full sequence.

Face stages (12/13/14) run last, after renumber, since they need each
photo's *final* current_path and only ever touch photos that don't already
have a 'detected' or 'embedded_metadata' face row -- a normal rescan (a
handful of new photos) does incremental face detection cheaply; the initial
run across the whole backlog is the slow one, not repeat rescans.
"""
import argparse
import subprocess
import sys
import time

from pipeline.common import db

STAGES = [
    ("01_scan", ["python3", "pipeline/stage01_scan.py"]),
    ("01b_remove_junk_files", ["python3", "pipeline/stage01b_remove_junk_files.py"]),
    ("02_extract_metadata", ["python3", "pipeline/stage02_extract_metadata.py"]),
    ("03_hash_exact", ["python3", "pipeline/stage03_hash_exact.py"]),
    ("04_classify_junk", ["python3", "pipeline/stage04_classify_junk.py"]),
    ("08_cluster_events", ["python3", "pipeline/stage08_cluster_events.py"]),
    ("05_organize_photos", ["python3", "pipeline/stage05_organize_photos.py"]),
    # Real HEIC photos -> JPEG (browsers and every later stage can't read HEIC);
    # the .heic goes to Trash. Before renumber/dedup/faces so they all see the .jpg.
    ("05b_convert_heic", ["python3", "pipeline/stage05b_convert_heic.py"]),
    ("06_organize_videos", ["python3", "pipeline/stage06_organize_videos.py"]),
    ("07_convert_videos", ["python3", "pipeline/stage07_convert_videos.py"]),
    ("11_renumber", ["python3", "pipeline/stage11_renumber.py"]),
    ("09_dedup_near", ["python3", "pipeline/stage09_dedup_near.py"]),
    # Near-dup grouping can put two byte-identical copies into two different
    # "similar" groups, so they're never shown side by side. This pulls them
    # into one exact group. Idempotent; never re-opens a settled group unless
    # a new live copy joins it.
    ("09b_regroup_exact_dups", ["python3", "pipeline/stage09b_regroup_exact_dups.py"]),
    ("10_classify_content", ["python3", "pipeline/stage10_classify_content.py"]),
    ("12_import_face_tags", ["python3", "pipeline/stage12_import_face_tags.py"]),
    ("13_detect_faces", ["python3", "pipeline/stage13_detect_faces.py"]),
    ("14_cluster_faces", ["python3", "pipeline/stage14_cluster_faces.py"]),
    # Live Photo clips (<= 3 s) borrow the people and, if they have none, the
    # GPS of the photo they were shot with. After 09 (phashes) and 14 (names).
    ("19_pair_live_clips", ["python3", "pipeline/stage19_pair_live_clips.py"]),
    # Description-search index (CLIP). Incremental like the face stages: only
    # embeds live photos with no row yet. Missing from this list before, so
    # nothing added or renumbered after its one manual run was searchable.
    ("16_clip_embeddings", ["python3", "pipeline/stage16_clip_embeddings.py"]),
    ("17_remove_empty_folders", ["python3", "pipeline/stage17_remove_empty_folders.py"]),
    # Stored album counts/date ranges drift when files leave by a path that
    # doesn't recount (purges, scripts, imports). Cheap; only touches stale ones.
    ("18_recount_albums", ["python3", "pipeline/stage18_recount_albums.py"]),
]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", help="Run only this stage name")
    parser.add_argument("--up-to", help="Run stages up to and including this stage name")
    args = parser.parse_args()

    db.init_db()

    names = [s[0] for s in STAGES]
    if args.only:
        stages_to_run = [s for s in STAGES if s[0] == args.only]
    elif args.up_to:
        idx = names.index(args.up_to)
        stages_to_run = STAGES[: idx + 1]
    else:
        stages_to_run = STAGES

    for name, cmd in stages_to_run:
        print(f"[{name}] starting...")
        t0 = time.time()
        result = subprocess.run(cmd)
        elapsed = time.time() - t0
        if result.returncode != 0:
            print(f"[{name}] FAILED after {elapsed:.0f}s (exit {result.returncode}). Fix and rerun to resume.")
            sys.exit(result.returncode)
        print(f"[{name}] done in {elapsed:.0f}s")

    print("\nAll requested stages complete.")


if __name__ == "__main__":
    main()

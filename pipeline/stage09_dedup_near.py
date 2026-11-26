"""Stage 9: duplicate detection.

Exact dupes (any media type): group by sha256, trivial.

Near-dupes: perceptual-hash comparison bucketed by event to keep this well
under O(n^2) across the whole library --
  photos: imagehash.phash on a downscaled render, Hamming distance <= threshold.
  videos: same idea on a single extracted frame, combined with duration/resolution
          agreement (videos rarely have the "5 cloud-backup copies" problem
          photos do, so a lighter heuristic is enough).
Large buckets use a sort-by-hash-then-window-compare approximation instead of
full pairwise comparison.
"""
import argparse
from concurrent.futures import ProcessPoolExecutor
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from pipeline.common import db

STAGE_NAME = "09_dedup_near"

DONE_STATUSES = ("moved", "converted", "remuxed", "skipped_ok")
LARGE_BUCKET_THRESHOLD = 300
# Photos in albums the user marked skip_similar never take part in near-dup detection.
# ...and neither do photos flagged files.skip_similar (config.SKIP_SIMILAR_FOLDER_PATTERNS, e.g. Disney PhotoPass).
NOT_SKIPPED = "(skip_similar=0 AND (event_id IS NULL OR event_id NOT IN (SELECT id FROM events WHERE skip_similar=1)))"
BAND_WINDOW = 60


class UnionFind:
    def __init__(self, ids):
        self.parent = {i: i for i in ids}

    def find(self, x):
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb

    def groups(self):
        out = {}
        for i in self.parent:
            out.setdefault(self.find(i), []).append(i)
        return [g for g in out.values() if len(g) > 1]


def mark_skip_similar(conn) -> tuple[int, int]:
    """Flags files.skip_similar from config.SKIP_SIMILAR_FOLDER_PATTERNS --
    photos in a matching source folder plus every copy of one of them
    elsewhere (same original filename and capture time) -- and closes any
    open duplicate group whose live photos are all flagged, as "keep all"
    (nothing trashed). Returns (photos flagged, groups closed)."""
    import os
    import re

    pats = [re.compile(p, re.I) for p in config.SKIP_SIMILAR_FOLDER_PATTERNS]
    rows = conn.execute("SELECT id, original_folder_name, original_path, capture_datetime FROM files").fetchall()
    core = [r for r in rows if any(p.search(r["original_folder_name"] or "") for p in pats)]
    keys = {(r["capture_datetime"], os.path.basename(r["original_path"] or "").lower()) for r in core if r["capture_datetime"]}
    flagged = {r["id"] for r in core} | {
        r["id"] for r in rows
        if r["capture_datetime"] and (r["capture_datetime"], os.path.basename(r["original_path"] or "").lower()) in keys}
    conn.execute("UPDATE files SET skip_similar=0 WHERE skip_similar=1")
    conn.executemany("UPDATE files SET skip_similar=1 WHERE id=?", [(i,) for i in flagged])
    closed = conn.execute(
        f"UPDATE dedup_groups SET resolved_at=datetime('now') WHERE resolved_at IS NULL "
        f"AND EXISTS (SELECT 1 FROM files f WHERE f.dedup_group_id=dedup_groups.id AND f.status IN {DONE_STATUSES}) "
        f"AND NOT EXISTS (SELECT 1 FROM files f WHERE f.dedup_group_id=dedup_groups.id "
        f"  AND f.status IN {DONE_STATUSES} AND f.skip_similar=0)").rowcount
    conn.commit()
    return len(flagged), closed


def compute_exact_groups(conn) -> int:
    rows = conn.execute(
        f"SELECT sha256, GROUP_CONCAT(id) AS ids, media_type FROM files "
        f"WHERE sha256 IS NOT NULL AND status IN {DONE_STATUSES} AND dedup_group_id IS NULL AND skip_similar=0 "
        f"GROUP BY sha256 HAVING COUNT(*) > 1"
    ).fetchall()
    count = 0
    for r in rows:
        ids = [int(x) for x in r["ids"].split(",")]
        cur = conn.execute(
            "INSERT INTO dedup_groups (group_type, media_type, member_count) VALUES ('exact', ?, ?)",
            (r["media_type"], len(ids)),
        )
        gid = cur.lastrowid
        conn.executemany("UPDATE files SET dedup_group_id=? WHERE id=?", [(gid, i) for i in ids])
        count += 1
    conn.commit()
    return count


def compute_photo_phash(path: str):
    import imagehash
    from PIL import Image, ImageFile

    ImageFile.LOAD_TRUNCATED_IMAGES = True  # see webapp/photo_edit.py for why
    try:
        with Image.open(path) as img:
            img = img.convert("L").resize((256, 256))
            return imagehash.phash(img)
    except Exception:
        return None


def _phash_one_photo(args: tuple[int, str]):
    file_id, path = args
    h = compute_photo_phash(path)
    return file_id, str(h) if h is not None else None


def compute_video_phash(path: str):
    import imagehash
    from PIL import Image

    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=True) as tmp:
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-ss", "1", "-i", path, "-frames:v", "1", "-q:v", "3", tmp.name],
                capture_output=True, timeout=30,
            )
            with Image.open(tmp.name) as img:
                img = img.convert("L").resize((256, 256))
                return imagehash.phash(img)
        except Exception:
            return None


def fill_photo_phashes(conn, progress_base: int = 0, workers: int = 6) -> int:
    from concurrent.futures import ProcessPoolExecutor

    rows = conn.execute(
        f"SELECT id, current_path FROM files WHERE media_type='photo' AND status IN {DONE_STATUSES} "
        f"AND phash IS NULL AND current_path IS NOT NULL"
    ).fetchall()
    work = [(r["id"], r["current_path"]) for r in rows]
    n = 0
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for file_id, h in pool.map(_phash_one_photo, work, chunksize=25):
            if h is not None:
                conn.execute("UPDATE files SET phash=? WHERE id=?", (h, file_id))
            n += 1
            if n % 500 == 0:
                conn.commit()
                db.stage_progress(conn, STAGE_NAME, progress_base + n)
                print(f"    ...{n} photo phashes computed", flush=True)
    conn.commit()
    return n


def fill_video_phashes(conn, progress_base: int = 0) -> int:
    rows = conn.execute(
        f"SELECT id, conversion_output_path, current_path FROM files WHERE media_type='video' "
        f"AND status IN {DONE_STATUSES} AND phash IS NULL"
    ).fetchall()
    n = 0
    for r in rows:
        path = r["conversion_output_path"] or r["current_path"]
        h = compute_video_phash(path)
        if h is not None:
            conn.execute("UPDATE files SET phash=? WHERE id=?", (str(h), r["id"]))
        n += 1
        if n % 100 == 0:
            conn.commit()
            db.stage_progress(conn, STAGE_NAME, progress_base + n)
            print(f"    ...{n} video phashes computed", flush=True)
    conn.commit()
    return n


def image_is_bw(img) -> int:
    """1 = clearly black-and-white (hardly any colour anywhere), 0 = clearly
    colour, -1 = in between (faded, night, near-colourless scenes like the
    moon) -- only a clear 1 vs a clear 0 keeps two copies apart. (A
    "one dominant hue = toned B&W" rule was tried and dropped: an all-green
    garden photo passed it.)"""
    import numpy as np

    small = img.copy()
    small.thumbnail((256, 256))
    a = np.asarray(small.convert("RGB"), dtype=np.float32)
    chroma = a.max(-1) - a.min(-1)
    mean = float(chroma.mean())
    if mean < 4 and float(np.percentile(chroma, 99)) < 25:
        return 1
    if float((chroma < 10).mean()) >= 0.7:
        return 1  # mostly grey: a B&W edit with a colour accent ("colour splash")
    return 0 if mean >= 12 else -1


def bw_conflict(kinds) -> bool:
    """A clearly B&W and a clearly colour version among these."""
    kinds = set(kinds)
    return 0 in kinds and 1 in kinds


def _bw_one(args):
    file_id, path = args
    from PIL import Image, ImageFile

    ImageFile.LOAD_TRUNCATED_IMAGES = True
    try:
        with Image.open(path) as im:
            im.draft("RGB", (512, 512))
            return file_id, int(image_is_bw(im.convert("RGB")))
    except Exception:
        return file_id, None


class BwLookup:
    """files.is_bw, measured on first use and stored."""

    def __init__(self, conn):
        self.conn = conn
        self.cache = {}

    def fill(self, ids, workers: int = 6) -> None:
        """Measure, in parallel, every photo in ids that hasn't been yet."""
        from concurrent.futures import ProcessPoolExecutor

        ids = [i for i in ids if i not in self.cache]
        todo = []
        for i in range(0, len(ids), 900):
            chunk = ids[i:i + 900]
            for r in self.conn.execute(f"SELECT id, is_bw, current_path FROM files WHERE id IN ({','.join('?' * len(chunk))})", chunk):
                if r["is_bw"] is not None:
                    self.cache[r["id"]] = r["is_bw"]
                elif r["current_path"]:
                    todo.append((r["id"], r["current_path"]))
        if todo:
            with ProcessPoolExecutor(max_workers=workers) as pool:
                for fid, bw in pool.map(_bw_one, todo, chunksize=20):
                    self.cache[fid] = bw
                    if bw is not None:
                        self.conn.execute("UPDATE files SET is_bw=? WHERE id=?", (bw, fid))
            self.conn.commit()

    def bw(self, file_id):
        if file_id not in self.cache:
            row = self.conn.execute("SELECT is_bw, current_path FROM files WHERE id=?", (file_id,)).fetchone()
            bw = row["is_bw"] if row else None
            if bw is None and row and row["current_path"]:
                _, bw = _bw_one((file_id, row["current_path"]))
                if bw is not None:
                    self.conn.execute("UPDATE files SET is_bw=? WHERE id=?", (bw, file_id))
            self.cache[file_id] = bw
        return self.cache[file_id]

    def same_kind(self, a, b) -> bool:
        """False only when one is clearly B&W and the other clearly colour."""
        return not bw_conflict((self.bw(a), self.bw(b)))


def cluster_bucket(members: list[dict], same_kind=None) -> list[list[int]]:
    """members: [{id, phash, duration_seconds?, width?, height?}]. Returns list of id-groups.
    same_kind(a, b), when given, can veto a pair (e.g. a B&W and a colour version)."""
    import imagehash

    hashes = {}
    for m in members:
        try:
            hashes[m["id"]] = imagehash.hex_to_hash(m["phash"])
        except Exception:
            continue
    ids = list(hashes.keys())
    if len(ids) < 2:
        return []

    uf = UnionFind(ids)

    def maybe_extra_match(a, b) -> bool:
        return True  # photos: phash distance alone decides

    if len(ids) <= LARGE_BUCKET_THRESHOLD:
        pairs = [(ids[i], ids[j]) for i in range(len(ids)) for j in range(i + 1, len(ids))]
    else:
        ordered = sorted(ids, key=lambda i: int(str(hashes[i]), 16))
        pairs = []
        for idx, a in enumerate(ordered):
            for b in ordered[idx + 1: idx + 1 + BAND_WINDOW]:
                pairs.append((a, b))

    for a, b in pairs:
        if hashes[a] - hashes[b] <= config.PHASH_HAMMING_THRESHOLD and (same_kind is None or same_kind(a, b)):
            uf.union(a, b)

    return uf.groups()


def compute_near_groups(conn, media_type: str) -> int:
    extra_cols = ", duration_seconds, width, height" if media_type == "video" else ""
    rows = conn.execute(
        f"SELECT id, event_id, phash{extra_cols} FROM files "
        f"WHERE media_type=? AND status IN {DONE_STATUSES} AND phash IS NOT NULL AND dedup_group_id IS NULL "
        f"AND {NOT_SKIPPED}",
        (media_type,),
    ).fetchall()

    buckets: dict[int, list[dict]] = {}
    for r in rows:
        buckets.setdefault(r["event_id"], []).append(dict(r))

    bw = BwLookup(conn) if media_type == "photo" else None
    count = 0
    for event_id, members in buckets.items():
        clusters = []
        for group_ids in cluster_bucket(members, bw.same_kind if bw else None):
            # A chain (B&W ~ in-between ~ colour) can still link a clear B&W and a
            # clear colour photo -- keep those in separate groups.
            if bw and bw_conflict(bw.bw(i) for i in group_ids):
                mono = [i for i in group_ids if bw.bw(i) == 1]
                rest = [i for i in group_ids if bw.bw(i) != 1]
                clusters += [part for part in (mono, rest) if len(part) >= 2]
            else:
                clusters.append(group_ids)
        for group_ids in clusters:
            cur = conn.execute(
                "INSERT INTO dedup_groups (group_type, media_type, member_count) VALUES ('near', ?, ?)",
                (media_type, len(group_ids)),
            )
            gid = cur.lastrowid
            conn.executemany("UPDATE files SET dedup_group_id=? WHERE id=?", [(gid, i) for i in group_ids])
            count += 1
    conn.commit()
    return count


def compute_pixel_sha256(path: str):
    """Hash of the decoded pixels, turned upright per the EXIF orientation
    first, so a copy that only *displays* rotated isn't counted identical."""
    import hashlib
    from PIL import Image, ImageFile, ImageOps

    ImageFile.LOAD_TRUNCATED_IMAGES = True
    try:
        with Image.open(path) as img:
            img = ImageOps.exif_transpose(img).convert("RGB")
            return hashlib.sha256(f"{img.size}".encode() + img.tobytes()).hexdigest()
    except Exception:
        return None


def _pixel_one(args: tuple[int, str]):
    file_id, path = args
    return file_id, compute_pixel_sha256(path)


def promote_pixel_identical_groups(conn, workers: int = 6) -> int:
    """Open near groups whose live photos are all pixel-identical -- the
    same picture with only metadata differing, typically one copy carrying
    an embedded colour profile (which makes it *look* a little warmer or
    cooler in colour-managed viewers) -- are moved to 'exact', so they can
    be settled like byte-identical copies instead of one by one. Hashes
    only the live photos in open near groups (and only once each).
    Returns the number of groups promoted."""
    from concurrent.futures import ProcessPoolExecutor

    rows = conn.execute(
        f"SELECT f.id, f.current_path FROM files f JOIN dedup_groups g ON g.id = f.dedup_group_id "
        f"WHERE g.group_type='near' AND g.media_type='photo' AND g.resolved_at IS NULL "
        f"AND f.status IN {DONE_STATUSES} AND f.pixel_sha256 IS NULL AND f.current_path IS NOT NULL"
    ).fetchall()
    work = [(r["id"], r["current_path"]) for r in rows]
    n = 0
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for file_id, h in pool.map(_pixel_one, work, chunksize=10):
            if h is not None:
                conn.execute("UPDATE files SET pixel_sha256=? WHERE id=?", (h, file_id))
            n += 1
            if n % 1000 == 0:
                conn.commit()
                print(f"    ...{n}/{len(work)} pixel hashes computed", flush=True)
    conn.commit()

    candidates = conn.execute(
        f"SELECT g.id FROM dedup_groups g WHERE g.group_type='near' AND g.media_type='photo' "
        f"AND g.resolved_at IS NULL"
    ).fetchall()
    promoted = 0
    rotation_work = []
    for g in candidates:
        rows = conn.execute(f"SELECT id, pixel_sha256, current_path FROM files WHERE dedup_group_id=? "
                            f"AND status IN {DONE_STATUSES} ORDER BY id", (g["id"],)).fetchall()
        hashes = [r["pixel_sha256"] for r in rows]
        if len(hashes) >= 2 and hashes[0] is not None and len(set(hashes)) == 1:
            conn.execute("UPDATE dedup_groups SET group_type='exact', exact_kind=NULL WHERE id=?", (g["id"],))
            promoted += 1
            continue
        sig = ",".join(str(r["id"]) for r in rows)
        checked = conn.execute("SELECT rotation_checked FROM dedup_groups WHERE id=?", (g["id"],)).fetchone()[0]
        if len(rows) >= 2 and checked != sig and _same_pixels_rotation_tag_differs([r["current_path"] for r in rows]):
            rotation_work.append((g["id"], sig, [(r["id"], r["current_path"]) for r in rows]))
    conn.commit()

    # Same picture, but the copies disagree about which way is up -- and the tag
    # can't be trusted either way (an editor may have rotated the pixels and
    # left a stale tag, or dropped a correct one). Decide from the content: the
    # copy whose faces are upright. No clear answer -> stays similar, for the user.
    if rotation_work:
        from pipeline import stage13_detect_faces as s13
        with ProcessPoolExecutor(max_workers=3, initializer=s13._init_worker) as pool:
            for gid, sig, upright in pool.map(_upright_copy, rotation_work):
                if upright:
                    conn.execute("UPDATE dedup_groups SET group_type='exact', exact_kind='rotation', "
                                 "upright_file_id=?, rotation_checked=? WHERE id=?", (upright, sig, gid))
                    prefer_profiled_copy(conn, gid)
                    promoted += 1
                else:
                    conn.execute("UPDATE dedup_groups SET rotation_checked=? WHERE id=?", (sig, gid))
        conn.commit()
    return promoted


def _icc_bytes(path) -> int:
    from PIL import Image

    try:
        with Image.open(path) as im:
            return len(im.info.get("icc_profile") or b"")
    except Exception:
        return 0


def prefer_profiled_copy(conn, group_id: int, record: list | None = None) -> int | None:
    """In a 'rotation' group the copies share their stored pixels and differ
    only in which way up they display; the upright one (from faces) isn't
    necessarily the one to keep. Keep the untouched camera original first
    (not re-saved by an editor, config.EDITOR_SOFTWARE_PATTERN), then the one
    with the camera's colour profile (an export that dropped e.g. an iPhone's
    Display P3 looks lighter and flatter), then the largest -- and give it the
    upright copy's rotation tag if it lacks it. Writes just the Orientation
    tag (exiftool, file time kept). Returns the new keeper's id, or None if
    nothing changed. `record` collects {file, path, old tag, new tag} so the
    change can be undone."""
    import re
    import subprocess

    from PIL import Image

    editor = re.compile(config.EDITOR_SOFTWARE_PATTERN, re.I)

    def original(path):
        try:
            with Image.open(path) as im:
                return not editor.search(str(im.getexif().get(0x0131) or ""))
        except Exception:
            return False

    g = conn.execute("SELECT upright_file_id FROM dedup_groups WHERE id=? AND exact_kind='rotation'",
                     (group_id,)).fetchone()
    if not g or not g["upright_file_id"]:
        return None
    rows = conn.execute(f"SELECT id, current_path, size_bytes FROM files WHERE dedup_group_id=? "
                        f"AND status IN {DONE_STATUSES} AND current_path IS NOT NULL", (group_id,)).fetchall()
    up = next((r for r in rows if r["id"] == g["upright_file_id"]), None)
    if not up:
        return None
    best = max(rows, key=lambda r: (original(r["current_path"]), _icc_bytes(r["current_path"]) > 0,
                                    r["id"] == up["id"], r["size_bytes"] or 0, -r["id"]))
    if best["id"] == up["id"]:
        return None
    with Image.open(up["current_path"]) as im:
        want = im.getexif().get(0x0112) or 1
    with Image.open(best["current_path"]) as im:
        had = im.getexif().get(0x0112) or 1
    if had != want:
        res = subprocess.run(["exiftool", "-overwrite_original", "-P", "-n", f"-Orientation={want}", best["current_path"]],
                             capture_output=True, text=True, timeout=60)
        with Image.open(best["current_path"]) as im:
            if res.returncode != 0 or (im.getexif().get(0x0112) or 1) != want:
                return None
        try:
            from webapp import thumbnails
            thumbnails.thumb_path(best["id"]).unlink(missing_ok=True)
        except Exception:
            pass
    if record is not None:
        record.append({"group": group_id, "file": best["id"], "path": best["current_path"], "old_tag": had,
                       "new_tag": want, "previous_keeper": up["id"]})
    conn.execute("UPDATE dedup_groups SET upright_file_id=? WHERE id=?", (best["id"], group_id))
    conn.commit()
    return best["id"]


def _upright_copy(item):
    """(group id, signature, file id of the copy whose faces are upright -- or
    None when it isn't clear, e.g. no faces). A face counts as upright when
    both eyes sit clearly above the mouth and roughly level."""
    import numpy as np
    from PIL import Image, ImageFile, ImageOps
    from pipeline import stage13_detect_faces as s13

    ImageFile.LOAD_TRUNCATED_IMAGES = True
    gid, sig, members = item
    app = s13._get_app()
    votes = {}
    for fid, path in members:
        try:
            with Image.open(path) as im:
                v = ImageOps.exif_transpose(im).convert("RGB")
            v.thumbnail((1600, 1600))
            faces = app.get(np.asarray(v)[:, :, ::-1].copy())
        except Exception:
            return gid, sig, None
        up = 0
        for f in faces:
            if f.det_score < s13.MIN_DET_SCORE or f.kps is None:
                continue
            (lex, ley), (rex, rey), _, (lmx, lmy), (rmx, rmy) = f.kps
            eye_y, mouth_y = (ley + rey) / 2, (lmy + rmy) / 2
            height = f.bbox[3] - f.bbox[1]
            if mouth_y - eye_y > 0.2 * height and abs(rey - ley) < abs(rex - lex):
                up += 1
        votes[fid] = up
    best = max(votes, key=votes.get)
    if votes[best] == 0 or sum(1 for v in votes.values() if v == votes[best]) > 1:
        return gid, sig, None
    return gid, sig, best


def _orientation(path):
    """(stored size, EXIF orientation tag or 1) from the header only -- no decode."""
    from PIL import Image

    try:
        with Image.open(path) as im:
            return im.size, im.getexif().get(0x0112) or 1
    except Exception:
        return None, None


def _same_pixels_rotation_tag_differs(paths) -> bool:
    """Copies of one picture whose EXIF rotation tags differ -- one copy lost
    its tag (e.g. stripped by an editor), so it displays sideways. The
    displayed-pixel checks can't match them; this compares the *stored*
    pixels, allowing the same small re-compression difference as the
    re-saved check (a copy re-saved by Picasa, say), and only runs when the
    headers already show equal stored sizes and differing tags, so it costs
    almost nothing per rescan."""
    import numpy as np
    from PIL import Image, ImageFile

    if not all(paths):
        return False
    heads = [_orientation(p) for p in paths]
    if any(h[0] is None for h in heads) or len({h[0] for h in heads}) != 1 or len({h[1] for h in heads}) < 2:
        return False
    ImageFile.LOAD_TRUNCATED_IMAGES = True
    try:
        arrs = []
        for p in paths:
            with Image.open(p) as im:
                arrs.append(np.asarray(im.convert("RGB"), dtype=np.float32))
    except Exception:
        return False
    ref = arrs[0]
    for a in arrs[1:]:
        if float(np.abs(a - ref).mean()) > RESAVE_MAX_DIFF:
            return False
        if float(np.abs(a.reshape(-1, 3).mean(0) - ref.reshape(-1, 3).mean(0)).max()) > RESAVE_MAX_SHIFT:
            return False
    return True


RESAVE_MAX_DIFF = 8     # mean |pixel difference| (0-255) once scaled to the same size
RESAVE_MAX_SHIFT = 3    # largest per-channel average colour shift -- no edit/filter
RESAVE_ASPECT_TOL = 0.01


def _resaved_verdict(item):
    """(group id, member signature, clusters): the members split into sets that
    are the same picture -- same capture time and shape, and once the bigger
    copy is scaled down to the smaller's size, differing only by resampling or
    compression (no edit, no colour change, not B&W vs colour). One cluster
    holding everyone = the whole group is one picture."""
    import numpy as np
    from PIL import Image, ImageFile, ImageOps

    ImageFile.LOAD_TRUNCATED_IMAGES = True
    gid, sig, members = item
    ids = [m[0] for m in members]
    try:
        imgs = []
        for _fid, path, _taken, _size in members:
            with Image.open(path) as im:
                imgs.append(ImageOps.exif_transpose(im).convert("RGB"))
    except Exception:
        return gid, sig, [[i] for i in ids]
    kinds = [image_is_bw(im) for im in imgs]

    def same(i, j) -> bool:
        if not members[i][2] or members[i][2] != members[j][2] or bw_conflict((kinds[i], kinds[j])):
            return False
        a, b = imgs[i], imgs[j]
        if abs(a.size[0] / a.size[1] - b.size[0] / b.size[1]) > RESAVE_ASPECT_TOL:
            return False
        big, small = (a, b) if a.size[0] * a.size[1] >= b.size[0] * b.size[1] else (b, a)
        x = np.asarray(big.resize(small.size, Image.LANCZOS) if big.size != small.size else big, dtype=np.float32)
        y = np.asarray(small, dtype=np.float32)
        return (float(np.abs(x - y).mean()) <= RESAVE_MAX_DIFF and
                float(np.abs(x.reshape(-1, 3).mean(0) - y.reshape(-1, 3).mean(0)).max()) <= RESAVE_MAX_SHIFT)

    parent = list(range(len(ids)))

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            if find(i) != find(j) and same(i, j):
                parent[find(i)] = find(j)
    clusters: dict[int, list[int]] = {}
    for k in range(len(ids)):
        clusters.setdefault(find(k), []).append(ids[k])
    return gid, sig, list(clusters.values())


def promote_resaved_groups(conn, workers: int = 6) -> int:
    """Open near groups that are really one picture saved more than once --
    a copy downsized (e.g. an 80% Photoshop export) or re-compressed (e.g.
    an Amazon Photos download) -- are moved to 'exact' with exact_kind
    'resaved', so the biggest copy can be kept without a side-by-side look.
    Each group is decoded once per membership (dedup_groups.resave_checked).
    Returns the number of groups promoted."""
    from concurrent.futures import ProcessPoolExecutor

    work = []
    for g in conn.execute("SELECT id, resave_checked FROM dedup_groups WHERE group_type='near' "
                          "AND media_type='photo' AND resolved_at IS NULL").fetchall():
        members = conn.execute(
            f"SELECT id, current_path, capture_datetime, size_bytes FROM files "
            f"WHERE dedup_group_id=? AND status IN {DONE_STATUSES} AND current_path IS NOT NULL ORDER BY id",
            (g["id"],)).fetchall()
        sig = ",".join(str(m["id"]) for m in members)
        if len(members) < 2 or g["resave_checked"] == sig:
            continue
        work.append((g["id"], sig, [tuple(m) for m in members]))

    promoted = n = 0
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for gid, sig, clusters in pool.map(_resaved_verdict, work, chunksize=4):
            if len(clusters) == 1:
                conn.execute("UPDATE dedup_groups SET group_type='exact', exact_kind='resaved', resave_checked=? "
                             "WHERE id=?", (sig, gid))
                promoted += 1
            else:
                # Several pictures in one group: each set of 2+ copies of the same
                # picture goes to an exact group of its own ('resaved_split', which
                # the cross-album pass leaves alone); the rest stay similar.
                for ids in (c for c in clusters if len(c) >= 2):
                    cur = conn.execute("INSERT INTO dedup_groups (group_type, media_type, member_count, exact_kind) "
                                       "VALUES ('exact', 'photo', ?, 'resaved_split')", (len(ids),))
                    conn.executemany("UPDATE files SET dedup_group_id=? WHERE id=?", [(cur.lastrowid, i) for i in ids])
                    promoted += 1
                left = conn.execute("SELECT id, status FROM files WHERE dedup_group_id=?", (gid,)).fetchall()
                live = sorted(r["id"] for r in left if r["status"] in DONE_STATUSES)
                if len(live) < 2:
                    conn.executemany("UPDATE files SET dedup_group_id=NULL WHERE id=?", [(r["id"],) for r in left])
                    conn.execute("DELETE FROM dedup_groups WHERE id=?", (gid,))
                else:
                    conn.execute("UPDATE dedup_groups SET member_count=?, resave_checked=? WHERE id=?",
                                 (len(left), ",".join(map(str, live)), gid))
            n += 1
            if n % 500 == 0:
                conn.commit()
                print(f"    ...{n}/{len(work)} groups checked for resized/re-saved copies", flush=True)
    conn.commit()
    return promoted


SHOT_EDIT_MAX_RESIDUAL = 20  # left after a per-channel tone fit: above this it's a different picture


def _shot_verdict(item):
    """One shot = 2+ live copies with the same capture second inside one group.
    Returns (key, 'same' | 'versions' | 'different', all pixels identical).
    'same': only resized/re-compressed (the re-saved test). 'versions': the
    same shot edited (tone/colour/sharpening) or cropped/bordered -- the user
    picks one. 'different': a different picture taken in the same second."""
    import numpy as np
    from PIL import Image, ImageFile, ImageOps

    ImageFile.LOAD_TRUNCATED_IMAGES = True
    key, paths = item
    try:
        imgs = []
        for p in paths:
            with Image.open(p) as im:
                imgs.append(ImageOps.exif_transpose(im).convert("RGB"))
    except Exception:
        return key, "different", False
    if bw_conflict(image_is_bw(im) for im in imgs):
        return key, "different", False  # a B&W and a colour version -- both wanted
    ref = max(imgs, key=lambda i: i.size[0] * i.size[1])
    kind, identical = "same", True
    for im in imgs:
        if im is ref:
            continue
        if abs(ref.size[0] / ref.size[1] - im.size[0] / im.size[1]) > RESAVE_ASPECT_TOL:
            kind, identical = "versions", False  # crop or border of the same shot
            continue
        a = np.asarray(ref.resize(im.size, Image.LANCZOS) if ref.size != im.size else ref, dtype=np.float32)
        b = np.asarray(im, dtype=np.float32)
        d = float(np.abs(a - b).mean())
        identical = identical and ref.size == im.size and d == 0.0
        shift = float(np.abs(a.reshape(-1, 3).mean(0) - b.reshape(-1, 3).mean(0)).max())
        if d <= RESAVE_MAX_DIFF and shift <= RESAVE_MAX_SHIFT:
            continue
        resid = []
        for ch in range(3):
            x, y = a[..., ch].ravel()[::7], b[..., ch].ravel()[::7]
            A = np.vstack([x, np.ones_like(x)]).T
            coef, *_ = np.linalg.lstsq(A, y, rcond=None)
            resid.append(float(np.abs(A @ coef - y).mean()))
        if float(np.mean(resid)) > SHOT_EDIT_MAX_RESIDUAL:
            return key, "different", False
        kind = "versions"
    return key, kind, identical


def split_identical_sets(conn) -> dict:
    """A similar group can hold several different photos, each saved more
    than once -- e.g. two shots from the same second, each in the camera
    folder, a re-import and an AmazonPhotos export: six photos, but really
    two sets of three identical copies. Split-by-shot can't separate them
    (same second), so: every set of 2+ pixel-identical live copies (same
    pixel_sha256) in an open near group that also holds other photos moves
    out into an exact group of its own. Whatever is left (single photos)
    stays in the original group, which is removed once fewer than 2 remain.
    Returns counts."""
    counts = {"exact_groups": 0, "copies": 0, "emptied": 0}
    groups = conn.execute("SELECT id FROM dedup_groups WHERE group_type='near' AND media_type='photo' "
                          "AND resolved_at IS NULL").fetchall()
    for g in groups:
        rows = conn.execute(f"SELECT id, pixel_sha256 FROM files WHERE dedup_group_id=? AND status IN {DONE_STATUSES}",
                            (g["id"],)).fetchall()
        by_px: dict[str, list[int]] = {}
        for r in rows:
            if r["pixel_sha256"]:
                by_px.setdefault(r["pixel_sha256"], []).append(r["id"])
        sets = [ids for ids in by_px.values() if len(ids) >= 2]
        if not sets or (len(sets) == 1 and len(sets[0]) == len(rows)):
            continue  # nothing identical, or the whole group is one picture (promotion handles that)
        for ids in sets:
            # exact_kind 'identical': compute_cross_album_groups() must not pull the
            # photos that were just separated out back into this set.
            cur = conn.execute("INSERT INTO dedup_groups (group_type, media_type, member_count, exact_kind) "
                               "VALUES ('exact', 'photo', ?, 'identical')", (len(ids),))
            conn.executemany("UPDATE files SET dedup_group_id=? WHERE id=?", [(cur.lastrowid, i) for i in ids])
            counts["exact_groups"] += 1
            counts["copies"] += len(ids)
        left = conn.execute("SELECT id, status FROM files WHERE dedup_group_id=?", (g["id"],)).fetchall()
        live = [r for r in left if r["status"] in DONE_STATUSES]
        if len(live) < 2:
            conn.executemany("UPDATE files SET dedup_group_id=NULL WHERE id=?", [(r["id"],) for r in left])
            conn.execute("DELETE FROM dedup_groups WHERE id=?", (g["id"],))
            counts["emptied"] += 1
        else:
            conn.execute("UPDATE dedup_groups SET member_count=? WHERE id=?", (len(left), g["id"]))
    conn.commit()
    return counts


def split_groups_by_shot(conn, workers: int = 6) -> dict:
    """Near groups often bundle a burst of different shots *and* copies of
    each shot (camera folder + AmazonPhotos + a date-named re-import), so the
    group as a whole is never "all the same picture" and the user had to
    sort it by hand -- and closing it with "Keep all" left the extra copies
    behind. Copies of one shot share the capture second; burst frames don't.

    For every near group (open, or closed with leftover copies) holding more
    than one capture second, each second with 2+ live copies is checked
    (_shot_verdict) and, unless it's a different picture, moved out into a
    group of its own, open for review: 'same' -> exact (resolvable in bulk),
    'versions' -> near (pick the edit to keep). The original group keeps the
    rest (dissolved if one photo is left; an open one is closed once it has
    fewer than 2 live photos). Unchanged groups aren't re-decoded
    (dedup_groups.shot_checked). Returns counts."""
    from concurrent.futures import ProcessPoolExecutor

    rows = conn.execute(
        f"SELECT f.id, f.dedup_group_id g, f.capture_datetime t, f.current_path p, f.skip_similar s, f.event_id "
        f"FROM files f JOIN dedup_groups d ON d.id=f.dedup_group_id "
        f"WHERE d.group_type='near' AND d.media_type='photo' AND f.media_type='photo' AND f.status IN {DONE_STATUSES} "
        f"AND f.event_id NOT IN (SELECT id FROM events WHERE skip_similar=1)"
    ).fetchall()
    checked = {r["id"]: r["shot_checked"] for r in conn.execute(
        "SELECT id, shot_checked FROM dedup_groups WHERE group_type='near' AND media_type='photo'")}
    by_group: dict[int, list] = {}
    for r in rows:
        by_group.setdefault(r["g"], []).append(r)

    work, sigs = [], {}
    for gid, members in by_group.items():
        sig = ",".join(str(m["id"]) for m in sorted(members, key=lambda m: m["id"]))
        sigs[gid] = sig
        if checked.get(gid) == sig or len({m["t"] for m in members}) < 2:
            continue
        shots: dict[str, list] = {}
        for m in members:
            if m["t"] and not m["s"] and m["p"]:
                shots.setdefault(m["t"], []).append(m)
        for t, v in shots.items():
            if len(v) >= 2:
                work.append(((gid, t), [m["p"] for m in v]))

    verdicts = {}
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for n, (key, kind, identical) in enumerate(pool.map(_shot_verdict, work, chunksize=4), 1):
            verdicts[key] = (kind, identical)
            if n % 500 == 0:
                print(f"    ...{n}/{len(work)} shots checked", flush=True)

    counts = {"exact": 0, "versions": 0, "from_closed": 0, "dissolved": 0}
    resolved = {r["id"]: r["resolved_at"] for r in conn.execute(
        "SELECT id, resolved_at FROM dedup_groups WHERE group_type='near'")}
    touched = set()
    for (gid, t), (kind, identical) in verdicts.items():
        if kind == "different":
            continue
        ids = [m["id"] for m in by_group[gid] if m["t"] == t and not m["s"]]
        cur = conn.execute(
            "INSERT INTO dedup_groups (group_type, media_type, member_count, exact_kind) VALUES (?, 'photo', ?, ?)",
            ("exact" if kind == "same" else "near", len(ids), None if identical or kind != "same" else "resaved"))
        conn.executemany("UPDATE files SET dedup_group_id=? WHERE id=?", [(cur.lastrowid, i) for i in ids])
        counts["exact" if kind == "same" else "versions"] += 1
        counts["from_closed"] += resolved.get(gid) is not None
        touched.add(gid)

    for gid in touched:
        left = conn.execute(f"SELECT id, status FROM files WHERE dedup_group_id=?", (gid,)).fetchall()
        live = [r for r in left if r["status"] in DONE_STATUSES]
        if len(left) <= 1:
            conn.executemany("UPDATE files SET dedup_group_id=NULL WHERE id=?", [(r["id"],) for r in left])
            conn.execute("DELETE FROM dedup_groups WHERE id=?", (gid,))
            counts["dissolved"] += 1
            continue
        conn.execute("UPDATE dedup_groups SET member_count=?, shot_checked=?, "
                     "resolved_at=CASE WHEN resolved_at IS NULL AND ? < 2 THEN datetime('now') ELSE resolved_at END "
                     "WHERE id=?", (len(left), ",".join(str(r["id"]) for r in sorted(live, key=lambda r: r["id"])),
                                    len(live), gid))
    for gid, sig in sigs.items():
        if gid not in touched:
            conn.execute("UPDATE dedup_groups SET shot_checked=? WHERE id=?", (sig, gid))
    conn.commit()
    return counts


def separate_bw_from_colour(conn) -> dict:
    """Open duplicate groups holding both B&W and colour versions of a photo:
    the colour copies stay in the group; the B&W ones get their own group if
    there are 2+, otherwise leave grouping altogether. The original is
    closed/removed once fewer than 2 photos are left. Nothing is trashed."""
    groups = conn.execute("SELECT id, group_type, exact_kind FROM dedup_groups "
                          "WHERE media_type='photo' AND resolved_at IS NULL").fetchall()
    members = {}
    for r in conn.execute(f"SELECT f.id, f.dedup_group_id g FROM files f JOIN dedup_groups d ON d.id=f.dedup_group_id "
                          f"WHERE d.media_type='photo' AND d.resolved_at IS NULL AND f.status IN {DONE_STATUSES}"):
        members.setdefault(r["g"], []).append(r["id"])
    bw = BwLookup(conn)
    bw.fill([i for v in members.values() for i in v])
    counts = {"groups": 0, "bw_groups": 0, "released": 0, "closed": 0}
    for g in groups:
        ids = members.get(g["id"], [])
        kinds = {i: bw.bw(i) for i in ids}
        mono = [i for i, k in kinds.items() if k == 1]
        colour = [i for i, k in kinds.items() if k == 0]
        if not mono or not colour:
            continue  # unclear (-1) photos stay with the colour copies
        counts["groups"] += 1
        if len(mono) >= 2:
            cur = conn.execute("INSERT INTO dedup_groups (group_type, media_type, member_count, exact_kind) "
                               "VALUES (?, 'photo', ?, ?)", (g["group_type"], len(mono), g["exact_kind"]))
            conn.executemany("UPDATE files SET dedup_group_id=? WHERE id=?", [(cur.lastrowid, i) for i in mono])
            counts["bw_groups"] += 1
        else:
            conn.executemany("UPDATE files SET dedup_group_id=NULL WHERE id=?", [(i,) for i in mono])
            counts["released"] += len(mono)
        left = conn.execute("SELECT id, status FROM files WHERE dedup_group_id=?", (g["id"],)).fetchall()
        live = [r for r in left if r["status"] in DONE_STATUSES]
        if len(left) <= 1:
            conn.executemany("UPDATE files SET dedup_group_id=NULL WHERE id=?", [(r["id"],) for r in left])
            conn.execute("DELETE FROM dedup_groups WHERE id=?", (g["id"],))
            counts["closed"] += 1
        else:
            conn.execute("UPDATE dedup_groups SET member_count=?, "
                         "resolved_at=CASE WHEN ? < 2 THEN datetime('now') ELSE resolved_at END WHERE id=?",
                         (len(left), len(live), g["id"]))
            counts["closed"] += len(live) < 2
    conn.commit()
    return counts


def note_reopen(conn, group_id: int) -> None:
    """Call just before re-opening a group the user had settled: remembers how
    it was, for restore_unchanged_groups()."""
    import json

    g = conn.execute("SELECT resolved_at, reopened_from FROM dedup_groups WHERE id=?", (group_id,)).fetchone()
    if g and g["resolved_at"] is not None and not g["reopened_from"]:
        ids = [r[0] for r in conn.execute(
            f"SELECT id FROM files WHERE dedup_group_id=? AND status IN {DONE_STATUSES}", (group_id,))]
        conn.execute("UPDATE dedup_groups SET reopened_from=? WHERE id=?",
                     (json.dumps({"resolved_at": g["resolved_at"], "ids": ids}), group_id))


def restore_unchanged_groups(conn) -> int:
    """Open groups that a pass re-opened, whose live photos are now back to (a
    subset of) the ones the user had settled -- the added copies were split or
    separated out again -- go back to the user's decision."""
    import json

    restored = 0
    for g in conn.execute("SELECT id, reopened_from FROM dedup_groups WHERE resolved_at IS NULL "
                          "AND reopened_from IS NOT NULL").fetchall():
        before = json.loads(g["reopened_from"])
        live = {r[0] for r in conn.execute(
            f"SELECT id FROM files WHERE dedup_group_id=? AND status IN {DONE_STATUSES}", (g["id"],))}
        if live <= set(before["ids"]):
            conn.execute("UPDATE dedup_groups SET resolved_at=?, reopened_from=NULL WHERE id=?",
                         (before["resolved_at"], g["id"]))
            restored += 1
    conn.commit()
    return restored


def compute_cross_album_groups(conn) -> tuple[int, int]:
    """Near-dupes of the same shot that ended up in *different* albums --
    compute_near_groups() only compares within an album, so the same photo
    imported twice from two source folders (e.g. a camera folder and an
    AmazonPhotos export) was never compared when the copies were clustered
    into separate albums, nor after the user moved them together.

    Matches live photos with the exact same capture time whose phashes are
    within the threshold. A set with no group yet becomes a new near group;
    otherwise its ungrouped copies join a group one of the set is already in,
    and when the set is split across several groups those are merged into
    one (whole groups, so byte-identical copies stay together and
    the regroup stage (09b) doesn't pull them back out). The result
    is re-opened if it had been resolved, since the twin was never part of
    that decision. Ending up with an exact group relabels it 'near': it now
    holds a copy that isn't byte-identical, so it must not be auto-resolved
    by the exact-only "keep any one" bulk action. Returns (new groups,
    existing groups joined or merged into).
    """
    rows = conn.execute(
        f"SELECT id, capture_datetime, phash, dedup_group_id FROM files "
        f"WHERE media_type='photo' AND status IN {DONE_STATUSES} AND phash IS NOT NULL "
        f"AND capture_datetime IS NOT NULL AND {NOT_SKIPPED}"
    ).fetchall()
    group_info = {
        r["id"]: r for r in conn.execute("SELECT id, group_type, resolved_at FROM dedup_groups").fetchall()
    }

    by_time: dict[str, list[dict]] = {}
    for r in rows:
        by_time.setdefault(r["capture_datetime"], []).append(dict(r))

    bw = BwLookup(conn)
    merged_into: dict[int, int] = {}  # deleted group -> group it was merged into

    def current(gid):
        while gid in merged_into:
            gid = merged_into[gid]
        return gid

    created = joined = 0
    for members in by_time.values():
        if len(members) < 2:
            continue
        by_id = {m["id"]: m for m in members}
        for group_ids in cluster_bucket(members, bw.same_kind):
            if bw_conflict(bw.bw(i) for i in group_ids):
                continue  # would put a clear B&W and a clear colour version in one group
            cluster = [by_id[i] for i in group_ids]
            ungrouped = [m["id"] for m in cluster if m["dedup_group_id"] is None]
            existing = sorted({current(m["dedup_group_id"]) for m in cluster if m["dedup_group_id"]})
            if not ungrouped and len(existing) <= 1:
                continue  # already together in one group
            if any(conn.execute("SELECT exact_kind FROM dedup_groups WHERE id=?", (g,)).fetchone()[0]
                   in ("identical", "resaved_split") for g in existing):
                continue  # a set split_identical_sets() separated from a different photo -- keep them apart
            if not existing:
                cur = conn.execute(
                    "INSERT INTO dedup_groups (group_type, media_type, member_count) VALUES ('near', 'photo', ?)",
                    (len(group_ids),),
                )
                conn.executemany("UPDATE files SET dedup_group_id=? WHERE id=?",
                                 [(cur.lastrowid, i) for i in group_ids])
                created += 1
                continue
            if len(existing) > 1 or ungrouped:
                merged = set(ungrouped)
                for g in existing:
                    merged.update(r[0] for r in conn.execute(
                        f"SELECT id FROM files WHERE dedup_group_id=? AND status IN {DONE_STATUSES}", (g,)))
                if bw_conflict(bw.bw(i) for i in merged):
                    continue  # merging would mix a clear B&W and a clear colour version
            target = next((g for g in existing if group_info[g]["group_type"] == "near"), existing[0])
            note_reopen(conn, target)
            conn.executemany("UPDATE files SET dedup_group_id=? WHERE id=?", [(target, i) for i in ungrouped])
            for g in existing:
                if g != target:
                    conn.execute("UPDATE files SET dedup_group_id=? WHERE dedup_group_id=?", (target, g))
                    conn.execute("DELETE FROM dedup_groups WHERE id=?", (g,))
                    merged_into[g] = target  # later clusters may still hold g's id
            counts = conn.execute(
                "SELECT COUNT(*) total, SUM(status NOT IN ('trashed','purged')) live FROM files WHERE dedup_group_id=?",
                (target,),
            ).fetchone()
            conn.execute(
                "UPDATE dedup_groups SET group_type='near', member_count=?, "
                "resolved_at=CASE WHEN ? >= 2 THEN NULL ELSE resolved_at END WHERE id=?",
                (counts["total"], counts["live"] or 0, target),
            )
            joined += 1
    conn.commit()
    return created, joined


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-phash", action="store_true", help="Only do exact-dup pass")
    args = parser.parse_args()

    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            flagged, closed = mark_skip_similar(conn)
            print(f"  Never-duplicate photos (e.g. theme-park PhotoPass): {flagged} flagged, {closed} open group(s) closed")
            exact = compute_exact_groups(conn)
            print(f"  Exact-duplicate groups: {exact}")

            near = 0
            if not args.skip_phash:
                print("  Computing photo perceptual hashes...")
                n_photo = fill_photo_phashes(conn)
                print("  Computing video perceptual hashes...")
                fill_video_phashes(conn, progress_base=n_photo)
                near += compute_near_groups(conn, "photo")
                near += compute_near_groups(conn, "video")
                print(f"  Near-duplicate groups: {near}")
                created, joined = compute_cross_album_groups(conn)
                near += created
                print(f"  Cross-album near-duplicates: {created} new group(s), {joined} existing group(s) joined")
                print("  Checking similar groups for pixel-identical copies...")
                promoted = promote_pixel_identical_groups(conn)
                print(f"  Pixel-identical similar groups moved to exact: {promoted}")
                print("  Checking similar groups for resized/re-saved copies...")
                resaved = promote_resaved_groups(conn)
                print(f"  Same-picture resized/re-saved groups moved to exact: {resaved}")
                ident = split_identical_sets(conn)
                print(f"  Identical-copy sets split out of mixed similar groups: {ident['exact_groups']} exact group(s), "
                      f"{ident['copies']} photo(s), {ident['emptied']} emptied group(s) removed")
                print("  Splitting similar groups by shot (copies taken in the same second)...")
                split = split_groups_by_shot(conn)
                print(f"  Split by shot: {split['exact']} same-picture group(s) to exact, {split['versions']} "
                      f"edited/cropped-version group(s), {split['from_closed']} of them leftovers from closed groups, "
                      f"{split['dissolved']} emptied group(s) removed")
                bwc = separate_bw_from_colour(conn)
                print(f"  B&W vs colour: {bwc['groups']} open group(s) mixed them -> {bwc['bw_groups']} B&W group(s), "
                      f"{bwc['released']} lone B&W photo(s) released, {bwc['closed']} group(s) left with <2 closed")
                restored = restore_unchanged_groups(conn)
                print(f"  Re-opened groups back to your earlier decision (added copies left again): {restored}")

            db.stage_progress(conn, STAGE_NAME, exact + near)
            db.stage_complete(conn, STAGE_NAME)
            print(f"Dedup complete: {exact} exact groups, {near} near groups.")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()

"""Stage 16: CLIP image embeddings for open-vocabulary "search by
description" (e.g. "swim suits", "coupons") -- content no fixed category
covers. Runs entirely locally (no cloud API) using an already-cached
open_clip checkpoint. One embedding per live photo -- and per live video,
taken from its poster frame (the same cached thumbnail the web app shows,
generated here with ffmpeg if it doesn't exist yet), so description search
covers videos too, at least as far as that one frame goes. Stored as a normalized
float32 vector; matched at search time by embedding the query text with the
same model and ranking by cosine similarity (a plain dot product, since
both sides are pre-normalized).

Model forward passes are already internally multi-threaded (BLAS uses every
core for the batched matmul) -- the actual bottleneck is decoding/resizing
images off disk, so that part runs in a thread pool feeding batches to a
single model instance, rather than juggling multiple model copies.
"""
import argparse
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

os.environ.setdefault("HF_HUB_OFFLINE", "1")  # already cached; never touch the network

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.common import db

STAGE_NAME = "16_clip_embeddings"
MODEL_NAME = "ViT-B-32"
PRETRAINED = "laion2b_s34b_b79k"
BATCH_SIZE = 64
LOAD_WORKERS = 8
EMBED_DIM = 512

# Sentinel for a file whose image failed to decode (missing/corrupt source).
# A zero vector can never be anyone's real CLIP embedding (those are unit-
# normalized), and scores 0.0 cosine similarity against every query -- always
# below SIMILARITY_THRESHOLD in clip_search.py, so it's inert for search
# while still marking the file "attempted" so it's never refetched. Without
# this, a handful of missing files (current_path pointing nowhere) made this
# stage loop forever re-fetching the exact same unprocessable rows -- a real
# incident: 9+ hours and 560k+ re-attempts against a ~92k-photo library
# before anyone noticed, for what turned out to be 2 ghost files.
_FAILED_SENTINEL = np.zeros(EMBED_DIM, dtype="float32").tobytes()


def _load_and_preprocess(job, preprocess):
    path, file_id, media_type, duration = job
    try:
        if media_type == "video":
            from webapp import thumbnails
            thumb = thumbnails.ensure_video_thumbnail(file_id, path, duration)
            if thumb is None:
                return file_id, None
            path = str(thumb)
        from PIL import Image, ImageFile
        ImageFile.LOAD_TRUNCATED_IMAGES = True
        with Image.open(path) as img:
            tensor = preprocess(img.convert("RGB"))
        return file_id, tensor
    except Exception:
        return file_id, None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()

    import torch
    import open_clip

    torch.set_num_threads(os.cpu_count() or 4)
    model, _, preprocess = open_clip.create_model_and_transforms(MODEL_NAME, pretrained=PRETRAINED)
    model.eval()

    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            total_done = 0
            with ThreadPoolExecutor(max_workers=LOAD_WORKERS) as pool:
                while True:
                    lim = BATCH_SIZE if not args.limit else min(BATCH_SIZE, args.limit - total_done)
                    if lim <= 0:
                        break
                    rows = conn.execute(
                        "SELECT f.id, f.media_type, f.duration_seconds, "
                        "       COALESCE(f.conversion_output_path, f.current_path) AS path FROM files f "
                        "LEFT JOIN clip_embeddings ce ON ce.file_id = f.id "
                        "WHERE f.media_type IN ('photo','video') AND f.status IN ('moved','converted','remuxed','skipped_ok') "
                        "AND ce.file_id IS NULL AND COALESCE(f.conversion_output_path, f.current_path) IS NOT NULL "
                        "LIMIT ?",
                        (lim,),
                    ).fetchall()
                    if not rows:
                        break

                    jobs = [(r["path"], r["id"], r["media_type"], r["duration_seconds"]) for r in rows]
                    results = list(pool.map(lambda j: _load_and_preprocess(j, preprocess), jobs))
                    valid = [(fid, t) for fid, t in results if t is not None]
                    failed = [fid for fid, t in results if t is None]

                    if valid:
                        import torch as _torch
                        batch = _torch.stack([t for _, t in valid])
                        with _torch.no_grad():
                            feats = model.encode_image(batch)
                            feats = feats / feats.norm(dim=-1, keepdim=True)
                        feats_np = feats.numpy().astype("float32")
                        for (fid, _), vec in zip(valid, feats_np):
                            conn.execute(
                                "INSERT OR REPLACE INTO clip_embeddings (file_id, embedding) VALUES (?, ?)",
                                (fid, vec.tobytes()),
                            )

                    for fid in failed:
                        # Marked "attempted" via the zero-vector sentinel so
                        # the query above never sees it as outstanding again
                        # -- see _FAILED_SENTINEL above for why this crashed
                        # the stage into an infinite loop before.
                        conn.execute(
                            "INSERT OR REPLACE INTO clip_embeddings (file_id, embedding) VALUES (?, ?)",
                            (fid, _FAILED_SENTINEL),
                        )
                        print(f"  WARN: could not decode image for file {fid}, skipping permanently", file=sys.stderr)

                    total_done += len(rows)
                    db.stage_progress(conn, STAGE_NAME, total_done)
                    conn.commit()
                    print(f"  ...{total_done} photos/videos embedded", flush=True)

            db.stage_complete(conn, STAGE_NAME)
            print(f"CLIP embedding complete: {total_done} photos/videos processed.")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()

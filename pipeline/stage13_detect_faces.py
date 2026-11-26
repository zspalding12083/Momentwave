"""Stage 13: local face detection + recognition embeddings for photos that
have NO pre-existing embedded face tags (see stage12_import_face_tags.py --
this only runs on photos stage12 already confirmed have zero MWG/embedded
region data, so real, manually-verified names from old Picasa/Windows Photo
Gallery tagging are never second-guessed by the model).

Fully local: insightface's buffalo_l model pack (ONNX, CPU-only via
onnxruntime) -- no cloud APIs, matching the same on-device-only requirement
as the meme/text/medical classifier. The one-time model *weight*
download (~280MB, from insightface's own GitHub releases, done once and
cached under ~/.insightface) is the only network activity; every actual
photo never leaves the machine.

Detected faces start unnamed (person_name NULL) and uncategorized
(cluster_id NULL) -- stage14_cluster_faces.py groups them by embedding
similarity afterward so the review UI can label a whole cluster (one
person) at once instead of every single face individually.

CPU-bound and slow per-image (~1s single-threaded) -- parallelized across
a process pool, each worker loading its own model instance once and
reusing it for every photo it's assigned (loading the model per-image
would dominate runtime). Idempotent: a 'detected' marker row (person_name
NULL, ignored) is written even when zero faces are found, so a photo is
never re-sent through the model twice.

IMPORTANT lesson from a real incident: onnxruntime's default CPU execution
provider tries to use *all available cores* for its own internal
(intra-op) threading, per session -- with N worker *processes* each also
running their own multi-threaded session, that's N-times oversubscription
on top of the process-level parallelism. A first run with 12 workers and
no thread cap drove load average to ~566 and pushed the whole machine into
heavy swapping (8GB swap nearly full), which made throughput *worse* than
fewer workers would have, not better. The _init_worker() env vars below
(set before onnxruntime is ever imported in that process) and a modest
worker count fix this -- always keep both.
"""
import argparse
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.common import db

STAGE_NAME = "13_detect_faces"
DONE_STATUSES = ("moved", "converted", "remuxed", "skipped_ok")
WORKERS = 6
# A fresh process pool is created for every batch below (torn down at the
# end of each `with` block), which doubles as protection against any
# single worker's memory footprint growing over a long run.
BATCH_SIZE = 300
MIN_DET_SCORE = 0.5

_worker_app = None


def _init_worker():
    # Env vars alone (tried first) did NOT work -- onnxruntime's CPU EP uses
    # its own thread pool on this build, not an OpenMP one, so OMP_NUM_THREADS
    # etc. are silently ignored. Confirmed by measurement: each worker still
    # ran at 230-310% CPU after setting them. The only reliable fix is
    # forcing SessionOptions.intra_op/inter_op_num_threads=1 at the moment
    # each session is actually constructed -- insightface doesn't expose a
    # clean way to pass that through, so patch the constructor it ultimately
    # calls (PickableInferenceSession subclasses onnxruntime.InferenceSession
    # without overriding __init__, so patching the base class's __init__
    # here, before insightface is ever imported, catches every session it
    # creates regardless of the kwarg path).
    for var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
                "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
        os.environ[var] = "1"

    import onnxruntime as ort

    _original_init = ort.InferenceSession.__init__

    def _patched_init(self, path_or_bytes, sess_options=None, providers=None, **kwargs):
        if sess_options is None:
            sess_options = ort.SessionOptions()
        sess_options.intra_op_num_threads = 1
        sess_options.inter_op_num_threads = 1
        return _original_init(self, path_or_bytes, sess_options=sess_options, providers=providers, **kwargs)

    ort.InferenceSession.__init__ = _patched_init


def _get_app():
    global _worker_app
    if _worker_app is None:
        import onnxruntime as ort
        from insightface.app import FaceAnalysis

        ort.set_default_logger_severity(3)
        _worker_app = FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
        _worker_app.prepare(ctx_id=-1, det_size=(640, 640))
    return _worker_app


def _detect_one(file_id_path):
    import cv2
    file_id, path = file_id_path
    try:
        app = _get_app()
        img = cv2.imread(path)
        if img is None:
            return file_id, [], "could not decode image"
        h, w = img.shape[:2]
        faces = app.get(img)
        results = []
        for f in faces:
            if f.det_score < MIN_DET_SCORE:
                continue
            x1, y1, x2, y2 = f.bbox
            x1, y1 = max(0.0, float(x1)), max(0.0, float(y1))
            x2, y2 = min(float(w), float(x2)), min(float(h), float(y2))
            if x2 <= x1 or y2 <= y1:
                continue
            region = (x1 / w, y1 / h, (x2 - x1) / w, (y2 - y1) / h)
            results.append((region, f.embedding.astype("float32").tobytes()))
        return file_id, results, None
    except Exception as e:
        return file_id, [], str(e)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, default=WORKERS)
    args = parser.parse_args()

    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            total = 0
            total_faces = 0
            errors = 0
            while True:
                lim = BATCH_SIZE if not args.limit else min(BATCH_SIZE, args.limit - total)
                if lim <= 0:
                    break
                rows = conn.execute(
                    f"SELECT id, current_path FROM files "
                    f"WHERE media_type='photo' AND status IN {DONE_STATUSES} AND current_path IS NOT NULL "
                    f"AND id NOT IN (SELECT file_id FROM faces WHERE source='detected') "
                    f"AND id IN (SELECT file_id FROM faces WHERE source='embedded_metadata' AND person_name IS NULL) "
                    f"LIMIT ?",
                    (lim,),
                ).fetchall()
                if not rows:
                    break

                work = [(r["id"], r["current_path"]) for r in rows]
                with ProcessPoolExecutor(max_workers=args.workers, initializer=_init_worker) as pool:
                    for file_id, results, err in pool.map(_detect_one, work):
                        if err:
                            errors += 1
                        if results:
                            for (rx, ry, rw, rh), emb in results:
                                conn.execute(
                                    "INSERT INTO faces (file_id, source, region_x, region_y, region_w, region_h, "
                                    "embedding, ignored, written_back) VALUES (?, 'detected', ?, ?, ?, ?, ?, 0, 1)",
                                    (file_id, rx, ry, rw, rh, emb),
                                )
                                total_faces += 1
                        else:
                            conn.execute(
                                "INSERT INTO faces (file_id, source, region_x, region_y, region_w, region_h, "
                                "ignored, written_back) VALUES (?, 'detected', 0, 0, 0, 0, 1, 1)",
                                (file_id,),
                            )
                conn.commit()
                total += len(rows)
                db.stage_progress(conn, STAGE_NAME, total)
                print(f"  ...{total} photos scanned, {total_faces} faces detected, {errors} errors", flush=True)

            db.stage_complete(conn, STAGE_NAME)
            print(f"Face detection complete: {total} photos scanned, {total_faces} faces detected, "
                  f"{errors} errors.")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()

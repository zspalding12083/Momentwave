"""Stage 14: groups newly-detected (unnamed) faces by embedding similarity
so the review UI can label a whole cluster -- one real person, seen across
many photos -- in a single action, instead of naming every individual face.

Runs after stage13_detect_faces.py. Only ever touches 'detected' faces with
no cluster yet (person_name IS NULL, ignored=0, cluster_id IS NULL) --
embedded_metadata faces already arrive named and are never clustered.

Incremental greedy clustering, not full pairwise comparison: an O(n^2)
distance matrix across ~100k+ faces would need tens of gigabytes of memory
and isn't necessary here -- we're really looking for the same few dozen
family/friends recurring often, plus many one-off background people. Each
new face is compared only against existing cluster centroids (a running
mean embedding per cluster, updated incrementally); if its best match
exceeds SIMILARITY_THRESHOLD, it joins that cluster, otherwise it starts a
new one. This is O(n*k) where k (live cluster count) stays far smaller than
n, and is fully vectorized as one matrix-vector product per face.

Rerunning only clusters faces that arrived since the last run (cluster_id
IS NULL) -- existing clusters' centroids are rebuilt from their current
members first, so new faces still merge correctly into an established
person's cluster.

When a new face's best match is a cluster someone has already named, it's
tagged with that name automatically (and written back to the photo's own
metadata) instead of sitting unnamed next to already-identified photos of
the same person -- the entire point of naming someone once is that the
next photo of them doesn't need naming again.
"""
import sys
from collections import Counter
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.common import db
from webapp import faces_ops

STAGE_NAME = "14_cluster_faces"
SIMILARITY_THRESHOLD = 0.62  # cosine similarity; buffalo_l/ArcFace embeddings -- conservative to avoid merging different people


def _normalize(v: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(v)
    return v / n if n > 1e-8 else v


def main():
    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            # Rebuild centroids for existing clusters from their current members.
            existing = conn.execute(
                "SELECT cluster_id, embedding FROM faces "
                "WHERE source='detected' AND cluster_id IS NOT NULL AND embedding IS NOT NULL"
            ).fetchall()
            centroids: dict[int, tuple[np.ndarray, int]] = {}
            for row in existing:
                emb = _normalize(np.frombuffer(row["embedding"], dtype="float32"))
                if row["cluster_id"] in centroids:
                    mean, count = centroids[row["cluster_id"]]
                    mean = _normalize((mean * count + emb) / (count + 1))
                    centroids[row["cluster_id"]] = (mean, count + 1)
                else:
                    centroids[row["cluster_id"]] = (emb, 1)

            next_cluster_id = (max(centroids.keys()) + 1) if centroids else 1

            # Whatever name (if any) a cluster has already been given --
            # majority vote per cluster_id, in case a cluster ever ended up
            # with more than one name across its members (shouldn't happen
            # in normal use, but never let a rare mismatch throw here).
            named_rows = conn.execute(
                "SELECT cluster_id, person_name FROM faces "
                "WHERE source='detected' AND cluster_id IS NOT NULL AND person_name IS NOT NULL"
            ).fetchall()
            cluster_names: dict[int, str] = {}
            votes: dict[int, Counter] = {}
            for row in named_rows:
                votes.setdefault(row["cluster_id"], Counter())[row["person_name"]] += 1
            for cid, counter in votes.items():
                cluster_names[cid] = counter.most_common(1)[0][0]

            pending = conn.execute(
                "SELECT id, file_id, embedding FROM faces "
                "WHERE source='detected' AND person_name IS NULL AND ignored=0 "
                "AND cluster_id IS NULL AND embedding IS NOT NULL"
            ).fetchall()
            print(f"Clustering {len(pending)} new faces against {len(centroids)} existing clusters "
                  f"({len(cluster_names)} already named)...")

            new_clusters = 0
            merged = 0
            auto_named_files: set[int] = set()
            for i, row in enumerate(pending):
                emb = _normalize(np.frombuffer(row["embedding"], dtype="float32"))
                best_id, best_sim = None, -1.0
                for cid, (mean, _count) in centroids.items():
                    sim = float(np.dot(emb, mean))
                    if sim > best_sim:
                        best_id, best_sim = cid, sim

                if best_id is not None and best_sim >= SIMILARITY_THRESHOLD:
                    mean, count = centroids[best_id]
                    centroids[best_id] = (_normalize((mean * count + emb) / (count + 1)), count + 1)
                    existing_name = cluster_names.get(best_id)
                    if existing_name:
                        conn.execute(
                            "UPDATE faces SET cluster_id=?, person_name=?, written_back=0 WHERE id=?",
                            (best_id, existing_name, row["id"]),
                        )
                        auto_named_files.add(row["file_id"])
                    else:
                        conn.execute("UPDATE faces SET cluster_id=? WHERE id=?", (best_id, row["id"]))
                    merged += 1
                else:
                    cid = next_cluster_id
                    next_cluster_id += 1
                    centroids[cid] = (emb, 1)
                    conn.execute("UPDATE faces SET cluster_id=? WHERE id=?", (cid, row["id"]))
                    new_clusters += 1

                if (i + 1) % 2000 == 0:
                    conn.commit()
                    print(f"  ...{i + 1}/{len(pending)} faces clustered", flush=True)

            conn.commit()

            if auto_named_files:
                faces_ops.write_back_regions_bulk(conn, auto_named_files)
                conn.commit()

            db.stage_progress(conn, STAGE_NAME, len(pending))
            db.stage_complete(conn, STAGE_NAME)
            print(f"Clustering complete: {len(pending)} faces processed, "
                  f"{merged} merged into existing clusters ({len(auto_named_files)} photos auto-named "
                  f"from an already-identified person), {new_clusters} new clusters started.")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()

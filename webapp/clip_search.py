"""Open-vocabulary "search by description" (e.g. "swim suits", "coupons") --
content no fixed category covers. Matches the search text against the CLIP
image embeddings pipeline/stage16_clip_embeddings.py computes for every
live photo and every live video's poster frame, entirely locally (no cloud API).

The model is loaded lazily and cached at module scope -- most requests to
this app never touch it, so there's no reason to pay its ~3-4s load time on
every process start.
"""
import os

os.environ.setdefault("HF_HUB_OFFLINE", "1")

MODEL_NAME = "ViT-B-32"
PRETRAINED = "laion2b_s34b_b79k"
SIMILARITY_THRESHOLD = 0.20  # below this, CLIP's ranking is noise, not a real match
# A file whose image failed to decode gets a zero-vector sentinel in
# clip_embeddings (see stage16_clip_embeddings.py) instead of no row --
# that keeps the indexer from retrying it forever. Its dot product with
# any query is always 0.0, which is always < SIMILARITY_THRESHOLD, so it
# naturally never surfaces here; no special-casing needed.
MAX_CANDIDATES = 500

_model = None
_tokenizer = None


def _get_model():
    global _model, _tokenizer
    if _model is None:
        import torch
        import open_clip

        model, _, _ = open_clip.create_model_and_transforms(MODEL_NAME, pretrained=PRETRAINED)
        model.eval()
        _tokenizer = open_clip.get_tokenizer(MODEL_NAME)
        _model = model
    return _model, _tokenizer


def search(conn, query_text: str, candidate_ids=None):
    """Returns {file_id: similarity_score} for every stored embedding that
    scores above SIMILARITY_THRESHOLD against query_text, capped at
    MAX_CANDIDATES (highest-scoring first is implied by the caller sorting
    on the returned scores -- this just hands back the candidate set).

    candidate_ids limits scoring to those files. Callers pass the files that
    already match the search's other filters (people, place, live status...)
    so the cap applies *within* them -- capping across the whole library
    first meant e.g. "swim suits" + one person returned only whichever of their
    photos happened to land in the library-wide top 500, and embeddings of
    since-deleted/renumbered files used up slots too."""
    query_text = query_text.strip()
    if not query_text:
        return {}

    import numpy as np
    import torch

    model, tokenizer = _get_model()
    with torch.no_grad():
        text_feat = model.encode_text(tokenizer([query_text]))
        text_feat = text_feat / text_feat.norm(dim=-1, keepdim=True)
    text_vec = text_feat.numpy().astype("float32")[0]

    rows = conn.execute("SELECT file_id, embedding FROM clip_embeddings").fetchall()
    if candidate_ids is not None:
        rows = [r for r in rows if r["file_id"] in candidate_ids]
    if not rows:
        return {}

    file_ids = [r["file_id"] for r in rows]
    matrix = np.frombuffer(b"".join(r["embedding"] for r in rows), dtype="float32").reshape(len(rows), -1)
    scores = matrix @ text_vec

    order = np.argsort(-scores)
    result = {}
    for i in order[:MAX_CANDIDATES]:
        score = float(scores[i])
        if score < SIMILARITY_THRESHOLD:
            break
        result[file_ids[i]] = score
    return result

"""Stage 10: local, CPU-only content classification for the three review
categories (meme / text_only / medical), using zero-shot CLIP.
Nothing leaves the machine -- the model runs entirely on-device.

Multi-class softmax over ensembled prompt groups (the three categories plus a
"normal photo" absorber, so ambiguous photos don't get forced into one of the
three buckets). Long-running (hours over 145k photos), so it's batched and
checkpoints to the DB every batch -- fully resumable by querying for photos
with no existing classification row (category='meme' used as the sentinel
since all three categories are written together per image).
"""
import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.common import db

STAGE_NAME = "10_classify_content"
MODEL_NAME = "ViT-B-32"
PRETRAINED = "laion2b_s34b_b79k"
MODEL_VERSION = f"open_clip:{MODEL_NAME}:{PRETRAINED}"
BATCH_SIZE = 256

CATEGORY_PROMPTS = {
    "meme": [
        "a meme with bold text caption",
        "an internet meme image",
        "a funny image macro with text overlaid",
    ],
    "text_only": [
        "a photo of a screenshot or document",
        "an image that is mostly text",
        "a picture of a text message conversation",
    ],
    "medical": [
        "a close-up photo of skin with a scar or wound",
        "a medical photo of an injury on skin",
        "a close-up of a bruise or rash on skin",
        "a dental photo showing teeth",
    ],
}
NORMAL_PROMPTS = [
    "a normal photograph of people, places, or objects",
    "an everyday photo",
]

DONE_STATUSES = ("moved", "converted", "remuxed", "skipped_ok")


def load_model():
    import open_clip
    import torch

    model, _, preprocess = open_clip.create_model_and_transforms(MODEL_NAME, pretrained=PRETRAINED)
    tokenizer = open_clip.get_tokenizer(MODEL_NAME)
    model.eval()
    torch.set_grad_enabled(False)
    return model, preprocess, tokenizer


def build_text_embeddings(model, tokenizer):
    import torch
    import torch.nn.functional as F

    categories = list(CATEGORY_PROMPTS.keys()) + ["normal"]
    prompt_groups = list(CATEGORY_PROMPTS.values()) + [NORMAL_PROMPTS]

    group_embeds = []
    for prompts in prompt_groups:
        tokens = tokenizer(prompts)
        with torch.no_grad():
            embeds = model.encode_text(tokens)
            embeds = F.normalize(embeds, dim=-1)
            group_embeds.append(embeds.mean(dim=0))
    text_matrix = torch.stack(group_embeds)  # (5, dim)
    text_matrix = F.normalize(text_matrix, dim=-1)
    return categories, text_matrix


def classify_batch(model, preprocess, categories, text_matrix, rows) -> list[tuple[int, dict]]:
    import torch
    import torch.nn.functional as F
    from PIL import Image, ImageFile

    ImageFile.LOAD_TRUNCATED_IMAGES = True  # see webapp/photo_edit.py for why

    images = []
    valid_rows = []
    failed = []  # (file_id, error_message) -- unopenable/corrupt files, never retried again
    for r in rows:
        try:
            with Image.open(r["current_path"]) as img:
                images.append(preprocess(img.convert("RGB")))
            valid_rows.append(r)
        except Exception as e:
            print(f"    WARN: could not open {r['current_path']}: {e}", file=sys.stderr)
            failed.append((r["id"], str(e)))

    if not images:
        return [], failed

    batch = torch.stack(images)
    with torch.no_grad():
        image_embeds = model.encode_image(batch)
        image_embeds = F.normalize(image_embeds, dim=-1)
        logits = 100.0 * image_embeds @ text_matrix.T
        probs = F.softmax(logits, dim=-1)

    results = []
    for r, prob_row in zip(valid_rows, probs):
        scores = {cat: float(prob_row[i]) for i, cat in enumerate(categories)}
        results.append((r["id"], scores))
    return results, failed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()

    print("Loading CLIP model (CPU)...")
    model, preprocess, tokenizer = load_model()
    categories, text_matrix = build_text_embeddings(model, tokenizer)
    print(f"Model ready: {MODEL_VERSION}")

    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            total = 0
            start_time = time.time()
            skipped = set()  # moved/missing mid-run: retried on the next run, not marked as errors
            while True:
                lim = BATCH_SIZE if not args.limit else min(BATCH_SIZE, args.limit - total)
                if lim <= 0:
                    break
                rows = conn.execute(
                    f"SELECT f.id, f.current_path FROM files f "
                    f"WHERE f.media_type='photo' AND f.status IN {DONE_STATUSES} "
                    f"AND f.current_path IS NOT NULL "
                    f"AND f.id NOT IN (SELECT file_id FROM classifications WHERE category='meme') "
                    + (f"AND f.id NOT IN ({','.join(str(i) for i in skipped)}) " if skipped else "")
                    + "LIMIT ?",
                    (lim,),
                ).fetchall()
                if not rows:
                    break

                results, failed = classify_batch(model, preprocess, categories, text_matrix, rows)
                for file_id, scores in results:
                    for cat in CATEGORY_PROMPTS:
                        conn.execute(
                            "INSERT OR REPLACE INTO classifications (file_id, category, score, model_version) "
                            "VALUES (?, ?, ?, ?)",
                            (file_id, cat, scores[cat], MODEL_VERSION),
                        )
                opened_path = {r["id"]: r["current_path"] for r in rows}
                for file_id, err in failed:
                    # A photo can be trashed, renumbered or moved to another album while
                    # this stage runs (bulk resolve, stage 11, the web app) -- that's not
                    # a broken file. Only mark it an error when it's still live, still at
                    # the same path, and still can't be opened (corrupt, or really gone).
                    now = conn.execute("SELECT status, current_path FROM files WHERE id=?", (file_id,)).fetchone()
                    if not now or now["status"] not in DONE_STATUSES:
                        continue  # trashed/purged meanwhile -- leave its status alone
                    if now["current_path"] != opened_path[file_id] or not os.path.exists(now["current_path"] or ""):
                        if now["current_path"] == opened_path[file_id]:
                            time.sleep(2)  # a rename in flight: give it a moment
                        if os.path.exists(now["current_path"] or "") or now["current_path"] != opened_path[file_id]:
                            skipped.add(file_id)  # moved: classified next run at its new path
                            continue
                    # Mark unopenable/corrupt files as errors so they permanently leave
                    # the "unclassified" pool instead of being retried every batch forever.
                    conn.execute(
                        "UPDATE files SET status='error', error_message=? WHERE id=?",
                        (f"classify: could not open ({err})", file_id),
                    )
                conn.commit()

                total += len(rows)
                elapsed = time.time() - start_time
                rate = total / elapsed if elapsed > 0 else 0
                db.stage_progress(conn, STAGE_NAME, total)
                print(f"  ...{total} photos classified ({rate:.1f}/sec)", flush=True)

            db.stage_complete(conn, STAGE_NAME)
            print(f"Classification complete: {total} photos classified.")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()

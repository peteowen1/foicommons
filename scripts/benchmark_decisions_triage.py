# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "google-genai",
#   "pypdfium2",
#   "pillow",
# ]
# ///
"""Benchmark gemini-decision-1 calibrated page triage against Haiku 5.5 ground truth
on C:\\dev\\foicommons\\data\\extract\\vision\\scanned_wayback\\ (6,886-page universe).

Uses page_features.csv (all 6,886 pages) + triage.json (629 positive stats/chart pages
and 63 full-size borderline negatives) to draw a stratified sample of 80 positives
(stats/chart) and 80 true negatives (pages rejected by Haiku triage from the full
6,886-page universe). Pre-renders PDF pages sequentially on the main thread (PDFium is
not thread-safe), then queries gemini-decision-1 concurrently and reports ROC-AUC,
threshold sweep, token usage, and projected cost for all 171,891 scanned archive pages.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import io
import json
import random
import time
from collections import Counter
from pathlib import Path

import pypdfium2 as pdfium
from google import genai

BASE = Path(r"C:\dev\foicommons\data\extract\vision\scanned_wayback")
TRIAGE_PATH = BASE / "triage.json"
PAGE_FEATURES_PATH = BASE / "page_features.csv"
CACHE_PATH = BASE / "decisions_benchmark_universe.json"


def norm_key(file_path: str, page: int) -> tuple[str, int]:
    return (file_path.replace("\\", "/").lower(), int(page))


def render_page_jpeg(pdf_path: str, page_1based: int, dpi: int = 100) -> bytes:
    doc = pdfium.PdfDocument(pdf_path)
    try:
        n_pages = len(doc)
        if page_1based < 1 or page_1based > n_pages:
            raise IndexError(f"page {page_1based} out of range (1..{n_pages})")
        page = doc[page_1based - 1]
        bmp = page.render(scale=dpi / 72.0)
        pil_img = bmp.to_pil().convert("RGB")
        pil_img.thumbnail((1024, 1024))
        buf = io.BytesIO()
        pil_img.save(buf, format="JPEG", quality=75)
        return buf.getvalue()
    finally:
        doc.close()


def score_image(item: dict, img_bytes: bytes) -> dict:
    client = genai.Client(http_options={"api_version": "v1beta"})
    res = client.decisions.create(
        model="gemini-decision-1",
        input=[{"type": "image", "data": img_bytes, "mime_type": "image/jpeg"}],
        questions={
            "page_kind": {
                "type": "choice",
                "instructions": (
                    "Classify this scanned Australian government FOI document page for statistical data extraction."
                ),
                "criteria": {
                    "stats": "Contains a quantitative data table (multiple rows/columns of statistics, counts, dollars, rates, percentages, or breakdowns) worth transcribing into a dataset.",
                    "chart": "Contains a quantitative chart/graph (bar, line, pie, scatter) with plotted statistical data or data labels, without a full numeric table.",
                    "none": "Prose letter, email, FOI decision notice, cover page, schedule/index of documents, redaction stamp, blank page, or purely narrative text without a statistical table or chart.",
                },
            }
        },
    )
    ans = res.answers["page_kind"]
    probs = dict(ans.probabilities or {})
    usage = res.usage.model_dump(exclude_none=True) if getattr(res, "usage", None) else {}
    return {
        "doc": item.get("doc", ""),
        "file": item["file"],
        "page": int(item["page"]),
        "truth_kind": item["kind"],
        "pred_choice": ans.choice,
        "p_stats": float(probs.get("stats", 0.0)),
        "p_chart": float(probs.get("chart", 0.0)),
        "p_none": float(probs.get("none", 0.0)),
        "p_pos": float(probs.get("stats", 0.0) + probs.get("chart", 0.0)),
        "confidence": float(ans.confidence),
        "input_tokens": int(usage.get("total_input_tokens", 0)),
        "output_tokens": int(usage.get("total_output_tokens", 0)),
    }


def roc_auc(labels: list[int], scores: list[float]) -> float:
    pairs = sorted(zip(scores, labels), key=lambda x: x[0])
    n_pos = sum(labels)
    n_neg = len(labels) - n_pos
    if n_pos == 0 or n_neg == 0:
        return float("nan")
    rank_sum = 0.0
    i = 0
    while i < len(pairs):
        j = i
        while j < len(pairs) and pairs[j][0] == pairs[i][0]:
            j += 1
        avg_rank = (i + 1 + j) / 2.0
        pos_in_tie = sum(pairs[k][1] for k in range(i, j))
        rank_sum += pos_in_tie * avg_rank
        i = j
    return (rank_sum - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n-pos", type=int, default=80)
    ap.add_argument("--n-neg", type=int, default=80)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--dpi", type=int, default=100)
    args = ap.parse_args()

    triage_rows = json.loads(TRIAGE_PATH.read_text(encoding="utf-8"))
    triage_map = {norm_key(r["file"], r["page"]): r for r in triage_rows}
    print("triage.json total:", len(triage_rows), "counts:", Counter(r["kind"] for r in triage_rows))

    with PAGE_FEATURES_PATH.open("r", encoding="utf-8") as fh:
        all_pages = list(csv.DictReader(fh))
    print(f"page_features.csv universe: {len(all_pages)} pages")

    pos_pool = [
        {"file": r["file"], "page": int(r["page"]), "kind": r["kind"], "doc": r.get("doc", "")}
        for r in triage_rows
        if r["kind"] in ("stats", "chart") and Path(r["file"]).exists()
    ]
    neg_pool = []
    for row in all_pages:
        k = norm_key(row["file"], int(row["page"]))
        tr = triage_map.get(k)
        if tr is not None and tr["kind"] in ("stats", "chart", "maybe"):
            continue
        if Path(row["file"]).exists():
            neg_pool.append(
                {
                    "file": row["file"],
                    "page": int(row["page"]),
                    "kind": "none",
                    "doc": tr.get("doc", "") if tr else "",
                }
            )
    print(f"Eligible universe: {len(pos_pool)} positives, {len(neg_pool)} negatives")

    rng = random.Random(args.seed)
    sample = rng.sample(pos_pool, min(args.n_pos, len(pos_pool))) + rng.sample(
        neg_pool, min(args.n_neg, len(neg_pool))
    )
    rng.shuffle(sample)

    # Load cache (also seed from previous partial cache if present)
    cache: dict[tuple[str, int], dict] = {}
    for cp in (BASE / "decisions_benchmark_200.json", CACHE_PATH):
        if cp.exists():
            for r in json.loads(cp.read_text(encoding="utf-8")):
                cache[norm_key(r["file"], r["page"])] = r

    todo = [s for s in sample if norm_key(s["file"], s["page"]) not in cache]
    print(f"Benchmark sample: {len(sample)} pages ({len(todo)} to call, {len(sample) - len(todo)} cached)")

    t0 = time.time()
    render_errors = []
    rendered: list[tuple[dict, bytes]] = []
    # PDFium is NOT thread-safe: render sequentially on main thread first
    for item in todo:
        try:
            img = render_page_jpeg(item["file"], int(item["page"]), dpi=args.dpi)
            rendered.append((item, img))
        except Exception as exc:
            render_errors.append((item["file"], item["page"], repr(exc)))
    t_render = time.time() - t0
    print(f"Rendered {len(rendered)}/{len(todo)} pages sequentially in {t_render:.1f}s (render_errors: {len(render_errors)})")

    api_errors = []
    t1 = time.time()
    if rendered:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
            futs = {ex.submit(score_image, item, img): item for item, img in rendered}
            for fut in concurrent.futures.as_completed(futs):
                item = futs[fut]
                try:
                    res = fut.result()
                    cache[norm_key(res["file"], res["page"])] = res
                except Exception as exc:
                    api_errors.append((item["file"], item["page"], repr(exc)))
        CACHE_PATH.write_text(json.dumps(list(cache.values()), indent=2), encoding="utf-8")

    t_api = time.time() - t1
    results = [cache[norm_key(s["file"], s["page"])] for s in sample if norm_key(s["file"], s["page"]) in cache]
    print(f"Scored {len(results)}/{len(sample)} pages (API {t_api:.1f}s, api_errors: {len(api_errors)})")
    if render_errors:
        print("Sample render errors:", render_errors[:3])
    if api_errors:
        print("Sample API errors:", api_errors[:3])

    labels = [1 if r["truth_kind"] in ("stats", "chart") else 0 for r in results]
    scores = [r["p_pos"] for r in results]
    auc = roc_auc(labels, scores)
    avg_in = sum(r["input_tokens"] for r in results) / max(1, len(results))
    tot_out = sum(r["output_tokens"] for r in results)
    proj_cost = (171_891 * avg_in / 1_000_000) * 0.10

    print(f"\nROC-AUC (stats+chart vs universe none): {auc:.4f} (n_pos={sum(labels)}, n_neg={len(labels)-sum(labels)})")
    print(f"Avg input tokens/page: {avg_in:.1f} | Total output tokens: {tot_out}")
    print(f"Projected cost for all 171,891 scanned archive pages @ $0.10/1M: ${proj_cost:.2f}")

    # Estimate archive-wide kept_rate using actual positive prevalence (~629/6886 = 9.13%)
    prev = len(pos_pool) / max(1, len(pos_pool) + len(neg_pool))
    print(f"\nThreshold sweep (on P(stats) + P(chart); archive prevalence={prev:.1%}):")
    print("  thresh | recall | fpr    | sample_prec | est_archive_kept | FP | FN")
    n_pos_s = max(1, sum(labels))
    n_neg_s = max(1, len(labels) - sum(labels))
    for thr in (0.02, 0.05, 0.10, 0.20, 0.35, 0.50, 0.70):
        tp = sum(1 for y, s in zip(labels, scores) if y == 1 and s >= thr)
        fp = sum(1 for y, s in zip(labels, scores) if y == 0 and s >= thr)
        fn = sum(1 for y, s in zip(labels, scores) if y == 1 and s < thr)
        rec = tp / n_pos_s
        fpr = fp / n_neg_s
        prec = tp / max(1, tp + fp)
        est_kept = prev * rec + (1 - prev) * fpr
        print(f"  {thr:6.2f} | {rec:6.1%} | {fpr:6.1%} | {prec:11.1%} | {est_kept:16.1%} | {fp:2d} | {fn:2d}")

    fns = [r for r in results if r["truth_kind"] in ("stats", "chart") and r["p_pos"] < 0.10]
    if fns:
        print(f"\nFalse negatives at thr=0.10 ({len(fns)}):")
        for r in fns[:8]:
            print(f"  {r['doc']} p{r['page']} truth={r['truth_kind']} p_pos={r['p_pos']:.3f} ({Path(r['file']).name})")


if __name__ == "__main__":
    main()

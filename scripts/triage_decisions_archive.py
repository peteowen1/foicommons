# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "google-genai",
#   "pypdfium2",
#   "pillow",
# ]
# ///
"""Resumable full-archive scanned-PDF triage using gemini-decision-1.

Benchmarked at 0.9983 ROC-AUC (100.0% recall, 0 FN at thr=0.50, cutting ~84% of
non-statistical pages at ~$0.13 / 1,000 pages) in scripts/benchmark_decisions_triage.py.

Design invariants:
- PDFium is NOT thread-safe: every page is rendered sequentially on the main thread
  in bounded batches, then sent concurrently to gemini-decision-1.
- Every scored page is flushed immediately to an append-only JSONL checkpoint
  (`scores.jsonl`) so crashes or Ctrl-C lose zero work or API spend.
- Hard `--max-cost-usd` budget cap halts cleanly before exceeding budget.
- Exports `triage_decisions.json` (all pages with P(stats)+P(chart) >= threshold)
  and `to_transcribe_decisions.json` (stats pages ready for vision extraction).

Examples:
  # Dry run across all surveyed scanned PDFs (counts pages & projected cost)
  python scripts/triage_decisions_archive.py --dry-run

  # Score one agency with a $2 cap
  python scripts/triage_decisions_archive.py --source dss --max-cost-usd 2.0

  # Resume full archive triage (default $25 cap, 16 concurrent API workers)
  python scripts/triage_decisions_archive.py --workers 16 --max-cost-usd 25.0

  # Re-export filtered lists at a stricter/looser threshold without API calls
  python scripts/triage_decisions_archive.py --export-only --threshold 0.35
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
from typing import Iterable

DEFAULT_ROOT = Path(r"C:\dev\foicommons")
DEFAULT_SURVEYS = [
    DEFAULT_ROOT / "data" / "survey" / "survey_agencies.csv",
    DEFAULT_ROOT / "data" / "survey" / "survey_docs.csv",
    DEFAULT_ROOT / "data" / "survey" / "survey_dss_wayback.csv",
]
DEFAULT_OUT_DIR = DEFAULT_ROOT / "data" / "extract" / "vision" / "decisions_triage"

# Calibrated from 160-page benchmark: ~1,289 input tokens/page, 0 output tokens, $0.10 / 1M input tokens
PRICE_PER_MILLION_INPUT_USD = 0.10
EST_TOKENS_PER_PAGE = 1289.0

DECISION_QUESTIONS = {
    "page_kind": {
        "type": "choice",
        "instructions": (
            "Classify this scanned Australian government FOI document page for statistical data extraction."
        ),
        "criteria": {
            "stats": (
                "Contains a quantitative data table (multiple rows/columns of statistics, "
                "counts, dollars, rates, percentages, or breakdowns) worth transcribing into a dataset."
            ),
            "chart": (
                "Contains a quantitative chart/graph (bar, line, pie, scatter) with plotted "
                "statistical data or data labels, without a full numeric table."
            ),
            "none": (
                "Prose letter, email, FOI decision notice, cover page, schedule/index of documents, "
                "redaction stamp, blank page, or purely narrative text without a statistical table or chart."
            ),
        },
    }
}


def norm_path(p: str) -> str:
    return p.replace("\\", "/").strip().lower()


def norm_key(file_path: str, page: int) -> tuple[str, int]:
    return (norm_path(file_path), int(page))


def load_survey_docs(
    survey_paths: Iterable[Path],
    *,
    sources: set[str] | None = None,
    include_mixed: bool = False,
    check_exists: bool = True,
) -> list[dict]:
    """Load deduplicated scanned PDF documents from survey CSVs."""
    seen: set[str] = set()
    docs: list[dict] = []
    for sp in survey_paths:
        if not sp.exists():
            continue
        with sp.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            for row in csv.DictReader(fh):
                ext = (row.get("ext") or "").lower().strip()
                if ext and ext != ".pdf":
                    continue
                if str(row.get("missing") or "0").strip() == "1":
                    continue
                src = (row.get("source") or "").strip().lower()
                if sources and src not in sources:
                    continue
                cls = (row.get("class") or "").strip().lower()
                try:
                    n_pages = int(float(row.get("pages") or 0))
                except ValueError:
                    n_pages = 0
                try:
                    n_scanned = int(float(row.get("scanned") or 0))
                except ValueError:
                    n_scanned = 0
                if n_pages <= 0:
                    continue
                is_scanned_doc = cls == "pdf: scanned/image only"
                if not is_scanned_doc:
                    if not (include_mixed and n_scanned > 0):
                        continue
                fp = (row.get("file") or "").strip()
                if not fp:
                    continue
                k = norm_path(fp)
                if k in seen:
                    continue
                if check_exists and not Path(fp).exists():
                    continue
                seen.add(k)
                docs.append(
                    {
                        "file": fp,
                        "source": src or "unknown",
                        "reference": (row.get("reference") or "").strip(),
                        "title": (row.get("title") or "").strip(),
                        "pages": n_pages,
                        "scanned": n_scanned,
                        "class": cls,
                    }
                )
    docs.sort(key=lambda d: (d["source"], norm_path(d["file"])))
    return docs


def load_checkpoint(jsonl_path: Path) -> dict[tuple[str, int], dict]:
    """Load previously scored pages from append-only JSONL checkpoint."""
    done: dict[tuple[str, int], dict] = {}
    if not jsonl_path.exists():
        return done
    with jsonl_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "file" in rec and "page" in rec:
                done[norm_key(rec["file"], rec["page"])] = rec
    return done


def estimate_cost_usd(total_input_tokens: int) -> float:
    return (total_input_tokens / 1_000_000.0) * PRICE_PER_MILLION_INPUT_USD


def render_doc_pages(
    doc_info: dict,
    pages_1based: list[int],
    *,
    dpi: int = 100,
    max_dim: int = 1024,
    jpeg_quality: int = 75,
) -> tuple[list[tuple[dict, bytes]], list[tuple[str, int, str]]]:
    """Open one PDF once on the main thread and render requested 1-based pages."""
    import pypdfium2 as pdfium

    rendered: list[tuple[dict, bytes]] = []
    errors: list[tuple[str, int, str]] = []
    fp = doc_info["file"]
    try:
        pdf = pdfium.PdfDocument(fp)
    except Exception as exc:
        for pg in pages_1based:
            errors.append((fp, pg, repr(exc)))
        return rendered, errors

    try:
        n_actual = len(pdf)
        for pg in pages_1based:
            if pg < 1 or pg > n_actual:
                continue
            try:
                page = pdf[pg - 1]
                bmp = page.render(scale=dpi / 72.0)
                pil_img = bmp.to_pil().convert("RGB")
                pil_img.thumbnail((max_dim, max_dim))
                buf = io.BytesIO()
                pil_img.save(buf, format="JPEG", quality=jpeg_quality)
                rendered.append(
                    (
                        {
                            "file": fp,
                            "source": doc_info["source"],
                            "reference": doc_info["reference"],
                            "title": doc_info["title"],
                            "page": int(pg),
                        },
                        buf.getvalue(),
                    )
                )
            except Exception as exc:
                errors.append((fp, pg, repr(exc)))
    finally:
        pdf.close()
    return rendered, errors


def score_image(
    item: dict,
    img_bytes: bytes,
    *,
    model: str = "gemini-decision-1",
    max_retries: int = 4,
) -> dict:
    """Call gemini-decision-1 on one JPEG page with bounded exponential backoff."""
    from google import genai

    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            client = genai.Client(http_options={"api_version": "v1beta"})
            res = client.decisions.create(
                model=model,
                input=[{"type": "image", "data": img_bytes, "mime_type": "image/jpeg"}],
                questions=DECISION_QUESTIONS,
            )
            ans = res.answers["page_kind"]
            probs = dict(ans.probabilities or {})
            usage = res.usage.model_dump(exclude_none=True) if getattr(res, "usage", None) else {}
            p_stats = float(probs.get("stats", 0.0))
            p_chart = float(probs.get("chart", 0.0))
            p_none = float(probs.get("none", 0.0))
            return {
                "file": item["file"],
                "source": item.get("source", ""),
                "reference": item.get("reference", ""),
                "title": item.get("title", ""),
                "page": int(item["page"]),
                "pred_choice": ans.choice,
                "p_stats": round(p_stats, 6),
                "p_chart": round(p_chart, 6),
                "p_none": round(p_none, 6),
                "p_pos": round(p_stats + p_chart, 6),
                "confidence": round(float(ans.confidence), 6),
                "input_tokens": int(usage.get("total_input_tokens", 0)),
                "output_tokens": int(usage.get("total_output_tokens", 0)),
                "scored_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < max_retries:
                time.sleep((2.0 ** attempt) + random.uniform(0.1, 0.6))
    raise RuntimeError(f"API failed after {max_retries} attempts: {last_exc!r}")


def export_triage_outputs(
    scored: dict[tuple[str, int], dict],
    out_dir: Path,
    *,
    threshold: float = 0.50,
) -> dict:
    """Write triage_decisions.json, to_transcribe_decisions.json, and summary.json."""
    out_dir.mkdir(parents=True, exist_ok=True)
    records = sorted(scored.values(), key=lambda r: (r.get("source", ""), norm_path(r["file"]), int(r["page"])))

    positives = []
    to_transcribe = []
    by_source: dict[str, dict[str, int]] = {}
    total_in = 0
    total_out = 0

    for r in records:
        src = r.get("source") or "unknown"
        st = by_source.setdefault(src, {"scored": 0, "stats": 0, "chart": 0, "none": 0})
        st["scored"] += 1
        total_in += int(r.get("input_tokens") or 0)
        total_out += int(r.get("output_tokens") or 0)
        p_pos = float(r.get("p_pos") or 0.0)
        if p_pos >= threshold:
            kind = "stats" if float(r.get("p_stats") or 0.0) >= float(r.get("p_chart") or 0.0) else "chart"
            st[kind] += 1
            entry = {
                "file": r["file"],
                "source": src,
                "reference": r.get("reference", ""),
                "title": r.get("title", ""),
                "page": int(r["page"]),
                "kind": kind,
                "p_pos": r["p_pos"],
                "p_stats": r["p_stats"],
                "p_chart": r["p_chart"],
            }
            positives.append(entry)
            if kind == "stats":
                to_transcribe.append(entry)
        else:
            st["none"] += 1

    (out_dir / "triage_decisions.json").write_text(json.dumps(positives, indent=1), encoding="utf-8")
    (out_dir / "to_transcribe_decisions.json").write_text(json.dumps(to_transcribe, indent=1), encoding="utf-8")

    summary = {
        "threshold": threshold,
        "pages_scored": len(records),
        "pages_positive": len(positives),
        "pages_stats": len(to_transcribe),
        "pages_chart": len(positives) - len(to_transcribe),
        "kept_rate": round(len(positives) / max(1, len(records)), 4),
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "actual_cost_usd": round(estimate_cost_usd(total_in), 4),
        "by_source": by_source,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Resumable gemini-decision-1 scanned FOI archive triage")
    ap.add_argument("--survey", type=Path, action="append", help="Survey CSV path (repeatable; defaults to all 3)")
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    ap.add_argument("--source", action="append", help="Filter to specific agency source(s), repeatable")
    ap.add_argument("--include-mixed", action="store_true", help="Include mixed PDFs with scanned>0 (not only scanned-only)")
    ap.add_argument("--threshold", type=float, default=0.50, help="P(stats)+P(chart) keep threshold (default 0.50)")
    ap.add_argument("--workers", type=int, default=16, help="Concurrent API workers (default 16)")
    ap.add_argument("--batch-size", type=int, default=64, help="Pages rendered per batch before API dispatch")
    ap.add_argument("--dpi", type=int, default=100, help="PDFium render DPI (default 100)")
    ap.add_argument("--limit", type=int, default=0, help="Max NEW pages to score in this run (0 = unlimited)")
    ap.add_argument("--max-cost-usd", type=float, default=25.0, help="Hard USD cap across checkpoint + this run")
    ap.add_argument("--dry-run", action="store_true", help="Count eligible docs/pages and projected cost without calling API")
    ap.add_argument("--export-only", action="store_true", help="Re-export filtered JSONs from checkpoint without calling API")
    args = ap.parse_args(argv)

    surveys = args.survey if args.survey else DEFAULT_SURVEYS
    sources = {s.strip().lower() for s in args.source} if args.source else None
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    ckpt_path = out_dir / "scores.jsonl"
    err_path = out_dir / "errors.jsonl"

    scored = load_checkpoint(ckpt_path)
    if args.export_only:
        summary = export_triage_outputs(scored, out_dir, threshold=args.threshold)
        print(json.dumps(summary, indent=2))
        return 0

    docs = load_survey_docs(surveys, sources=sources, include_mixed=args.include_mixed, check_exists=True)
    total_pages = sum(d["pages"] for d in docs)
    todo_by_doc: list[tuple[dict, list[int]]] = []
    todo_pages = 0
    for d in docs:
        missing = [pg for pg in range(1, d["pages"] + 1) if norm_key(d["file"], pg) not in scored]
        if missing:
            todo_by_doc.append((d, missing))
            todo_pages += len(missing)

    spent_tokens = sum(int(r.get("input_tokens") or 0) for r in scored.values())
    spent_usd = estimate_cost_usd(spent_tokens)
    planned_pages = min(todo_pages, args.limit) if args.limit > 0 else todo_pages
    proj_add_usd = (planned_pages * EST_TOKENS_PER_PAGE / 1_000_000.0) * PRICE_PER_MILLION_INPUT_USD
    src_counts = Counter()
    for d, pgs in todo_by_doc:
        src_counts[d["source"]] += len(pgs)

    print(f"Eligible scanned docs: {len(docs):,} ({total_pages:,} total pages)")
    print(f"Already checkpointed:  {len(scored):,} pages (${spent_usd:.4f} spent)")
    print(f"Remaining unscored:    {todo_pages:,} pages (planned this run: {planned_pages:,}, est +${proj_add_usd:.2f})")
    print(f"Top remaining sources: {src_counts.most_common(8)}")

    if args.dry_run or planned_pages == 0:
        if len(scored) > 0:
            summary = export_triage_outputs(scored, out_dir, threshold=args.threshold)
            print("Exported checkpoint summary:", json.dumps({k: v for k, v in summary.items() if k != "by_source"}))
        return 0

    # Fail fast before rendering PDFs if google-genai or pypdfium2 is missing (use `uv run scripts/triage_decisions_archive.py ...`)
    try:
        from google import genai  # noqa: F401
        import pypdfium2  # noqa: F401
    except ImportError as exc:
        raise SystemExit(
            f"Missing dependency ({exc}). Run with: uv run scripts/triage_decisions_archive.py ..."
        ) from exc

    t_start = time.time()
    scored_this_run = 0
    attempted_this_run = 0
    err_this_run = 0
    consecutive_errors = 0
    budget_halted = False
    error_halted = False
    pending_batch: list[tuple[dict, bytes]] = []

    def flush_batch(batch: list[tuple[dict, bytes]]) -> None:
        nonlocal spent_tokens, scored_this_run, attempted_this_run, err_this_run, consecutive_errors
        if not batch:
            return
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
            futs = {ex.submit(score_image, item, img): item for item, img in batch}
            with ckpt_path.open("a", encoding="utf-8") as ckfh, err_path.open("a", encoding="utf-8") as erfh:
                for fut in concurrent.futures.as_completed(futs):
                    item = futs[fut]
                    attempted_this_run += 1
                    try:
                        rec = fut.result()
                        ckfh.write(json.dumps(rec) + "\n")
                        ckfh.flush()
                        scored[norm_key(rec["file"], rec["page"])] = rec
                        spent_tokens += int(rec.get("input_tokens") or 0)
                        scored_this_run += 1
                        consecutive_errors = 0
                    except Exception as exc:
                        erfh.write(
                            json.dumps({"stage": "api", "file": item["file"], "page": item["page"], "err": repr(exc)})
                            + "\n"
                        )
                        erfh.flush()
                        err_this_run += 1
                        consecutive_errors += 1

    for d, missing_pages in todo_by_doc:
        if args.limit > 0 and attempted_this_run + len(pending_batch) >= args.limit:
            break
        if estimate_cost_usd(spent_tokens) >= args.max_cost_usd:
            budget_halted = True
            break
        if consecutive_errors >= 10:
            error_halted = True
            break

        # Cap pages taken from this doc if --limit is tight
        take = missing_pages
        if args.limit > 0:
            rem = args.limit - (attempted_this_run + len(pending_batch))
            take = missing_pages[: max(0, rem)]
        if not take:
            break

        # Render in chunks of batch_size so memory stays bounded on 1,000-page PDFs
        for i in range(0, len(take), args.batch_size):
            chunk = take[i : i + args.batch_size]
            rendered, rerrs = render_doc_pages(d, chunk, dpi=args.dpi)
            if rerrs:
                with err_path.open("a", encoding="utf-8") as erfh:
                    for fp, pg, emsg in rerrs:
                        erfh.write(json.dumps({"stage": "render", "file": fp, "page": pg, "err": emsg}) + "\n")
                        err_this_run += 1
                        attempted_this_run += 1
            pending_batch.extend(rendered)
            if len(pending_batch) >= args.batch_size:
                flush_batch(pending_batch)
                pending_batch = []
                elapsed = time.time() - t_start
                rate = scored_this_run / max(0.1, elapsed)
                print(
                    f"[progress] +{scored_this_run:,}/{planned_pages:,} pages "
                    f"({rate:.1f} pg/s, errors={err_this_run}, spent=${estimate_cost_usd(spent_tokens):.4f})",
                    flush=True,
                )
                if estimate_cost_usd(spent_tokens) >= args.max_cost_usd:
                    budget_halted = True
                    break
                if consecutive_errors >= 10:
                    error_halted = True
                    break

    if pending_batch and not budget_halted and not error_halted:
        flush_batch(pending_batch)

    summary = export_triage_outputs(scored, out_dir, threshold=args.threshold)
    flag = " [HALTED AT BUDGET CAP]" if budget_halted else (" [HALTED ON CONSECUTIVE ERRORS]" if error_halted else "")
    print(f"Done in {time.time() - t_start:.1f}s | +{scored_this_run:,} scored, {err_this_run} errors{flag}")
    print(json.dumps({k: v for k, v in summary.items() if k != "by_source"}, indent=2))
    return 1 if error_halted else 0


if __name__ == "__main__":
    raise SystemExit(main())

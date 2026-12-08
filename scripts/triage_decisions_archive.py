# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "google-genai",
#   "pypdfium2",
#   "pillow",
# ]
# ///
"""Resumable full-archive scanned-PDF triage using gemini-decision-1.

Benchmarked on 160 stratified ground-truth pages (scanned_wayback universe):
- 768px grayscale @ 72 DPI: 0.9991 ROC-AUC, 100.0% recall (0 FN, 4/80 FP) at thr=0.50,
  cutting >80% of non-statistical pages at ~$0.13 / 1,000 pages (0 output tokens).

High-throughput & cost-saving architecture:
- Multiprocess PDFium rendering (`--render-workers 4`, isolated per-process PDFium)
  feeding a bounded producer-consumer queue so rendering and API calls fully overlap.
- Thread-local persistent `genai.Client` per API worker (`--workers 40`) for HTTP/2
  keep-alive connection reuse (eliminates per-page client init + TLS overhead).
- Free local pre-filters before hitting the API:
  1. Blank / solid-redacted page skip (`stddev < 3.5` on grayscale thumbnail).
  2. Exact SHA-256 deduplication across re-released FOI pages (`$0.00` reuse).
- Append-only JSONL checkpoint (`scores.jsonl`), periodic live JSON export every
  `--export-every` pages, hard `--max-cost-usd` budget cap, and consecutive-error breaker.

Examples:
  # Dry run across all surveyed scanned PDFs
  python scripts/triage_decisions_archive.py --dry-run

  # Resume full archive sweep (auto-skips already-checkpointed pages)
  uv run scripts/triage_decisions_archive.py --workers 40 --render-workers 4 --max-cost-usd 35.0

  # Re-export filtered lists at a custom threshold without API calls
  python scripts/triage_decisions_archive.py --export-only --threshold 0.35
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import hashlib
import io
import json
import queue
import random
import threading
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

# Calibrated from 160-page benchmark: 1,289 input tokens/page, 0 output tokens, $0.10 / 1M input tokens
PRICE_PER_MILLION_INPUT_USD = 0.10
EST_TOKENS_PER_PAGE = 1289.0
BLANK_STDDEV_THRESHOLD = 3.5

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

_THREAD_LOCAL = threading.local()


def _get_thread_client():
    client = getattr(_THREAD_LOCAL, "client", None)
    if client is None:
        from google import genai

        client = genai.Client(http_options={"api_version": "v1beta"})
        _THREAD_LOCAL.client = client
    return client


def norm_path(p: str) -> str:
    return p.replace("\\", "/").strip().lower()


def norm_key(file_path: str, page: int) -> tuple[str, int]:
    return (norm_path(file_path), int(page))


def is_blank_or_solid_gray(pil_gray, stddev_threshold: float = BLANK_STDDEV_THRESHOLD) -> bool:
    """Return True if a grayscale page image is blank white or solid black redaction."""
    from PIL import ImageStat

    st = ImageStat.Stat(pil_gray)
    return float(st.stddev[0]) < stddev_threshold


def make_blank_record(item: dict, sha256_hex: str) -> dict:
    return {
        "file": item["file"],
        "source": item.get("source", ""),
        "reference": item.get("reference", ""),
        "title": item.get("title", ""),
        "page": int(item["page"]),
        "pred_choice": "none",
        "p_stats": 0.0,
        "p_chart": 0.0,
        "p_none": 1.0,
        "p_pos": 0.0,
        "confidence": 1.0,
        "input_tokens": 0,
        "output_tokens": 0,
        "sha256": sha256_hex,
        "skip_reason": "blank_or_solid",
        "scored_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def make_dedup_record(item: dict, cached: dict, sha256_hex: str) -> dict:
    return {
        "file": item["file"],
        "source": item.get("source", ""),
        "reference": item.get("reference", ""),
        "title": item.get("title", ""),
        "page": int(item["page"]),
        "pred_choice": cached.get("pred_choice", "none"),
        "p_stats": float(cached.get("p_stats", 0.0)),
        "p_chart": float(cached.get("p_chart", 0.0)),
        "p_none": float(cached.get("p_none", 1.0)),
        "p_pos": float(cached.get("p_pos", 0.0)),
        "confidence": float(cached.get("confidence", 1.0)),
        "input_tokens": 0,
        "output_tokens": 0,
        "sha256": sha256_hex,
        "skip_reason": "sha256_dedup",
        "dedup_from": f"{cached.get('file', '')}#p{cached.get('page', '')}",
        "scored_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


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


def load_checkpoint(jsonl_path: Path) -> tuple[dict[tuple[str, int], dict], dict[str, dict]]:
    """Load scored pages + sha256 lookup from append-only JSONL checkpoint."""
    done: dict[tuple[str, int], dict] = {}
    by_sha: dict[str, dict] = {}
    if not jsonl_path.exists():
        return done, by_sha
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
                sha = rec.get("sha256")
                if sha and sha not in by_sha:
                    by_sha[sha] = rec
    return done, by_sha


def estimate_cost_usd(total_input_tokens: int) -> float:
    return (total_input_tokens / 1_000_000.0) * PRICE_PER_MILLION_INPUT_USD


def render_doc_pages_worker(
    task: tuple[dict, list[int], int, int, int, bool]
) -> tuple[list[tuple[dict, bytes, str, bool]], list[tuple[str, int, str]]]:
    """Top-level picklable worker for ProcessPoolExecutor (isolated PDFium instance)."""
    doc_info, pages_1based, dpi, max_dim, jpeg_quality, grayscale = task
    import pypdfium2 as pdfium

    rendered: list[tuple[dict, bytes, str, bool]] = []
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
                pil_img = bmp.to_pil().convert("L" if grayscale else "RGB")
                pil_gray = pil_img if grayscale else pil_img.convert("L")
                blank = is_blank_or_solid_gray(pil_gray)
                pil_img.thumbnail((max_dim, max_dim))
                buf = io.BytesIO()
                pil_img.save(buf, format="JPEG", quality=jpeg_quality)
                raw = buf.getvalue()
                sha = hashlib.sha256(raw).hexdigest()
                rendered.append(
                    (
                        {
                            "file": fp,
                            "source": doc_info["source"],
                            "reference": doc_info["reference"],
                            "title": doc_info["title"],
                            "page": int(pg),
                        },
                        raw,
                        sha,
                        blank,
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
    sha256_hex: str,
    *,
    model: str = "gemini-decision-1",
    max_retries: int = 4,
) -> dict:
    """Call gemini-decision-1 using thread-local keep-alive client with backoff."""
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            client = _get_thread_client()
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
                "sha256": sha256_hex,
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
    skipped_blank = 0
    skipped_dedup = 0

    for r in records:
        src = r.get("source") or "unknown"
        st = by_source.setdefault(src, {"scored": 0, "stats": 0, "chart": 0, "none": 0})
        st["scored"] += 1
        total_in += int(r.get("input_tokens") or 0)
        total_out += int(r.get("output_tokens") or 0)
        sr = r.get("skip_reason")
        if sr == "blank_or_solid":
            skipped_blank += 1
        elif sr == "sha256_dedup":
            skipped_dedup += 1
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
                "sha256": r.get("sha256"),
                "skip_reason": sr,
                "dedup_from": r.get("dedup_from"),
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
        "pages_skipped_blank": skipped_blank,
        "pages_skipped_dedup": skipped_dedup,
        "kept_rate": round(len(positives) / max(1, len(records)), 4),
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "actual_cost_usd": round(estimate_cost_usd(total_in), 4),
        "by_source": by_source,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Resumable high-throughput gemini-decision-1 FOI archive triage")
    ap.add_argument("--survey", type=Path, action="append", help="Survey CSV path (repeatable; defaults to all 3)")
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    ap.add_argument("--source", action="append", help="Filter to specific agency source(s), repeatable")
    ap.add_argument("--include-mixed", action="store_true", help="Include mixed PDFs with scanned>0")
    ap.add_argument("--threshold", type=float, default=0.50, help="P(stats)+P(chart) keep threshold (default 0.50)")
    ap.add_argument("--workers", type=int, default=40, help="Concurrent API worker threads (default 40)")
    ap.add_argument("--render-workers", type=int, default=4, help="Parallel PDFium render processes (default 4)")
    ap.add_argument("--chunk-size", type=int, default=32, help="Pages per PDFium render task (default 32)")
    ap.add_argument("--dpi", type=int, default=72, help="PDFium render DPI (default 72)")
    ap.add_argument("--max-dim", type=int, default=768, help="Max thumbnail dimension in px (default 768)")
    ap.add_argument("--rgb", action="store_true", help="Render RGB instead of grayscale (default: grayscale)")
    ap.add_argument("--no-skip-blank", action="store_true", help="Disable local blank/solid-redacted page skip")
    ap.add_argument("--no-dedup", action="store_true", help="Disable exact SHA-256 duplicate-page reuse")
    ap.add_argument("--export-every", type=int, default=2000, help="Refresh summary/JSON exports every N pages")
    ap.add_argument("--limit", type=int, default=0, help="Max NEW pages to process in this run (0 = unlimited)")
    ap.add_argument("--max-cost-usd", type=float, default=35.0, help="Hard USD cap across checkpoint + this run")
    ap.add_argument("--dry-run", action="store_true", help="Count eligible docs/pages and projected cost without API")
    ap.add_argument("--export-only", action="store_true", help="Re-export filtered JSONs from checkpoint without API")
    args = ap.parse_args(argv)

    surveys = args.survey if args.survey else DEFAULT_SURVEYS
    sources = {s.strip().lower() for s in args.source} if args.source else None
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    ckpt_path = out_dir / "scores.jsonl"
    err_path = out_dir / "errors.jsonl"

    scored, by_sha = load_checkpoint(ckpt_path)
    if args.export_only:
        summary = export_triage_outputs(scored, out_dir, threshold=args.threshold)
        print(json.dumps(summary, indent=2))
        return 0

    docs = load_survey_docs(surveys, sources=sources, include_mixed=args.include_mixed, check_exists=True)
    total_pages = sum(d["pages"] for d in docs)
    render_tasks: list[tuple[dict, list[int], int, int, int, bool]] = []
    todo_pages = 0
    src_counts: Counter = Counter()
    remaining_limit = args.limit if args.limit > 0 else 10**12

    for d in docs:
        if remaining_limit <= 0:
            break
        missing = [pg for pg in range(1, d["pages"] + 1) if norm_key(d["file"], pg) not in scored]
        if not missing:
            continue
        todo_pages += len(missing)
        src_counts[d["source"]] += len(missing)
        take = missing[:remaining_limit]
        remaining_limit -= len(take)
        for i in range(0, len(take), args.chunk_size):
            render_tasks.append((d, take[i : i + args.chunk_size], args.dpi, args.max_dim, 75, not args.rgb))

    spent_tokens = sum(int(r.get("input_tokens") or 0) for r in scored.values())
    spent_usd = estimate_cost_usd(spent_tokens)
    planned_pages = min(todo_pages, args.limit) if args.limit > 0 else todo_pages
    proj_add_usd = (planned_pages * EST_TOKENS_PER_PAGE / 1_000_000.0) * PRICE_PER_MILLION_INPUT_USD

    print(f"Eligible scanned docs: {len(docs):,} ({total_pages:,} total pages)")
    print(f"Already checkpointed:  {len(scored):,} pages (${spent_usd:.4f} spent, {len(by_sha):,} unique hashes)")
    print(f"Remaining unscored:    {todo_pages:,} pages (planned this run: {planned_pages:,}, est +${proj_add_usd:.2f})")
    print(f"Top remaining sources: {src_counts.most_common(8)}")

    if args.dry_run or planned_pages == 0:
        if len(scored) > 0:
            summary = export_triage_outputs(scored, out_dir, threshold=args.threshold)
            print("Exported checkpoint summary:", json.dumps({k: v for k, v in summary.items() if k != "by_source"}))
        return 0

    try:
        from google import genai  # noqa: F401
        import pypdfium2  # noqa: F401
    except ImportError as exc:
        raise SystemExit(
            f"Missing dependency ({exc}). Run with: uv run scripts/triage_decisions_archive.py ..."
        ) from exc

    t_start = time.time()
    lock = threading.Lock()
    stop_event = threading.Event()
    work_q: queue.Queue = queue.Queue(maxsize=max(128, args.workers * 4))
    sentinel = object()

    state = {
        "spent_tokens": spent_tokens,
        "processed": 0,
        "api_scored": 0,
        "blank_skipped": 0,
        "dedup_skipped": 0,
        "errors": 0,
        "consecutive_errors": 0,
        "budget_halted": False,
        "error_halted": False,
        "next_progress": 250,
        "next_export": args.export_every if args.export_every > 0 else 10**12,
    }

    ckfh = ckpt_path.open("a", encoding="utf-8")
    erfh = err_path.open("a", encoding="utf-8")

    def record_success(rec: dict, *, from_api: bool = False, blank: bool = False, dedup: bool = False) -> None:
        with lock:
            ckfh.write(json.dumps(rec) + "\n")
            ckfh.flush()
            scored[norm_key(rec["file"], rec["page"])] = rec
            sha = rec.get("sha256")
            if sha and sha not in by_sha:
                by_sha[sha] = rec
            state["spent_tokens"] += int(rec.get("input_tokens") or 0)
            state["processed"] += 1
            if from_api:
                state["api_scored"] += 1
                state["consecutive_errors"] = 0
            if blank:
                state["blank_skipped"] += 1
            if dedup:
                state["dedup_skipped"] += 1

            if estimate_cost_usd(state["spent_tokens"]) >= args.max_cost_usd:
                state["budget_halted"] = True
                stop_event.set()

            if state["processed"] >= state["next_progress"]:
                elapsed = max(0.1, time.time() - t_start)
                rate = state["processed"] / elapsed
                print(
                    f"[progress] +{state['processed']:,}/{planned_pages:,} pages "
                    f"({rate:.1f} pg/s | api={state['api_scored']:,} blank={state['blank_skipped']:,} "
                    f"dedup={state['dedup_skipped']:,} err={state['errors']} | "
                    f"spent=${estimate_cost_usd(state['spent_tokens']):.4f})",
                    flush=True,
                )
                state["next_progress"] += 250

            if state["processed"] >= state["next_export"]:
                export_triage_outputs(scored, out_dir, threshold=args.threshold)
                state["next_export"] += args.export_every

    def record_error(stage: str, fp: str, pg: int, emsg: str) -> None:
        with lock:
            erfh.write(json.dumps({"stage": stage, "file": fp, "page": pg, "err": emsg}) + "\n")
            erfh.flush()
            state["errors"] += 1
            if stage == "api":
                state["consecutive_errors"] += 1
                if state["consecutive_errors"] >= 15:
                    state["error_halted"] = True
                    stop_event.set()

    def api_worker() -> None:
        while True:
            job = work_q.get()
            try:
                if job is sentinel:
                    return
                if stop_event.is_set():
                    continue
                item, img_bytes, sha = job
                if not args.no_dedup:
                    with lock:
                        hit = by_sha.get(sha)
                    if hit is not None:
                        record_success(make_dedup_record(item, hit, sha), dedup=True)
                        continue
                try:
                    rec = score_image(item, img_bytes, sha)
                    record_success(rec, from_api=True)
                except Exception as exc:
                    record_error("api", item["file"], item["page"], repr(exc))
            finally:
                work_q.task_done()

    threads = [threading.Thread(target=api_worker, daemon=True) for _ in range(args.workers)]
    for t in threads:
        t.start()

    try:
        if args.render_workers <= 1:
            for rtask in render_tasks:
                if stop_event.is_set():
                    break
                rendered, rerrs = render_doc_pages_worker(rtask)
                for fp, pg, emsg in rerrs:
                    record_error("render", fp, pg, emsg)
                for item, raw, sha, blank in rendered:
                    if stop_event.is_set():
                        break
                    if blank and not args.no_skip_blank:
                        record_success(make_blank_record(item, sha), blank=True)
                    elif not args.no_dedup and sha in by_sha:
                        with lock:
                            hit = by_sha.get(sha)
                        if hit is not None:
                            record_success(make_dedup_record(item, hit, sha), dedup=True)
                        else:
                            work_q.put((item, raw, sha))
                    else:
                        work_q.put((item, raw, sha))
        else:
            # Resilient multiprocess render loop: if a corrupt PDF causes a native PDFium
            # segfault (BrokenProcessPool), quarantine the in-flight chunks into errors.jsonl,
            # spin up a fresh ProcessPoolExecutor, and keep going without losing progress.
            max_inflight = args.render_workers * 2
            task_idx = 0
            quarantined_files: set[str] = set()
            while task_idx < len(render_tasks) and not stop_event.is_set():
                inflight: dict[concurrent.futures.Future, tuple[dict, list[int], int, int, int, bool]] = {}
                try:
                    with concurrent.futures.ProcessPoolExecutor(max_workers=args.render_workers) as pool:
                        while len(inflight) < max_inflight and task_idx < len(render_tasks):
                            rt = render_tasks[task_idx]
                            task_idx += 1
                            if norm_path(rt[0]["file"]) in quarantined_files:
                                continue
                            inflight[pool.submit(render_doc_pages_worker, rt)] = rt

                        while inflight:
                            done_futs, _ = concurrent.futures.wait(
                                list(inflight.keys()), return_when=concurrent.futures.FIRST_COMPLETED
                            )
                            for fut in done_futs:
                                rt = inflight.pop(fut)
                                if not stop_event.is_set():
                                    rendered, rerrs = fut.result()
                                    for fp, pg, emsg in rerrs:
                                        record_error("render", fp, pg, emsg)
                                    for item, raw, sha, blank in rendered:
                                        if stop_event.is_set():
                                            break
                                        if blank and not args.no_skip_blank:
                                            record_success(make_blank_record(item, sha), blank=True)
                                        else:
                                            if not args.no_dedup:
                                                with lock:
                                                    hit = by_sha.get(sha)
                                                if hit is not None:
                                                    record_success(make_dedup_record(item, hit, sha), dedup=True)
                                                    continue
                                            work_q.put((item, raw, sha))
                                while not stop_event.is_set() and len(inflight) < max_inflight and task_idx < len(render_tasks):
                                    nxt = render_tasks[task_idx]
                                    task_idx += 1
                                    if norm_path(nxt[0]["file"]) in quarantined_files:
                                        continue
                                    inflight[pool.submit(render_doc_pages_worker, nxt)] = nxt
                except concurrent.futures.process.BrokenProcessPool as exc:
                    # Quarantine any PDFs that were in-flight when PDFium crashed, then restart pool
                    bad_docs = {rt[0]["file"] for rt in inflight.values()}
                    for fp in sorted(bad_docs):
                        quarantined_files.add(norm_path(fp))
                        record_error("pdfium_crash_quarantine", fp, 0, repr(exc))
                    print(
                        f"[warn] PDFium worker crash recovered; quarantined {len(bad_docs)} in-flight PDF(s) and restarting pool...",
                        flush=True,
                    )
    finally:
        stop_event.set()
        for _ in range(args.workers):
            try:
                work_q.put_nowait(sentinel)
            except queue.Full:
                pass
        for t in threads:
            t.join(timeout=15)
        ckfh.close()
        erfh.close()

    summary = export_triage_outputs(scored, out_dir, threshold=args.threshold)
    flag = (
        " [HALTED AT BUDGET CAP]"
        if state["budget_halted"]
        else (" [HALTED ON CONSECUTIVE ERRORS]" if state["error_halted"] else "")
    )
    elapsed = max(0.1, time.time() - t_start)
    print(
        f"Done in {elapsed:.1f}s ({state['processed'] / elapsed:.1f} pg/s) | "
        f"+{state['processed']:,} processed (api={state['api_scored']:,}, "
        f"blank={state['blank_skipped']:,}, dedup={state['dedup_skipped']:,}, err={state['errors']}){flag}"
    )
    print(json.dumps({k: v for k, v in summary.items() if k != "by_source"}, indent=2))
    return 1 if state["error_halted"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

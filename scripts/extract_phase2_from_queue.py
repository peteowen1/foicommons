#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "google-genai>=3.2.0",
#   "pydantic",
#   "pypdfium2",
#   "pillow",
#   "pyarrow",
#   "pandas",
#   "rapidocr-onnxruntime",
# ]
# ///
"""Phase 2 structured table & chart extractor driven by `phase2_clean_queue.parquet`.

Reads the verified `gemini-decision-2` clean queue (`phase2_clean_queue.parquet`,
ordered by `queue_rank`), skips every page already present in prior Phase-2
checkpoints (`transcribe_ckpt.jsonl`), prior vision `.meta.json` artifacts, or
this run's own crash-safe `extractions.jsonl` checkpoint at $0.00 cost, and runs
structured Gemini vision extraction across the top N uncached pages under a
strict hard USD spend cap.

Reuses core schema, rendering, RapidOCR, serialization, and verification helpers
from `scripts/transcribe_vision.py` and `scripts/vision_tools.py`, while extending
the Pydantic output schema to handle both:
  1. Verbatim printed statistical tables (`source_kind="table"`, `is_approximate=False`)
  2. Charts with printed numeric data labels (`source_kind="chart_labeled"`, `is_approximate=False`)
  3. Unlabeled statistical charts digitized cleanly at labeled axis ticks / key turning
     points (`source_kind="chart_axis_read"`, `is_approximate=True`)

Outputs (all under gitignored `data/extract/vision/`):
  - `data/extract/vision/phase2_top500/extractions.jsonl`
  - `data/extract/vision/phase2_top500/<source>/<key>/p<page:04d>_t<n>.csv`
  - `data/extract/vision/phase2_top500/<source>/<key>/p<page:04d>_t<n>.meta.json`
  - `data/extract/vision/phase2_top500/catalog.parquet`
  - `data/extract/vision/decisions_v2_rank/phase2_top500_summary.json`
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import queue
import random
import re
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from pydantic import BaseModel, Field

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import transcribe_vision as tv  # noqa: E402
import vision_tools as vt  # noqa: E402

ROOT = Path("C:/dev/foicommons")
DATA = ROOT / "data"
VISION_DIR = DATA / "extract" / "vision"
DEFAULT_QUEUE_PARQUET = VISION_DIR / "decisions_v2_rank" / "phase2_clean_queue.parquet"
DEFAULT_OUT_DIR = VISION_DIR / "phase2_top500"
DEFAULT_SUMMARY_JSON = VISION_DIR / "decisions_v2_rank" / "phase2_top500_summary.json"
DEFAULT_PRIOR_CKPT = VISION_DIR / "transcribe_ckpt.jsonl"

SKIP_META_DIRS = {
    "ocr",
    "raw_responses",
    "pilot",
    "decisions_triage",
    "decisions_v2_rank",
    "phase2_top500",
    "phase2_top2500",
    "phase2_full_clean",
    "sheets",
    "packed",
}

QUEUE_SYSTEM_PROMPT = """You are an exact statistical table and chart transcriber for Australian Freedom of Information (FOI) releases.

Inspect the rendered PDF page carefully and extract EVERY statistical / administrative data table and clean statistical chart (counts, dollar amounts, percentages, rates, waiting times, caseloads, staffing, budgets, funding, housing, crime, energy, health, education, or economic time series).

Classification (`page_status`):
- "extracted": page contains 1 or more statistical tables and/or clean statistical charts with extractable structured data.
- "no_data": page has only prose, emails, schedules of documents, forms, org charts, maps without numeric series, blank pages, or non-statistical checklists.
- "research_table": page contains only regression/econometric model output or academic survey-methodology tables (do not transcribe).
- "redacted_or_unreadable": numbers/axes are almost entirely redacted/blacked out or completely illegible.

For each item in `items`, set `source_kind` accurately:
- "table": printed statistical/administrative data table (`is_approximate` MUST be false).
- "chart_labeled": ONLY when exact numeric values are literally printed as text data labels directly on the bars/points/slices (`is_approximate` MUST be false; copy printed labels verbatim). If you have to read or estimate values off the y-axis, DO NOT use `chart_labeled`.
- "chart_axis_read": statistical chart WITHOUT printed point data labels (`is_approximate` MUST be true). Read values carefully from the plotted series against the printed y-axis/x-axis scale at labeled x-axis ticks and clearly distinct peaks/troughs/forecast endpoints (typically 5 to 35 clean milestone rows; even for dense continuous multi-decade charts, extract the labeled x-axis ticks + key peaks/troughs/endpoints rather than skipping the chart; NEVER hallucinate precision beyond what the axis scale supports).

Strict transcription rules:
1. Tidy rectangular format: single header row of short `snake_case` column names (`columns`), and `rows` as a list of string lists where EVERY row has the EXACT same length as `columns`.
2. One observation per row: repeat group/category labels down every row (never leave merged-cell blanks).
3. Copy printed numbers VERBATIM without thousands commas, `$`, or `%` (e.g. write `12345` not `12,345`, `45.2` not `45.2%`, `1200.50` keeping printed trailing zeros). Keep financial years formatted with a hyphen like `2018-19` (never `201819`). Put units (`$`, `$000`, `$m`, `%`, `rate per 100,000`, `recipients`, etc.) in `units` or column names.
4. Preserve suppression/redaction markers verbatim: `<5`, `<20`, `n.p.`, `redacted`, `n/a`, `-`.
5. For `"table"` items: OMIT printed total/subtotal rows from `rows` and record them in `col_totals` ONLY when the emitted `rows` are mutually exclusive and actually sum to that printed total (do NOT add `col_totals` when rows represent overlapping demographic subgroups that do not sum to the All-group total; keep the All-group row in `rows` or note it in `notes`). KEEP printed total columns in `columns`/`rows` and declare them in `row_sums`.
6. If a page contains BOTH a printed table AND a chart displaying the exact same numbers already in that table, extract the printed table (`source_kind="table"`) and do NOT emit a duplicate chart item. If the chart shows distinct additional years or series not in the table, extract both as separate items.
7. Set `time_span` concisely if temporal (e.g. `"2020-21 to 2024-25"`, `"1989-90 to 2019-20"`, `"Jun-81 to Jun-29"`), or `""` if non-temporal.
8. Set `headline_finding` to one crisp factual sentence citing 2-3 exact numbers from the extracted rows (mentioning if approximate for `chart_axis_read`).
9. NEVER guess, interpolate, or alter a printed digit to make a sum pass. Copy exactly what is printed.
"""


class QueueExtractedItem(tv.ExtractedTable):
    """Extends `transcribe_vision.ExtractedTable` with chart/table provenance metadata."""

    source_kind: Literal["table", "chart_labeled", "chart_axis_read"] = Field(
        description="Whether this item is a printed table, a data-labeled chart, or an axis-read chart."
    )
    is_approximate: bool = Field(
        default=False,
        description="False for verbatim printed tables and data-labeled charts; True for axis-read charts.",
    )
    time_span: str = Field(
        default="",
        description="Time span covered (e.g. '2020-21 to 2024-25', '2009 to 2015'), or '' if cross-sectional.",
    )
    headline_finding: str = Field(
        default="",
        description="One concise factual sentence citing 2-3 key numbers from this extracted item.",
    )


class QueuePageExtraction(BaseModel):
    page_status: Literal["extracted", "no_data", "research_table", "redacted_or_unreadable"]
    skip_reason: str = Field(default="", description="Brief reason if page_status != 'extracted'.")
    items: list[QueueExtractedItem] = Field(default_factory=list)


def refused_queue_page(reason: str = "gemini_recitation_block") -> QueuePageExtraction:
    return QueuePageExtraction.model_construct(
        page_status=tv.MODEL_REFUSED,
        skip_reason=reason,
        items=[],
    )


def _norm_rel_path(path_str: str, root: Path = ROOT) -> str:
    s = str(path_str or "").replace("\\", "/").strip()
    root_prefix = root.as_posix().rstrip("/") + "/"
    if s.lower().startswith(root_prefix.lower()):
        s = s[len(root_prefix):]
    return s.lower()


def load_existing_cache_keys(
    prior_ckpt: Path = DEFAULT_PRIOR_CKPT,
    vision_dir: Path = VISION_DIR,
    run_ckpt: Path | None = None,
    scan_meta_json: bool = True,
    root: Path = ROOT,
) -> dict[str, set[Any]]:
    """Collect all already-extracted page identifiers across prior runs and this run.

    Returns dict of sets: `prior_sha`, `prior_dp`, `prior_fp`, `run_sha`, `run_dp`, `run_fp`.
    """
    prior_sha: set[str] = set()
    prior_dp: set[tuple[str, int]] = set()
    prior_fp: set[tuple[str, int]] = set()

    if prior_ckpt and prior_ckpt.exists():
        with prior_ckpt.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sha = str(r.get("page_sha256") or "").strip()
                if sha:
                    prior_sha.add(sha)
                did = str(r.get("doc_id") or "").strip()
                pg = r.get("page")
                if did and pg is not None:
                    try:
                        prior_dp.add((did, int(pg)))
                    except (TypeError, ValueError):
                        pass
                fp = _norm_rel_path(str(r.get("file") or ""), root=root)
                if fp and pg is not None:
                    try:
                        prior_fp.add((fp, int(pg)))
                    except (TypeError, ValueError):
                        pass

    if scan_meta_json and vision_dir and vision_dir.exists():
        for dirpath, dirnames, filenames in os.walk(vision_dir):
            dirnames[:] = [d for d in dirnames if d not in SKIP_META_DIRS]
            for fn in filenames:
                if not fn.endswith(".meta.json"):
                    continue
                try:
                    with open(os.path.join(dirpath, fn), "r", encoding="utf-8") as mf:
                        m = json.load(mf)
                except Exception:
                    continue
                sha = str(m.get("page_sha256") or "").strip()
                if sha:
                    prior_sha.add(sha)
                did = str(m.get("doc_id") or "").strip()
                sp = _norm_rel_path(str(m.get("source_pdf") or ""), root=root)
                for p in m.get("pages") or []:
                    try:
                        pi = int(p)
                    except (TypeError, ValueError):
                        continue
                    if did:
                        prior_dp.add((did, pi))
                    if sp:
                        prior_fp.add((sp, pi))

    run_sha: set[str] = set()
    run_dp: set[tuple[str, int]] = set()
    run_fp: set[tuple[str, int]] = set()
    if run_ckpt and run_ckpt.exists():
        with run_ckpt.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                for k in ("render_sha256", "triage_sha256", "page_sha256"):
                    v = str(r.get(k) or "").strip()
                    if v:
                        run_sha.add(v)
                did = str(r.get("doc_id") or "").strip()
                pg = r.get("page")
                if did and pg is not None:
                    try:
                        run_dp.add((did, int(pg)))
                    except (TypeError, ValueError):
                        pass
                fp = _norm_rel_path(str(r.get("rel_path") or r.get("file") or ""), root=root)
                if fp and pg is not None:
                    try:
                        run_fp.add((fp, int(pg)))
                    except (TypeError, ValueError):
                        pass

    return {
        "prior_sha": prior_sha,
        "prior_dp": prior_dp,
        "prior_fp": prior_fp,
        "run_sha": run_sha,
        "run_dp": run_dp,
        "run_fp": run_fp,
    }


def classify_queue_cache_status(row: dict[str, Any], cache_keys: dict[str, set[Any]], root: Path = ROOT) -> str:
    """Return 'run_ckpt', 'prior_phase2', or 'uncached' for a queue row."""
    tsha = str(row.get("triage_sha256") or "").strip()
    rsha = str(row.get("render_sha256") or "").strip()
    did = str(row.get("doc_id") or "").strip()
    pg = int(row["page"])
    rel = _norm_rel_path(str(row.get("rel_path") or row.get("file") or ""), root=root)

    if (
        (rsha and rsha in cache_keys["run_sha"])
        or (tsha and tsha in cache_keys["run_sha"])
        or (did and (did, pg) in cache_keys["run_dp"])
        or (rel and (rel, pg) in cache_keys["run_fp"])
    ):
        return "run_ckpt"

    if (
        (tsha and tsha in cache_keys["prior_sha"])
        or (rsha and rsha in cache_keys["prior_sha"])
        or (did and (did, pg) in cache_keys["prior_dp"])
        or (rel and (rel, pg) in cache_keys["prior_fp"])
    ):
        return "prior_phase2"

    return "uncached"


def select_uncached_queue(
    queue_df: pd.DataFrame,
    cache_keys: dict[str, set[Any]],
    limit: int = 500,
    root: Path = ROOT,
    require_file_exists: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Order by `queue_rank`, filter out cached pages and duplicate SHAs, return top `limit`."""
    df = queue_df.sort_values("queue_rank", ascending=True, kind="mergesort")
    counts = Counter()
    selected: list[dict[str, Any]] = []
    seen_sha: set[str] = set()

    for rec in df.to_dict(orient="records"):
        counts["queue_total"] += 1
        status = classify_queue_cache_status(rec, cache_keys, root=root)
        counts[f"cache_{status}"] += 1
        if status != "uncached":
            continue
        rsha = str(rec.get("render_sha256") or "").strip()
        if rsha and rsha in seen_sha:
            counts["intra_queue_dup"] += 1
            continue
        if require_file_exists and not Path(str(rec.get("file") or "")).exists():
            counts["missing_pdf"] += 1
            continue
        if rsha:
            seen_sha.add(rsha)
        counts["eligible_uncached"] += 1
        if limit <= 0 or len(selected) < limit:
            selected.append(rec)

    counts["selected_for_run"] = len(selected)
    return selected, dict(counts)


def extract_usage_tokens(usage: Any) -> tuple[int, int, int]:
    """Return (input_tokens, billed_output_tokens, thought_tokens) from Interactions API usage.

    Note: In Gemini Interactions API, `total_output_tokens` is output text tokens while
    `total_thought_tokens` may be reported separately (both billed at the output token rate).
    If `total_tokens` >= `in + out + thought`, `out` excludes thoughts so billed output is
    `out + thought`; otherwise `out` already includes thoughts.
    """
    if usage is None:
        return 0, 0, 0
    in_tok = int(getattr(usage, "total_input_tokens", None) or getattr(usage, "input_tokens", 0) or 0)
    out_tok = int(getattr(usage, "total_output_tokens", None) or getattr(usage, "output_tokens", 0) or 0)
    thought_tok = int(getattr(usage, "total_thought_tokens", None) or getattr(usage, "thought_tokens", 0) or 0)
    total_tok = int(getattr(usage, "total_tokens", None) or 0)
    if thought_tok > 0 and total_tok > 0:
        # Check whether total_tokens == in + out + thought (separate) vs in + out (already included)
        if abs(total_tok - (in_tok + out_tok + thought_tok)) <= abs(total_tok - (in_tok + out_tok)):
            billed_out = out_tok + thought_tok
        else:
            billed_out = out_tok
    elif thought_tok > 0:
        billed_out = out_tok + thought_tok
    else:
        billed_out = out_tok
    return in_tok, billed_out, thought_tok


class _OCRPool:
    """Bounded thread-safe pool of RapidOCR instances with strict ONNX thread caps (no busy-spin)."""

    def __init__(self, max_workers: int = 4, intra_op_threads: int = 1) -> None:
        self._max_workers = max(1, int(max_workers))
        self._intra_op_threads = max(1, int(intra_op_threads))
        self._pool: queue.Queue[Any] = queue.Queue(maxsize=self._max_workers)
        self._created = 0
        self._init_lock = threading.Lock()

    def _create_engine(self) -> Any:
        from onnxruntime import GraphOptimizationLevel, InferenceSession, SessionOptions
        from rapidocr_onnxruntime import RapidOCR

        engine = RapidOCR(use_angle_cls=False)
        if hasattr(getattr(engine, "text_recognizer", None), "rec_batch_num"):
            engine.text_recognizer.rec_batch_num = 16
        # rapidocr_onnxruntime<=1.3 ignores intra_op_num_threads kwargs and spawns 24+ spinning
        # ONNX threads per session; re-bind Det and Rec with strict thread caps and no busy-spin.
        for wrapper in (
            getattr(getattr(engine, "text_detector", None), "infer", None),
            getattr(getattr(engine, "text_recognizer", None), "session", None),
        ):
            sess = getattr(wrapper, "session", None)
            model_path = getattr(sess, "_model_path", None)
            if wrapper is None or not model_path:
                continue
            so = SessionOptions()
            so.log_severity_level = 4
            so.enable_cpu_mem_arena = True
            so.graph_optimization_level = GraphOptimizationLevel.ORT_ENABLE_ALL
            so.intra_op_num_threads = self._intra_op_threads
            so.inter_op_num_threads = 1
            so.add_session_config_entry("session.intra_op.allow_spinning", "0")
            so.add_session_config_entry("session.inter_op.allow_spinning", "0")
            wrapper.session = InferenceSession(
                model_path,
                sess_options=so,
                providers=["CPUExecutionProvider"],
            )
        return engine

    def _borrow(self) -> Any:
        try:
            return self._pool.get_nowait()
        except queue.Empty:
            pass
        create_new = False
        with self._init_lock:
            if self._created < self._max_workers:
                self._created += 1
                create_new = True
        if create_new:
            return self._create_engine()
        return self._pool.get()

    def _release(self, engine: Any) -> None:
        self._pool.put(engine)

    def run_ocr(self, img_array: Any) -> list[Any]:
        engine = self._borrow()
        try:
            res, _ = engine(img_array)
            return res or []
        finally:
            self._release(engine)


def render_page_and_ocr_safe(
    pdf_path: str,
    page: int,
    vision_dpi: int,
    ocr_dpi: int,
    ocr_json_path: Path | None,
    run_ocr: bool,
    ocr_pool: _OCRPool | None = None,
) -> tuple[bytes, bool, int]:
    """Render page via PDFium, run RapidOCR on numpy arrays (compatible with RapidOCR 1.4+), auto-rotate."""
    import pypdfium2 as pdfium
    from PIL import Image

    with tv._PDFIUM_LOCK:
        doc = pdfium.PdfDocument(pdf_path)
        try:
            pg = doc[page - 1]
            pw, ph = pg.get_size()
            max_pt = max(float(pw), float(ph), 1.0)
            im_ocr = None
            if run_ocr and ocr_json_path is not None and not ocr_json_path.exists():
                ocr_scale = min(ocr_dpi / 72.0, 2600.0 / max_pt)
                bm_ocr = pg.render(scale=ocr_scale)
                im_ocr = bm_ocr.to_pil().convert("RGB")
            vis_scale = min(vision_dpi / 72.0, 2200.0 / max_pt)
            bm_vis = pg.render(scale=vis_scale)
            im_vis = bm_vis.to_pil().convert("RGB")
        finally:
            doc.close()

    rotated = False
    ocr_res: list[Any] = []
    if run_ocr and ocr_json_path is not None:
        if im_ocr is not None:
            if ocr_pool is not None:
                res = ocr_pool.run_ocr(np.asarray(im_ocr))
                if tv._is_sideways(res):
                    rotated = True
                    im_rot = im_ocr.rotate(-90, expand=True)
                    res2 = ocr_pool.run_ocr(np.asarray(im_rot))
                    if res2 and len(res2) >= len(res):
                        res = res2
            else:
                with tv._OCR_LOCK:
                    ocr = tv._get_ocr()
                    res, _ = ocr(np.asarray(im_ocr))
                    res = res or []
                    if tv._is_sideways(res):
                        rotated = True
                        im_rot = im_ocr.rotate(-90, expand=True)
                        res2, _ = ocr(np.asarray(im_rot))
                        if res2 and len(res2) >= len(res):
                            res = res2
            ocr_res = res
            ocr_json_path.parent.mkdir(parents=True, exist_ok=True)
            ocr_json_path.write_text(json.dumps(res), encoding="utf-8")
        elif ocr_json_path.exists():
            try:
                ocr_res = json.loads(ocr_json_path.read_text(encoding="utf-8"))
                rotated = tv._is_sideways(ocr_res)
            except Exception:
                ocr_res = []
                rotated = False

    ocr_nums = tv.count_ocr_numeric_tokens(ocr_res) if run_ocr else -1
    if rotated:
        im_vis = im_vis.rotate(-90, expand=True)
    if max(im_vis.size) > 2200:
        im_vis.thumbnail((2200, 2200), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    im_vis.save(buf, format="JPEG", quality=85, optimize=True)
    return buf.getvalue(), rotated, ocr_nums


def call_gemini_extract_queue_page(
    jpeg_bytes: bytes,
    item: dict[str, Any],
    model: str,
    resolution: str,
    api_key: str | None = None,
    max_retries: int = 5,
    extra_hint: str = "",
    service_tier: str = "flex",
    thinking_level: str = "minimal",
    raw_path: Path | None = None,
    client: Any = None,
) -> tuple[QueuePageExtraction, int, int, int]:
    """Call Gemini Interactions API for structured table/chart extraction."""
    cli = client if client is not None else tv._get_client(api_key)
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    triage_hint = (
        f"Triage hint: kind={item.get('triage_kind', '')}, "
        f"p_table={float(item.get('p_extractable_numeric_table') or 0.0):.2f}, "
        f"p_chart={float(item.get('p_clean_statistical_chart') or 0.0):.2f}, "
        f"topic={item.get('public_interest_topic', '')}"
    )
    context = (
        f"Source agency: {item.get('canonical_agency') or item.get('source', '')}\n"
        f"Reference: {item.get('reference', '')}\n"
        f"Document title: {item.get('title', '')}\n"
        f"Page: {item.get('page', '')}\n"
        f"{triage_hint}\n\n"
        f"{QUEUE_SYSTEM_PROMPT}"
    )
    if extra_hint:
        context += f"\n\nVERIFICATION RE-CHECK NOTE:\n{extra_hint}"

    schema = QueuePageExtraction.model_json_schema()
    eff_thinking = tv.resolve_thinking_level(model, thinking_level)

    request_record = {
        "model": model,
        "resolution": resolution,
        "service_tier": service_tier,
        "thinking_level": eff_thinking,
        "image_sha256": hashlib.sha256(jpeg_bytes).hexdigest(),
        "image_bytes": len(jpeg_bytes),
        "queue_rank": item.get("queue_rank"),
        "render_sha256": item.get("render_sha256"),
        "doc_id": item.get("doc_id"),
        "file": item.get("rel_path"),
        "page": item.get("page"),
        "is_repair": bool(extra_hint),
    }

    def _save(attempt: int, **reply: Any) -> None:
        tv.save_raw_response(
            raw_path,
            attempt,
            {
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "attempt": attempt + 1,
                "request": request_record,
                **reply,
            },
        )

    last_err: Exception | None = None
    for attempt in range(max_retries):
        saved = False
        try:
            kwargs: dict[str, Any] = {
                "model": model,
                "input": [
                    {"type": "text", "text": context},
                    {
                        "type": "image",
                        "data": b64,
                        "mime_type": "image/jpeg",
                        "resolution": resolution,
                    },
                ],
                "response_format": {
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": schema,
                },
                "generation_config": {
                    "thinking_level": eff_thinking,
                },
                "store": False,
            }
            if service_tier and service_tier != "standard":
                kwargs["service_tier"] = service_tier
            interaction = cli.interactions.create(**kwargs)
            raw_text = interaction.output_text or ""
            _save(attempt, output_text=raw_text, interaction=tv._interaction_dump(interaction))
            saved = True
            parsed = QueuePageExtraction.model_validate_json(raw_text)
            in_tok, billed_out, thought_tok = extract_usage_tokens(getattr(interaction, "usage", None))
            return parsed, in_tok, billed_out, thought_tok
        except Exception as exc:
            last_err = exc
            msg = str(exc).lower()
            if not saved:
                _save(attempt, error_type=type(exc).__name__, error=str(exc))
            if "402" in msg or "payment_required" in msg or "prepayment credits are depleted" in msg:
                raise RuntimeError(f"BILLING_402: {exc}") from exc
            if "monthly spending cap" in msg or "project spend cap" in msg:
                raise RuntimeError(f"BILLING_SPEND_CAP: {exc}") from exc
            if "recitation" in msg or "prohibited_content" in msg:
                return refused_queue_page(), 0, 0, 0
            if attempt + 1 < max_retries:
                backoff = min(2.0 * (2**attempt), 30.0) + random.uniform(0.1, 0.9)
                time.sleep(backoff)
    raise RuntimeError(f"Gemini extraction failed after {max_retries} attempts: {last_err}") from last_err


def serialize_queue_item_artifacts(
    qitem: QueueExtractedItem,
    queue_row: dict[str, Any],
    out_dir: Path,
    folder_key: str,
    item_idx: int,
    model: str,
    ocr_rel_paths: list[str],
) -> tuple[Path, Path, dict[str, Any]]:
    """Serialize via `transcribe_vision.serialize_table_artifacts` and attach queue metadata."""
    # Ensure page_sha256 is populated for downstream compatibility
    compat_item = dict(queue_row)
    compat_item["page_sha256"] = queue_row.get("triage_sha256") or queue_row.get("render_sha256")
    csv_path, meta_path = tv.serialize_table_artifacts(
        table=qitem,
        item=compat_item,
        out_dir=out_dir,
        folder_key=folder_key,
        table_idx=item_idx,
        model=model,
        ocr_rel_paths=ocr_rel_paths,
    )
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    is_approx = bool(qitem.is_approximate or qitem.source_kind == "chart_axis_read")
    meta.update(
        {
            "source_kind": qitem.source_kind,
            "is_approximate": is_approx,
            "time_span": qitem.time_span.strip(),
            "headline_finding": qitem.headline_finding.strip(),
            "queue_rank": int(queue_row["queue_rank"]),
            "overall_rank": int(queue_row.get("overall_rank") or queue_row["queue_rank"]),
            "composite_rank_score": float(queue_row.get("composite_rank_score") or 0.0),
            "public_interest_topic": str(queue_row.get("public_interest_topic") or ""),
            "canonical_agency": str(queue_row.get("canonical_agency") or queue_row.get("source") or ""),
            "canonical_agency_slug": str(queue_row.get("canonical_agency_slug") or ""),
            "reference": str(queue_row.get("reference") or ""),
            "triage_kind": str(queue_row.get("triage_kind") or ""),
            "render_sha256": str(queue_row.get("render_sha256") or ""),
            "triage_sha256": str(queue_row.get("triage_sha256") or ""),
        }
    )

    verify_res: dict[str, Any] = {"status": "na_approx", "ocr": "", "row_sums": "", "col_totals": "", "detail": ""}
    eff_source_kind = qitem.source_kind
    if qitem.source_kind in ("table", "chart_labeled"):
        try:
            verify_res = vt.check_table(csv_path.as_posix()[:-4], meta)
        except Exception as exc:
            verify_res = {"status": "error", "ocr": "", "row_sums": "", "col_totals": "", "detail": str(exc)[:200]}
        # Auto-downgrade chart_labeled -> chart_axis_read if >50% of numeric values are absent from OCR/text
        if qitem.source_kind == "chart_labeled":
            m_ocr = re.match(r"fail \((\d+)/(\d+)\)", str(verify_res.get("ocr") or ""))
            if m_ocr:
                miss_n, tot_n = int(m_ocr.group(1)), int(m_ocr.group(2))
                if tot_n >= 4 and (miss_n / tot_n) > 0.50:
                    eff_source_kind = "chart_axis_read"
                    is_approx = True
                    meta["source_kind"] = eff_source_kind
                    meta["is_approximate"] = True
                    meta["notes"] = (meta["notes"] + " [auto-reclassified from chart_labeled: >50% values axis-read]").strip()
                    verify_res["status"] = "na_approx"
    meta["verification"] = verify_res
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    # Read back normalized CSV dimensions
    with csv_path.open("r", encoding="utf-8", newline="") as cf:
        reader = list(csv.reader(cf))
    norm_cols = reader[0] if reader else []
    n_rows = max(0, len(reader) - 1)
    n_cols = len(norm_cols)

    item_summary = {
        "item_idx": item_idx,
        "source_kind": eff_source_kind,
        "is_approximate": is_approx,
        "title": meta["title"],
        "units": meta["units"],
        "time_span": meta["time_span"],
        "headline_finding": meta["headline_finding"],
        "notes": meta["notes"],
        "columns": norm_cols,
        "n_rows": n_rows,
        "n_cols": n_cols,
        "csv_path": csv_path.as_posix(),
        "meta_path": meta_path.as_posix(),
        "verify_status": verify_res.get("status", ""),
        "verify_ocr": verify_res.get("ocr", ""),
        "verify_row_sums": verify_res.get("row_sums", ""),
        "verify_col_totals": verify_res.get("col_totals", ""),
        "verify_detail": str(verify_res.get("detail") or "")[:200],
    }
    return csv_path, meta_path, item_summary


def load_extractions_jsonl(path: Path) -> list[dict[str, Any]]:
    """Load deduplicated extraction records from JSONL (last write wins per render_sha256)."""
    if not path.exists():
        return []
    by_key: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for idx, line in enumerate(fh):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            key = str(rec.get("render_sha256") or f"{rec.get('rel_path')}|{rec.get('page')}|{idx}")
            if key not in by_key:
                order.append(key)
            by_key[key] = rec
    return [by_key[k] for k in order]


def _dataset_compelling_score(row: dict[str, Any]) -> float:
    """Rank extracted datasets for `top_15_datasets` favoring exact verified rich tables & charts."""
    score = float(row.get("composite_rank_score") or 0.0)
    sk = str(row.get("source_kind") or "")
    vs = str(row.get("verify_status") or "")
    n_rows = int(row.get("n_rows") or 0)
    n_cols = int(row.get("n_cols") or 0)
    has_ts = bool(str(row.get("time_span") or "").strip())
    has_headline = len(str(row.get("headline_finding") or "").strip()) >= 20

    if sk == "table":
        score += 18.0
    elif sk == "chart_labeled":
        score += 14.0
    else:
        score += 2.0

    if vs == "pass":
        score += 8.0
    elif vs == "check":
        score += 3.0
    elif vs == "flag":
        score -= 6.0

    if n_rows >= 4 and n_cols >= 3:
        score += 6.0
    elif n_rows >= 3 and n_cols >= 2:
        score += 3.0
    elif n_rows < 2 or n_cols < 2:
        score -= 15.0

    if has_ts:
        score += 4.0
    if has_headline:
        score += 2.0
    return round(score, 3)


def seed_run_checkpoint(seed_ckpt: Path | None, run_ckpt: Path) -> set[str]:
    """Ensure records from `seed_ckpt` exist in `run_ckpt` (deduped by render_sha256) and return seeded keys."""
    if not seed_ckpt or not seed_ckpt.exists():
        return set()
    seed_records = load_extractions_jsonl(seed_ckpt)
    seed_keys: set[str] = set()
    for rec in seed_records:
        k = str(rec.get("render_sha256") or f"{rec.get('rel_path')}|{rec.get('page')}")
        if k:
            seed_keys.add(k)

    if seed_ckpt.resolve() == run_ckpt.resolve():
        return seed_keys

    existing_records = load_extractions_jsonl(run_ckpt)
    existing_keys = {
        str(rec.get("render_sha256") or f"{rec.get('rel_path')}|{rec.get('page')}")
        for rec in existing_records
    }
    to_append = [
        rec for rec in seed_records
        if str(rec.get("render_sha256") or f"{rec.get('rel_path')}|{rec.get('page')}") not in existing_keys
    ]
    if to_append:
        run_ckpt.parent.mkdir(parents=True, exist_ok=True)
        with run_ckpt.open("a", encoding="utf-8") as fh:
            for rec in to_append:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return seed_keys


def _select_top_diverse_datasets(rows: list[dict[str, Any]], top_n: int = 15) -> list[dict[str, Any]]:
    """Select top N diverse datasets across docs/agencies."""
    scored_candidates: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        if row["n_rows"] < 2 or row["n_cols"] < 2:
            continue
        scored_candidates.append((_dataset_compelling_score(row), row))
    scored_candidates.sort(key=lambda pair: (-pair[0], pair[1]["queue_rank"], pair[1]["item_idx"]))

    chosen: list[dict[str, Any]] = []
    doc_counts = Counter()
    agency_counts = Counter()
    for sc, row in scored_candidates:
        if len(chosen) >= top_n:
            break
        did = row["doc_id"] or row["rel_path"]
        ag = row["canonical_agency"]
        if doc_counts[did] >= 1 or agency_counts[ag] >= 3:
            continue
        doc_counts[did] += 1
        agency_counts[ag] += 1
        chosen.append(_format_top_dataset(row, sc, len(chosen) + 1))

    used_csvs = {d["csv_path"] for d in chosen}
    for sc, row in scored_candidates:
        if len(chosen) >= top_n:
            break
        if row["csv_path"] in used_csvs:
            continue
        did = row["doc_id"] or row["rel_path"]
        if doc_counts[did] >= 2:
            continue
        doc_counts[did] += 1
        used_csvs.add(row["csv_path"])
        chosen.append(_format_top_dataset(row, sc, len(chosen) + 1))
    return chosen


def _verification_pass_rate(verify_counts: Counter[str]) -> float | None:
    passed = int(verify_counts.get("pass", 0))
    flagged = int(verify_counts.get("flag", 0))
    verifiable = passed + flagged
    if verifiable == 0:
        return None
    return round(100.0 * passed / verifiable, 2)


def build_catalog_and_summary(
    records: list[dict[str, Any]],
    queue_stats: dict[str, int],
    catalog_parquet: Path,
    summary_json: Path,
    runtime_seconds: float | None = None,
    model: str = "",
    repair_model: str = "",
    service_tier: str = "flex",
    budget_cap_usd: float = 2.20,
    seed_keys: set[str] | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Build flattened `catalog.parquet` and summary JSON from extraction records."""
    flat_rows: list[dict[str, Any]] = []
    new_flat_rows: list[dict[str, Any]] = []
    status_counts = Counter()
    kind_counts = Counter()
    verify_counts = Counter()
    new_status_counts = Counter()
    new_kind_counts = Counter()
    new_verify_counts = Counter()
    agency_stats: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"pages": 0, "extracted_pages": 0, "items": 0, "tables": 0, "charts_labeled": 0, "charts_axis_read": 0, "rows": 0, "cost_usd": 0.0}
    )

    total_in = 0
    total_out = 0
    total_thought = 0
    total_cost = 0.0
    repaired_pages = 0
    latencies: list[float] = []

    seed_set = seed_keys or set()
    new_pages = 0
    new_succeeded = 0
    new_in = 0
    new_out = 0
    new_thought = 0
    new_cost = 0.0
    new_repaired = 0
    new_agencies: set[str] = set()

    for rec in records:
        rec_key = str(rec.get("render_sha256") or f"{rec.get('rel_path')}|{rec.get('page')}")
        is_new = rec_key not in seed_set
        st = str(rec.get("page_status") or "unknown")
        status_counts[st] += 1
        r_in = int(rec.get("input_tokens") or 0)
        r_out = int(rec.get("output_tokens") or 0)
        r_th = int(rec.get("thought_tokens") or 0)
        total_in += r_in
        total_out += r_out
        total_thought += r_th
        c = float(rec.get("cost_usd") or 0.0)
        total_cost += c
        if rec.get("repaired"):
            repaired_pages += 1
        if rec.get("latency_ms") is not None:
            latencies.append(float(rec["latency_ms"]))

        agency = str(rec.get("canonical_agency") or rec.get("source") or "Unknown")
        ag = agency_stats[agency]
        ag["pages"] += 1
        ag["cost_usd"] += c
        items = rec.get("items") or []
        if st == "extracted" and items:
            ag["extracted_pages"] += 1

        if is_new:
            new_pages += 1
            new_status_counts[st] += 1
            new_in += r_in
            new_out += r_out
            new_thought += r_th
            new_cost += c
            new_agencies.add(agency)
            if rec.get("repaired"):
                new_repaired += 1
            if st == "extracted" and items:
                new_succeeded += 1

        for it in items:
            sk = str(it.get("source_kind") or "table")
            kind_counts[sk] += 1
            vs = str(it.get("verify_status") or "")
            if vs:
                verify_counts[vs] += 1
            if is_new:
                new_kind_counts[sk] += 1
                if vs:
                    new_verify_counts[vs] += 1
            nr = int(it.get("n_rows") or 0)
            nc = int(it.get("n_cols") or 0)
            ag["items"] += 1
            ag["rows"] += nr
            if sk == "table":
                ag["tables"] += 1
            elif sk == "chart_labeled":
                ag["charts_labeled"] += 1
            else:
                ag["charts_axis_read"] += 1

            flat_row = {
                "queue_rank": int(rec.get("queue_rank") or 0),
                "overall_rank": int(rec.get("overall_rank") or 0),
                "composite_rank_score": float(rec.get("composite_rank_score") or 0.0),
                "canonical_agency": agency,
                "canonical_agency_slug": str(rec.get("canonical_agency_slug") or ""),
                "source": str(rec.get("source") or ""),
                "reference": str(rec.get("reference") or ""),
                "doc_id": str(rec.get("doc_id") or ""),
                "doc_title": str(rec.get("doc_title") or ""),
                "rel_path": str(rec.get("rel_path") or ""),
                "page": int(rec.get("page") or 0),
                "triage_kind": str(rec.get("triage_kind") or ""),
                "public_interest_topic": str(rec.get("public_interest_topic") or ""),
                "item_idx": int(it.get("item_idx") or 1),
                "source_kind": sk,
                "is_approximate": bool(it.get("is_approximate", sk == "chart_axis_read")),
                "title": str(it.get("title") or ""),
                "units": str(it.get("units") or ""),
                "time_span": str(it.get("time_span") or ""),
                "n_rows": nr,
                "n_cols": nc,
                "columns_json": json.dumps(it.get("columns") or [], ensure_ascii=False),
                "headline_finding": str(it.get("headline_finding") or ""),
                "notes": str(it.get("notes") or ""),
                "verify_status": vs,
                "verify_ocr": str(it.get("verify_ocr") or ""),
                "verify_row_sums": str(it.get("verify_row_sums") or ""),
                "verify_col_totals": str(it.get("verify_col_totals") or ""),
                "csv_path": str(it.get("csv_path") or ""),
                "meta_path": str(it.get("meta_path") or ""),
                "model": str(rec.get("model") or model),
                "repaired": bool(rec.get("repaired")),
                "cost_usd": round(c, 6),
                "render_sha256": str(rec.get("render_sha256") or ""),
                "is_new_batch": is_new,
            }
            flat_rows.append(flat_row)
            if is_new:
                new_flat_rows.append(flat_row)

    catalog_df = pd.DataFrame(flat_rows)
    catalog_parquet.parent.mkdir(parents=True, exist_ok=True)
    if len(catalog_df) > 0:
        catalog_df = catalog_df.sort_values(["queue_rank", "item_idx"], ascending=[True, True]).reset_index(drop=True)
        pq.write_table(pa.Table.from_pandas(catalog_df, preserve_index=False), catalog_parquet, compression="snappy")
    else:
        empty_schema = pa.schema([("queue_rank", pa.int64()), ("title", pa.string())])
        pq.write_table(pa.Table.from_pylist([], schema=empty_schema), catalog_parquet, compression="snappy")

    top_15 = _select_top_diverse_datasets(flat_rows, top_n=15)
    top_20 = _select_top_diverse_datasets(flat_rows, top_n=20)
    top_20_new = _select_top_diverse_datasets(new_flat_rows, top_n=20)

    n_attempted = len(records)
    n_succeeded = sum(1 for r in records if r.get("page_status") == "extracted" and (r.get("items") or []))
    total_rows = int(sum(r["n_rows"] for r in flat_rows))
    new_total_rows = int(sum(r["n_rows"] for r in new_flat_rows))

    agencies_ranked = sorted(
        (
            {
                "canonical_agency": ag,
                "pages": st["pages"],
                "extracted_pages": st["extracted_pages"],
                "items": st["items"],
                "tables": st["tables"],
                "charts_labeled": st["charts_labeled"],
                "charts_axis_read": st["charts_axis_read"],
                "rows": st["rows"],
                "cost_usd": round(st["cost_usd"], 5),
            }
            for ag, st in agency_stats.items()
        ),
        key=lambda x: (-x["items"], -x["pages"], x["canonical_agency"]),
    )

    lat_summary: dict[str, float] = {}
    if latencies:
        s_lat = sorted(latencies)
        lat_summary = {
            "mean_ms": round(sum(s_lat) / len(s_lat), 1),
            "p50_ms": round(s_lat[len(s_lat) // 2], 1),
            "p95_ms": round(s_lat[min(len(s_lat) - 1, int(len(s_lat) * 0.95))], 1),
        }

    summary: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": model,
        "repair_model": repair_model,
        "service_tier": service_tier,
        "budget_cap_usd": budget_cap_usd,
        "queue_stats": queue_stats,
        "pages_attempted": n_attempted,
        "pages_succeeded_with_data": n_succeeded,
        "extraction_success_rate_pct": round(100.0 * n_succeeded / max(n_attempted, 1), 2),
        "page_status_counts": dict(status_counts),
        "repaired_pages": repaired_pages,
        "total_items_extracted": len(flat_rows),
        "source_kind_counts": dict(kind_counts),
        "total_rows_extracted": total_rows,
        "verification_status_counts": dict(verify_counts),
        "verification_pass_rate_pct": _verification_pass_rate(verify_counts),
        "new_batch": {
            "seed_pages_reused": len(seed_set),
            "pages_attempted": new_pages,
            "pages_succeeded_with_data": new_succeeded,
            "extraction_success_rate_pct": round(100.0 * new_succeeded / max(new_pages, 1), 2),
            "page_status_counts": dict(new_status_counts),
            "repaired_pages": new_repaired,
            "total_items_extracted": len(new_flat_rows),
            "source_kind_counts": dict(new_kind_counts),
            "total_rows_extracted": new_total_rows,
            "verification_status_counts": dict(new_verify_counts),
            "verification_pass_rate_pct": _verification_pass_rate(new_verify_counts),
            "agencies_covered_n": len(new_agencies),
            "tokens": {
                "input_tokens": new_in,
                "billed_output_tokens": new_out,
                "thought_tokens": new_thought,
            },
            "exact_cost_usd": round(new_cost, 6),
            "mean_cost_per_page_usd": round(new_cost / max(new_pages, 1), 6),
        },
        "agencies_covered_n": len(agencies_ranked),
        "agencies_breakdown": agencies_ranked,
        "tokens": {
            "input_tokens": total_in,
            "billed_output_tokens": total_out,
            "thought_tokens": total_thought,
            "mean_input_per_page": round(total_in / max(n_attempted, 1), 1),
            "mean_output_per_page": round(total_out / max(n_attempted, 1), 1),
        },
        "exact_cost_usd": round(total_cost, 6),
        "mean_cost_per_page_usd": round(total_cost / max(n_attempted, 1), 6),
        "runtime_seconds": round(runtime_seconds, 2) if runtime_seconds is not None else None,
        "latency": lat_summary,
        "artifacts": {
            "extractions_jsonl": (catalog_parquet.parent / "extractions.jsonl").as_posix(),
            "catalog_parquet": catalog_parquet.as_posix(),
            "summary_json": summary_json.as_posix(),
        },
        "top_15_datasets": top_15,
        "top_20_datasets": top_20,
        "top_20_new_datasets": top_20_new,
    }
    summary_json.parent.mkdir(parents=True, exist_ok=True)
    summary_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return catalog_df, summary


def _format_top_dataset(row: dict[str, Any], score: float, rank_idx: int) -> dict[str, Any]:
    foi_id = row["reference"].strip() or Path(row["rel_path"]).stem
    return {
        "rank": rank_idx,
        "compelling_score": score,
        "agency": row["canonical_agency"],
        "foi_id": foi_id,
        "doc_id": row["doc_id"],
        "rel_path": row["rel_path"],
        "page": row["page"],
        "queue_rank": row["queue_rank"],
        "composite_rank_score": round(row["composite_rank_score"], 3),
        "topic": row["public_interest_topic"],
        "source_kind": row["source_kind"],
        "is_approximate": row["is_approximate"],
        "title": row["title"],
        "units": row["units"],
        "dimensions": f"{row['n_rows']} x {row['n_cols']}",
        "n_rows": row["n_rows"],
        "n_cols": row["n_cols"],
        "time_span": row["time_span"],
        "headline_numbers": row["headline_finding"],
        "verify_status": row["verify_status"],
        "verify_ocr": row["verify_ocr"],
        "csv_path": row["csv_path"],
        "meta_path": row["meta_path"],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Phase-2 structured table/chart extraction from phase2_clean_queue.parquet")
    ap.add_argument("--queue-parquet", type=Path, default=DEFAULT_QUEUE_PARQUET)
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    ap.add_argument("--summary-json", type=Path, default=DEFAULT_SUMMARY_JSON)
    ap.add_argument("--prior-ckpt", type=Path, default=DEFAULT_PRIOR_CKPT)
    ap.add_argument(
        "--seed-ckpt",
        type=Path,
        default=None,
        help="Optional prior queue extractions.jsonl (e.g. phase2_top500/extractions.jsonl) to seed into out-dir at $0.00 cost",
    )
    ap.add_argument("--limit", type=int, default=500, help="Max NEW uncached pages to extract (default 500)")
    ap.add_argument("--workers", type=int, default=12, help="Concurrent API workers (default 12)")
    ap.add_argument("--ocr-workers", type=int, default=4, help="Concurrent RapidOCR CPU worker instances (default 4)")
    ap.add_argument("--model", default="gemini-3.5-flash-lite", help="Pass-1 Gemini model ID")
    ap.add_argument("--repair-model", default="gemini-3.8-flash", help="Escalation model for failed table checks")
    ap.add_argument("--service-tier", default="flex", choices=["flex", "standard"])
    ap.add_argument("--thinking-level", default="minimal", choices=["minimal", "low", "medium", "high"])
    ap.add_argument("--repair-thinking-level", default="low", choices=["minimal", "low", "medium", "high"])
    ap.add_argument("--resolution", default="high", choices=["low", "medium", "high", "ultra_high"])
    ap.add_argument("--vision-dpi", type=int, default=200)
    ap.add_argument("--ocr-dpi", type=int, default=216)
    ap.add_argument(
        "--ocr-mode",
        default="auto",
        choices=["auto", "all", "none"],
        help="RapidOCR mode: auto (table-likely pages + lazy on-demand for extracted tables/labeled charts), all, or none",
    )
    ap.add_argument("--no-repair", action="store_true", help="Disable repair escalation on flagged tables")
    ap.add_argument("--skip-ocr", action="store_true", help="Alias for --ocr-mode none")
    ap.add_argument("--max-cost-usd", type=float, default=2.20, help="Hard cumulative USD spend cap (default 2.20)")
    ap.add_argument(
        "--max-spend-usd",
        type=float,
        default=None,
        help="Hard NEW USD spend cap for this run (excludes prior/seeded checkpoint spend)",
    )
    ap.add_argument("--dry-run", action="store_true", help="Print queue & cost estimate without API calls")
    ap.add_argument("--rebuild-outputs", action="store_true", help="Rebuild catalog.parquet & summary JSON from extractions.jsonl only")
    args = ap.parse_args(argv)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    run_ckpt = args.out_dir / "extractions.jsonl"
    catalog_parquet = args.out_dir / "catalog.parquet"
    seed_keys = seed_run_checkpoint(args.seed_ckpt, run_ckpt)

    queue_df = pd.read_parquet(args.queue_parquet)
    cache_keys = load_existing_cache_keys(
        prior_ckpt=args.prior_ckpt,
        vision_dir=VISION_DIR,
        run_ckpt=run_ckpt,
        scan_meta_json=True,
        root=ROOT,
    )
    selected, queue_stats = select_uncached_queue(
        queue_df=queue_df,
        cache_keys=cache_keys,
        limit=args.limit,
        root=ROOT,
        require_file_exists=True,
    )

    existing_records = load_extractions_jsonl(run_ckpt)
    prior_run_cost = sum(float(r.get("cost_usd") or 0.0) for r in existing_records)
    eff_budget_cap = args.max_spend_usd if args.max_spend_usd is not None else args.max_cost_usd
    cap_tracks_new_only = args.max_spend_usd is not None

    if args.rebuild_outputs:
        _, summary = build_catalog_and_summary(
            records=existing_records,
            queue_stats=queue_stats,
            catalog_parquet=catalog_parquet,
            summary_json=args.summary_json,
            runtime_seconds=None,
            model=args.model,
            repair_model=args.repair_model,
            service_tier=args.service_tier,
            budget_cap_usd=eff_budget_cap,
            seed_keys=seed_keys,
        )
        print(
            f"REBUILT | pages={summary['pages_attempted']} items={summary['total_items_extracted']} "
            f"rows={summary['total_rows_extracted']} cost=${summary['exact_cost_usd']:.4f}"
        )
        return 0

    # Estimate per-page cost conservatively for budget reservation
    est_pass1 = tv.estimate_cost_usd(args.model, 2200, 950, args.service_tier)
    est_repair = tv.estimate_cost_usd(args.repair_model, 3200, 1800, args.service_tier)
    est_total = len(selected) * (est_pass1 + (0.0 if args.no_repair else 0.12 * est_repair))
    cap_label = f"new_cap=${eff_budget_cap:.2f}" if cap_tracks_new_only else f"cum_cap=${eff_budget_cap:.2f}"
    print(
        f"QUEUE | total={queue_stats.get('queue_total', 0)} | prior_reused={queue_stats.get('cache_prior_phase2', 0)} "
        f"| run_ckpt_reused={queue_stats.get('cache_run_ckpt', 0)} (seeded={len(seed_keys)}) "
        f"| uncached_avail={queue_stats.get('eligible_uncached', 0)} "
        f"| selected={len(selected)} | model={args.model} ({args.service_tier}/{args.thinking_level}) "
        f"| prior_run_cost=${prior_run_cost:.4f} | est_new=${est_total:.3f} | {cap_label}",
        flush=True,
    )
    if args.dry_run or not selected:
        return 0

    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        print("ERROR: GEMINI_API_KEY (or GOOGLE_API_KEY) not set in environment", file=sys.stderr)
        return 2

    # Compute multi-PDF reference counts across full queue for clean folder keys
    pdf_by_ref: dict[tuple[str, str], set[str]] = {}
    for src, ref, rel in zip(queue_df["source"], queue_df["reference"], queue_df["rel_path"]):
        r_s = str(ref or "").strip()
        if r_s:
            pdf_by_ref.setdefault((str(src or ""), r_s), set()).add(str(rel or ""))
    multi_ref_counts = Counter({k: len(v) for k, v in pdf_by_ref.items()})

    budget_lock = threading.Lock()
    write_lock = threading.Lock()
    stop_event = threading.Event()
    ocr_pool = _OCRPool(max_workers=args.ocr_workers)
    committed_cost = 0.0 if cap_tracks_new_only else prior_run_cost
    reserved_cost = 0.0
    stats = Counter()
    consecutive_errors = 0
    max_consecutive_errors = 15

    # Reserve conservatively per in-flight pass-1 call so concurrent workers never exceed cap
    pass1_reserve = max(est_pass1 * 2.5, 0.004)
    repair_reserve = max(est_repair * 1.5, 0.008)

    def _try_reserve(amount: float) -> bool:
        nonlocal reserved_cost
        with budget_lock:
            if stop_event.is_set() or (committed_cost + reserved_cost + amount > eff_budget_cap):
                stop_event.set()
                return False
            reserved_cost += amount
            return True

    def _settle(reserved: float, actual: float) -> None:
        nonlocal committed_cost, reserved_cost
        with budget_lock:
            reserved_cost = max(0.0, reserved_cost - reserved)
            committed_cost += actual
            if committed_cost >= eff_budget_cap:
                stop_event.set()

    def process_one(row: dict[str, Any]) -> dict[str, Any]:
        if stop_event.is_set():
            return {"skipped_cap": True}
        if not _try_reserve(pass1_reserve):
            return {"skipped_cap": True}

        t_start = time.perf_counter()
        fkey = tv.doc_folder_key(row, multi_ref_counts)
        src_slug = tv.slug(str(row.get("source") or "unknown"), 80)
        pg = int(row["page"])
        ocr_path = args.out_dir / "ocr" / src_slug / fkey / f"p{pg:04d}.json"
        raw_stem = args.out_dir / "raw_responses" / src_slug / fkey / f"p{pg:04d}"

        # Run RapidOCR upfront on stats pages (or all); lazy on-demand if a chart page yields table/chart_labeled
        eff_ocr_mode = "none" if args.skip_ocr else args.ocr_mode
        run_ocr_here = (
            eff_ocr_mode == "all"
            or (eff_ocr_mode == "auto" and str(row.get("triage_kind") or "") == "stats")
        )
        try:
            jpeg_bytes, rotated, _ocr_nums = render_page_and_ocr_safe(
                pdf_path=str(row["file"]),
                page=pg,
                vision_dpi=args.vision_dpi,
                ocr_dpi=args.ocr_dpi,
                ocr_json_path=ocr_path,
                run_ocr=run_ocr_here,
                ocr_pool=ocr_pool,
            )
            parsed, in_tok, out_tok, thought_tok = call_gemini_extract_queue_page(
                jpeg_bytes=jpeg_bytes,
                item=row,
                model=args.model,
                resolution=args.resolution,
                api_key=api_key,
                service_tier=args.service_tier,
                thinking_level=args.thinking_level,
                raw_path=raw_stem.with_name(raw_stem.name + "_extract"),
            )
        except Exception:
            _settle(pass1_reserve, 0.0)
            raise

        pass1_cost = tv.estimate_cost_usd(args.model, in_tok, out_tok, args.service_tier)
        _settle(pass1_reserve, pass1_cost)
        total_cost = pass1_cost

        # Lazy on-demand OCR when auto mode skipped upfront OCR but the model extracted a verbatim table or labeled chart
        if (
            eff_ocr_mode == "auto"
            and not run_ocr_here
            and parsed.page_status == "extracted"
            and any(it.source_kind in ("table", "chart_labeled") for it in parsed.items)
        ):
            render_page_and_ocr_safe(
                pdf_path=str(row["file"]),
                page=pg,
                vision_dpi=args.vision_dpi,
                ocr_dpi=args.ocr_dpi,
                ocr_json_path=ocr_path,
                run_ocr=True,
                ocr_pool=ocr_pool,
            )
            run_ocr_here = True

        ocr_rel = [ocr_path.as_posix()] if (run_ocr_here and ocr_path.exists()) else []

        def _emit_all(p_obj: QueuePageExtraction, used_model: str) -> tuple[list[tuple[Path, Path]], list[dict[str, Any]]]:
            pairs: list[tuple[Path, Path]] = []
            summaries: list[dict[str, Any]] = []
            if p_obj.page_status == "extracted":
                idx = 0
                for qit in p_obj.items:
                    if not qit.columns or not qit.rows:
                        continue
                    idx += 1
                    cp, mp, isum = serialize_queue_item_artifacts(
                        qitem=qit,
                        queue_row=row,
                        out_dir=args.out_dir,
                        folder_key=fkey,
                        item_idx=idx,
                        model=used_model,
                        ocr_rel_paths=ocr_rel,
                    )
                    pairs.append((cp, mp))
                    summaries.append(isum)
            return pairs, summaries

        pairs, item_summaries = _emit_all(parsed, args.model)
        used_model = args.model
        repaired = False
        first_read_issues: list[str] = []

        # Escalate blind repair ONLY for printed verbatim tables that failed OCR or arithmetic checks
        flagged_tables = [
            it for it in item_summaries
            if it["source_kind"] == "table" and it["verify_status"] == "flag"
        ]
        if flagged_tables and not args.no_repair:
            first_read_issues = [
                f"t{it['item_idx']}: ocr={it['verify_ocr']} rs={it['verify_row_sums']} ct={it['verify_col_totals']} ({it['verify_detail'][:120]})"
                for it in flagged_tables[:10]
            ]
            if _try_reserve(repair_reserve):
                try:
                    parsed2, in2, out2, th2 = call_gemini_extract_queue_page(
                        jpeg_bytes=jpeg_bytes,
                        item=row,
                        model=args.repair_model,
                        resolution="ultra_high",
                        api_key=api_key,
                        extra_hint=tv.REPAIR_HINT,
                        service_tier=args.service_tier,
                        thinking_level=args.repair_thinking_level,
                        raw_path=raw_stem.with_name(raw_stem.name + "_repair"),
                    )
                    rep_cost = tv.estimate_cost_usd(args.repair_model, in2, out2, args.service_tier)
                    _settle(repair_reserve, rep_cost)
                    in_tok += in2
                    out_tok += out2
                    thought_tok += th2
                    total_cost += rep_cost
                    if parsed2.page_status == "extracted" and parsed2.items:
                        for old_cp, old_mp in pairs:
                            old_cp.unlink(missing_ok=True)
                            old_mp.unlink(missing_ok=True)
                        parsed = parsed2
                        used_model = args.repair_model
                        pairs, item_summaries = _emit_all(parsed, used_model)
                        repaired = True
                except Exception as rep_exc:
                    _settle(repair_reserve, 0.0)
                    first_read_issues.append(f"repair_error: {str(rep_exc)[:120]}")

        latency_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
        return {
            "queue_rank": int(row["queue_rank"]),
            "overall_rank": int(row.get("overall_rank") or row["queue_rank"]),
            "composite_rank_score": float(row.get("composite_rank_score") or 0.0),
            "render_sha256": str(row.get("render_sha256") or ""),
            "triage_sha256": str(row.get("triage_sha256") or ""),
            "doc_id": str(row.get("doc_id") or ""),
            "canonical_agency": str(row.get("canonical_agency") or row.get("source") or ""),
            "canonical_agency_slug": str(row.get("canonical_agency_slug") or ""),
            "source": str(row.get("source") or ""),
            "reference": str(row.get("reference") or ""),
            "doc_title": str(row.get("title") or ""),
            "rel_path": str(row.get("rel_path") or ""),
            "page": pg,
            "triage_kind": str(row.get("triage_kind") or ""),
            "public_interest_topic": str(row.get("public_interest_topic") or ""),
            "model": used_model,
            "service_tier": args.service_tier,
            "rotated": rotated,
            "repaired": repaired,
            "first_read_issues": first_read_issues,
            "page_status": parsed.page_status,
            "skip_reason": parsed.skip_reason,
            "n_items": len(item_summaries),
            "items": item_summaries,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "thought_tokens": thought_tok,
            "cost_usd": round(total_cost, 6),
            "latency_ms": latency_ms,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {pool.submit(process_one, r): r for r in selected}
        with run_ckpt.open("a", encoding="utf-8") as ckpt_fh:
            for fut in as_completed(futs):
                r = futs[fut]
                try:
                    rec = fut.result()
                except Exception as exc:
                    stats["errors"] += 1
                    consecutive_errors += 1
                    print(f"ERR qr={r['queue_rank']} {r['rel_path']} p{r['page']}: {exc}", file=sys.stderr, flush=True)
                    if "BILLING_402" in str(exc) or "BILLING_SPEND_CAP" in str(exc) or consecutive_errors >= max_consecutive_errors:
                        print("STOPPING: billing/spend-cap or consecutive error circuit breaker tripped.", file=sys.stderr, flush=True)
                        stop_event.set()
                    continue
                if rec.get("skipped_cap"):
                    stats["skipped_cap"] += 1
                    continue
                consecutive_errors = 0
                with write_lock:
                    ckpt_fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    ckpt_fh.flush()
                    stats["pages"] += 1
                    stats[f"status_{rec['page_status']}"] += 1
                    stats["items"] += int(rec["n_items"])
                    stats["rows"] += sum(int(it.get("n_rows") or 0) for it in rec.get("items") or [])
                    if rec.get("repaired"):
                        stats["repaired"] += 1
                    if stats["pages"] % 10 == 0 or stats["pages"] == len(selected) or len(selected) <= 10:
                        dt = max(time.time() - t0, 0.1)
                        print(
                            f"PROGRESS {stats['pages']}/{len(selected)} | items={stats['items']} rows={stats['rows']} "
                            f"| repaired={stats['repaired']} err={stats['errors']} "
                            f"| {stats['pages']/dt:.2f} pg/s | committed=${committed_cost:.4f}",
                            flush=True,
                        )

    dt = max(time.time() - t0, 0.1)
    all_records = load_extractions_jsonl(run_ckpt)
    _, summary = build_catalog_and_summary(
        records=all_records,
        queue_stats=queue_stats,
        catalog_parquet=catalog_parquet,
        summary_json=args.summary_json,
        runtime_seconds=dt,
        model=args.model,
        repair_model=args.repair_model,
        service_tier=args.service_tier,
        budget_cap_usd=eff_budget_cap,
        seed_keys=seed_keys,
    )
    print(
        f"DONE | new_pages={stats['pages']} total_pages={summary['pages_attempted']} "
        f"| items={summary['total_items_extracted']} rows={summary['total_rows_extracted']} "
        f"| kinds={summary['source_kind_counts']} | verify={summary['verification_status_counts']} "
        f"| agencies={summary['agencies_covered_n']} | elapsed={dt:.1f}s "
        f"| exact_cost=${summary['exact_cost_usd']:.4f} (mean=${summary['mean_cost_per_page_usd']:.5f}/pg)",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

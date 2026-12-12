#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "google-genai",
#   "pydantic",
#   "pypdfium2",
#   "pillow",
#   "rapidocr-onnxruntime",
# ]
# ///
"""Phase 2 structured vision table extractor for deduplicated FOI table pages.

Reads `to_transcribe_dedup.json` (from `scripts/dedup_triage_queue.py`), renders
each unique PDF page via PDFium, runs independent local RapidOCR (288 DPI
grayscale) for verification + auto-orientation detection, calls the Gemini
Interactions API (`client.interactions.create`) with strict Pydantic structured
output, and emits drop-in files compatible with:
  - `python scripts/vision_tools.py verify`
  - `python scripts/build_catalogue.py`
  - `python scripts/build_facts.py`

Output layout:
  <out_dir>/<source>/<key>/p<page:04d>_t<n>.csv
  <out_dir>/<source>/<key>/p<page:04d>_t<n>.meta.json
  <out_dir>/ocr/<source>/<key>/p<page:04d>.json
  <out_dir>/transcribe_ckpt.jsonl
"""

from __future__ import annotations

import argparse
import base64
import csv
import gzip
import hashlib
import io
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

ROOT = Path("C:/dev/foicommons")
DATA = ROOT / "data"
DEFAULT_QUEUE = DATA / "extract" / "vision" / "decisions_triage" / "to_transcribe_dedup.json"
DEFAULT_OUT_DIR = DATA / "extract" / "vision"

# Official USD per 1M tokens (Standard tier) from Gemini Developer API Pricing (Dec 2026).
# Flex / Batch inference is 50% of Standard.
MODEL_PRICING_PER_M: dict[str, tuple[float, float]] = {
    "gemini-4-carbon": (4.00, 20.00),
    "gemini-4-argon": (4.00, 20.00),
    "gemini-4-neon": (3.00, 15.00),
    "gemini-4-hydrogen": (1.50, 7.50),       # cheapest Gemini 4 ($0.75/$3.75 on flex)
    "gemini-3.8-flash": (0.75, 3.75),        # promo through 2026-12-31 ($0.375/$1.875 on flex; $1.50/$7.50 Jan 1)
    "gemini-3.6-flash": (0.75, 3.75),        # promo through 2026-12-31 ($0.375/$1.875 on flex)
    "gemini-3.5-flash-lite": (0.30, 2.50),   # $0.15/$1.25 on flex
}

MINIMAL_THINKING_SUPPORTED = {
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
}

SYSTEM_PROMPT = """You are an exact statistical table transcriber for Australian Freedom of Information (FOI) releases.

Inspect the rendered PDF page carefully and extract EVERY statistical / administrative data table (counts, dollar amounts, percentages, rates, waiting times, caseloads, staffing, budgets, funding, or measurements broken down by category, region, or time period).

Classification (`page_status`):
- "tables": page contains 1 or more statistical / administrative tables to transcribe.
- "no_tables": page has only prose, emails, schedules of documents, forms, org charts, blank pages, or non-statistical checklists.
- "research_table": page contains only regression/econometric model output or academic survey-methodology tables (do not transcribe).
- "redacted_or_unreadable": table numbers are almost entirely redacted/blacked out or completely illegible.

Strict transcription rules when `page_status == "tables"`:
1. Tidy rectangular format: single header row of short `snake_case` column names (`columns`), and `rows` as a list of string lists where EVERY row has the EXACT same length as `columns`.
2. One observation per row: repeat group/category labels down every row (never leave merged-cell blanks).
3. Copy numbers VERBATIM without thousands commas, `$`, or `%` (e.g. write `12345` not `12,345`, `45.2` not `45.2%`, `1200.50` keeping printed trailing zeros). Keep financial years formatted with a hyphen like `2018-19` (never `201819`). Put units (`$`, `$000`, `%`, `recipients`, etc.) in `units` or column names.
4. Preserve suppression/redaction markers verbatim: `<5`, `<20`, `n.p.`, `redacted`, `n/a`, `-`.
5. Printed TOTAL ROWS: OMIT printed total/subtotal rows from `rows`, and record them in `col_totals` so arithmetic can be verified independently.
6. Printed TOTAL COLUMNS: KEEP printed total columns in `columns`/`rows`, and declare the addition rule in `row_sums` (`parts` + `total`).
7. NEVER guess, interpolate, or alter a digit to make a sum pass. Transcribe exactly what is printed. If a digit is unclear, note it in `notes`.
"""


class RowSumRule(BaseModel):
    parts: list[str] = Field(description="Column names whose values sum to `total` on each row.")
    total: str = Field(description="Name of the printed total column.")
    tol: float = Field(default=0.0, description="Allowed rounding tolerance (0 for exact counts).")
    skip: str | None = Field(default=None, description="Optional regex on first column for rows to skip (e.g. '^Average').")


class ColTotalEntry(BaseModel):
    group: str = Field(description="Group label matching `group_by` column, or 'all' when `group_by` is null.")
    value: str = Field(description="Printed total value as text without commas/$ or %.")


class ColTotalRule(BaseModel):
    col: str = Field(description="Column name summed down rows.")
    group_by: str | None = Field(default=None, description="Grouping column name, or null for grand total over all rows.")
    totals: list[ColTotalEntry] = Field(description="Printed totals per group (or single 'all' entry for grand total).")
    tol: float = Field(default=0.0, description="Allowed rounding tolerance (0 for exact counts).")


class ExtractedTable(BaseModel):
    title: str = Field(description="Concise descriptive table title including period/scope if shown.")
    units: str = Field(default="", description="Units of numeric columns (e.g. 'counts', '$000', 'percent').")
    notes: str = Field(default="", description="Footnotes, suppression notes, or caveats printed with the table.")
    columns: list[str] = Field(description="Short snake_case column headers.")
    rows: list[list[str]] = Field(description="Data rows (omitting printed total rows); each row has len == len(columns).")
    row_sums: list[RowSumRule] = Field(default_factory=list, description="Horizontal addition rules for printed total columns.")
    col_totals: list[ColTotalRule] = Field(default_factory=list, description="Vertical total rules for omitted printed total rows.")


class PageExtraction(BaseModel):
    page_status: Literal["tables", "no_tables", "research_table", "redacted_or_unreadable"]
    skip_reason: str = Field(default="", description="Brief reason if page_status != 'tables'.")
    tables: list[ExtractedTable] = Field(default_factory=list)


def slug(s: str, n: int = 60) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s or "").strip("_")[:n] or "x"


def estimate_cost_usd(model: str, in_tokens: int, out_tokens: int, service_tier: str = "standard") -> float:
    in_p, out_p = MODEL_PRICING_PER_M.get(model, (1.50, 7.50))
    mult = 0.5 if service_tier == "flex" else 1.0
    return mult * ((in_tokens / 1_000_000.0) * in_p + (out_tokens / 1_000_000.0) * out_p)


def resolve_thinking_level(model: str, requested: str) -> str:
    """Map 'minimal' -> 'low' on Gemini 4 / 3.8 models that do not support 'minimal'."""
    if requested == "minimal" and model not in MINIMAL_THINKING_SUPPORTED:
        return "low"
    return requested


def count_ocr_numeric_tokens(ocr_res: list[Any]) -> int:
    """Count distinct numeric tokens (digits/counts/money/%) found by local RapidOCR."""
    n = 0
    for item in ocr_res or []:
        txt = str(item[1]) if len(item) > 1 else ""
        n += len(re.findall(r"\d+(?:[.,]\d+)?", txt))
    return n


def doc_folder_key(item: dict[str, Any], multi_ref_counts: Counter[tuple[str, str]]) -> str:
    src = item.get("source") or "unknown"
    ref = (item.get("reference") or "").strip()
    stem = Path(item.get("rel_path") or item.get("file") or "doc.pdf").stem
    if not ref:
        return slug(stem)
    key = slug(ref)
    if multi_ref_counts[(src, ref)] > 1:
        key = f"{key}__{slug(stem, 40)}"
    return key


def normalize_cell(v: Any) -> str:
    if v is None:
        return ""
    s = str(v).strip()
    # Strip thousands separators / $ / % only on pure numeric cells
    s_compact = s.replace(" ", "")
    if re.fullmatch(r"\(?-?\$?\d[\d,]*(\.\d+)?%?\)?", s_compact):
        return s_compact.replace(",", "").replace("$", "").replace("%", "")
    return s


def serialize_table_artifacts(
    table: ExtractedTable,
    item: dict[str, Any],
    out_dir: Path,
    folder_key: str,
    table_idx: int,
    model: str,
    ocr_rel_paths: list[str],
) -> tuple[Path, Path]:
    """Write <out_dir>/<source>/<key>/p<page:04d>_t<n>.csv and .meta.json."""
    src = slug(item.get("source") or "unknown", 80)
    page = int(item["page"])
    tdir = out_dir / src / folder_key
    tdir.mkdir(parents=True, exist_ok=True)
    stem = f"p{page:04d}_t{table_idx}"
    csv_path = tdir / f"{stem}.csv"
    meta_path = tdir / f"{stem}.meta.json"

    cols = [re.sub(r"[^a-z0-9_]+", "_", c.strip().lower()).strip("_") or f"col_{i+1}" for i, c in enumerate(table.columns)]
    # Deduplicate column names cleanly if model repeated one
    seen: dict[str, int] = {}
    uniq_cols: list[str] = []
    for c in cols:
        if c in seen:
            seen[c] += 1
            uniq_cols.append(f"{c}_{seen[c]}")
        else:
            seen[c] = 1
            uniq_cols.append(c)

    col_map = dict(zip(table.columns, uniq_cols))
    ncols = len(uniq_cols)

    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(uniq_cols)
        for row in table.rows:
            cells = [normalize_cell(x) for x in row[:ncols]]
            if len(cells) < ncols:
                cells.extend([""] * (ncols - len(cells)))
            w.writerow(cells)

    row_sums_meta = []
    for rs in table.row_sums:
        parts = [col_map.get(p, p) for p in rs.parts if col_map.get(p, p) in uniq_cols]
        tot = col_map.get(rs.total, rs.total)
        if len(parts) >= 2 and tot in uniq_cols:
            rule: dict[str, Any] = {"parts": parts, "total": tot, "tol": rs.tol}
            if rs.skip:
                rule["skip"] = rs.skip
            row_sums_meta.append(rule)

    col_totals_meta = []
    for ct in table.col_totals:
        col_name = col_map.get(ct.col, ct.col)
        if col_name not in uniq_cols or not ct.totals:
            continue
        gb = col_map.get(ct.group_by, ct.group_by) if ct.group_by else None
        if gb and gb not in uniq_cols:
            gb = None
        totals_dict = {}
        for entry in ct.totals:
            v_str = normalize_cell(entry.value)
            try:
                v_num: Any = int(v_str) if re.fullmatch(r"-?\d+", v_str) else float(v_str)
            except ValueError:
                v_num = v_str
            totals_dict[entry.group] = v_num
        col_totals_meta.append({
            "col": col_name,
            "group_by": gb,
            "totals": totals_dict,
            "tol": ct.tol,
        })

    rel_pdf = (item.get("rel_path") or "").replace("\\", "/").strip()
    source_pdf = (ROOT / rel_pdf).as_posix() if rel_pdf and not rel_pdf.lower().startswith("c:/") else (item.get("file") or "").replace("\\", "/")

    meta: dict[str, Any] = {
        "source_pdf": source_pdf,
        "pages": [page],
        "title": table.title.strip() or item.get("title") or f"{src} p{page} table {table_idx}",
        "units": table.units.strip(),
        "transcriber": f"{model} (vision structured)",
        "notes": table.notes.strip(),
        "ocr": ocr_rel_paths,
        "row_sums": row_sums_meta,
        "col_totals": col_totals_meta,
        "page_sha256": item.get("page_sha256"),
        "doc_id": item.get("doc_id"),
    }
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return csv_path, meta_path


_OCR_ENGINE: Any = None
_OCR_LOCK = threading.Lock()
_CLIENT_LOCAL = threading.local()
_PDFIUM_LOCK = threading.Lock()


def _get_ocr():
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR
        # Cap ONNX thread pool so background runs never starve the host laptop or local CI runner
        _OCR_ENGINE = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
    return _OCR_ENGINE


def _get_client(api_key: str | None = None):
    cli = getattr(_CLIENT_LOCAL, "client", None)
    if cli is None:
        from google import genai
        cli = genai.Client(api_key=api_key) if api_key else genai.Client()
        _CLIENT_LOCAL.client = cli
    return cli


def _is_sideways(ocr_res: list[Any]) -> bool:
    """Detect 90-degree rotated pages where most OCR text boxes are taller than wide."""
    if not ocr_res:
        return False
    tall = 0
    total = 0
    for box, txt, _ in ocr_res:
        if len(str(txt).strip()) < 3:
            continue
        xs = [pt[0] for pt in box]
        ys = [pt[1] for pt in box]
        w = max(xs) - min(xs)
        h = max(ys) - min(ys)
        if h > 1.5 * max(w, 1.0):
            tall += 1
        total += 1
    return total >= 6 and (tall / total) > 0.55


def render_page_and_ocr(
    pdf_path: str,
    page: int,
    vision_dpi: int,
    ocr_dpi: int,
    ocr_json_path: Path | None,
    run_ocr: bool,
) -> tuple[bytes, bool, int]:
    """Render page via PDFium, optionally run RapidOCR (writing JSON), auto-rotate if sideways.

    Returns (jpeg_bytes_for_gemini, rotated_90, ocr_numeric_tokens).
    """
    import pypdfium2 as pdfium
    from PIL import Image

    # PDFium's C++ runtime is not thread-safe; serialize open+render (~20ms/page)
    with _PDFIUM_LOCK:
        doc = pdfium.PdfDocument(pdf_path)
        try:
            pg = doc[page - 1]
            im_ocr = None
            if run_ocr and ocr_json_path is not None and not ocr_json_path.exists():
                bm_ocr = pg.render(scale=ocr_dpi / 72.0)
                im_ocr = bm_ocr.to_pil().convert("RGB")
            bm_vis = pg.render(scale=vision_dpi / 72.0)
            im_vis = bm_vis.to_pil().convert("RGB")
        finally:
            doc.close()

    rotated = False
    ocr_res: list[Any] = []
    if run_ocr and ocr_json_path is not None:
        if im_ocr is not None:
            # Serialize ONNX RapidOCR through one shared model (~0.25s/pg) so high
            # API concurrency (--workers 16-24 for Flex) never spawns 24x RAM/CPU pools
            with _OCR_LOCK:
                ocr = _get_ocr()
                res, _ = ocr(im_ocr)
                res = res or []
                if _is_sideways(res):
                    rotated = True
                    im_rot = im_ocr.rotate(-90, expand=True)
                    res2, _ = ocr(im_rot)
                    if res2 and len(res2) >= len(res):
                        res = res2
            ocr_res = res
            ocr_json_path.parent.mkdir(parents=True, exist_ok=True)
            ocr_json_path.write_text(json.dumps(res), encoding="utf-8")
        elif ocr_json_path.exists():
            try:
                ocr_res = json.loads(ocr_json_path.read_text(encoding="utf-8"))
                rotated = _is_sideways(ocr_res)
            except Exception:
                ocr_res = []
                rotated = False

    ocr_nums = count_ocr_numeric_tokens(ocr_res) if run_ocr else -1
    if rotated:
        im_vis = im_vis.rotate(-90, expand=True)
    if max(im_vis.size) > 2200:
        im_vis.thumbnail((2200, 2200), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    im_vis.save(buf, format="JPEG", quality=85, optimize=True)
    return buf.getvalue(), rotated, ocr_nums


# The API refused the page (a recitation or content block). Nothing is known about the page itself, so it is
# not "redacted_or_unreadable"; 258 pages were stored that way until 11 December 2026. This status is set by
# the script only: it is not in the schema the model fills in, so the model cannot choose it.
MODEL_REFUSED = "model_refused"


def refused_page(reason: str = "gemini_recitation_block") -> PageExtraction:
    return PageExtraction.model_construct(page_status=MODEL_REFUSED, skip_reason=reason, tables=[])


# The second read of a page whose first read failed a check. It is told only that a check flagged the page:
# no cell, no value, no sum. Until 12 December 2026 it was given the failing cells and sums, which lets a
# model change a digit until the sum works (640 published tables passed only after such a repair).
REPAIR_HINT = (
    "An automatic check flagged the first transcription of this page. It may be wrong anywhere on the page. "
    "Transcribe the page again from the image alone, reading every digit carefully (watch for dropped "
    "digits, misaligned columns and subtotal columns). Copy what is printed even where the printed figures "
    "do not add up: never change a number to make a total work."
)


def is_refused(ckpt_row: dict[str, Any]) -> bool:
    """A checkpoint row for a page the API refused, under the current status or the pre-11-December label."""
    return (ckpt_row.get("page_status") == MODEL_REFUSED
            or "recitation_block" in str(ckpt_row.get("skip_reason") or ""))


def save_raw_response(raw_path: Path | None, attempt: int, record: dict[str, Any]) -> Path | None:
    """Write one model reply exactly as received, gzipped, before anything parses it.

    One file per API call (a retry gets its own). A page that fails to parse, is blocked, or later turns
    out wrong can then be re-read without paying for the call again. A failed write is reported and does
    not stop the page: the reply is still parsed and used.
    """
    if raw_path is None:
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = raw_path.with_name(f"{raw_path.name}_{stamp}_a{attempt + 1}.json.gz")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".part")
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            json.dump(record, fh, ensure_ascii=False, default=str)
        tmp.replace(path)
        return path
    except OSError as exc:
        print(f"WARNING: raw model reply not saved to {path}: {exc}", flush=True)
        return None


def _interaction_dump(interaction: Any) -> Any:
    """Everything the API returned, as plain data; falls back to repr if the object cannot be dumped."""
    for name in ("model_dump", "to_dict", "dict"):
        fn = getattr(interaction, name, None)
        if callable(fn):
            try:
                return fn(mode="json") if name == "model_dump" else fn()
            except Exception:
                continue
    return repr(interaction)


def call_gemini_extract(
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
) -> tuple[PageExtraction, int, int]:
    """Call Gemini Interactions API with inline JPEG, Flex tier, thinking_level, and Pydantic schema.

    raw_path: file stem (no extension) under which every reply, and every error, is saved before parsing.
    """
    client = _get_client(api_key)
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    context = (
        f"Source agency: {item.get('source', '')}\n"
        f"Reference: {item.get('reference', '')}\n"
        f"Document title: {item.get('title', '')}\n"
        f"Page: {item.get('page', '')}\n\n"
        f"{SYSTEM_PROMPT}"
    )
    if extra_hint:
        context += f"\n\nVERIFICATION RE-CHECK NOTE:\n{extra_hint}"
    schema = PageExtraction.model_json_schema()
    eff_thinking = resolve_thinking_level(model, thinking_level)

    request_record = {
        "model": model, "resolution": resolution, "service_tier": service_tier, "thinking_level": eff_thinking,
        "prompt": context, "image_sha256": hashlib.sha256(jpeg_bytes).hexdigest(), "image_bytes": len(jpeg_bytes),
        "dedup_key": item.get("dedup_key"), "page_sha256": item.get("page_sha256"), "doc_id": item.get("doc_id"),
        "file": item.get("rel_path"), "page": item.get("page"), "is_repair": bool(extra_hint),
    }

    def _save(attempt: int, **reply: Any) -> None:
        save_raw_response(raw_path, attempt, {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "attempt": attempt + 1,
            "request": request_record, **reply})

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
            interaction = client.interactions.create(**kwargs)
            raw_text = interaction.output_text or ""
            # saved before parsing: a reply that fails validation below is the one most worth keeping
            _save(attempt, output_text=raw_text, interaction=_interaction_dump(interaction))
            saved = True
            parsed = PageExtraction.model_validate_json(raw_text)
            usage = getattr(interaction, "usage", None)
            in_tok = int(getattr(usage, "total_input_tokens", None) or getattr(usage, "input_tokens", 0) or 0)
            out_tok = int(getattr(usage, "total_output_tokens", None) or getattr(usage, "output_tokens", 0) or 0)
            return parsed, in_tok, out_tok
        except Exception as exc:
            last_err = exc
            msg = str(exc).lower()
            if not saved:   # the API call itself failed (block, quota, network): keep what it said
                _save(attempt, error_type=type(exc).__name__, error=str(exc))
            # Stop immediately on billing / quota depletion (HTTP 402) without wasting retries
            if "402" in msg or "payment_required" in msg or "prepayment credits are depleted" in msg:
                raise RuntimeError(f"BILLING_402: {exc}") from exc
            # Do not retry deterministic safety/recitation HTTP 400 blocks (wastes 5x API calls & ~60s)
            if "recitation" in msg or "prohibited_content" in msg:
                return refused_page(), 0, 0
            if attempt + 1 < max_retries:
                time.sleep(min(2.0 * (2**attempt), 30.0))
    raise RuntimeError(f"Gemini extraction failed after {max_retries} attempts: {last_err}") from last_err


def load_checkpoint(ckpt_path: Path) -> tuple[dict[str, dict[str, Any]], int, int, float]:
    done: dict[str, dict[str, Any]] = {}
    tot_in = 0
    tot_out = 0
    tot_cost = 0.0
    if not ckpt_path.exists():
        return done, tot_in, tot_out, tot_cost
    with ckpt_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            k = r.get("dedup_key")
            if k:
                done[k] = r
                ri = int(r.get("input_tokens") or 0)
                ro = int(r.get("output_tokens") or 0)
                tot_in += ri
                tot_out += ro
                if r.get("cost_usd") is not None:
                    tot_cost += float(r["cost_usd"])
                else:
                    tot_cost += estimate_cost_usd(
                        str(r.get("model") or "gemini-4-hydrogen"),
                        ri,
                        ro,
                        str(r.get("service_tier") or "standard"),
                    )
    return done, tot_in, tot_out, tot_cost


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Phase 2 structured Gemini vision table extractor")
    ap.add_argument("--queue", type=Path, default=DEFAULT_QUEUE, help="Deduplicated queue JSON")
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Output vision directory")
    ap.add_argument("--pilot-dir", type=Path, default=None, help="Optional isolated output dir (e.g. data/extract/vision/pilot/gemini_p2)")
    ap.add_argument("--retry-refused", action="store_true",
                    help="Send pages the API refused last time again (default: skip them like any finished page)")
    ap.add_argument("--source", action="append", help="Filter to agency source(s), repeatable")
    ap.add_argument("--min-p-stats", type=float, default=0.50, help="Minimum p_stats threshold (default 0.50)")
    ap.add_argument("--sort-by-p-stats", action="store_true", help="Process highest-confidence p_stats pages first")
    ap.add_argument("--limit", type=int, default=0, help="Max NEW pages to process in this run (0 = unlimited)")
    ap.add_argument("--workers", type=int, default=8, help="Concurrent API workers (default 8)")
    ap.add_argument("--model", default="gemini-3.5-flash-lite", help="Pass-1 Gemini model ID (default gemini-3.5-flash-lite)")
    ap.add_argument("--repair-model", default="gemini-3.8-flash", help="Escalation model when OCR/sum check fails (default gemini-3.8-flash)")
    ap.add_argument("--service-tier", default="flex", choices=["flex", "standard"], help="Gemini inference tier (default flex = 50%% off)")
    ap.add_argument("--thinking-level", default="minimal", choices=["minimal", "low", "medium", "high"], help="Pass-1 thinking level (default minimal)")
    ap.add_argument("--repair-thinking-level", default="low", choices=["minimal", "low", "medium", "high"], help="Repair thinking level (default low)")
    ap.add_argument("--resolution", default="high", choices=["low", "medium", "high", "ultra_high"])
    ap.add_argument("--vision-dpi", type=int, default=200, help="Render DPI for Gemini image (default 200)")
    ap.add_argument("--ocr-dpi", type=int, default=288, help="Render DPI for local RapidOCR (default 288)")
    ap.add_argument("--min-ocr-numbers", type=int, default=6, help="Free local OCR pre-filter: skip API call if fewer numeric tokens (default 6; 0 disables)")
    ap.add_argument("--no-repair", action="store_true", help="Disable automatic ultra_high escalation re-read on OCR/sum failure")
    ap.add_argument("--skip-ocr", action="store_true", help="Skip local RapidOCR generation")
    ap.add_argument("--max-cost-usd", type=float, default=15.0, help="Hard USD spend cap for NEW calls in this run (default 15.0)")
    ap.add_argument("--dry-run", action="store_true", help="Report eligible queue size & estimated cost without API calls")
    ap.add_argument("--verify", action="store_true", help="Run vision_tools.check_table() on every emitted table")
    args = ap.parse_args(argv)

    out_dir = args.pilot_dir if args.pilot_dir else args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    ckpt_path = out_dir / "transcribe_ckpt.jsonl"

    queue = json.loads(args.queue.read_text(encoding="utf-8"))
    sources = {s.strip().lower() for s in args.source} if args.source else None
    multi_ref = Counter((r.get("source", ""), (r.get("reference") or "").strip()) for r in queue if (r.get("reference") or "").strip())
    # Count unique PDFs per (source, ref)
    pdf_by_ref: dict[tuple[str, str], set[str]] = {}
    for r in queue:
        ref = (r.get("reference") or "").strip()
        if ref:
            pdf_by_ref.setdefault((r.get("source", ""), ref), set()).add(r.get("rel_path") or r.get("file") or "")
    multi_ref_counts = Counter({k: len(v) for k, v in pdf_by_ref.items()})

    done, tot_in, tot_out, prev_cost = load_checkpoint(ckpt_path)
    n_refused = sum(1 for r in done.values() if is_refused(r))
    if n_refused:
        print(f"CHECKPOINT | {n_refused} pages the API refused "
              f"({'will be sent again' if args.retry_refused else 'skipped; --retry-refused sends them again'})")
    if args.retry_refused:
        done = {k: r for k, r in done.items() if not is_refused(r)}
    eligible = [
        r for r in queue
        if float(r.get("p_stats") or 0.0) >= args.min_p_stats
        and (
            sources is None
            or (r.get("source") or "").lower() in sources
            or (r.get("canonical_agency_slug") or "").lower() in sources
        )
        and r.get("dedup_key") not in done
        and Path(r["file"]).exists()
    ]
    if args.sort_by_p_stats:
        eligible.sort(key=lambda r: (-float(r.get("p_stats") or 0.0), r.get("source", ""), r.get("rel_path", ""), int(r["page"])))
    if args.limit > 0:
        eligible = eligible[: args.limit]

    est_per_pg = estimate_cost_usd(args.model, 2400, 650, args.service_tier)
    if not args.no_repair:
        est_per_pg += 0.18 * estimate_cost_usd(args.repair_model, 3200, 900, args.service_tier)
    est_add = len(eligible) * est_per_pg
    print(
        f"QUEUE | eligible={len(eligible)} (already_done={len(done)}, min_p_stats={args.min_p_stats}) "
        f"| pass1={args.model} ({args.service_tier}/{args.thinking_level}) -> repair={args.repair_model} "
        f"| prior_cost=${prev_cost:.4f} | est_batch=${est_add:.2f} (~${est_per_pg:.4f}/pg) | run_cap=${args.max_cost_usd:.2f}"
    )
    if args.dry_run or not eligible:
        return 0

    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        print("ERROR: GEMINI_API_KEY (or GOOGLE_API_KEY) not set in environment", file=sys.stderr)
        return 2

    write_lock = threading.Lock()
    stop_event = threading.Event()
    stats = Counter()
    run_cost = 0.0
    emitted_tables: list[tuple[Path, Path]] = []

    sys.path.insert(0, str(ROOT / "scripts"))
    import vision_tools as vt

    def _check_written(pairs: list[tuple[Path, Path]]) -> list[str]:
        issues: list[str] = []
        for cp, mp in pairs:
            meta = json.loads(mp.read_text(encoding="utf-8"))
            res = vt.check_table(cp.as_posix()[:-4], meta)
            bad = [
                f"{k}={res[k]}"
                for k in ("ocr", "row_sums", "col_totals")
                if res.get(k, "").startswith("fail")
            ]
            if bad:
                issues.append(f"{cp.name}: {', '.join(bad)} ({res.get('detail', '')[:200]})")
        return issues

    def process_one(item: dict[str, Any]) -> dict[str, Any]:
        if stop_event.is_set():
            return {"skipped_cap": True}
        fkey = doc_folder_key(item, multi_ref_counts)
        src_slug = slug(item.get("source") or "unknown", 80)
        pg = int(item["page"])
        ocr_path = out_dir / "ocr" / src_slug / fkey / f"p{pg:04d}.json"
        raw_stem = out_dir / "raw_responses" / src_slug / fkey / f"p{pg:04d}"
        jpeg_bytes, rotated, ocr_nums = render_page_and_ocr(
            pdf_path=item["file"],
            page=pg,
            vision_dpi=args.vision_dpi,
            ocr_dpi=args.ocr_dpi,
            ocr_json_path=ocr_path,
            run_ocr=not args.skip_ocr,
        )
        # Zero-API-cost pre-filter: skip pages where local RapidOCR sees virtually no numbers
        if (not args.skip_ocr) and args.min_ocr_numbers > 0 and 0 <= ocr_nums < args.min_ocr_numbers:
            return {
                "dedup_key": item["dedup_key"],
                "page_sha256": item.get("page_sha256"),
                "doc_id": item.get("doc_id"),
                "file": item["rel_path"],
                "source": item.get("source"),
                "page": pg,
                "model": args.model,
                "service_tier": args.service_tier,
                "rotated": rotated,
                "repaired": False,
                "page_status": "no_tables",
                "skip_reason": f"ocr_prefilter_few_numbers ({ocr_nums} < {args.min_ocr_numbers})",
                "n_tables": 0,
                "tables": [],
                "input_tokens": 0,
                "output_tokens": 0,
                "cost_usd": 0.0,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }

        parsed, in_tok, out_tok = call_gemini_extract(
            jpeg_bytes=jpeg_bytes,
            item=item,
            model=args.model,
            resolution=args.resolution,
            api_key=api_key,
            service_tier=args.service_tier,
            thinking_level=args.thinking_level,
            raw_path=raw_stem.with_name(raw_stem.name + "_extract"),
        )
        call_cost = estimate_cost_usd(args.model, in_tok, out_tok, args.service_tier)
        ocr_rel = [ocr_path.as_posix()] if (not args.skip_ocr and ocr_path.exists()) else []

        def _emit(p_obj: PageExtraction, used_model: str) -> list[tuple[Path, Path]]:
            pairs: list[tuple[Path, Path]] = []
            if p_obj.page_status == "tables":
                t_idx = 0
                for tbl in p_obj.tables:
                    if not tbl.columns or not tbl.rows:
                        continue
                    t_idx += 1
                    pairs.append(
                        serialize_table_artifacts(
                            table=tbl,
                            item=item,
                            out_dir=out_dir,
                            folder_key=fkey,
                            table_idx=t_idx,
                            model=used_model,
                            ocr_rel_paths=ocr_rel,
                        )
                    )
            return pairs

        pairs = _emit(parsed, args.model)
        repaired = False
        used_model = args.model
        first_read_issues: list[str] = []
        if pairs and not args.no_repair:
            issues = _check_written(pairs)
            if issues:
                first_read_issues = issues[:20]
                hint = REPAIR_HINT
                parsed2, in2, out2 = call_gemini_extract(
                    jpeg_bytes=jpeg_bytes,
                    item=item,
                    model=args.repair_model,
                    resolution="ultra_high",
                    api_key=api_key,
                    extra_hint=hint,
                    service_tier=args.service_tier,
                    thinking_level=args.repair_thinking_level,
                    raw_path=raw_stem.with_name(raw_stem.name + "_repair"),
                )
                in_tok += in2
                out_tok += out2
                call_cost += estimate_cost_usd(args.repair_model, in2, out2, args.service_tier)
                if parsed2.page_status == "tables" and parsed2.tables:
                    for old_cp, old_mp in pairs:
                        old_cp.unlink(missing_ok=True)
                        old_mp.unlink(missing_ok=True)
                    parsed = parsed2
                    used_model = args.repair_model
                    pairs = _emit(parsed, used_model)
                    repaired = True

        written = [cp.as_posix() for cp, _ in pairs]
        with write_lock:
            emitted_tables.extend(pairs)

        return {
            "dedup_key": item["dedup_key"],
            "page_sha256": item.get("page_sha256"),
            "doc_id": item.get("doc_id"),
            "file": item["rel_path"],
            "source": item.get("source"),
            "page": pg,
            "model": used_model,
            "service_tier": args.service_tier,
            "rotated": rotated,
            "repaired": repaired,
            # what the checks said about the first read; never shown to the repair model
            "first_read_issues": first_read_issues,
            "page_status": parsed.page_status,
            "skip_reason": parsed.skip_reason,
            "n_tables": len(written),
            "tables": written,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cost_usd": round(call_cost, 6),
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {pool.submit(process_one, it): it for it in eligible}
        with ckpt_path.open("a", encoding="utf-8") as ckpt_fh:
            for fut in as_completed(futs):
                it = futs[fut]
                try:
                    rec = fut.result()
                except Exception as exc:
                    stats["errors"] += 1
                    print(f"ERR {it['rel_path']} p{it['page']}: {exc}", file=sys.stderr)
                    if "BILLING_402" in str(exc):
                        print("STOPPING: API billing/prepayment credits depleted (HTTP 402).", file=sys.stderr)
                        stop_event.set()
                    continue
                if rec.get("skipped_cap"):
                    continue
                with write_lock:
                    ckpt_fh.write(json.dumps(rec) + "\n")
                    ckpt_fh.flush()
                    tot_in += int(rec["input_tokens"])
                    tot_out += int(rec["output_tokens"])
                    run_cost += float(rec.get("cost_usd") or 0.0)
                    stats["pages"] += 1
                    stats[f"status_{rec['page_status']}"] += 1
                    if rec.get("repaired"):
                        stats["repaired"] += 1
                    if str(rec.get("skip_reason") or "").startswith("ocr_prefilter"):
                        stats["ocr_skipped"] += 1
                    stats["tables"] += int(rec["n_tables"])
                    if run_cost >= args.max_cost_usd:
                        stop_event.set()
                    if stats["pages"] % 10 == 0 or stats["pages"] == len(eligible):
                        dt = max(time.time() - t0, 0.1)
                        print(
                            f"PROGRESS {stats['pages']}/{len(eligible)} | tables={stats['tables']} "
                            f"| repaired={stats['repaired']} ocr_skip={stats['ocr_skipped']} "
                            f"| {stats['pages']/dt:.2f} pg/s | run_cost=${run_cost:.4f}"
                        )

    dt = max(time.time() - t0, 0.1)
    print(
        f"DONE | pages={stats['pages']} tables={stats['tables']} repaired={stats['repaired']} "
        f"ocr_skip={stats['ocr_skipped']} errors={stats['errors']} "
        f"| statuses={{tables:{stats['status_tables']}, no_tables:{stats['status_no_tables']}, "
        f"research:{stats['status_research_table']}, redacted:{stats['status_redacted_or_unreadable']}, "
        f"model_refused:{stats['status_' + MODEL_REFUSED]}}} "
        f"| elapsed={dt:.1f}s | run_cost=${run_cost:.4f} (total_with_prior=${prev_cost + run_cost:.4f})"
    )

    if args.verify and emitted_tables:
        sys.path.insert(0, str(ROOT / "scripts"))
        import vision_tools as vt
        v_counts = Counter()
        for cp, mp in emitted_tables:
            meta = json.loads(mp.read_text(encoding="utf-8"))
            base = cp.as_posix()[:-4]
            res = vt.check_table(base, meta)
            v_counts[res["status"]] += 1
            print(
                f"VERIFY {res['status']:9s} | ocr={res['ocr'] or '-':12s} | rs={res['row_sums'] or '-':6s} "
                f"| ct={res['col_totals'] or '-':6s} | {cp.name} | {res['detail'][:120]}"
            )
        print(f"VERIFY SUMMARY: {dict(v_counts)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

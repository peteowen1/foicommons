#!/usr/bin/env python3
"""v2 Native Multi-Page PDF Chunk Extractor (Gemini 3.5 Flash-Lite Flex).

Replaces legacy `pdfplumber` text-layer scraping (`scripts/extract_tables.py`, retired)
and avoids splitting multi-page FOI tables across separate single-page image calls.

How it works:
  1. Slices a PDF into exact page ranges (`--pages 25-26` or contiguous chunks of
     `--chunk-pages 4`) in memory via `pypdf` (no rasterization, no RapidOCR needed).
  2. Sends raw `application/pdf` bytes directly to `gemini-3.5-flash-lite` on `flex`
     service tier (`50%` off) via the `google-genai` Interactions API with a strict
     Pydantic schema (`ChunkExtraction`).
  3. Extracts each logical table ONCE across continuation pages, plus plain-English
     `takeaway`, `topics`, `units`, `notes`, and arithmetic verification rules
     (`row_sums`, `col_totals`).
  4. Runs deterministic arithmetic checks (`check_table_arithmetic`) and quality
     checks (rejecting blank/generic headers or pipe-dumped titles).

Usage:
  uv run --with google-genai --with pydantic --with pypdf python scripts/extract_pdf_chunks.py \
      data/raw/australian-federal-police/fb383008_LEX-4542.pdf --pages 25-26
"""

from __future__ import annotations

import argparse
import base64
import csv
import io
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

MODEL_DEFAULT = "gemini-3.5-flash-lite"
FLEX_IN_PER_M = 0.15
FLEX_OUT_PER_M = 1.25


class RowSumRule(BaseModel):
    parts: list[str] = Field(description="Column names whose values sum to `total` on each row.")
    total: str = Field(description="Name of the printed total column.")
    tol: float = Field(default=0.0, description="Rounding tolerance (0 for exact counts).")


class ColTotalEntry(BaseModel):
    group: str = Field(description="Group label or 'all' for grand total.")
    value: str = Field(description="Printed total value as plain digits without commas/$ or %.")


class ColTotalRule(BaseModel):
    col: str = Field(description="Column name summed vertically.")
    group_by: str | None = Field(default=None, description="Grouping column or null for grand total.")
    totals: list[ColTotalEntry] = Field(default_factory=list)
    tol: float = Field(default=0.0)


class ExtractedDataset(BaseModel):
    title: str = Field(description="Clean descriptive dataset title (NEVER pipe-delimited raw cells or 'Total | ...'). Include scope/period if printed.")
    takeaway: str = Field(description="One crisp plain-English phrase/sentence (<=130 chars) explaining what this table measures, starting directly with the subject.")
    topics: list[str] = Field(default_factory=list, description="2 to 4 concise lowercase topic tags.")
    pages: str = Field(description="Page range within the provided PDF chunk, e.g. '1-2' or '1'.")
    units: str = Field(default="", description="Units of numeric columns (e.g. 'offences', '$000', 'percent').")
    notes: str = Field(default="", description="Footnotes, caveats, or suppression notes.")
    columns: list[str] = Field(description="Clean, non-empty, human-readable snake_case column names (NEVER 'col_1' or blank).")
    rows: list[list[str]] = Field(description="Unified data rows stitched across continuation pages, omitting printed grand-total rows and repeated headers. Each row MUST have len == len(columns).")
    row_sums: list[RowSumRule] = Field(default_factory=list)
    col_totals: list[ColTotalRule] = Field(default_factory=list)


class ChunkExtraction(BaseModel):
    chunk_status: Literal["tables", "no_tables", "redacted_or_unreadable"]
    skip_reason: str = Field(default="")
    datasets: list[ExtractedDataset] = Field(default_factory=list)


def parse_page_spec(spec: str, total_pages: int) -> list[int]:
    """Parse 1-based page spec like '25-26' or '1,3-5' into sorted unique 1-based page numbers."""
    pages: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            lo, hi = int(lo_s.strip()), int(hi_s.strip())
            if lo < 1 or hi > total_pages or lo > hi:
                raise ValueError(f"Page range {part} out of bounds for {total_pages}-page PDF")
            pages.update(range(lo, hi + 1))
        else:
            p = int(part)
            if p < 1 or p > total_pages:
                raise ValueError(f"Page {p} out of bounds for {total_pages}-page PDF")
            pages.add(p)
    return sorted(pages)


def slice_pdf_bytes(pdf_path: Path, page_nums_1based: list[int]) -> tuple[bytes, str]:
    """Slice exact 1-based pages from a PDF into bytes + optional embedded text-layer hint."""
    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(str(pdf_path))
    writer = PdfWriter()
    text_parts: list[str] = []
    for p in page_nums_1based:
        page = reader.pages[p - 1]
        writer.add_page(page)
        try:
            txt = (page.extract_text() or "").strip()
        except Exception:
            txt = ""
        if txt:
            text_parts.append(f"--- PDF Page {p} embedded text ---\n{txt[:18000]}")
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue(), "\n\n".join(text_parts)


def _to_float(val: str) -> float | None:
    s = (val or "").strip().replace(",", "").replace("$", "").replace("%", "").replace(" ", "")
    if not s or s in {"-", "–", "—", "n/a", "na", "nil", "np", "<5"}:
        return None
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    try:
        return float(s)
    except ValueError:
        return None


def check_dataset_quality(ds: ExtractedDataset) -> tuple[str, list[str]]:
    """Deterministic structural + arithmetic check on an extracted dataset."""
    issues: list[str] = []
    if not ds.title or ds.title.count("|") >= 2:
        issues.append("bad_title")
    if len(ds.columns) < 2 or len(ds.rows) < 1:
        issues.append("too_small")
    bad_cols = [c for c in ds.columns if not c.strip() or re.fullmatch(r"col_?\d+", c.strip(), re.I)]
    if bad_cols:
        issues.append(f"generic_or_blank_cols:{bad_cols}")
    ragged = sum(1 for r in ds.rows if len(r) != len(ds.columns))
    if ragged:
        issues.append(f"ragged_rows:{ragged}")

    col_idx = {c: i for i, c in enumerate(ds.columns)}
    checks_run = 0
    checks_failed = 0

    for rule in ds.row_sums:
        if rule.total not in col_idx or any(p not in col_idx for p in rule.parts):
            continue
        t_i = col_idx[rule.total]
        p_is = [col_idx[p] for p in rule.parts]
        for r in ds.rows:
            if len(r) != len(ds.columns):
                continue
            tot = _to_float(r[t_i])
            parts = [_to_float(r[i]) for i in p_is]
            if tot is None or any(v is None for v in parts):
                continue
            checks_run += 1
            if abs(sum(v for v in parts if v is not None) - tot) > max(rule.tol, 1e-6):
                checks_failed += 1

    for rule in ds.col_totals:
        if rule.col not in col_idx:
            continue
        c_i = col_idx[rule.col]
        g_i = col_idx.get(rule.group_by) if rule.group_by else None
        for entry in rule.totals:
            expected = _to_float(entry.value)
            if expected is None:
                continue
            vals: list[float] = []
            for r in ds.rows:
                if len(r) != len(ds.columns):
                    continue
                if g_i is not None and r[g_i].strip().lower() != entry.group.strip().lower():
                    continue
                v = _to_float(r[c_i])
                if v is not None:
                    vals.append(v)
            if not vals:
                continue
            checks_run += 1
            if abs(sum(vals) - expected) > max(rule.tol, 1e-6):
                checks_failed += 1

    if checks_failed:
        issues.append(f"arithmetic_mismatch:{checks_failed}/{checks_run}")

    if issues:
        return "flagged", issues
    return ("pass_verified" if checks_run > 0 else "pass_no_totals"), []


def build_chunk_prompt(page_nums: list[int], source_hint: str = "", text_hint: str = "") -> str:
    p_str = f"{page_nums[0]}-{page_nums[-1]}" if len(page_nums) > 1 else str(page_nums[0])
    ctx = f"Source context: {source_hint}\n" if source_hint else ""
    txt_block = (
        f"\nEmbedded PDF text layer (use to verify exact spellings and dense small-font digits; trust visual PDF layout for column alignment):\n{text_hint}\n"
        if text_hint
        else ""
    )
    return (
        f"{ctx}"
        f"You are extracting clean, machine-readable statistical tables from pages {p_str} "
        "of an Australian Government Freedom of Information (FOI) PDF release.\n\n"
        "Rules:\n"
        "1. ALWAYS extract tables whenever numbers/headers are legible (in the PDF visual layout or embedded text). "
        "Use `chunk_status='redacted_or_unreadable'` ONLY if pages are genuinely blacked out or completely illegible scans — NEVER refuse merely because a table is large or multi-page.\n"
        "2. If a table spans multiple pages in this chunk (continuation pages), STITCH it into ONE "
        "unified dataset: keep all data rows in order, drop repeated column-header rows, and keep "
        "a single clean header row.\n"
        "3. Give every dataset a clean human-readable `title` reflecting the actual subject/offence/metric "
        "and time period (NEVER copy a raw 'Total | 181 | 158...' row as the title!).\n"
        "4. Flatten multi-row merged headers into clear snake_case `columns` (e.g. `suburb`, `q1_2010_jan_mar`). "
        "NEVER use blank headers or `col_1`/`col_2`.\n"
        "5. Omit printed 'Total' / 'Grand Total' rows from `rows`, and record their printed totals in `col_totals` "
        "(and any horizontal row-total column in `row_sums`) so our deterministic verifier can check every sum.\n"
        "6. Write a concise plain-English `takeaway` (<=130 chars, no 'This table shows' prefix) and 2-4 lowercase `topics`.\n"
        "7. Transcribe every number verbatim; do not invent or round values. Preserve `<5` or `n/a` where printed."
        f"{txt_block}"
    )


def extract_pdf_chunk(
    pdf_path: Path,
    page_nums: list[int],
    model: str = MODEL_DEFAULT,
    service_tier: str = "flex",
    resolution: str = "high",
    source_hint: str = "",
    api_key: str | None = None,
) -> tuple[ChunkExtraction, dict[str, Any]]:
    from google import genai

    chunk_bytes, text_hint = slice_pdf_bytes(pdf_path, page_nums)
    b64_pdf = base64.b64encode(chunk_bytes).decode("ascii")
    prompt = build_chunk_prompt(page_nums, source_hint=source_hint, text_hint=text_hint)
    client = genai.Client(api_key=api_key) if api_key else genai.Client()

    t0 = time.perf_counter()
    for attempt in range(4):
        try:
            resp = client.interactions.create(
                model=model,
                input=[
                    {"type": "text", "text": prompt},
                    {
                        "type": "document",
                        "data": b64_pdf,
                        "mime_type": "application/pdf",
                        "resolution": resolution,
                    },
                ],
                service_tier=service_tier,
                generation_config={"thinking_level": "minimal"},
                response_format=ChunkExtraction.model_json_schema(),
                store=False,
            )
            txt = getattr(resp, "output_text", None) or ""
            if not txt and getattr(resp, "outputs", None):
                txt = "\n".join(getattr(o, "text", "") or "" for o in resp.outputs)
            parsed = ChunkExtraction.model_validate_json(txt)
            usage = getattr(resp, "usage", None)
            in_tok = int(getattr(usage, "total_input_tokens", 0) or getattr(usage, "input_tokens", 0) or 0)
            out_tok = int(getattr(usage, "total_output_tokens", 0) or getattr(usage, "output_tokens", 0) or 0)
            mult = 0.5 if service_tier == "flex" else 1.0
            cost = mult * ((in_tok * (FLEX_IN_PER_M * 2) + out_tok * (FLEX_OUT_PER_M * 2)) / 1e6)
            meta = {
                "pdf": str(pdf_path),
                "pages": page_nums,
                "chunk_kb": round(len(chunk_bytes) / 1024.0, 1),
                "model": model,
                "service_tier": service_tier,
                "in_tokens": in_tok,
                "out_tokens": out_tok,
                "cost_usd": round(cost, 6),
                "seconds": round(time.perf_counter() - t0, 2),
            }
            return parsed, meta
        except Exception:
            if attempt < 3:
                time.sleep(2 * (2**attempt))
                continue
            raise
    raise RuntimeError("unreachable")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Extract multi-page FOI tables directly from PDF chunks via Gemini Flex")
    ap.add_argument("pdf", type=Path, help="Path to local PDF file")
    ap.add_argument("--pages", required=True, help="1-based page spec, e.g. '25-26' or '1-4'")
    ap.add_argument("--source-hint", default="", help="Optional agency / FOI reference context")
    ap.add_argument("--model", default=MODEL_DEFAULT)
    ap.add_argument("--tier", default="flex", choices=["flex", "standard"])
    ap.add_argument("--resolution", default="high", choices=["low", "medium", "high", "ultra_high"])
    ap.add_argument("--out-dir", type=Path, default=None, help="Optional directory to write clean JSON + CSVs")
    args = ap.parse_args(argv)

    from pypdf import PdfReader

    total_pages = len(PdfReader(str(args.pdf)).pages)
    page_nums = parse_page_spec(args.pages, total_pages)
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")

    extraction, meta = extract_pdf_chunk(
        args.pdf, page_nums, model=args.model, service_tier=args.tier,
        resolution=args.resolution, source_hint=args.source_hint, api_key=api_key,
    )

    print(
        f"PDF CHUNK OK | pages={args.pages} ({meta['chunk_kb']} KB, res={args.resolution}) | status={extraction.chunk_status} | "
        f"datasets={len(extraction.datasets)} | tok={meta['in_tokens']}/{meta['out_tokens']} | "
        f"cost=${meta['cost_usd']:.5f} | {meta['seconds']}s"
    )
    if extraction.skip_reason:
        print(f"  skip_reason: {extraction.skip_reason}")
    for idx, ds in enumerate(extraction.datasets, 1):
        status, issues = check_dataset_quality(ds)
        print(
            f"  [{idx}] {status} | {ds.title!r} | {len(ds.rows)}x{len(ds.columns)} | "
            f"cols={ds.columns[:6]} | takeaway={ds.takeaway!r} | issues={issues}"
        )
        if args.out_dir:
            args.out_dir.mkdir(parents=True, exist_ok=True)
            csv_p = args.out_dir / f"chunk_p{args.pages}_t{idx}.csv"
            with csv_p.open("w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(ds.columns)
                w.writerows(ds.rows)
    if args.out_dir:
        args.out_dir.mkdir(parents=True, exist_ok=True)
        out_json = args.out_dir / f"chunk_p{args.pages}.json"
        out_json.write_text(
            json.dumps({"meta": meta, "extraction": extraction.model_dump()}, indent=2),
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

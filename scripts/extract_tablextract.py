"""Opt-in $0 born-digital PDF & HTML table extractor powered by @context-dot-dev/tablextract.

Complements the Gemini vision pipeline on born-digital FOI PDFs (especially tables with nested
multi-row headers like "Calendar Year > 2019/2020/2021") and HTML <table> agency disclosure logs,
with automatic Table-of-Contents / colophon / duplicate-table filtering.

Note: Tablextract only reads selectable text layers and HTML <table> markup. Scanned/image-only
or redacted FOI PDFs return 0 tables and continue through the Gemini vision pipeline.

Usage:
  python -P scripts/extract_tablextract.py <file.pdf|file.html> [--max-pages N] [--write-csv <dir>]
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE_SCRIPT = REPO_ROOT / "scripts" / "tablextract_bridge.mjs"

NUM_RE = re.compile(r"^\(?[-+]?\$?\d[\d,]*(?:\.\d+)?%?\)?$")
SMALL_INT_RE = re.compile(r"^\d{1,3}$")
TOC_HINT_RE = re.compile(r"\b(contents|table of contents|index|appendix|section)\b", re.I)


def is_numeric_cell(val: str) -> bool:
    s = str(val or "").strip().replace(" ", "").replace("’", "").replace("'", "")
    if not s:
        return False
    return bool(NUM_RE.match(s))


def table_metrics(headers: list[str], rows: list[list[str]]) -> dict[str, Any]:
    """Compute structural & numeric-density statistics for one extracted table."""
    n_rows = len(rows)
    n_cols = len(headers) if headers else max((len(r) for r in rows), default=0)
    flat = [str(c or "").strip() for r in rows for c in r]
    filled = [c for c in flat if c != ""]
    numeric = [c for c in filled if is_numeric_cell(c)]

    col_numeric_counts = [0] * n_cols
    col_small_int_counts = [0] * n_cols
    col_filled_counts = [0] * n_cols
    for r in rows:
        for j in range(min(len(r), n_cols)):
            c = str(r[j] or "").strip()
            if not c:
                continue
            col_filled_counts[j] += 1
            if is_numeric_cell(c):
                col_numeric_counts[j] += 1
            if SMALL_INT_RE.match(c):
                col_small_int_counts[j] += 1

    numeric_cols = [
        j for j in range(n_cols)
        if col_filled_counts[j] > 0 and (col_numeric_counts[j] / col_filled_counts[j]) >= 0.5
    ]

    # Detect Table-of-Contents pattern: 2-3 columns where ONLY the last column is small page numbers
    # (monotonically non-decreasing or TOC-titled) and earlier columns are prose headings.
    toc_like = False
    if n_cols in (2, 3) and len(numeric_cols) == 1 and numeric_cols[0] == n_cols - 1 and n_rows >= 3:
        last_vals = [str(r[n_cols - 1]).strip() for r in rows if len(r) >= n_cols and str(r[n_cols - 1]).strip()]
        small_ratio = sum(1 for v in last_vals if SMALL_INT_RE.match(v)) / max(len(last_vals), 1)
        header_blob = " ".join(str(h) for h in headers)
        ints = [int(v) for v in last_vals if SMALL_INT_RE.match(v)]
        monotonic = len(ints) >= 3 and all(ints[i] <= ints[i + 1] for i in range(len(ints) - 1)) and ints[-1] > ints[0]
        if small_ratio >= 0.8 and (monotonic or bool(TOC_HINT_RE.search(header_blob))):
            toc_like = True

    return {
        "n_rows": n_rows,
        "n_cols": n_cols,
        "cells": len(flat),
        "empty_share": round(1.0 - len(filled) / len(flat), 3) if flat else 1.0,
        "numeric_share": round(len(numeric) / len(filled), 3) if filled else 0.0,
        "numeric_cols": len(numeric_cols),
        "toc_like": toc_like,
    }


def table_digest(headers: list[str], rows: list[list[str]]) -> str:
    """Stable SHA-256 fingerprint of normalized header + row text for exact deduplication."""
    norm = {
        "h": [re.sub(r"\s+", " ", str(h or "").strip().lower()) for h in headers],
        "r": [[re.sub(r"\s+", " ", str(c or "").strip().lower()) for c in row] for row in rows],
    }
    payload = json.dumps(norm, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def filter_tables(
    tables: list[dict[str, Any]],
    *,
    min_rows: int = 2,
    min_cols: int = 2,
    min_numeric_share: float = 0.15,
    require_numeric: bool = True,
    drop_toc: bool = True,
    dedupe: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Filter raw tablextract tables, dropping noise, TOCs, and exact duplicates.

    Returns ``(kept, dropped)`` where each kept table gains a ``metrics`` dict and each dropped
    table records ``drop_reason``.
    """
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    seen_digests: set[str] = set()

    for tbl in tables:
        headers = list(tbl.get("headers") or [])
        rows = [list(r) for r in (tbl.get("rows") or [])]
        metrics = table_metrics(headers, rows)
        enriched = {**tbl, "headers": headers, "rows": rows, "metrics": metrics}

        reason = None
        if metrics["n_rows"] < min_rows or metrics["n_cols"] < min_cols:
            reason = "too_small"
        elif drop_toc and metrics["toc_like"]:
            reason = "toc_like"
        elif require_numeric and metrics["numeric_share"] < min_numeric_share:
            reason = "low_numeric"
        elif dedupe:
            dig = table_digest(headers, rows)
            if dig in seen_digests:
                reason = "duplicate"
            else:
                seen_digests.add(dig)

        if reason is not None:
            dropped.append({**enriched, "drop_reason": reason})
        else:
            kept.append(enriched)

    return kept, dropped


def extract_file(
    path: str | os.PathLike[str],
    *,
    max_pages: int = 0,
    min_rows: int = 2,
    min_cols: int = 2,
    min_numeric_share: float = 0.15,
    filter_noise: bool = True,
    node_bin: str = "node",
    timeout_s: int = 120,
) -> dict[str, Any]:
    """Run ``tablextract_bridge.mjs`` on a PDF or HTML file and apply quality filtering."""
    target = Path(path).resolve()
    cmd = [node_bin, str(BRIDGE_SCRIPT), str(target)]
    if max_pages > 0:
        cmd.extend(["--max-pages", str(max_pages)])

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout_s,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"tablextract_bridge failed (exit {proc.returncode}): {proc.stderr.strip()}")

    raw = json.loads(proc.stdout)
    raw_tables = raw.get("tables") or []
    is_html = raw.get("mode") == "html"

    if filter_noise:
        kept, dropped = filter_tables(
            raw_tables,
            min_rows=min_rows,
            min_cols=min_cols,
            min_numeric_share=min_numeric_share,
            require_numeric=not is_html,
            drop_toc=not is_html,
            dedupe=True,
        )
    else:
        kept = [{**t, "metrics": table_metrics(t.get("headers") or [], t.get("rows") or [])} for t in raw_tables]
        dropped = []

    return {
        "mode": raw.get("mode"),
        "file": raw.get("file"),
        "elapsed_ms": raw.get("elapsed_ms"),
        "raw_count": len(raw_tables),
        "tables": kept,
        "dropped": dropped,
    }


def write_tables_csv(result: dict[str, Any], out_dir: str | os.PathLike[str]) -> list[Path]:
    """Write each kept table as UTF-8 CSV (header + rows) into ``out_dir``."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(result["file"]).stem).strip("_")[:60] or "doc"
    written: list[Path] = []
    for i, tbl in enumerate(result["tables"], 1):
        p = out / f"{stem}_t{i:02d}.csv"
        with p.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(tbl["headers"])
            w.writerows(tbl["rows"])
        written.append(p)
    return written


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Extract born-digital PDF or HTML tables via tablextract.")
    ap.add_argument("file", help="Path to PDF or HTML file")
    ap.add_argument("--max-pages", type=int, default=0, help="Optional max PDF pages to inspect (0 = all)")
    ap.add_argument("--min-numeric", type=float, default=0.15, help="Minimum numeric cell share for PDF tables")
    ap.add_argument("--no-filter", action="store_true", help="Disable TOC/colophon/duplicate filtering")
    ap.add_argument("--write-csv", default="", help="Optional directory to write extracted CSV files")
    ap.add_argument("--json", action="store_true", help="Emit full JSON result to stdout")
    args = ap.parse_args(argv)

    res = extract_file(
        args.file,
        max_pages=args.max_pages,
        min_numeric_share=args.min_numeric,
        filter_noise=not args.no_filter,
    )
    if args.write_csv:
        written = write_tables_csv(res, args.write_csv)
        res["csv_files"] = [str(p).replace("\\", "/") for p in written]

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(
            f"{Path(res['file']).name} ({res['mode']}, {res['elapsed_ms']} ms): "
            f"{len(res['tables'])} kept / {res['raw_count']} raw "
            f"(dropped: {len(res['dropped'])})"
        )
        for i, t in enumerate(res["tables"], 1):
            m = t["metrics"]
            print(f"  t{i}: {m['n_rows']}x{m['n_cols']} num={m['numeric_share']:.0%} headers={t['headers'][:4]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

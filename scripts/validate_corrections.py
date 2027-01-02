#!/usr/bin/env python3
"""Validate community correction CSVs and build a non-destructive corrections.parquet sidecar.

Corrections live under `corrections/*.csv` and NEVER overwrite machine readings in
`verified_facts.parquet`. Researchers can LEFT JOIN `corrections.parquet` on
`(table_id, csv_line, column)` to compare machine readings against verified human fixes.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CORRECTIONS_DIR = ROOT / "corrections"
DEFAULT_OUT = ROOT / "data" / "public" / "corrections.parquet"

REQUIRED_COLUMNS = (
    "table_id",
    "csv_line",
    "column",
    "reading_raw",
    "reading_corrected",
    "source_page_url",
    "contributor",
    "note",
)

TABLE_ID_RE = re.compile(r"^[a-f0-9]{8,64}$", re.I)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
AU_MOBILE_RE = re.compile(r"\b(?:\+?61\s?4|04)\d{2}[\s-]?\d{3}[\s-]?\d{3}\b")

SCHEMA = pa.schema(
    [
        ("table_id", pa.string()),
        ("csv_line", pa.string()),
        ("column", pa.string()),
        ("reading_raw", pa.string()),
        ("reading_corrected", pa.string()),
        ("source_page_url", pa.string()),
        ("contributor", pa.string()),
        ("note", pa.string()),
        ("source_file", pa.string()),
    ]
)


def _has_pii(text: str) -> str | None:
    if EMAIL_RE.search(text):
        return "contains email address"
    if AU_MOBILE_RE.search(text):
        return "contains Australian mobile number"
    return None


def validate_corrections(
    corrections_dir: Path = DEFAULT_CORRECTIONS_DIR,
    known_table_ids: set[str] | None = None,
) -> tuple[list[dict[str, str]], list[str]]:
    """Return `(rows, errors)` across all `*.csv` files in `corrections_dir`."""
    rows: list[dict[str, str]] = []
    errors: list[str] = []
    seen_keys: dict[tuple[str, str, str], str] = {}

    if not corrections_dir.exists():
        return rows, errors

    for csv_path in sorted(corrections_dir.glob("*.csv")):
        with csv_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            fieldnames = tuple(reader.fieldnames or ())
            if fieldnames != REQUIRED_COLUMNS:
                errors.append(
                    f"{csv_path.name}: header mismatch; expected {list(REQUIRED_COLUMNS)}, got {list(fieldnames)}"
                )
                continue
            for line_no, raw in enumerate(reader, start=2):
                loc = f"{csv_path.name}:{line_no}"
                rec = {k: (raw.get(k) or "").strip() for k in REQUIRED_COLUMNS}
                for req in REQUIRED_COLUMNS[:-1]:  # note is optional
                    if not rec[req]:
                        errors.append(f"{loc}: required field {req!r} is blank")
                if rec["table_id"] and not TABLE_ID_RE.match(rec["table_id"]):
                    errors.append(f"{loc}: invalid table_id {rec['table_id']!r}")
                if known_table_ids is not None and rec["table_id"] and rec["table_id"] not in known_table_ids:
                    errors.append(f"{loc}: table_id {rec['table_id']!r} not found in public tables")
                if rec["csv_line"] and not rec["csv_line"].isdigit():
                    errors.append(f"{loc}: csv_line must be a positive integer, got {rec['csv_line']!r}")
                if rec["source_page_url"] and not rec["source_page_url"].startswith(("http://", "https://")):
                    errors.append(f"{loc}: source_page_url must start with http:// or https://")
                for col in ("reading_raw", "reading_corrected", "note"):
                    pii_hit = _has_pii(rec[col])
                    if pii_hit:
                        errors.append(f"{loc}: field {col!r} {pii_hit}")
                key = (rec["table_id"], rec["csv_line"], rec["column"])
                if all(key):
                    if key in seen_keys:
                        errors.append(f"{loc}: duplicate correction key {key} (already in {seen_keys[key]})")
                    else:
                        seen_keys[key] = loc
                rec["source_file"] = csv_path.name
                rows.append(rec)

    return rows, errors


def write_corrections_parquet(rows: list[dict[str, str]], out_path: Path = DEFAULT_OUT) -> Path:
    """Write validated corrections rows (including empty 0-row schema) to Parquet."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cols: dict[str, list[Any]] = {field.name: [] for field in SCHEMA}
    for row in rows:
        for field in SCHEMA:
            cols[field.name].append(row.get(field.name, ""))
    table = pa.table(cols, schema=SCHEMA)
    pq.write_table(table, out_path)
    return out_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Validate corrections/*.csv and optionally build corrections.parquet")
    ap.add_argument("--corrections-dir", type=Path, default=DEFAULT_CORRECTIONS_DIR)
    ap.add_argument("--out", type=Path, default=None, help="Optional Parquet output path")
    args = ap.parse_args(argv)

    rows, errors = validate_corrections(args.corrections_dir)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print(f"OK: {len(rows)} correction row(s) validated in {args.corrections_dir}")
    if args.out is not None:
        write_corrections_parquet(rows, args.out)
        print(f"Wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""v2 Public Exporter for Australian FOI Data Commons.

Optimal architecture:
  - Strictly Verified-only public catalog (retires raw pdfplumber `Machine leads` and
    failed `vision_flagged` tables from the web explorer; bulk Parquet keeps provenance).
  - Multi-page table stitcher: merges contiguous verified continuation pages from the
    same document sharing schema & base title stem into ONE clean logical dataset.
  - Deterministic Quality Gate: quarantines any table with blank/synthetic headers
    (`col_1`, `col_2`...), pipe-dumped titles, Excel letter bars (`A|B|C|D`), or
    non-year numeric data rows promoted to column headers.
  - Slim Catalog + Lazy Per-Dataset JSON/CSV:
      * `catalog_slim.json` (<150 KB gzipped — instant mobile load, zero inline rows)
      * `datasets/<dataset_id>.json` (full stitched table fetched lazily on click)
      * `verified_csv/<dataset_id>.csv` (1-click clean stitched CSV download)
      * `quality_audit.json` (transparent audit log of every quarantined table)
      * `manifest.json`, `explorer_index.json` (compat), `*.parquet`
"""

from __future__ import annotations

import argparse
import collections
import csv
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parent))  # so `python -P` finds the sibling module
from pii_screen import TITLE_MARK, PiiScreen  # noqa: E402
import vision_tools  # noqa: E402  (stdlib-only at import; the number rule below must match its OCR check)

ROOT = Path("C:/dev/foicommons")
DATA = ROOT / "data"
DEFAULT_DB = DATA / "catalogue" / "catalogue.duckdb"
DEFAULT_OUT = DATA / "public"
DEFAULT_PII_LIST = DATA / "pii" / "suppressions.json"

ATTRIBUTION_NOTICE = (
    "Verified statistical datasets derived from Australian Commonwealth Freedom of Information "
    "(FOI) disclosure logs. Original source material © Commonwealth of Australia. "
    "Tables were transcribed from scanned pages by a vision model. A table is listed when every automated "
    "check that could run on it passed; `checks_run` on each dataset names those checks, and many tables "
    "had no arithmetic check. `OCR` means the table's numbers were found somewhere on the page by a separate "
    "OCR pass, not that each is in the right cell. Always verify against the linked agency release."
)
DEFAULT_VERIFY = DATA / "extract" / "vision" / "verify_report.csv"
DEFAULT_COUNTERS = DATA / "catalogue" / "counter_columns.csv"

# verify_report.csv column -> the name published in `checks_run`
CHECK_NAMES = {"text_layer": "text layer", "ocr": "OCR", "ocr_position": "OCR position", "ab_agree": "two readings",
               "row_sums": "row sums", "col_totals": "column totals"}
ARITHMETIC = {"row sums", "column totals"}


UNFINISHED_MARKER = ".export_unfinished"


class ChecksMissing(RuntimeError):
    """A listed table has no row in verify_report.csv, so what was checked cannot be stated."""


def _verify_key(path: str) -> str:
    p = (path or "").replace("\\", "/")
    return p.split("/vision/", 1)[-1].removesuffix(".csv")


def load_verify(path: Path) -> dict[str, dict[str, str]]:
    if not path.exists():
        raise ChecksMissing(f"{path} not found: run `python -P scripts/vision_tools.py verify` first")
    with path.open(encoding="utf-8", newline="") as fh:
        return {_verify_key(r["table"]): r for r in csv.DictReader(fh)}


def numbers_testable(rows: list[list[str]], lone_digits: bool) -> int:
    """How many cells a presence check can test: the cells vision_tools.verify_table counts. The text-layer
    check tests every numeric cell; the OCR check (ocr_missing) skips lone digits. With none to test, either
    check passes having tested nothing, so it is not reported as a check."""
    n = 0
    for r in rows:
        for v in r:
            if not vision_tools.NUM_CELL.match((v or "").strip().replace(" ", "")):
                continue
            if not lone_digits and re.fullmatch(r"\d", vision_tools.norm(v).strip("()").lstrip("-")):
                continue
            n += 1
    return n


def ocr_numbers_testable(rows: list[list[str]]) -> int:
    return numbers_testable(rows, lone_digits=False)


def checks_for(vrow: dict[str, str], rows: list[list[str]]) -> list[str]:
    """Names of the checks that ran and passed on one table, in a fixed order. May be empty."""
    out = []
    for col, name in CHECK_NAMES.items():
        v = (vrow.get(col) or "").strip()
        if not v or v.startswith("n/a"):
            continue
        if col == "ocr_position" and v != "pass":
            continue        # "not confirmed" is not a failure and not a check that passed: say nothing
        if col == "ocr" and numbers_testable(rows, lone_digits=False) == 0:
            continue
        if col == "text_layer" and numbers_testable(rows, lone_digits=True) == 0:
            continue
        out.append(name)
    return out

YEAR_HDR_RE = re.compile(r"^(?:fy\s*)?(?:19\d{2}|20\d{2})(?:[-/–]\d{2,4})?$", re.I)
NUM_HDR_RE = re.compile(r"^-?\d[\d,\.%]*$")
# col_2024 is a year the transcriber prefixed, a real name; col_1, col_17 are placeholders. Under the old
# rule two correct tables with only year columns were set aside (12 December 2026).
SYNTH_HDR_RE = re.compile(r"^(?:col(?:umn)?_(?!(?:19|20)\d{2}$)\d+|unnamed.*|)$", re.I)
EXCEL_LETTERS = [chr(c) for c in range(ord("A"), ord("Z") + 1)]

GENERIC_TITLE_RE = re.compile(
    r"^(?:continued\b|table\s*\d+\s*\(?continued|appendix\s+[a-z0-9]+$|"
    r"geographical\s+data$|summary\s+table$|sheet\s*\d+$|document\s*\d+$|"
    r"attachment\s+[a-z0-9]+$)",
    re.I,
)

CONT_STRIP_RE = re.compile(
    r"(?:\s*[\(\[]?\s*(?:\bcontinued(?:\s+from\s+previous\s+page)?\b|\bcont\.|\bpage\s*\d+\b|\bp\.\s*\d+\b)\s*[\)\]]?\s*)+",
    re.I,
)

FEATURED_SPECS = [
    (
        "Large Consultancy Firms - Total Contracts",
        "Finance FOI 25-26-147",
        "The $1.86B Big-9 consultancy rebound (88% not flagged as consultancy)",
        "11-year internal Finance panel tracking Deloitte, EY, KPMG, PwC, Scyne, Accenture, McKinsey, BCG & Nous (2014-15 to 2024-25).",
    ),
    (
        "Large Consultancy Firms - Contracts Flagged as Consultancy",
        "Finance FOI 25-26-147",
        "Only 12.3% of Big-9 contracts are flagged as 'Consultancy'",
        "Compares formal consultancy-flagged spend ($228.9M in 2024-25) against total Commonwealth contracts ($1,858.4M).",
    ),
    (
        "Top 20 agencies by charges collected in 2024-25",
        "APSC LEX 1720",
        "Which Commonwealth agencies bill citizens the most for FOI",
        "DCCEEW billed charges on 35.7% of FOI requests ($40,485 notified / $19,382 collected), ahead of Health and Agriculture.",
    ),
    (
        "Use of exemptions in agency FOI decisions in 2024-25",
        "APSC LEX 1720",
        "How departments use FOI secrecy exemptions",
        "Breakdown of national security (s 33), Cabinet (s 34), law enforcement (s 37), legal privilege (s 42), and statutory secrecy claims.",
    ),
    (
        "MEDICARE BENEFITS SCHEDULE (MBS) Fee Comparison",
        "DVA FOI 68773",
        "DVA pays GPs 115% and psychiatrists 145% of Medicare fees",
        "Direct comparison of Department of Veterans' Affairs medical provider fee schedules against standard Medicare Benefits Schedule rates.",
    ),
    (
        "KNIFE OR SHARP INST",
        "AFP LEX 4660",
        "ACT Policing knife & sharp-instrument offence locations",
        "Breakdown of reported offence locations across Canberra released under ACT Policing FOI LEX 4660.",
    ),
    (
        "Numeracy test results by attempt number and year",
        "Education FOI",
        "Teacher LANTITE numeracy test results by attempt (2018-2022)",
        "450 verified facts breaking down initial-teacher-education numeracy pass counts across attempt numbers and years.",
    ),
    (
        "COVID-19 associated deaths by jurisdiction and age group",
        "Health FOI 3596",
        "COVID-19 associated deaths by state and age group",
        "234 verified facts released under Health FOI 3596 detailing age-group and jurisdiction mortality breakdowns.",
    ),
    (
        "Adjusted Summary Table - 2010 Budget",
        "Treasury FOI",
        "Treasury modelling of Superannuation Guarantee increase on national savings",
        "Internal Treasury projections of superannuation funds under management and private vs public savings impacts.",
    ),
    (
        "ABSTUDY (Living Allowance), Austudy and Youth Allowance",
        "DSS LEX 55799",
        "Current vs suspended student payment recipients (Youth Allowance, Austudy, ABSTUDY)",
        "Stitched multi-page demographic and payment-suspension breakdown released by the Department of Social Services.",
    ),
]


# A column the extraction could not name (col_2, column_5, c3, v3, unnamed_1, field_4). Facts from one
# stay in the facts file, flagged unnamed_column, so a reader can leave them out (Pete, 11 December 2026).
UNNAMED_COLUMN_RE = r"(col(umn)?[_ ]?([a-z]|\d{1,2})|[cvx]\d{1,2}|(unnamed|field)[_: ]*\d{0,2})"


class FeaturedClaimWrong(RuntimeError):
    """A number typed into the featured shelf no longer matches the dataset it describes."""


class _Table:
    """One featured dataset's published columns and rows, for checking typed claims."""

    def __init__(self, needle: str, cols: list[str], rows: list[list[str]]):
        self.needle, self.cols, self.rows = needle, cols, rows

    def cell(self, row_starts: str, col: str, key_col: str | None = None) -> float:
        """The number in column `col` of the one row whose key column starts with `row_starts`."""
        k = self.cols.index(key_col) if key_col else 0
        hits = [r for r in self.rows if str(r[k]).strip().startswith(row_starts)]
        if len(hits) != 1:
            raise FeaturedClaimWrong(f"{self.needle!r}: {len(hits)} rows start with {row_starts!r}, need exactly 1")
        return float(str(hits[0][self.cols.index(col)]).replace(",", "").replace("$", ""))

    def text(self, row_starts: str, col: str, key_col: str) -> str:
        k = self.cols.index(key_col)
        hits = [r for r in self.rows if str(r[k]).strip() == row_starts]
        if len(hits) != 1:
            raise FeaturedClaimWrong(f"{self.needle!r}: {len(hits)} rows have {key_col}={row_starts!r}, need exactly 1")
        return str(hits[0][self.cols.index(col)])


_TOTAL = "Large Consultancy Firms - Total Contracts"
_FLAGGED = "Large Consultancy Firms - Contracts Flagged as Consultancy"
_CHARGES = "Top 20 agencies by charges collected in 2024-25"
_MBS = "MEDICARE BENEFITS SCHEDULE (MBS) Fee Comparison"

# Every number typed into a FEATURED_SPECS headline or blurb, as a check against the published rows.
# t(needle) gives the dataset a spec matched. The export fails if a check is false or cannot be run,
# so a re-extraction that changes a figure cannot leave the old one on the front page.
FEATURED_CHECKS: list[tuple[str, Any]] = [
    ("$1.86B Big-9 total in 2024-25", lambda t: round(t(_TOTAL).cell("2024-2025", "total_value_m") / 1000, 2) == 1.86),
    ("$1,858.4M total in 2024-25", lambda t: t(_TOTAL).cell("2024-2025", "total_value_m") == 1858.4),
    ("$228.9M flagged as consultancy in 2024-25", lambda t: t(_FLAGGED).cell("2024-2025", "total_value") == 228.9),
    ("12.3% flagged", lambda t: round(
        100 * t(_FLAGGED).cell("2024-2025", "total_value") / t(_TOTAL).cell("2024-2025", "total_value_m"), 1) == 12.3),
    ("88% not flagged", lambda t: round(
        100 * (1 - t(_FLAGGED).cell("2024-2025", "total_value") / t(_TOTAL).cell("2024-2025", "total_value_m"))) == 88),
    ("DCCEEW notified charges on 35.7% of requests", lambda t: round(
        100 * t(_CHARGES).cell("Department of Climate Change", "requests_where_charges_notified")
        / t(_CHARGES).cell("Department of Climate Change", "requests_received"), 1) == 35.7),
    ("DCCEEW $40,485 notified", lambda t: t(_CHARGES).cell(
        "Department of Climate Change", "total_charges_notified_dollars") == 40485),
    ("DCCEEW $19,382 collected", lambda t: t(_CHARGES).cell(
        "Department of Climate Change", "total_charges_collected_dollars") == 19382),
    ("DCCEEW first, ahead of Health and Agriculture", lambda t: (
        t(_CHARGES).text("1", "agency", "rank").startswith("Department of Climate Change")
        and t(_CHARGES).text("2", "agency", "rank").startswith("Department of Health")
        and t(_CHARGES).text("3", "agency", "rank").startswith("Department of Agriculture"))),
    ("DVA pays GPs 115% of the Medicare fee", lambda t: t(_MBS).cell("GP consultations", "percent_of_mbs_fee") == 115),
    ("DVA pays psychiatrists 145%", lambda t: t(_MBS).cell(
        "Out of hospital psychiatric", "percent_of_mbs_fee") == 145),
]


def check_featured_claims(tables: dict[str, _Table]) -> int:
    """Run FEATURED_CHECKS against the matched featured datasets; raise on the first that fails."""
    def t(needle: str) -> _Table:
        if needle not in tables:
            raise FeaturedClaimWrong(f"no featured dataset matched {needle!r}, so its typed numbers are unchecked")
        return tables[needle]
    for claim, fn in FEATURED_CHECKS:
        try:
            ok = fn(t)
        except (ValueError, IndexError) as exc:
            raise FeaturedClaimWrong(f"featured claim {claim!r} could not be checked: {exc}") from exc
        if not ok:
            raise FeaturedClaimWrong(f"featured claim {claim!r} no longer matches the published rows. "
                                     "Correct FEATURED_SPECS and FEATURED_CHECKS together.")
    return len(FEATURED_CHECKS)


def parse_page_numbers(pages_str: str | None) -> list[int]:
    nums = [int(m) for m in re.findall(r"\d+", str(pages_str or ""))]
    return sorted(set(nums))


def format_page_range(pages: list[int]) -> str:
    if not pages:
        return ""
    s = sorted(set(pages))
    if len(s) == 1:
        return str(s[0])
    if s[-1] - s[0] == len(s) - 1:
        return f"{s[0]}–{s[-1]}"
    if len(s) <= 4:
        return ", ".join(str(x) for x in s)
    return f"{s[0]}–{s[-1]} ({len(s)} pp.)"


def clean_title_stem(title: str) -> str:
    """Normalize a table title for continuation grouping while preserving distinct sub-tables."""
    t = CONT_STRIP_RE.sub(" ", (title or "").strip())
    t = re.sub(r"^continued\s+from\s+previous\s+page\s*[:\-]*", "", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip(" -:")
    return t


def human_title(title: str, caption: str, request_title: str, table_id: str) -> str:
    raw_base = (title or "").strip() or (caption or "").strip()
    base = clean_title_stem(raw_base) or raw_base
    req = (request_title or "").strip()
    if not base or base.count("|") >= 2:
        return (req or table_id)[:240]
    if req and GENERIC_TITLE_RE.search(base):
        short_req = req[:95].rstrip(" .:-")
        if short_req.lower() not in base.lower():
            return f"{short_req} — {base}"[:240]
    return base[:240]


def read_full_csv(csv_path: Path) -> tuple[list[str], list[list[str]]]:
    if not csv_path.exists():
        return [], []
    try:
        with csv_path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            reader = csv.reader(fh)
            header = [c.strip() for c in next(reader, [])]
            if not header:
                return [], []
            rows: list[list[str]] = []
            for r in reader:
                padded = [v.strip() for v in r[: len(header)]]
                if len(padded) < len(header):
                    padded.extend([""] * (len(header) - len(padded)))
                if any(padded):
                    rows.append(padded)
            return header, rows
    except Exception:
        return [], []


def quality_check_table(title: str, cols: list[str], rows: list[list[str]]) -> list[str]:
    """Deterministic quality gate — returns list of violation codes (empty = PASS)."""
    issues: list[str] = []
    if not cols or len(cols) < 2:
        issues.append("fewer_than_2_cols")
    if not rows:
        issues.append("empty_rows")
    if (title or "").count("|") >= 2:
        issues.append("pipe_dumped_title")
    if cols:
        n = len(cols)
        # Excel A|B|C|D... column letter bar
        upper = [c.strip().upper() for c in cols[:6]]
        if len(upper) >= 4 and upper == EXCEL_LETTERS[: len(upper)]:
            issues.append("excel_col_letters")
        blank = sum(1 for c in cols if SYNTH_HDR_RE.fullmatch(c.strip()))
        if blank / n >= 0.4:
            issues.append(f"blank_or_synthetic_headers({blank}/{n})")
        non_year_num = sum(
            1 for c in cols if NUM_HDR_RE.fullmatch(c.strip()) and not YEAR_HDR_RE.fullmatch(c.strip())
        )
        if n >= 3 and non_year_num / n >= 0.4:
            issues.append(f"numeric_data_as_header({non_year_num}/{n})")
    return issues


def stitch_verified_records(records: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Quality-gate and stitch contiguous verified continuation pages into logical datasets.

    Each input record must carry: table_id, doc_id, agency_slug, agency, portfolio,
    foi_reference, request_title, release_date_iso, doc_url, title, caption, units,
    pages, n_facts, cols, rows.
    """
    clean_items: list[dict[str, Any]] = []
    quarantined: list[dict[str, Any]] = []

    for rec in records:
        cols = rec["cols"]
        rows = rec["rows"]
        title = human_title(rec.get("title", ""), rec.get("caption", ""), rec.get("request_title", ""), rec["table_id"])
        issues = quality_check_table(title, cols, rows)
        if issues:
            quarantined.append({
                "table_id": rec["table_id"],
                "agency": rec.get("agency", ""),
                "ref": rec.get("foi_reference", ""),
                "title": title[:140],
                "reasons": issues,
            })
            continue
        item = dict(rec)
        item["clean_title"] = title
        item["title_stem"] = clean_title_stem(title).lower()
        item["page_nums"] = parse_page_numbers(rec.get("pages"))
        item["first_page"] = item["page_nums"][0] if item["page_nums"] else 0
        item["col_sig"] = tuple(c.lower().strip() for c in cols)
        clean_items.append(item)

    # Group by (doc_id, col_sig, title_stem) — only stitches identical tables within the same PDF
    grouped: dict[tuple[str, tuple[str, ...], str], list[dict[str, Any]]] = collections.defaultdict(list)
    for item in clean_items:
        grouped[(item["doc_id"] or item["table_id"], item["col_sig"], item["title_stem"])].append(item)

    datasets: list[dict[str, Any]] = []
    for (_doc_id, _col_sig, _stem), members in grouped.items():
        members.sort(key=lambda x: (x["first_page"], x["table_id"]))
        # Split into contiguous clusters (allow up to 2-page gap for blank/divider pages)
        clusters: list[list[dict[str, Any]]] = []
        for m in members:
            if not clusters:
                clusters.append([m])
                continue
            prev_last = clusters[-1][-1]["page_nums"][-1] if clusters[-1][-1]["page_nums"] else 0
            cur_first = m["first_page"]
            if prev_last and cur_first and (cur_first - prev_last) <= 2:
                clusters[-1].append(m)
            elif not prev_last and not cur_first:
                clusters[-1].append(m)
            else:
                clusters.append([m])

        for cl in clusters:
            lead = cl[0]
            cols = lead["cols"]
            cols_lower = [c.lower().strip() for c in cols]
            stitched_rows: list[list[str]] = []
            all_pages: list[int] = []
            total_facts = 0
            source_ids: list[str] = []
            for m in cl:
                source_ids.append(m["table_id"])
                all_pages.extend(m["page_nums"])
                total_facts += int(m.get("n_facts") or 0)
                for row in m["rows"]:
                    # Drop repeated header rows inside continuation pages
                    if [v.lower().strip() for v in row] == cols_lower:
                        continue
                    stitched_rows.append(row)

            # Stable dataset_id: keep lead table_id if single-page, else short hash of lead + cluster size
            if len(cl) == 1:
                ds_id = lead["table_id"]
            else:
                h = hashlib.sha1(("|".join(source_ids)).encode("utf-8")).hexdigest()[:12]
                ds_id = f"ds_{h}"

            first_pg = min(all_pages) if all_pages else 0
            doc_url = lead.get("doc_url") or ""
            pdf_page_url = f"{doc_url}#page={first_pg}" if (doc_url and first_pg and "#" not in doc_url and doc_url.lower().endswith(".pdf")) else doc_url

            datasets.append({
                "id": ds_id,
                "tier": "verified",
                "agency_slug": lead["agency_slug"],
                "agency": lead["agency"],
                "portfolio": lead.get("portfolio") or "",
                "ref": lead.get("foi_reference") or "",
                "date": lead.get("release_date_iso") or "",
                "title": lead["clean_title"],
                "request": (lead.get("request_title") or "")[:240],
                "units": (lead.get("units") or "")[:120],
                "pages": format_page_range(all_pages) or (lead.get("pages") or ""),
                "first_page": first_pg,
                "stitched_pages": len(cl),
                "source_table_ids": source_ids,
                "rows": len(stitched_rows),
                "cols": len(cols),
                # the real count, 0 included: before 10 Dec 2026 a table with no facts showed rows x (cols - 1)
                "facts": total_facts,
                "doc_url": doc_url,
                "pdf_page_url": pdf_page_url,
                "csv": f"verified_csv/{ds_id}.csv",
                "dataset_json": f"datasets/{ds_id}.json",
                "_cols": cols,
                "_rows": stitched_rows,
            })

    datasets.sort(key=lambda d: (-d["facts"], -(d["rows"]), d["date"] or ""), reverse=False)
    # Sort strictly by facts desc, date desc
    datasets.sort(key=lambda d: (-d["facts"], d["id"]))
    return datasets, quarantined


def _sql_list(ids: set[str]) -> str:
    """SQL IN-list of ids; ids are hex strings, checked so nothing else reaches the SQL."""
    for i in ids:
        if not re.fullmatch(r"[A-Za-z0-9_\-]+", i):
            raise ValueError(f"suppression id is not a plain id: {i!r}")
    return "(" + ", ".join(f"'{i}'" for i in sorted(ids)) + ")" if ids else "('')"


def prune_stale(folder: Path, suffix: str, keep_ids: set[str]) -> int:
    """Delete files an earlier export wrote that this export no longer produces.

    Without this, a table that stopped qualifying (failed its check, quarantined, excluded
    for personal information) stays in data/public and is still uploaded.
    """
    if not keep_ids:
        raise RuntimeError(f"refusing to prune {folder}: this export produced no datasets")
    n = 0
    for p in folder.glob(f"*{suffix}"):
        if p.stem not in keep_ids:
            p.unlink()
            n += 1
    return n


def export_public(
    db_path: Path, out_dir: Path, pii_list: Path = DEFAULT_PII_LIST, allow_unmatched: bool = False,
    verify_path: Path = DEFAULT_VERIFY, counters_path: Path = DEFAULT_COUNTERS,
) -> dict[str, Any]:
    screen = PiiScreen.load(pii_list)
    out_dir.mkdir(parents=True, exist_ok=True)
    # Present from the first write until every check has passed. publish_public_r2.py refuses to
    # upload while it exists: an export that stopped part-way, or whose suppression list did not
    # fully match, has left unscreened files in out_dir.
    unfinished = out_dir / UNFINISHED_MARKER
    unfinished.write_text("export started and did not finish cleanly; do not publish\n", encoding="utf-8")
    csv_out = out_dir / "verified_csv"
    ds_out = out_dir / "datasets"
    csv_out.mkdir(parents=True, exist_ok=True)
    ds_out.mkdir(parents=True, exist_ok=True)

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        # Personal-information screen (scripts/pii_screen.py): every text column below goes through it.
        withheld_request_titles = {
            r[0] for r in con.execute(
                f"SELECT title FROM requests WHERE request_id IN {_sql_list(screen.request_titles)}"
            ).fetchall() if r[0]
        }

        def lineage_title(text: Any) -> Any:
            # request titles copied onto tables carry no request_id, so match on the text
            if isinstance(text, str) and text in withheld_request_titles:
                screen.counts["request_title_withheld_on_table"] += 1
                return TITLE_MARK
            return screen.clean_text(text)

        V = "VARCHAR"
        con.create_function("pii_text", screen.clean_text, [V], V)
        con.create_function("pii_req_title", screen.request_title, [V, V], V, null_handling="special")
        con.create_function("pii_tab_title", screen.table_title, [V, V], V, null_handling="special")
        con.create_function("pii_lineage_title", lineage_title, [V], V)
        con.create_function("pii_fact", screen.clean_cell, [V, V], V, null_handling="special")
        excluded_sql = _sql_list(screen.exclude_tables)

        # What was actually checked on each listed table (verify_report.csv), published as `checks_run`
        verify = load_verify(verify_path)
        table_checks: dict[str, list[str]] = {}
        for tid, csv_path in con.execute(
            "SELECT table_id, csv_path FROM tables WHERE method = 'vision' AND check_status LIKE 'pass%'"
        ).fetchall():
            vrow = verify.get(_verify_key(csv_path))
            if vrow is None or vrow.get("status") != "pass":
                raise ChecksMissing(f"table {tid} is listed as passed but verify_report.csv "
                                    f"{'has no row for it' if vrow is None else 'says ' + repr(vrow.get('status'))}")
            _, body = read_full_csv(ROOT / (csv_path or "").replace("\\", "/"))
            table_checks[tid] = checks_for(vrow, body)
        if not table_checks:
            raise ChecksMissing("no passed vision tables found")
        # build_facts.py writes the row-counter columns it left out; a missing file means a stale facts build
        if not counters_path.exists():
            raise ChecksMissing(f"{counters_path} not found: rerun `python3 -P scripts/build_facts.py`")
        with counters_path.open(encoding="utf-8", newline="") as fh:
            counter_columns = sum(1 for r in csv.DictReader(fh) if r["table_id"] in table_checks)
        con.create_function(
            "checks_run", lambda tid: "; ".join(table_checks[tid]) if tid in table_checks else None,
            [V], V, null_handling="special")
        # listed cells: read their text from the source CSVs before the fact rows are screened
        for tid, csv_path in con.execute(
            f"SELECT table_id, csv_path FROM tables WHERE table_id IN {_sql_list(set(screen.cells))}"
        ).fetchall():
            # an unreadable CSV resolves nothing; require_all_matched() then fails the export
            screen.resolve_cells(tid, *read_full_csv(ROOT / (csv_path or "").replace("\\", "/")))

        # 1. Typed Parquet exports (ZSTD compressed, zero raw PDFs)
        con.execute(f"""
            COPY (
                SELECT agency_slug, agency, portfolio, website, type_of_body,
                       TRY_CAST(staff_asl AS INTEGER) AS staff_asl, foi_page_url
                FROM agencies
                ORDER BY agency
            ) TO '{(out_dir / 'agencies.parquet').as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)
        """)

        con.execute(f"""
            COPY (
                SELECT r.request_id, r.log_slug, l.agency_slug, a.agency,
                       r.foi_reference, pii_req_title(r.request_id, r.title) AS title,
                       r.release_date_iso, r.decision_std,
                       TRY_CAST(r.n_documents AS INTEGER) AS n_documents
                FROM requests r
                LEFT JOIN logs l ON r.log_slug = l.log_slug
                LEFT JOIN agencies a ON l.agency_slug = a.agency_slug
                ORDER BY r.release_date_iso DESC NULLS LAST, r.request_id
            ) TO '{(out_dir / 'requests.parquet').as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)
        """)

        con.execute(f"""
            COPY (
                WITH doc_urls AS (
                    SELECT DISTINCT ON (doc_id) doc_id, doc_url
                    FROM document_sources
                    WHERE doc_url IS NOT NULL AND doc_url <> ''
                    ORDER BY doc_id, doc_url
                )
                SELECT t.table_id, t.doc_id, t.method, t.pages,
                       TRY_CAST(t.table_n AS INTEGER) AS table_n,
                       pii_tab_title(t.table_id, t.title) AS title,
                       pii_tab_title(t.table_id, t.caption) AS caption,
                       pii_text(t.units) AS units,
                       TRY_CAST(t.n_rows AS INTEGER) AS n_rows,
                       TRY_CAST(t.n_cols AS INTEGER) AS n_cols,
                       t.check_status,
                       CASE
                         -- passed, but no check had anything to test (a table of text): not "verified"
                         WHEN t.method = 'vision' AND t.check_status LIKE 'pass%'
                              AND COALESCE(checks_run(t.table_id), '') = '' THEN 'vision_unchecked'
                         WHEN t.method = 'vision' AND t.check_status LIKE 'pass%' THEN 'verified'
                         WHEN t.method = 'vision' THEN 'vision_flagged'
                         ELSE 'legacy_pdfplumber'
                       END AS trust_tier,
                       checks_run(t.table_id) AS checks_run,
                       tl.agency_slug, tl.agency, tl.foi_reference,
                       pii_lineage_title(tl.request_title) AS request_title,
                       tl.release_date_iso, du.doc_url
                FROM tables t
                LEFT JOIN (
                    SELECT DISTINCT ON (table_id)
                           table_id, agency_slug, agency, foi_reference,
                           request_title, release_date_iso
                    FROM table_lineage
                    -- a table can link to several requests: pick one the same way every run
                    ORDER BY table_id, release_date_iso NULLS LAST, request_id
                ) tl ON t.table_id = tl.table_id
                LEFT JOIN doc_urls du ON t.doc_id = du.doc_id
                WHERE t.table_id NOT IN {excluded_sql}
                ORDER BY trust_tier, tl.agency, t.table_id
            ) TO '{(out_dir / 'tables.parquet').as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)
        """)

        has_facts = con.execute(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'facts'"
        ).fetchone()[0] > 0
        n_facts_total = 0
        n_verified_facts = 0
        n_checked_facts = 0
        n_unnamed_facts = 0
        if has_facts:
            n_facts_total = int(con.execute("SELECT COUNT(*) FROM facts").fetchone()[0])
            # every text column of facts except the ids goes through the screen
            fact_schema = con.execute("DESCRIBE facts").fetchall()
            not_text = [r[0] for r in fact_schema if r[1] != "VARCHAR"]
            if not_text:
                raise RuntimeError(f"facts columns are not VARCHAR, so the screen cannot cover them: {not_text}")
            fact_text_cols = [
                r[0] for r in fact_schema if r[0] not in ("fact_id", "table_id", "check_status", "layout")
            ]
            fact_replace = ", ".join(f'pii_fact(table_id, "{c}") AS "{c}"' for c in fact_text_cols)
            con.execute(f"""
                COPY (
                    SELECT * REPLACE ({fact_replace}),
                           -- the file and total are named "verified", but a table passes when every
                           -- check that could run passed, and for some tables none could. These two
                           -- columns say, per fact, what was tested on its source table.
                           COALESCE(checks_run(table_id), '') AS checks_run,
                           COALESCE(checks_run(table_id), '') <> '' AS checked,
                           regexp_full_match(lower(trim("column")), '{UNNAMED_COLUMN_RE}') AS unnamed_column
                    FROM facts
                    WHERE layout = 'checked' AND check_status LIKE 'pass%'
                      AND table_id NOT IN {excluded_sql}
                ) TO '{(out_dir / 'verified_facts.parquet').as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)
            """)
            n_verified_facts = int(con.execute(
                "SELECT COUNT(*) FROM facts WHERE layout = 'checked' AND check_status LIKE 'pass%' "
                f"AND table_id NOT IN {excluded_sql}"
            ).fetchone()[0])
            n_checked_facts = int(con.execute(
                "SELECT COUNT(*) FROM facts WHERE layout = 'checked' AND check_status LIKE 'pass%' "
                f"AND table_id NOT IN {excluded_sql} AND COALESCE(checks_run(table_id), '') <> ''"
            ).fetchone()[0])
            n_unnamed_facts = int(con.execute(
                "SELECT COUNT(*) FROM facts WHERE layout = 'checked' AND check_status LIKE 'pass%' "
                f"AND table_id NOT IN {excluded_sql} "
                f"""AND regexp_full_match(lower(trim("column")), '{UNNAMED_COLUMN_RE}')"""
            ).fetchone()[0])

        # 2. Fetch ONLY Verified vision tables for the public explorer (retires legacy pdfplumber!)
        rows = con.execute("""
            WITH lineage AS (
                SELECT DISTINCT ON (table_id)
                       table_id, agency_slug, agency, portfolio, foi_reference,
                       request_title, release_date_iso
                FROM table_lineage
                -- a table can link to several requests: pick one the same way every run
                ORDER BY table_id, release_date_iso NULLS LAST, request_id
            ),
            doc_urls AS (
                SELECT DISTINCT ON (doc_id) doc_id, doc_url
                FROM document_sources
                WHERE doc_url IS NOT NULL AND doc_url <> ''
                ORDER BY doc_id, doc_url
            ),
            fact_counts AS (
                SELECT table_id, COUNT(*) AS n_facts
                FROM facts
                GROUP BY table_id
            )
            SELECT t.table_id, t.doc_id, t.pages, t.title, t.caption, t.units,
                   t.csv_path, COALESCE(fc.n_facts, 0) AS n_facts,
                   l.agency_slug, l.agency, l.portfolio, l.foi_reference,
                   l.request_title, l.release_date_iso, du.doc_url
            FROM tables t
            LEFT JOIN lineage l ON t.table_id = l.table_id
            LEFT JOIN doc_urls du ON t.doc_id = du.doc_id
            LEFT JOIN fact_counts fc ON t.table_id = fc.table_id
            WHERE t.method = 'vision' AND t.check_status LIKE 'pass%'
            ORDER BY l.agency, t.doc_id, t.pages, t.table_id
        """).fetchall()

        col_names = [
            "table_id", "doc_id", "pages", "title", "caption", "units",
            "csv_path", "n_facts", "agency_slug", "agency", "portfolio",
            "foi_reference", "request_title", "release_date_iso", "doc_url",
        ]

        raw_verified: list[dict[str, Any]] = []
        for raw in rows:
            rec = dict(zip(col_names, raw))
            if screen.is_excluded(rec["table_id"]):
                continue
            rec["title"] = screen.table_title(rec["table_id"], rec["title"])
            rec["caption"] = screen.table_title(rec["table_id"], rec["caption"])
            rec["units"] = screen.clean_text(rec["units"])
            rec["request_title"] = lineage_title(rec["request_title"])
            csv_rel = (rec["csv_path"] or "").replace("\\", "/")
            cols, body_rows = read_full_csv(ROOT / csv_rel) if csv_rel else ([], [])
            rec["agency_slug"] = rec["agency_slug"] or "unknown"
            rec["agency"] = rec["agency"] or rec["agency_slug"]
            # header and body go through the same screen, so a repeated header row still
            # equals the header when the stitcher looks for it
            rec["cols"] = screen.clean_rows(rec["table_id"], [cols])[0]
            rec["rows"] = screen.clean_rows(rec["table_id"], body_rows)
            raw_verified.append(rec)

        n_agencies = int(con.execute("SELECT COUNT(DISTINCT agency_slug) FROM table_lineage").fetchone()[0])
        n_requests = int(con.execute("SELECT COUNT(*) FROM requests").fetchone()[0])
        n_docs = int(con.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
        n_tables_all = int(con.execute("SELECT COUNT(*) FROM tables").fetchone()[0])
    finally:
        con.close()

    datasets, quarantined = stitch_verified_records(raw_verified)
    if not datasets:
        raise RuntimeError(
            f"export produced 0 datasets from {len(raw_verified)} verified tables "
            "(source CSVs unreadable?): nothing written to datasets/ or verified_csv/, nothing pruned"
        )

    # Write stitched CSVs + lazy per-dataset JSONs and build slim catalog
    # Load optional Gemini Flex dataset enrichments (plain-English takeaway + topics)
    enr_path = ROOT / "data" / "extract" / "vision" / "dataset_enrichments.jsonl"
    enrichments: dict[str, dict[str, Any]] = {}
    if enr_path.exists():
        for line in enr_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                if isinstance(rec.get("takeaway"), str):
                    rec["takeaway"] = screen.clean_text(rec["takeaway"])
                if isinstance(rec.get("topics"), list):
                    rec["topics"] = [screen.clean_text(t) for t in rec["topics"]]
                if rec.get("id"):
                    enrichments[rec["id"]] = rec
            except Exception:
                continue

    slim_catalog: list[dict[str, Any]] = []
    checks_tally: collections.Counter = collections.Counter()
    agency_stats: dict[str, dict[str, Any]] = {}
    ds_rows: dict[str, tuple[list[str], list[list[str]]]] = {}
    for ds in datasets:
        cols = ds.pop("_cols")
        body_rows = ds.pop("_rows")
        ds_rows[ds["id"]] = (cols, body_rows)
        # A takeaway was written by a model that read the unscreened table. Where the table has
        # a withheld title or cell, or its request title is withheld, drop the takeaway and topics.
        if ds["request"] == TITLE_MARK or any(screen.is_listed_table(t) for t in ds["source_table_ids"]):
            if enrichments.pop(ds["id"], None) is not None:
                screen.counts["takeaway_dropped"] += 1

        # a stitched dataset claims only the checks that ran on every one of its pages
        per_page = [table_checks[t] for t in ds["source_table_ids"]]
        ds_checks = [c for c in CHECK_NAMES.values() if all(c in pc for pc in per_page)]
        ds_arith = any(c in ARITHMETIC for c in ds_checks)
        checks_tally[("; ".join(ds_checks) or "none")] += 1

        # Write clean stitched CSV
        with (csv_out / f"{ds['id']}.csv").open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(cols)
            w.writerows(body_rows)

        # Write lazy full dataset JSON (fetched on demand when user clicks a row/card)
        ds_payload = {
            "id": ds["id"],
            "title": ds["title"],
            "agency": ds["agency"],
            "ref": ds["ref"],
            "date": ds["date"],
            "pages": ds["pages"],
            "stitched_pages": ds["stitched_pages"],
            "units": ds["units"],
            "doc_url": ds["doc_url"],
            "pdf_page_url": ds["pdf_page_url"],
            "csv": ds["csv"],
            "checks_run": ds_checks,
            "arithmetic_checked": ds_arith,
            "takeaway": (enrichments.get(ds["id"]) or {}).get("takeaway", ""),
            "topics": (enrichments.get(ds["id"]) or {}).get("topics", []),
            "cols": cols,
            "rows": body_rows,
        }
        (ds_out / f"{ds['id']}.json").write_text(json.dumps(ds_payload, separators=(",", ":")), encoding="utf-8")

        ag_slug = ds["agency_slug"]
        st = agency_stats.setdefault(ag_slug, {
            "slug": ag_slug,
            "agency": ds["agency"],
            "portfolio": ds["portfolio"],
            "verified_datasets": 0,
            "verified_tables": 0,
            "listed_datasets": 0,
            "facts": 0,
        })
        # verified_* count only datasets a check tested; listed_datasets is everything shown
        st["listed_datasets"] += 1
        if ds_checks:
            st["verified_datasets"] += 1
            st["verified_tables"] += ds["stitched_pages"]
        st["facts"] += ds["facts"]

        slim_catalog.append({
            "id": ds["id"],
            # "unchecked": listed, but no automated check tested anything on some page of it (Pete, 10 Dec 2026)
            "tier": "verified" if ds_checks else "unchecked",
            "agency_slug": ds["agency_slug"],
            "agency": ds["agency"],
            "ref": ds["ref"],
            "date": ds["date"],
            "title": ds["title"],
            "request": ds["request"],
            "units": ds["units"],
            "pages": ds["pages"],
            "stitched_pages": ds["stitched_pages"],
            "rows": ds["rows"],
            "cols": ds["cols"],
            "facts": ds["facts"],
            "doc_url": ds["doc_url"],
            "pdf_page_url": ds["pdf_page_url"],
            "csv": ds["csv"],
            "dataset_json": ds["dataset_json"],
            "checks_run": ds_checks,
            "arithmetic_checked": ds_arith,
            "takeaway": (enrichments.get(ds["id"]) or {}).get("takeaway", ""),
            "topics": (enrichments.get(ds["id"]) or {}).get("topics", []),
        })

    # Remove files an earlier export wrote that this one no longer produces
    live_ids = {t["id"] for t in slim_catalog}
    pruned_csv = prune_stale(csv_out, ".csv", live_ids)
    pruned_json = prune_stale(ds_out, ".json", live_ids)

    agencies_list = sorted(agency_stats.values(), key=lambda x: (-x["listed_datasets"], -x["facts"], x["agency"]))

    # Curated featured shelf (all verified, stitched, quality-gated)
    featured: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    featured_tables: dict[str, _Table] = {}
    for needle, tag, headline, blurb in FEATURED_SPECS:
        nl = needle.lower()
        hit = next((t for t in slim_catalog if nl in (t["title"] or "").lower() and t["id"] not in used_ids), None)
        if hit:
            # a fact count typed into the shelf text must still be the matched dataset's count
            for typed in re.findall(r"(\d[\d,]*) verified facts", f"{headline} {blurb}"):
                if int(typed.replace(",", "")) != hit["facts"]:
                    raise RuntimeError(f"featured shelf text for {needle!r} says {typed} verified facts; "
                                       f"dataset {hit['id']} has {hit['facts']}. Update FEATURED_SPECS.")
            used_ids.add(hit["id"])
            featured_tables[needle] = _Table(needle, *ds_rows[hit["id"]])
            featured.append({
                "id": hit["id"],
                "tag": tag,
                "headline": headline,
                "blurb": blurb,
                "agency": hit["agency"],
                "date": hit["date"],
                "rows": hit["rows"],
                "cols": hit["cols"],
                "facts": hit["facts"],
                "stitched_pages": hit["stitched_pages"],
            })
    n_featured_checks = check_featured_claims(featured_tables)
    print(f"FEATURED SHELF | {len(featured)} datasets, {n_featured_checks} typed numbers checked against their rows")

    quality_audit = {
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "raw_verified_pages_checked": len(raw_verified),
        "quarantined_count": len(quarantined),
        "stitched_logical_datasets": len(slim_catalog),
        "continuation_pages_collapsed": (len(raw_verified) - len(quarantined)) - len(slim_catalog),
        "legacy_pdfplumber_exposed_in_web_ui": 0,
        "pii_screen": screen.public_report(),
        # datasets by the checks that ran on every page of them; "none" = no check tested anything
        "datasets_by_checks_run": dict(sorted(checks_tally.items(), key=lambda kv: -kv[1])),
        "datasets_with_an_arithmetic_check": sum(n for k, n in checks_tally.items() if set(k.split("; ")) & ARITHMETIC),
        "row_counter_columns_left_out_of_facts": counter_columns,
        "stale_files_pruned": {"verified_csv": pruned_csv, "datasets": pruned_json},
        "quarantined": quarantined,
    }

    manifest = {
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "schema_version": 2,
        "attribution": ATTRIBUTION_NOTICE,
        "totals": {
            "agencies_with_tables": n_agencies,
            "agencies_with_verified": len(agencies_list),
            "foi_requests": n_requests,
            "unique_documents": n_docs,
            "raw_tables": n_tables_all,
            "facts_total": n_facts_total,
            "verified_facts": n_verified_facts,
            "checked_facts": n_checked_facts,
            "unnamed_column_facts": n_unnamed_facts,
            "verified_source_tables": len(raw_verified) - len(quarantined),
            # listed = verified + unchecked; a page that labels its whole list should read listed_datasets
            "verified_datasets": sum(1 for t in slim_catalog if t["tier"] == "verified"),
            "listed_datasets": len(slim_catalog),
            "unchecked_datasets": sum(1 for t in slim_catalog if t["tier"] == "unchecked"),
            "quarantined_tables": len(quarantined),
            "explorer_verified_tables": sum(1 for t in slim_catalog if t["tier"] == "verified"),
            "explorer_total_tables": len(slim_catalog),
        },
        "artifacts": [
            "catalog_slim.json",
            "oaic_scorecard.json",
            "oaic_scorecard.parquet",
            "quality_audit.json",
            "agencies.parquet",
            "requests.parquet",
            "tables.parquet",
            "verified_facts.parquet",
        ],
    }

    slim_payload = {
        "manifest": manifest,
        "quality_audit": {k: v for k, v in quality_audit.items() if k != "quarantined"},
        "agencies": agencies_list,
        "featured": featured,
        "tables": slim_catalog,
    }

    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (out_dir / "quality_audit.json").write_text(json.dumps(quality_audit, indent=2), encoding="utf-8")
    slim_bytes = json.dumps(slim_payload, separators=(",", ":")).encode("utf-8")
    (out_dir / "catalog_slim.json").write_bytes(slim_bytes)
    # Keep explorer_index.json updated cleanly (zero legacy pdfplumber junk) for backward compatibility
    (out_dir / "explorer_index.json").write_bytes(slim_bytes)

    print(
        f"V2 PUBLIC EXPORT COMPLETE | verified_src={len(raw_verified)} -> quarantined={len(quarantined)} -> "
        f"stitched_datasets={len(slim_catalog)} (collapsed {quality_audit['continuation_pages_collapsed']} continuations) | "
        f"catalog_slim={len(slim_bytes)/1024:.0f} KB | featured={len(featured)} | agencies={len(agencies_list)}"
    )
    rep = screen.public_report()
    print(f"PII SCREEN | applied={rep['applied']} | list sizes={rep['list_sizes']}")
    print(f"STALE FILES PRUNED | verified_csv={pruned_csv} datasets={pruned_json}")
    if not allow_unmatched:
        # raises: a listed entry that matched nothing protects nothing. Do not publish this tree.
        screen.require_all_matched()
    elif screen.unmatched():
        print(f"WARNING (--allow-unmatched): listed entries that matched nothing: {screen.unmatched()}")
    if not screen.unmatched():  # under --allow-unmatched the marker stays: look, do not publish
        unfinished.unlink()
    return manifest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Export v2 verified stitched FOI datasets + slim catalog")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--pii-list", type=Path, default=DEFAULT_PII_LIST,
                    help="personal-information suppression list (ids only; see scripts/pii_screen.py)")
    ap.add_argument("--allow-unmatched", action="store_true",
                    help="do not fail when a listed id or cell key matched nothing")
    args = ap.parse_args(argv)
    export_public(args.db, args.out_dir, args.pii_list, args.allow_unmatched)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Export rights-compliant public Parquet + instant-search explorer JSON from catalogue.duckdb.

Never republishes raw PDFs (per docs/rights.md). Exports only extracted tabular statistics,
catalogue metadata, source URLs, FOI references, and `© Commonwealth of Australia` attribution.

Outputs under `data/public/` (or `--out-dir`):
  - `agencies.parquet`, `requests.parquet`, `tables.parquet`, `verified_facts.parquet`
  - `explorer_index.json` (agencies summary, featured datasets, searchable table catalog)
  - `verified_csv/<table_id>.csv` (1-click clean CSV downloads for every Verified table)
  - `manifest.json` (totals, trust-tier breakdown, rights & attribution notice)
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb

GENERIC_TITLE_RE = re.compile(
    r"^(?:continued\b|table\s*\d+\s*\(?continued|appendix\s+[a-z0-9]+$|"
    r"geographical\s+data$|summary\s+table$|sheet\s*\d+$|document\s*\d+$|"
    r"attachment\s+[a-z0-9]+$)",
    re.I,
)


def human_title(title: str, caption: str, request_title: str, table_id: str) -> str:
    base = (title or "").strip() or (caption or "").strip()
    req = (request_title or "").strip()
    if not base:
        return (req or table_id)[:240]
    if req and GENERIC_TITLE_RE.search(base):
        short_req = req[:95].rstrip(" .:-")
        if short_req.lower() not in base.lower():
            return f"{short_req} — {base}"[:240]
    return base[:240]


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
        "Detailed demographic and payment-suspension breakdown released by the Department of Social Services.",
    ),
]

ROOT = Path("C:/dev/foicommons")
DATA = ROOT / "data"
DEFAULT_DB = DATA / "catalogue" / "catalogue.duckdb"
DEFAULT_OUT = DATA / "public"

ATTRIBUTION_NOTICE = (
    "Extracted statistical tables derived from Commonwealth Freedom of Information (FOI) "
    "disclosure logs. Original source material © Commonwealth of Australia. "
    "Always verify against the linked agency disclosure log release."
)


def read_preview(
    csv_rel: str,
    max_rows: int = 8,
    max_cols: int = 20,
    max_cell_chars: int = 80,
) -> tuple[list[str], list[list[str]]]:
    p = ROOT / csv_rel
    if not p.exists():
        return [], []
    def _clip(s: str) -> str:
        s = " ".join(s.split())
        return (s[: max_cell_chars - 1] + "…") if len(s) > max_cell_chars else s
    try:
        with p.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            reader = csv.reader(fh)
            raw_header = next(reader, [])
            if not raw_header:
                return [], []
            header = [_clip(c) or f"col_{i+1}" for i, c in enumerate(raw_header[:max_cols])]
            rows = []
            for row in reader:
                if len(rows) >= max_rows:
                    break
                clipped = [_clip(v) for v in row[: len(header)]]
                if len(clipped) < len(header):
                    clipped.extend([""] * (len(header) - len(clipped)))
                if any(clipped):
                    rows.append(clipped)
            return (header, rows) if rows else ([], [])
    except Exception:
        return [], []


def export_public(db_path: Path, out_dir: Path, max_machine_tables: int = 6000) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_out = out_dir / "verified_csv"
    csv_out.mkdir(parents=True, exist_ok=True)

    con = duckdb.connect(str(db_path), read_only=True)
    try:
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
                       r.foi_reference, r.title, r.release_date_iso, r.decision_std,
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
                )
                SELECT t.table_id, t.doc_id, t.method, t.pages,
                       TRY_CAST(t.table_n AS INTEGER) AS table_n,
                       t.title, t.caption, t.units,
                       TRY_CAST(t.n_rows AS INTEGER) AS n_rows,
                       TRY_CAST(t.n_cols AS INTEGER) AS n_cols,
                       t.check_status,
                       CASE
                         WHEN t.method = 'vision' AND t.check_status LIKE 'pass%' THEN 'verified'
                         WHEN t.method = 'vision' THEN 'vision_flagged'
                         ELSE 'machine_lead'
                       END AS trust_tier,
                       tl.agency_slug, tl.agency, tl.foi_reference, tl.request_title,
                       tl.release_date_iso, du.doc_url
                FROM tables t
                LEFT JOIN (
                    SELECT DISTINCT ON (table_id)
                           table_id, agency_slug, agency, foi_reference,
                           request_title, release_date_iso
                    FROM table_lineage
                ) tl ON t.table_id = tl.table_id
                LEFT JOIN doc_urls du ON t.doc_id = du.doc_id
                ORDER BY trust_tier, tl.agency, t.table_id
            ) TO '{(out_dir / 'tables.parquet').as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)
        """)

        # Check if facts table exists in DuckDB
        has_facts = con.execute(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'facts'"
        ).fetchone()[0] > 0
        n_facts_total = 0
        n_verified_facts = 0
        if has_facts:
            n_facts_total = int(con.execute("SELECT COUNT(*) FROM facts").fetchone()[0])
            con.execute(f"""
                COPY (
                    SELECT * FROM facts
                    WHERE layout = 'checked' AND check_status LIKE 'pass%'
                ) TO '{(out_dir / 'verified_facts.parquet').as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)
            """)
            n_verified_facts = int(con.execute(
                "SELECT COUNT(*) FROM facts WHERE layout = 'checked' AND check_status LIKE 'pass%'"
            ).fetchone()[0])

        # 2. Build compact JSON catalog for instant client-side explorer
        # Include ALL verified/vision tables + top informative text-layer tables (ranked by facts/rows)
        rows = con.execute("""
            WITH lineage AS (
                SELECT DISTINCT ON (table_id)
                       table_id, agency_slug, agency, portfolio, foi_reference,
                       request_title, release_date_iso
                FROM table_lineage
            ),
            doc_urls AS (
                SELECT DISTINCT ON (doc_id) doc_id, doc_url
                FROM document_sources
                WHERE doc_url IS NOT NULL AND doc_url <> ''
            ),
            fact_counts AS (
                SELECT table_id, COUNT(*) AS n_facts
                FROM facts
                GROUP BY table_id
            )
            SELECT t.table_id, t.method, t.pages, t.title, t.caption, t.units,
                   TRY_CAST(t.n_rows AS INTEGER) AS n_rows,
                   TRY_CAST(t.n_cols AS INTEGER) AS n_cols,
                   t.check_status, t.csv_path,
                   COALESCE(fc.n_facts, 0) AS n_facts,
                   l.agency_slug, l.agency, l.portfolio, l.foi_reference,
                   l.request_title, l.release_date_iso, du.doc_url
            FROM tables t
            LEFT JOIN lineage l ON t.table_id = l.table_id
            LEFT JOIN doc_urls du ON t.doc_id = du.doc_id
            LEFT JOIN fact_counts fc ON t.table_id = fc.table_id
            WHERE (t.method = 'vision')
               OR (COALESCE(fc.n_facts, 0) >= 10 AND TRY_CAST(t.n_rows AS INTEGER) >= 2 AND TRY_CAST(t.n_cols AS INTEGER) >= 2)
            ORDER BY
              CASE WHEN t.method = 'vision' AND t.check_status LIKE 'pass%' THEN 0
                   WHEN t.method = 'vision' THEN 1
                   ELSE 2 END,
              COALESCE(fc.n_facts, 0) DESC,
              l.release_date_iso DESC NULLS LAST
        """).fetchall()

        cols = [
            "table_id", "method", "pages", "title", "caption", "units",
            "n_rows", "n_cols", "check_status", "csv_path", "n_facts",
            "agency_slug", "agency", "portfolio", "foi_reference",
            "request_title", "release_date_iso", "doc_url",
        ]

        catalog: list[dict[str, Any]] = []
        agency_stats: dict[str, dict[str, Any]] = {}
        n_verified_tables = 0
        n_vision_flagged = 0
        n_machine_leads = 0

        for raw in rows:
            rec = dict(zip(cols, raw))
            is_vision = rec["method"] == "vision"
            is_verified = is_vision and str(rec["check_status"] or "").startswith("pass")
            if is_verified:
                tier = "verified"
                n_verified_tables += 1
            elif is_vision:
                tier = "vision_flagged"
                n_vision_flagged += 1
            else:
                if n_machine_leads >= max_machine_tables:
                    continue
                tier = "machine_lead"
                n_machine_leads += 1

            ag_slug = rec["agency_slug"] or "unknown"
            ag_name = rec["agency"] or ag_slug
            st = agency_stats.setdefault(ag_slug, {
                "slug": ag_slug,
                "agency": ag_name,
                "portfolio": rec["portfolio"] or "",
                "verified_tables": 0,
                "total_tables": 0,
                "facts": 0,
            })
            st["total_tables"] += 1
            st["facts"] += int(rec["n_facts"] or 0)
            if is_verified:
                st["verified_tables"] += 1

            # Copy clean CSV for every vision table and extract inline preview for ALL tiers
            dl_rel = None
            prev_cols: list[str] = []
            prev_rows: list[list[str]] = []
            csv_rel = (rec["csv_path"] or "").replace("\\", "/")
            if is_vision and csv_rel:
                src_csv = ROOT / csv_rel
                if src_csv.exists():
                    dst = csv_out / f"{rec['table_id']}.csv"
                    shutil.copy2(src_csv, dst)
                    dl_rel = f"verified_csv/{rec['table_id']}.csv"
                    prev_cols, prev_rows = read_preview(csv_rel, max_rows=6, max_cols=18, max_cell_chars=80)
            elif csv_rel:
                prev_cols, prev_rows = read_preview(csv_rel, max_rows=5, max_cols=10, max_cell_chars=55)

            display_title = human_title(rec["title"], rec["caption"], rec["request_title"], rec["table_id"])
            catalog.append({
                "id": rec["table_id"],
                "tier": tier,
                "status": rec["check_status"] or "",
                "agency_slug": ag_slug,
                "agency": ag_name,
                "ref": rec["foi_reference"] or "",
                "date": rec["release_date_iso"] or "",
                "title": display_title[:240],
                "request": (rec["request_title"] or "")[:240],
                "units": (rec["units"] or "")[:120],
                "pages": rec["pages"] or "",
                "rows": int(rec["n_rows"] or 0),
                "cols": int(rec["n_cols"] or 0),
                "facts": int(rec["n_facts"] or 0),
                "doc_url": rec["doc_url"] or "",
                "csv": dl_rel,
                "preview_cols": prev_cols,
                "preview_rows": prev_rows,
            })

        # Totals across full catalogue
        n_agencies = int(con.execute("SELECT COUNT(DISTINCT agency_slug) FROM table_lineage").fetchone()[0])
        n_requests = int(con.execute("SELECT COUNT(*) FROM requests").fetchone()[0])
        n_docs = int(con.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
        n_tables_all = int(con.execute("SELECT COUNT(*) FROM tables").fetchone()[0])
    finally:
        con.close()

    agencies_list = sorted(agency_stats.values(), key=lambda x: (-x["verified_tables"], -x["facts"], x["agency"]))

    manifest = {
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "attribution": ATTRIBUTION_NOTICE,
        "totals": {
            "agencies_with_tables": n_agencies,
            "foi_requests": n_requests,
            "unique_documents": n_docs,
            "raw_tables": n_tables_all,
            "facts_total": n_facts_total,
            "verified_facts": n_verified_facts,
            "explorer_verified_tables": n_verified_tables,
            "explorer_vision_flagged": n_vision_flagged,
            "explorer_machine_leads": n_machine_leads,
            "explorer_total_tables": len(catalog),
        },
        "artifacts": [
            "agencies.parquet",
            "requests.parquet",
            "tables.parquet",
            "verified_facts.parquet",
            "explorer_index.json",
        ],
    }

    # Pick verified featured tables dynamically by title match (1 per curated story card)
    featured: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    verified_only = [t for t in catalog if t["tier"] == "verified"]
    for needle, tag, headline, blurb in FEATURED_SPECS:
        nl = needle.lower()
        hit = next((t for t in verified_only if nl in (t["title"] or "").lower() and t["id"] not in used_ids), None)
        if hit:
            used_ids.add(hit["id"])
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
            })

    explorer = {
        "manifest": manifest,
        "agencies": agencies_list,
        "featured": featured,
        "tables": catalog,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (out_dir / "explorer_index.json").write_text(json.dumps(explorer, separators=(",", ":")), encoding="utf-8")
    print(
        f"PUBLIC EXPORT COMPLETE | verified_tables={n_verified_tables} | vision_flagged={n_vision_flagged} "
        f"| machine_leads={n_machine_leads} | verified_facts={n_verified_facts:,} / {n_facts_total:,} "
        f"| agencies={len(agencies_list)} -> {out_dir}"
    )
    return manifest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Export public Parquet and explorer JSON for FOI Commons")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--max-machine-tables", type=int, default=6000)
    args = ap.parse_args(argv)
    export_public(args.db, args.out_dir, max_machine_tables=args.max_machine_tables)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

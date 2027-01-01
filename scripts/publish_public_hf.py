#!/usr/bin/env python3
"""Generate the Hugging Face Dataset Card and publish curated foicommons Parquet artifacts.

Safety & rights invariants (matching publish_public_r2.py):
  - Refuses to publish if `data/public/.export_unfinished` exists.
  - Never uploads raw PDFs or anything under `data/pii/`.
  - Strictly uploads the screened public Parquet tables, manifest/quality_audit JSONs,
    non-destructive `corrections/` sidecar, and the generated `README.md` Dataset Card.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parent))
from validate_corrections import validate_corrections, write_corrections_parquet  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PUBLIC_DIR = ROOT / "data" / "public"
CORRECTIONS_DIR = ROOT / "corrections"
DOCS_CARD_PATH = ROOT / "docs" / "DATASET-CARD.md"
UNFINISHED_MARKER = ".export_unfinished"

DEFAULT_REPO_ID = "peteowen1/foicommons-au"

PARQUET_SUBSETS: tuple[tuple[str, str, str], ...] = (
    (
        "verified_facts",
        "verified_facts.parquet",
        "One row per extracted statistical cell from screened vision-transcribed Commonwealth FOI tables, with period, geography, category, `value`, `value_raw`, and `checks_run` provenance.",
    ),
    (
        "tables",
        "tables.parquet",
        "Complete table index across 14,312 unique Commonwealth FOI documents (both `vision` and `pdfplumber` extractions), carrying `trust_tier`, `checks_run`, and source `doc_url`.",
    ),
    (
        "requests",
        "requests.parquet",
        "Commonwealth FOI disclosure-log entries (`foi_reference`, title, standardised decision, release date, and document count).",
    ),
    (
        "agencies",
        "agencies.parquet",
        "Australian Government Organisations Register (AGOR) agency directory mapped to disclosure logs.",
    ),
    (
        "oaic_scorecard",
        "oaic_scorecard.parquet",
        "OAIC Commonwealth FOI agency secrecy scorecard (FY 2024–25 full-year + YTD 2025–26 refusal, delay, charge, and statutory exemption metrics across 228 agencies).",
    ),
    (
        "anao_audits",
        "anao_audits.parquet",
        "Australian National Audit Office (ANAO) performance audit reports metadata feed.",
    ),
)


def _parquet_row_count(path: Path) -> int:
    if not path.exists():
        return 0
    return pq.read_metadata(path).num_rows


def _fmt_int(n: int | float) -> str:
    return f"{int(n):,}"


def render_dataset_card(
    manifest: dict[str, Any],
    quality_audit: dict[str, Any],
    row_counts: dict[str, int],
    repo_id: str = DEFAULT_REPO_ID,
    n_corrections: int = 0,
) -> str:
    """Build a Hugging Face YAML-frontmatter Dataset Card grounded in live export files."""
    t = manifest.get("totals", {})
    built_at = manifest.get("built_at", "unknown")
    checks_map: dict[str, int] = quality_audit.get("datasets_by_checks_run", {})
    arith_datasets = int(quality_audit.get("datasets_with_an_arithmetic_check", 0))
    listed_datasets = int(t.get("listed_datasets", 0))
    verified_datasets = int(t.get("verified_datasets", 0))
    unchecked_datasets = int(t.get("unchecked_datasets", 0))
    verified_facts = int(t.get("verified_facts", 0))
    checked_facts = int(t.get("checked_facts", 0))
    unnamed_facts = int(t.get("unnamed_column_facts", 0))
    quarantined = int(t.get("quarantined_tables", 0))
    agencies_verified = int(t.get("agencies_with_verified", 0))
    foi_requests = int(t.get("foi_requests", 0))
    unique_docs = int(t.get("unique_documents", 0))
    raw_tables = int(t.get("raw_tables", 0))

    pii_applied = (quality_audit.get("pii_screen") or {}).get("applied", {})
    pii_total = sum(int(v) for v in pii_applied.values()) if isinstance(pii_applied, dict) else 0

    yaml_configs = []
    for cfg_name, fname, _ in PARQUET_SUBSETS:
        yaml_configs.append(
            f"  - config_name: {cfg_name}\n"
            f"    data_files:\n"
            f"      - split: train\n"
            f"        path: data/{fname}"
        )
    if n_corrections > 0:
        yaml_configs.append(
            "  - config_name: corrections\n"
            "    data_files:\n"
            "      - split: train\n"
            "        path: data/corrections.parquet"
        )
    configs_block = "\n".join(yaml_configs)

    subset_rows = []
    for cfg_name, fname, desc in PARQUET_SUBSETS:
        subset_rows.append(f"| `data/{fname}` | `{cfg_name}` | {_fmt_int(row_counts.get(cfg_name, 0))} | {desc} |")
    if n_corrections > 0:
        subset_rows.append(
            f"| `data/corrections.parquet` | `corrections` | {_fmt_int(n_corrections)} | Non-destructive community cell corrections verified against linked agency PDFs. |"
        )
    subsets_md = "\n".join(subset_rows)

    top_checks = list(checks_map.items())[:10]
    checks_md = "\n".join(
        f"| `{k}` | {_fmt_int(v)} | {100.0 * v / max(1, listed_datasets):.1f}% |" for k, v in top_checks
    )

    return f"""---
license: cc-by-4.0
language:
  - en
pretty_name: Australian Commonwealth FOI Data Commons
tags:
  - australia
  - freedom-of-information
  - foi
  - government
  - public-policy
  - civic-data
  - tabular
  - ocr
  - public-figures
size_categories:
  - 100K<n<1M
configs:
{configs_block}
---

# Australian Commonwealth FOI Data Commons (`foicommons`)

Structured statistical tables, agency secrecy metrics, and disclosure-log metadata extracted from **Australian Commonwealth Freedom of Information (FOI) disclosure logs** — published open-access as Parquet alongside [Public Figures (`/foi/`)](https://publicfigures.com.au/foi/) and [github.com/peteowen1/foicommons](https://github.com/peteowen1/foicommons).

- **Snapshot built:** `{built_at}`
- **Coverage:** `{_fmt_int(foi_requests)}` disclosure-log entries · `{_fmt_int(unique_docs)}` unique documents · `{_fmt_int(raw_tables)}` extracted tables across `{agencies_verified}` verified agencies (`54` agencies with tables)
- **Verified public facts:** `{_fmt_int(verified_facts)}` statistical cells across `{_fmt_int(listed_datasets)}` stitched logical datasets (`{_fmt_int(verified_datasets)}` check-passed, `{_fmt_int(unchecked_datasets)}` unchecked, `{_fmt_int(arith_datasets)}` arithmetic-checked, `{_fmt_int(quarantined)}` quarantined by header/structure gates)
- **Raw PDFs are NOT republished here.** Every dataset and table links directly back to the official agency release (`doc_url`) so you can verify any number against the original government document.

## Quick Start (2 lines of Python or DuckDB)

```python
import pandas as pd

facts = pd.read_parquet("hf://datasets/{repo_id}/data/verified_facts.parquet")
oaic = pd.read_parquet("hf://datasets/{repo_id}/data/oaic_scorecard.parquet")
```

```sql
-- DuckDB (zero download boilerplate)
SELECT agency, COUNT(*) AS n_tables, SUM(n_rows) AS total_rows
FROM 'hf://datasets/{repo_id}/data/tables.parquet'
WHERE trust_tier = 'verified'
GROUP BY 1 ORDER BY 2 DESC LIMIT 15;
```

```python
from datasets import load_dataset

facts = load_dataset("{repo_id}", "verified_facts", split="train")
```

## Subsets & Files

| File | Config | Rows | Description |
| :--- | :--- | ---: | :--- |
{subsets_md}

Additional metadata snapshots: `metadata/manifest.json` and `metadata/quality_audit.json`.

## How Good Is It? (Measured Checks & Known Faults)

These are **machine transcriptions** from scanned and text-layer government PDFs — not hand-keyed official releases. Always verify high-stakes figures against the linked agency PDF (`doc_url`).

### 1. Automated Verification Breakdown (`datasets_by_checks_run`)

Every listed vision table passed all automated checks that could run on it; `checks_run` on each dataset and fact row states *which* checks actually tested numbers (a check with zero testable cells is never reported as passed):

| Checks Run & Passed | Stitched Datasets | Share of Listed (`{_fmt_int(listed_datasets)}`) |
| :--- | ---: | ---: |
{checks_md}

### 2. Measured Error & Audit Findings

- **OCR presence vs. OCR position check (`scripts/ocr_position_report.py`, Dec 2026):** Standard cell-presence OCR checks pass a single-digit mutation **15.0%** of the time (`12,373 / 82,521` tested cells) and cannot detect swapped cells. Adding a strict line-and-column spatial check (`OCR position`) reduced single-digit mutation leakage to **0.8%** (`701 / 82,521`) — datasets passing it carry `OCR position` in `checks_run`.
- **Blind repair & eye audit (Dec 2026):** Repair reads are blind (told only that a check flagged the page, never given failing cells or sums). All `17` published tables (`290` facts) that passed after earlier repair without an OCR/text digit check were audited by eye against their source scans: **0 wrong digits**.
- **Header & structure quality gate:** `{_fmt_int(quarantined)}` tables with synthetic/blank headers (`col_1`, `col_2`, ...), Excel letter bars, or empty rows are quarantined out of the verified public list (`metadata/quality_audit.json` lists every quarantined table and reason).
- **Personal information screening:** Automated and human-reviewed suppression passes applied `{_fmt_int(pii_total)}` redactions/removals across request titles, table titles, emails, mobile numbers, and private-individual cells before export (`0` unmatched suppression entries).

### 3. Known Faults & Coverage Gaps

- **Unchecked datasets (`{_fmt_int(unchecked_datasets)}` of `{_fmt_int(listed_datasets)}`):** Tables where no independent check could test any numeric cell remain published with `checked = false` (`{ _fmt_int(verified_facts - checked_facts)}` facts). Filter `WHERE checked = true` for strictly checked facts (`{_fmt_int(checked_facts)}`).
- **Unnamed columns (`{_fmt_int(unnamed_facts)}` facts):** Cells whose source column lacked a printed header carry `unnamed_column = true`.
- **Lone-digit cells:** Presence OCR checks skip single-digit values (`0`–`9`), so lone digits without arithmetic totals are untested by OCR alone.
- **Agency coverage gaps:** NDIS returned HTTP 403 and is excluded under our politeness rules (no block/Cloudflare bypass). Right to Know scraping is paused pending written permission. Text-layer (`pdfplumber`) tables in `tables.parquet` carry unchecked machine measure labels and are excluded from `verified_facts.parquet`.
- **Raw vs. cleaned values:** `verified_facts.parquet` preserves both `value` (normalised numeric string) and `value_raw` (as printed, including brackets, commas, `%`, `<5`, `-`).

## Adding Corrections (Non-Destructive PRs)

Never overwrite machine readings. Submit verified fixes as a CSV under `corrections/<your-handle>-<YYYY-MM-DD>.csv` via a Pull Request on [Hugging Face](https://huggingface.co/datasets/{repo_id}/discussions) or [GitHub](https://github.com/peteowen1/foicommons/tree/dev/corrections):

```csv
table_id,csv_line,column,reading_raw,reading_corrected,source_page_url,contributor,note
```

See [`corrections/README.md`](https://github.com/peteowen1/foicommons/blob/dev/corrections/README.md) for schema validation rules.

## Source, Rights & Attribution

- **Original source material:** © Commonwealth of Australia (agency FOI disclosure logs, OAIC FOI statistics, ANAO performance audit listings). Derived structured datasets are released under **CC BY 4.0**.
- **No PDF redistribution:** Source PDFs are retained privately only as a working archive; each record links directly to the agency URL.
- **Takedown:** If any record contains private personal information or an attribution error, open an issue or discussion and it will be removed promptly without argument.
- **Citation:** `Pete Owen, Australian Commonwealth FOI Data Commons (foicommons), https://huggingface.co/datasets/{repo_id} & https://publicfigures.com.au/foi/, CC BY 4.0.`
"""


def collect_hf_files(
    public_dir: Path = PUBLIC_DIR,
    corrections_dir: Path = CORRECTIONS_DIR,
) -> tuple[list[tuple[Path, str]], dict[str, int], int]:
    """Validate export safety & corrections and return `(files_to_upload, row_counts, n_corrections)`."""
    if (public_dir / UNFINISHED_MARKER).exists():
        raise RuntimeError(
            f"{public_dir / UNFINISHED_MARKER} exists: last export was incomplete or failed PII checks. Refusing to publish."
        )

    corr_rows, corr_errors = validate_corrections(corrections_dir)
    if corr_errors:
        raise RuntimeError("Correction validation failed:\n" + "\n".join(corr_errors))

    files: list[tuple[Path, str]] = []
    row_counts: dict[str, int] = {}
    for cfg_name, fname, _ in PARQUET_SUBSETS:
        p = public_dir / fname
        if not p.exists():
            raise FileNotFoundError(f"Missing required public Parquet artifact: {p}")
        files.append((p, f"data/{fname}"))
        row_counts[cfg_name] = _parquet_row_count(p)

    for meta_name in ("manifest.json", "quality_audit.json"):
        mp = public_dir / meta_name
        if mp.exists():
            files.append((mp, f"metadata/{meta_name}"))

    if corr_rows:
        corr_pq = public_dir / "corrections.parquet"
        write_corrections_parquet(corr_rows, corr_pq)
        files.append((corr_pq, "data/corrections.parquet"))

    corr_readme = corrections_dir / "README.md"
    if corr_readme.exists():
        files.append((corr_readme, "corrections/README.md"))
    for csv_path in sorted(corrections_dir.glob("*.csv")) if corrections_dir.exists() else []:
        files.append((csv_path, f"corrections/{csv_path.name}"))

    return files, row_counts, len(corr_rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate Dataset Card and publish foicommons Parquet to Hugging Face")
    ap.add_argument("--repo-id", default=DEFAULT_REPO_ID)
    ap.add_argument("--public-dir", type=Path, default=PUBLIC_DIR)
    ap.add_argument("--corrections-dir", type=Path, default=CORRECTIONS_DIR)
    ap.add_argument("--write-docs-card", type=Path, default=DOCS_CARD_PATH)
    ap.add_argument("--dry-run", action="store_true", help="Generate Dataset Card and validate files without uploading")
    args = ap.parse_args(argv)

    manifest = json.loads((args.public_dir / "manifest.json").read_text(encoding="utf-8"))
    quality_audit = json.loads((args.public_dir / "quality_audit.json").read_text(encoding="utf-8"))
    files, row_counts, n_corr = collect_hf_files(args.public_dir, args.corrections_dir)

    card = render_dataset_card(
        manifest=manifest,
        quality_audit=quality_audit,
        row_counts=row_counts,
        repo_id=args.repo_id,
        n_corrections=n_corr,
    )

    if args.write_docs_card:
        args.write_docs_card.parent.mkdir(parents=True, exist_ok=True)
        args.write_docs_card.write_text(card, encoding="utf-8")
        print(f"Wrote Dataset Card -> {args.write_docs_card}")

    total_mb = sum(p.stat().st_size for p, _ in files) / 1e6
    print(f"Prepared {len(files)} files ({total_mb:.2f} MB) for hf://datasets/{args.repo_id}")
    for p, dest in files:
        print(f"  {dest} ({p.stat().st_size:,} B)")

    if args.dry_run:
        return 0

    from huggingface_hub import CommitOperationAdd, HfApi  # lazy import so unit tests run without network deps

    api = HfApi()
    api.create_repo(repo_id=args.repo_id, repo_type="dataset", exist_ok=True, private=False)

    ops = [
        CommitOperationAdd(path_in_repo="README.md", path_or_fileobj=card.encode("utf-8")),
        *[CommitOperationAdd(path_in_repo=dest, path_or_fileobj=str(p)) for p, dest in files],
    ]
    commit = api.create_commit(
        repo_id=args.repo_id,
        repo_type="dataset",
        operations=ops,
        commit_message=f"Publish foicommons snapshot ({manifest.get('built_at', 'latest')})",
    )
    print(f"Published -> https://huggingface.co/datasets/{args.repo_id} ({commit.commit_url})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

---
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
  - config_name: verified_facts
    data_files:
      - split: train
        path: data/verified_facts.parquet
  - config_name: tables
    data_files:
      - split: train
        path: data/tables.parquet
  - config_name: requests
    data_files:
      - split: train
        path: data/requests.parquet
  - config_name: agencies
    data_files:
      - split: train
        path: data/agencies.parquet
  - config_name: oaic_scorecard
    data_files:
      - split: train
        path: data/oaic_scorecard.parquet
  - config_name: anao_audits
    data_files:
      - split: train
        path: data/anao_audits.parquet
---

# Australian Commonwealth FOI Data Commons (`foicommons`)

Structured statistical tables, agency secrecy metrics, and disclosure-log metadata extracted from **Australian Commonwealth Freedom of Information (FOI) disclosure logs** — published open-access as Parquet alongside [Public Figures (`/foi/`)](https://publicfigures.com.au/foi/) and [github.com/peteowen1/foicommons](https://github.com/peteowen1/foicommons).

- **Snapshot built:** `2026-12-18T04:37:49+00:00`
- **Coverage:** `12,320` disclosure-log entries · `14,312` unique documents · `146,336` extracted tables across `41` verified agencies (`54` agencies with tables)
- **Verified public facts:** `254,888` statistical cells across `8,369` stitched logical datasets (`7,425` check-passed, `944` unchecked, `2,190` arithmetic-checked, `89` quarantined by header/structure gates)
- **Raw PDFs are NOT republished here.** Every dataset and table links directly back to the official agency release (`doc_url`) so you can verify any number against the original government document.

## Quick Start (2 lines of Python or DuckDB)

```python
import pandas as pd

facts = pd.read_parquet("hf://datasets/peteowen1/foicommons-au/data/verified_facts.parquet")
oaic = pd.read_parquet("hf://datasets/peteowen1/foicommons-au/data/oaic_scorecard.parquet")
```

```sql
-- DuckDB (zero download boilerplate)
SELECT agency, COUNT(*) AS n_tables, SUM(n_rows) AS total_rows
FROM 'hf://datasets/peteowen1/foicommons-au/data/tables.parquet'
WHERE trust_tier = 'verified'
GROUP BY 1 ORDER BY 2 DESC LIMIT 15;
```

```python
from datasets import load_dataset

facts = load_dataset("peteowen1/foicommons-au", "verified_facts", split="train")
```

## Subsets & Files

| File | Config | Rows | Description |
| :--- | :--- | ---: | :--- |
| `data/verified_facts.parquet` | `verified_facts` | 254,888 | One row per extracted statistical cell from screened vision-transcribed Commonwealth FOI tables, with period, geography, category, `value`, `value_raw`, and `checks_run` provenance. |
| `data/tables.parquet` | `tables` | 146,336 | Complete table index across 14,312 unique Commonwealth FOI documents (both `vision` and `pdfplumber` extractions), carrying `trust_tier`, `checks_run`, and source `doc_url`. |
| `data/requests.parquet` | `requests` | 12,320 | Commonwealth FOI disclosure-log entries (`foi_reference`, title, standardised decision, release date, and document count). |
| `data/agencies.parquet` | `agencies` | 195 | Australian Government Organisations Register (AGOR) agency directory mapped to disclosure logs. |
| `data/oaic_scorecard.parquet` | `oaic_scorecard` | 228 | OAIC Commonwealth FOI agency secrecy scorecard (FY 2024–25 full-year + YTD 2025–26 refusal, delay, charge, and statutory exemption metrics across 228 agencies). |
| `data/anao_audits.parquet` | `anao_audits` | 50 | Australian National Audit Office (ANAO) performance audit reports metadata feed. |

Additional metadata snapshots: `metadata/manifest.json` and `metadata/quality_audit.json`.

## How Good Is It? (Measured Checks & Known Faults)

These are **machine transcriptions** from scanned and text-layer government PDFs — not hand-keyed official releases. Always verify high-stakes figures against the linked agency PDF (`doc_url`).

### 1. Automated Verification Breakdown (`datasets_by_checks_run`)

Every listed vision table passed all automated checks that could run on it; `checks_run` on each dataset and fact row states *which* checks actually tested numbers (a check with zero testable cells is never reported as passed):

| Checks Run & Passed | Stitched Datasets | Share of Listed (`8,369`) |
| :--- | ---: | ---: |
| `OCR; OCR position` | 2,282 | 27.3% |
| `OCR` | 2,233 | 26.7% |
| `none` | 944 | 11.3% |
| `OCR; OCR position; column totals` | 623 | 7.4% |
| `OCR; column totals` | 561 | 6.7% |
| `text layer; OCR; OCR position` | 395 | 4.7% |
| `text layer; OCR` | 297 | 3.5% |
| `OCR; OCR position; row sums` | 287 | 3.4% |
| `OCR; row sums` | 190 | 2.3% |
| `column totals` | 144 | 1.7% |

### 2. Measured Error & Audit Findings

- **OCR presence vs. OCR position check (`scripts/ocr_position_report.py`, Dec 2026):** Standard cell-presence OCR checks pass a single-digit mutation **15.0%** of the time (`12,373 / 82,521` tested cells) and cannot detect swapped cells. Adding a strict line-and-column spatial check (`OCR position`) reduced single-digit mutation leakage to **0.8%** (`701 / 82,521`) — datasets passing it carry `OCR position` in `checks_run`.
- **Blind repair & eye audit (Dec 2026):** Repair reads are blind (told only that a check flagged the page, never given failing cells or sums). All `17` published tables (`290` facts) that passed after earlier repair without an OCR/text digit check were audited by eye against their source scans: **0 wrong digits**.
- **Header & structure quality gate:** `89` tables with synthetic/blank headers (`col_1`, `col_2`, ...), Excel letter bars, or empty rows are quarantined out of the verified public list (`metadata/quality_audit.json` lists every quarantined table and reason).
- **Personal information screening:** Automated and human-reviewed suppression passes applied `436` redactions/removals across request titles, table titles, emails, mobile numbers, and private-individual cells before export (`0` unmatched suppression entries).

### 3. Known Faults & Coverage Gaps

- **Unchecked datasets (`944` of `8,369`):** Tables where no independent check could test any numeric cell remain published with `checked = false` (`7,774` facts). Filter `WHERE checked = true` for strictly checked facts (`247,114`).
- **Unnamed columns (`7,733` facts):** Cells whose source column lacked a printed header carry `unnamed_column = true`.
- **Lone-digit cells:** Presence OCR checks skip single-digit values (`0`–`9`), so lone digits without arithmetic totals are untested by OCR alone.
- **Agency coverage gaps:** NDIS returned HTTP 403 and is excluded under our politeness rules (no block/Cloudflare bypass). Right to Know scraping is paused pending written permission. Text-layer (`pdfplumber`) tables in `tables.parquet` carry unchecked machine measure labels and are excluded from `verified_facts.parquet`.
- **Raw vs. cleaned values:** `verified_facts.parquet` preserves both `value` (normalised numeric string) and `value_raw` (as printed, including brackets, commas, `%`, `<5`, `-`).

## Adding Corrections (Non-Destructive PRs)

Never overwrite machine readings. Submit verified fixes as a CSV under `corrections/<your-handle>-<YYYY-MM-DD>.csv` via a Pull Request on [Hugging Face](https://huggingface.co/datasets/peteowen1/foicommons-au/discussions) or [GitHub](https://github.com/peteowen1/foicommons/tree/dev/corrections):

```csv
table_id,csv_line,column,reading_raw,reading_corrected,source_page_url,contributor,note
```

See [`corrections/README.md`](https://github.com/peteowen1/foicommons/blob/dev/corrections/README.md) for schema validation rules.

## Source, Rights & Attribution

- **Original source material:** © Commonwealth of Australia (agency FOI disclosure logs, OAIC FOI statistics, ANAO performance audit listings). Derived structured datasets are released under **CC BY 4.0**.
- **No PDF redistribution:** Source PDFs are retained privately only as a working archive; each record links directly to the agency URL.
- **Takedown:** If any record contains private personal information or an attribution error, open an issue or discussion and it will be removed promptly without argument.
- **Citation:** `Pete Owen, Australian Commonwealth FOI Data Commons (foicommons), https://huggingface.co/datasets/peteowen1/foicommons-au & https://publicfigures.com.au/foi/, CC BY 4.0.`

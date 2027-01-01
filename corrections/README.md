# Community Corrections (`corrections/`)

Machine readings in `verified_facts.parquet` and `tables.parquet` are **never overwritten** by human corrections. Instead, verified fixes live alongside them as append-only CSV files in this directory and publish as a separate `corrections` sidecar table (`corrections.parquet`) so researchers can inspect both the raw machine reading and any human-checked correction side-by-side.

## Schema

Add a CSV file named `corrections/<your-handle>-<YYYY-MM-DD>.csv` (UTF-8, comma-separated) with these exact columns:

| Column | Required | Description |
|---|---|---|
| `table_id` | Yes | 12-char hex `table_id` from `tables.parquet` / `verified_facts.parquet` |
| `csv_line` | Yes | 1-based data row number (`csv_line` in `verified_facts.parquet`) |
| `column` | Yes | Exact column name as it appears in the extracted CSV |
| `reading_raw` | Yes | Value currently published in `verified_facts.parquet` (`value_raw`) |
| `reading_corrected` | Yes | Value as printed on the linked agency PDF scan (use `WITHHOLD` if the cell contains private personal information) |
| `source_page_url` | Yes | Direct `http(s)://` URL to the agency disclosure log or PDF page |
| `contributor` | Yes | Your GitHub or Hugging Face handle |
| `note` | No | Brief explanation (e.g. `scanned digit 8 read as 3 on p.14`) |

## Rules

1. **Verify against the original agency release** (`doc_url` / `pdf_page_url`).
2. **Never add personal information** (private individual names, emails, phone numbers).
3. **Only contribute text you are free to share under CC BY 4.0.** Do not copy transcriptions from paywalled or restricted third-party services.
4. Validate locally before opening a PR on GitHub or Hugging Face:

```bash
python -P scripts/validate_corrections.py
```

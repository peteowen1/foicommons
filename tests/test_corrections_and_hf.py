"""Tests for community corrections validation and Hugging Face Dataset Card publishing."""

from __future__ import annotations

import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from scripts import publish_public_hf as hf_pub
from scripts import validate_corrections as vc


def _write_dummy_parquet(path: Path, n_rows: int = 3) -> None:
    tbl = pa.table({"id": [str(i) for i in range(n_rows)]})
    pq.write_table(tbl, path)


def test_validate_corrections_accepts_clean_csv_and_writes_parquet(tmp_path: Path) -> None:
    cdir = tmp_path / "corrections"
    cdir.mkdir()
    (cdir / "alice-2027-01-02.csv").write_text(
        "table_id,csv_line,column,reading_raw,reading_corrected,source_page_url,contributor,note\n"
        "abcdef123456,4,Total,\"1,230\",\"1,280\",https://dss.gov.au/foi/doc.pdf,alice,scanned 8 read as 3\n",
        encoding="utf-8",
    )

    rows, errors = vc.validate_corrections(cdir, known_table_ids={"abcdef123456"})
    assert errors == []
    assert len(rows) == 1
    assert rows[0]["reading_corrected"] == "1,280"
    assert rows[0]["source_file"] == "alice-2027-01-02.csv"

    out_pq = tmp_path / "corrections.parquet"
    vc.write_corrections_parquet(rows, out_pq)
    tbl = pq.read_table(out_pq)
    assert tbl.num_rows == 1
    assert tbl.column("table_id").to_pylist() == ["abcdef123456"]


def test_validate_corrections_rejects_pii_duplicates_and_bad_schema(tmp_path: Path) -> None:
    cdir = tmp_path / "corrections"
    cdir.mkdir()
    (cdir / "bad.csv").write_text(
        "table_id,csv_line,column,reading_raw,reading_corrected,source_page_url,contributor,note\n"
        "abcdef123456,2,Name,Jane,jane@example.com,https://dss.gov.au/doc.pdf,bob,email leak\n"
        "abcdef123456,2,Name,Jane,0412 345 678,ftp://bad.url,bob,dup + phone + bad url\n",
        encoding="utf-8",
    )

    _, errors = vc.validate_corrections(cdir)
    joined = "\n".join(errors)
    assert "email address" in joined
    assert "Australian mobile" in joined
    assert "duplicate correction key" in joined
    assert "http:// or https://" in joined


def test_collect_hf_files_refuses_unfinished_export(tmp_path: Path) -> None:
    pub = tmp_path / "public"
    pub.mkdir()
    (pub / hf_pub.UNFINISHED_MARKER).write_text("in progress", encoding="utf-8")
    with pytest.raises(RuntimeError, match="incomplete"):
        hf_pub.collect_hf_files(pub, tmp_path / "corrections")


def test_render_dataset_card_and_collect_files(tmp_path: Path) -> None:
    pub = tmp_path / "public"
    pub.mkdir()
    for _, fname, _ in hf_pub.PARQUET_SUBSETS:
        _write_dummy_parquet(pub / fname, n_rows=5)

    manifest = {
        "built_at": "2026-12-18T04:37:49+00:00",
        "totals": {
            "agencies_with_verified": 41,
            "foi_requests": 12320,
            "unique_documents": 14312,
            "raw_tables": 146336,
            "verified_facts": 254888,
            "checked_facts": 247114,
            "unnamed_column_facts": 7733,
            "verified_datasets": 7425,
            "listed_datasets": 8369,
            "unchecked_datasets": 944,
            "quarantined_tables": 89,
        },
    }
    quality_audit = {
        "datasets_by_checks_run": {"OCR; OCR position": 2282, "OCR": 2233},
        "datasets_with_an_arithmetic_check": 2190,
        "pii_screen": {"applied": {"cell_removed": 65, "email_removed": 6}},
    }
    (pub / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (pub / "quality_audit.json").write_text(json.dumps(quality_audit), encoding="utf-8")

    files, row_counts, n_corr = hf_pub.collect_hf_files(pub, tmp_path / "corrections")
    assert n_corr == 0
    assert row_counts["verified_facts"] == 5
    dests = {d for _, d in files}
    assert "data/verified_facts.parquet" in dests
    assert "metadata/manifest.json" in dests
    assert not any(d.endswith(".pdf") for d in dests)

    card = hf_pub.render_dataset_card(manifest, quality_audit, row_counts, repo_id="peteowen1/foicommons-au")
    assert card.startswith("---\nlicense: cc-by-4.0")
    assert "config_name: verified_facts" in card
    assert "254,888" in card
    assert "15.0%" in card and "0.8%" in card
    assert "hf://datasets/peteowen1/foicommons-au/data/verified_facts.parquet" in card

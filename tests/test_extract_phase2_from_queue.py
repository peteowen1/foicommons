"""Unit tests for Phase-2 clean-queue table & chart extraction (`scripts/extract_phase2_from_queue.py`)."""

from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import extract_phase2_from_queue as epq  # noqa: E402
import transcribe_vision as tv  # noqa: E402


def test_load_existing_cache_keys_and_select_uncached_queue(tmp_path: Path) -> None:
    root = tmp_path
    pdf = root / "data" / "raw" / "ag" / "doc.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"%PDF-1.4\n")

    vision_dir = root / "data" / "extract" / "vision"
    vision_dir.mkdir(parents=True, exist_ok=True)

    prior_ckpt = vision_dir / "transcribe_ckpt.jsonl"
    prior_ckpt.write_text(
        json.dumps({"page_sha256": "sha_prior_1", "doc_id": "d1", "file": "data/raw/ag/doc.pdf", "page": 1}) + "\n",
        encoding="utf-8",
    )

    # Pre-existing .meta.json (e.g. pre-ckpt vision extraction)
    meta_dir = vision_dir / "ag" / "REF2"
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "p0002_t1.meta.json").write_text(
        json.dumps({"source_pdf": pdf.as_posix(), "pages": [2], "doc_id": "d2"}),
        encoding="utf-8",
    )

    # Current run checkpoint
    run_ckpt = vision_dir / "phase2_top500" / "extractions.jsonl"
    run_ckpt.parent.mkdir(parents=True, exist_ok=True)
    run_ckpt.write_text(
        json.dumps({"render_sha256": "sha_run_3", "doc_id": "d3", "rel_path": "data/raw/ag/doc.pdf", "page": 3}) + "\n",
        encoding="utf-8",
    )

    cache_keys = epq.load_existing_cache_keys(
        prior_ckpt=prior_ckpt,
        vision_dir=vision_dir,
        run_ckpt=run_ckpt,
        scan_meta_json=True,
        root=root,
    )

    rows = [
        # Cached via prior_ckpt (triage_sha)
        {"queue_rank": 1, "render_sha256": "r1", "triage_sha256": "sha_prior_1", "doc_id": "d1", "rel_path": "data/raw/ag/doc.pdf", "file": pdf.as_posix(), "page": 1},
        # Cached via prior .meta.json (doc_id, page)
        {"queue_rank": 2, "render_sha256": "r2", "triage_sha256": "t2", "doc_id": "d2", "rel_path": "data/raw/ag/doc.pdf", "file": pdf.as_posix(), "page": 2},
        # Cached via run_ckpt
        {"queue_rank": 3, "render_sha256": "sha_run_3", "triage_sha256": "t3", "doc_id": "d3", "rel_path": "data/raw/ag/doc.pdf", "file": pdf.as_posix(), "page": 3},
        # Uncached #1
        {"queue_rank": 5, "render_sha256": "r_new_a", "triage_sha256": "t_new_a", "doc_id": "d4", "rel_path": "data/raw/ag/doc.pdf", "file": pdf.as_posix(), "page": 4},
        # Duplicate render_sha256 of Uncached #1 -> skipped
        {"queue_rank": 6, "render_sha256": "r_new_a", "triage_sha256": "t_new_a2", "doc_id": "d4b", "rel_path": "data/raw/ag/doc.pdf", "file": pdf.as_posix(), "page": 5},
        # Uncached #2 (out of order in input DF -> sorted by queue_rank)
        {"queue_rank": 4, "render_sha256": "r_new_b", "triage_sha256": "t_new_b", "doc_id": "d5", "rel_path": "data/raw/ag/doc.pdf", "file": pdf.as_posix(), "page": 6},
    ]
    selected, stats = epq.select_uncached_queue(pd.DataFrame(rows), cache_keys, limit=10, root=root)
    assert stats["cache_prior_phase2"] == 2
    assert stats["cache_run_ckpt"] == 1
    assert stats["intra_queue_dup"] == 1
    assert [r["queue_rank"] for r in selected] == [4, 5]


def test_extract_usage_tokens_handles_thoughts_and_totals() -> None:
    assert epq.extract_usage_tokens(None) == (0, 0, 0)
    # Thoughts reported separately from total_output_tokens
    u_sep = SimpleNamespace(total_input_tokens=2000, total_output_tokens=500, total_thought_tokens=300, total_tokens=2800)
    assert epq.extract_usage_tokens(u_sep) == (2000, 800, 300)
    # Thoughts already included in total_output_tokens
    u_inc = SimpleNamespace(total_input_tokens=2000, total_output_tokens=800, total_thought_tokens=300, total_tokens=2800)
    assert epq.extract_usage_tokens(u_inc) == (2000, 800, 300)
    # Zero thoughts
    u_zero = SimpleNamespace(total_input_tokens=1500, total_output_tokens=400, total_thought_tokens=0, total_tokens=1900)
    assert epq.extract_usage_tokens(u_zero) == (1500, 400, 0)


class _FakeInteraction:
    def __init__(self, text: str, in_tok: int = 1800, out_tok: int = 420):
        self.output_text = text
        self.usage = SimpleNamespace(
            total_input_tokens=in_tok,
            total_output_tokens=out_tok,
            total_thought_tokens=0,
            total_tokens=in_tok + out_tok,
        )

    def model_dump(self, mode: str = "json") -> dict:
        return {"output_text": self.output_text, "id": "fake-q"}


class _FakeClient:
    def __init__(self, replies):
        self._replies = list(replies)
        self.interactions = self

    def create(self, **kwargs):
        r = self._replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return _FakeInteraction(r)


def test_call_gemini_extract_queue_page_and_errors(tmp_path: Path) -> None:
    payload = {
        "page_status": "extracted",
        "skip_reason": "",
        "items": [
            {
                "source_kind": "table",
                "is_approximate": False,
                "time_span": "2022-23 to 2024-25",
                "headline_finding": "Total cases fell from 4,703 to 3,134.",
                "title": "ACT Court Outcomes",
                "units": "cases",
                "notes": "",
                "columns": ["year", "cases"],
                "rows": [["2022-23", "4,703"], ["2024-25", "3,134"]],
                "row_sums": [],
                "col_totals": [],
            }
        ],
    }
    row = {
        "canonical_agency": "Australian Federal Police",
        "reference": "LEX 4660",
        "title": "Briefs",
        "page": 12,
        "queue_rank": 79,
        "render_sha256": "abc",
        "doc_id": "d1",
        "rel_path": "data/raw/afp/f.pdf",
        "triage_kind": "stats",
        "p_extractable_numeric_table": 0.99,
        "p_clean_statistical_chart": 0.89,
        "public_interest_topic": "defence_national_security",
    }
    raw_stem = tmp_path / "p0012_extract"
    parsed, in_t, out_t, th_t = epq.call_gemini_extract_queue_page(
        b"jpegbytes", row, "gemini-3.5-flash-lite", "high", raw_path=raw_stem, client=_FakeClient([json.dumps(payload)])
    )
    assert parsed.page_status == "extracted"
    assert len(parsed.items) == 1
    assert parsed.items[0].source_kind == "table"
    assert (in_t, out_t, th_t) == (1800, 420, 0)
    raw_files = list(tmp_path.glob("*.json.gz"))
    assert len(raw_files) == 1
    saved = json.load(gzip.open(raw_files[0], "rt", encoding="utf-8"))
    assert saved["request"]["queue_rank"] == 79

    # Recitation block -> MODEL_REFUSED without raising
    refused, i2, o2, _ = epq.call_gemini_extract_queue_page(
        b"jpegbytes", row, "gemini-3.5-flash-lite", "high", client=_FakeClient([ValueError("400 RECITATION block")])
    )
    assert refused.page_status == tv.MODEL_REFUSED
    assert (i2, o2) == (0, 0)

    # HTTP 402 -> immediate BILLING_402 error
    with pytest.raises(RuntimeError, match="BILLING_402"):
        epq.call_gemini_extract_queue_page(
            b"jpegbytes", row, "gemini-3.5-flash-lite", "high", client=_FakeClient([RuntimeError("402 payment_required")])
        )

    # HTTP 429 monthly spending cap -> immediate BILLING_SPEND_CAP error (no retries)
    cap_client = _FakeClient(
        [
            RuntimeError("Error code: 429 - Your project is temporarily rate-limited to prevent exceeding its monthly spending cap."),
            json.dumps(payload),
        ]
    )
    with pytest.raises(RuntimeError, match="BILLING_SPEND_CAP"):
        epq.call_gemini_extract_queue_page(
            b"jpegbytes", row, "gemini-3.5-flash-lite", "high", client=cap_client
        )
    # Second reply was never consumed because it fast-failed on attempt 1
    assert len(cap_client._replies) == 1


def test_serialize_queue_item_auto_reclassifies_unlabeled_chart(tmp_path: Path) -> None:
    out_dir = tmp_path / "vision" / "phase2_top500"
    ocr_path = out_dir / "ocr" / "treasury" / "FOI1" / "p0032.json"
    ocr_path.parent.mkdir(parents=True, exist_ok=True)
    # OCR only contains axis ticks 0, 10, 20 — NOT the plotted series points 8.5, 7.2, 9.7, 7.0, 3.6
    ocr_path.write_text(json.dumps([([[0, 0], [10, 0], [10, 10], [0, 10]], "0 10 20 Jun-90 Jun-20", 0.99)]), encoding="utf-8")

    qitem = epq.QueueExtractedItem(
        source_kind="chart_labeled",
        is_approximate=False,
        time_span="Jun-90 to Jun-20",
        headline_finding="Saving ratio peaked at 19.8%.",
        title="Household saving ratio",
        units="%",
        columns=["period", "ratio"],
        rows=[["Jun-90", "8.5"], ["Dec-90", "7.2"], ["Jun-91", "9.7"], ["Dec-91", "7.0"], ["Dec-19", "3.6"]],
    )
    qrow = {
        "source": "department-of-the-treasury",
        "canonical_agency": "Department of the Treasury",
        "canonical_agency_slug": "department-of-the-treasury",
        "reference": "FOI1",
        "title": "National Accounts",
        "page": 32,
        "queue_rank": 29,
        "overall_rank": 29,
        "composite_rank_score": 93.5,
        "public_interest_topic": "budget_consultancy_spend",
        "triage_kind": "chart",
        "rel_path": "data/raw/treasury/doc.pdf",
        "file": str(tmp_path / "missing.pdf"),
        "doc_id": "doc_t1",
        "render_sha256": "r_t1",
        "triage_sha256": "t_t1",
    }
    csv_path, meta_path, summary = epq.serialize_queue_item_artifacts(
        qitem=qitem,
        queue_row=qrow,
        out_dir=out_dir,
        folder_key="FOI1",
        item_idx=1,
        model="gemini-3.5-flash-lite",
        ocr_rel_paths=[ocr_path.as_posix()],
    )
    assert csv_path.exists() and meta_path.exists()
    assert summary["source_kind"] == "chart_axis_read"
    assert summary["is_approximate"] is True
    assert summary["verify_status"] == "na_approx"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["source_kind"] == "chart_axis_read"
    assert meta["is_approximate"] is True


def test_build_catalog_and_summary_ranking_and_diversity(tmp_path: Path) -> None:
    records = [
        {
            "queue_rank": 10,
            "overall_rank": 10,
            "composite_rank_score": 93.0,
            "render_sha256": "sha1",
            "doc_id": "d1",
            "canonical_agency": "Australian Federal Police",
            "canonical_agency_slug": "afp",
            "source": "afp",
            "reference": "LEX 4660",
            "doc_title": "ACT Policing Briefs",
            "rel_path": "data/raw/afp/a.pdf",
            "page": 12,
            "triage_kind": "stats",
            "public_interest_topic": "defence_national_security",
            "model": "gemini-3.5-flash-lite",
            "repaired": False,
            "page_status": "extracted",
            "input_tokens": 2000,
            "output_tokens": 600,
            "thought_tokens": 0,
            "cost_usd": 0.00105,
            "latency_ms": 12000.0,
            "items": [
                {
                    "item_idx": 1,
                    "source_kind": "table",
                    "is_approximate": False,
                    "title": "ACT Court Outcomes",
                    "units": "cases",
                    "time_span": "2020-21 to 2024-25",
                    "headline_finding": "Success rate fell from 92.9% to 88.8%.",
                    "notes": "",
                    "columns": ["outcome", "2020_21", "2024_25"],
                    "n_rows": 5,
                    "n_cols": 3,
                    "csv_path": "/tmp/a.csv",
                    "meta_path": "/tmp/a.meta.json",
                    "verify_status": "pass",
                    "verify_ocr": "pass",
                    "verify_row_sums": "",
                    "verify_col_totals": "pass",
                }
            ],
        },
        {
            "queue_rank": 5,
            "overall_rank": 5,
            "composite_rank_score": 94.1,
            "render_sha256": "sha2",
            "doc_id": "d2",
            "canonical_agency": "Australian Institute of Criminology",
            "canonical_agency_slug": "aic",
            "source": "aic",
            "reference": "",
            "doc_title": "AIC Estimates",
            "rel_path": "data/raw/aic/b.pdf",
            "page": 17,
            "triage_kind": "chart",
            "public_interest_topic": "other",
            "model": "gemini-3.5-flash-lite",
            "repaired": False,
            "page_status": "extracted",
            "input_tokens": 2050,
            "output_tokens": 750,
            "thought_tokens": 0,
            "cost_usd": 0.00124,
            "latency_ms": 18000.0,
            "items": [
                {
                    "item_idx": 1,
                    "source_kind": "chart_axis_read",
                    "is_approximate": True,
                    "title": "Child Murder Victimisation Rate",
                    "units": "rate per 100,000",
                    "time_span": "1989-90 to 2019-20",
                    "headline_finding": "Rate declined from ~0.84 to ~0.35 per 100,000.",
                    "notes": "",
                    "columns": ["year", "rate"],
                    "n_rows": 31,
                    "n_cols": 2,
                    "csv_path": "/tmp/b.csv",
                    "meta_path": "/tmp/b.meta.json",
                    "verify_status": "na_approx",
                    "verify_ocr": "",
                    "verify_row_sums": "",
                    "verify_col_totals": "",
                }
            ],
        },
    ]
    cat_path = tmp_path / "catalog.parquet"
    sum_path = tmp_path / "summary.json"
    df, summary = epq.build_catalog_and_summary(
        records=records,
        queue_stats={"queue_total": 8501, "cache_prior_phase2": 4335},
        catalog_parquet=cat_path,
        summary_json=sum_path,
        runtime_seconds=25.0,
        model="gemini-3.5-flash-lite",
        repair_model="gemini-3.8-flash",
    )
    assert cat_path.exists() and sum_path.exists()
    assert len(df) == 2
    assert summary["pages_attempted"] == 2
    assert summary["pages_succeeded_with_data"] == 2
    assert summary["total_items_extracted"] == 2
    assert summary["total_rows_extracted"] == 36
    assert summary["agencies_covered_n"] == 2
    # Verified verbatim table should outrank axis-read chart in top_15_datasets
    assert summary["top_15_datasets"][0]["agency"] == "Australian Federal Police"
    assert summary["top_15_datasets"][0]["source_kind"] == "table"
    assert summary["top_15_datasets"][1]["agency"] == "Australian Institute of Criminology"
    assert summary["verification_pass_rate_pct"] == 100.0
    assert len(summary["top_20_datasets"]) == 2
    assert len(summary["top_20_new_datasets"]) == 2


def test_seed_run_checkpoint_and_new_batch_summary(tmp_path: Path) -> None:
    seed_ckpt = tmp_path / "phase2_top500" / "extractions.jsonl"
    seed_ckpt.parent.mkdir(parents=True, exist_ok=True)
    seed_rec = {
        "queue_rank": 1,
        "overall_rank": 1,
        "composite_rank_score": 95.0,
        "render_sha256": "sha_seed_1",
        "doc_id": "d_seed",
        "canonical_agency": "Department of the Treasury",
        "canonical_agency_slug": "treasury",
        "source": "treasury",
        "reference": "FOI 100",
        "doc_title": "Seed Doc",
        "rel_path": "data/raw/treasury/s.pdf",
        "page": 1,
        "triage_kind": "stats",
        "public_interest_topic": "budget_consultancy_spend",
        "model": "gemini-3.5-flash-lite",
        "repaired": False,
        "page_status": "extracted",
        "input_tokens": 2000,
        "output_tokens": 500,
        "thought_tokens": 0,
        "cost_usd": 0.002,
        "latency_ms": 5000.0,
        "items": [
            {
                "item_idx": 1,
                "source_kind": "table",
                "is_approximate": False,
                "title": "Seed Table",
                "units": "AUD",
                "time_span": "2024-25",
                "headline_finding": "Seed spending reached 100m in 2024-25.",
                "notes": "",
                "columns": ["year", "spend"],
                "n_rows": 4,
                "n_cols": 2,
                "csv_path": "/tmp/seed.csv",
                "meta_path": "/tmp/seed.meta.json",
                "verify_status": "pass",
                "verify_ocr": "pass",
                "verify_row_sums": "",
                "verify_col_totals": "",
            }
        ],
    }
    seed_ckpt.write_text(json.dumps(seed_rec) + "\n", encoding="utf-8")

    run_ckpt = tmp_path / "phase2_top2500" / "extractions.jsonl"
    keys1 = epq.seed_run_checkpoint(seed_ckpt, run_ckpt)
    assert keys1 == {"sha_seed_1"}
    assert len(epq.load_extractions_jsonl(run_ckpt)) == 1
    # Re-running seed_run_checkpoint is idempotent (no duplicate lines)
    keys2 = epq.seed_run_checkpoint(seed_ckpt, run_ckpt)
    assert keys2 == {"sha_seed_1"}
    assert len(run_ckpt.read_text(encoding="utf-8").splitlines()) == 1

    new_rec = dict(seed_rec)
    new_rec.update(
        {
            "queue_rank": 501,
            "render_sha256": "sha_new_2",
            "doc_id": "d_new",
            "canonical_agency": "Department of Veterans' Affairs",
            "cost_usd": 0.0015,
            "items": [
                {
                    **seed_rec["items"][0],
                    "title": "New DVA Claims Table",
                    "csv_path": "/tmp/new.csv",
                    "meta_path": "/tmp/new.meta.json",
                }
            ],
        }
    )
    _, summary = epq.build_catalog_and_summary(
        records=[seed_rec, new_rec],
        queue_stats={"queue_total": 8501},
        catalog_parquet=tmp_path / "phase2_top2500" / "catalog.parquet",
        summary_json=tmp_path / "phase2_top2500_summary.json",
        seed_keys=keys1,
    )
    assert summary["pages_attempted"] == 2
    assert summary["new_batch"]["seed_pages_reused"] == 1
    assert summary["new_batch"]["pages_attempted"] == 1
    assert summary["new_batch"]["exact_cost_usd"] == 0.0015
    assert summary["new_batch"]["verification_pass_rate_pct"] == 100.0
    assert len(summary["top_20_new_datasets"]) == 1
    assert summary["top_20_new_datasets"][0]["agency"] == "Department of Veterans' Affairs"


def test_ocr_pool_and_skip_meta_dirs() -> None:
    assert "phase2_full_clean" in epq.SKIP_META_DIRS

    created = 0

    class _FakeOCRPool(epq._OCRPool):
        def _create_engine(self):
            nonlocal created
            created += 1
            return lambda arr: ([(arr, "123", 0.99)], None)

    pool = _FakeOCRPool(max_workers=2, intra_op_threads=1)
    assert pool.run_ocr("img1") == [("img1", "123", 0.99)]
    assert pool.run_ocr("img2") == [("img2", "123", 0.99)]
    # Single-threaded sequential calls reuse the first created engine without spawning extra instances
    assert created == 1


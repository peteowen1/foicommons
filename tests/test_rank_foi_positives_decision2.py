"""Unit tests for scripts/rank_foi_positives_decision2.py."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import rank_foi_positives_decision2 as r2  # noqa: E402


def _make_fake_decision_response(
    *,
    redaction: float = 0.15,
    legibility: float = 2.85,
    topic: str = "budget_consultancy_spend",
    p_ts: float = 0.92,
    p_tbl: float = 0.96,
    p_cht: float = 0.08,
    p_bp: float = 0.03,
    p_pii: float = 0.02,
    p_ex: float = 0.10,
    story: float = 2.75,
    in_tokens: int = 1350,
) -> SimpleNamespace:
    class _Usage:
        def model_dump(self, exclude_none: bool = True) -> dict:
            return {"total_input_tokens": in_tokens, "total_output_tokens": 0}

    return SimpleNamespace(
        answers={
            "redaction_severity": SimpleNamespace(score=redaction, confidence=0.88),
            "table_legibility": SimpleNamespace(score=legibility, confidence=0.91),
            "public_interest_topic": SimpleNamespace(
                choice=topic,
                confidence=0.85,
                probabilities={topic: 0.85, "other": 0.15},
            ),
            "has_multi_year_time_series": SimpleNamespace(noul=p_ts, confidence=0.92),
            "has_extractable_numeric_table": SimpleNamespace(noul=p_tbl, confidence=0.96),
            "has_clean_statistical_chart": SimpleNamespace(noul=p_cht, confidence=0.92),
            "is_boilerplate_or_schedule_only": SimpleNamespace(noul=p_bp, confidence=0.97),
            "contains_personal_pii_risk": SimpleNamespace(noul=p_pii, confidence=0.98),
            "exemption_stamp_visible": SimpleNamespace(noul=p_ex, confidence=0.90),
            "story_value_score": SimpleNamespace(score=story, confidence=0.84),
        },
        usage=_Usage(),
    )


def test_question_schema_and_model_constants() -> None:
    assert r2.MODEL_NAME == "gemini-decision-2"
    assert len(r2.DECISION_QUESTIONS) == 10
    expected_keys = {
        "redaction_severity",
        "table_legibility",
        "public_interest_topic",
        "has_multi_year_time_series",
        "has_extractable_numeric_table",
        "has_clean_statistical_chart",
        "is_boilerplate_or_schedule_only",
        "contains_personal_pii_risk",
        "exemption_stamp_visible",
        "story_value_score",
    }
    assert set(r2.DECISION_QUESTIONS.keys()) == expected_keys
    assert r2.DECISION_QUESTIONS["redaction_severity"]["type"] == "score"
    assert len(r2.DECISION_QUESTIONS["redaction_severity"]["criteria"]) == 4
    assert r2.DECISION_QUESTIONS["public_interest_topic"]["type"] == "choice"
    assert set(r2.DECISION_QUESTIONS["public_interest_topic"]["criteria"].keys()) == set(r2.TOPICS)
    assert r2.DECISION_QUESTIONS["has_multi_year_time_series"]["type"] == "noul"


def test_parse_decision_response_and_derived_routing() -> None:
    clean_res = _make_fake_decision_response()
    parsed = r2.parse_decision_response(clean_res)
    assert parsed["is_clean_extractable"] is True
    assert parsed["is_multi_year"] is True
    assert parsed["skip_reasons"] == []
    assert parsed["primary_skip_reason"] == "none"
    assert parsed["output_tokens"] == 0
    assert parsed["composite_rank_score"] > 80.0

    redacted_res = _make_fake_decision_response(redaction=2.75, story=0.20, p_tbl=0.15)
    parsed_red = r2.parse_decision_response(redacted_res)
    assert parsed_red["is_heavily_redacted"] is True
    assert parsed_red["is_severely_redacted"] is True
    assert parsed_red["is_clean_extractable"] is False
    assert "heavy_redaction" in parsed_red["skip_reasons"]
    assert parsed_red["primary_skip_reason"] == "heavy_redaction"

    boilerplate_res = _make_fake_decision_response(p_bp=0.91, p_ex=0.88, story=0.10)
    parsed_bp = r2.parse_decision_response(boilerplate_res)
    assert parsed_bp["is_boilerplate"] is True
    assert parsed_bp["has_exemption_stamp"] is True
    assert parsed_bp["is_clean_extractable"] is False
    assert "boilerplate_schedule" in parsed_bp["skip_reasons"]
    assert parsed_bp["composite_rank_score"] < parsed["composite_rank_score"]


def test_dedup_prefers_non_mirror_and_stratified_sample_balances(tmp_path: Path) -> None:
    cat_dir = tmp_path / "data" / "catalogue"
    cat_dir.mkdir(parents=True)
    with (cat_dir / "agencies.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["agency_slug", "agency"])
        w.writeheader()
        w.writerow({"agency_slug": "department-of-the-treasury", "agency": "Department of the Treasury"})
        w.writerow({"agency_slug": "department-of-defence", "agency": "Department of Defence"})
    with (cat_dir / "logs.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["log_slug", "agency_slug"])
        w.writeheader()
        w.writerow({"log_slug": "department-of-the-treasury", "agency_slug": "department-of-the-treasury"})
        w.writerow({"log_slug": "department-of-defence", "agency_slug": "department-of-defence"})

    rows = [
        # Duplicate sha across mirror ANAO slug and primary Treasury slug
        {
            "file": "C:/fake/anao/a.pdf",
            "source": "australian-national-audit-office-foi-disclosure-log",
            "page": 1,
            "kind": "stats",
            "p_pos": 0.99,
            "p_stats": 0.99,
            "p_chart": 0.0,
            "sha256": "same_sha_1",
        },
        {
            "file": "C:/fake/treasury/a.pdf",
            "source": "department-of-the-treasury",
            "page": 1,
            "kind": "stats",
            "p_pos": 0.98,
            "p_stats": 0.98,
            "p_chart": 0.0,
            "sha256": "same_sha_1",
        },
    ]
    # Add 10 Treasury + 10 Defence unique pages
    for i in range(10):
        rows.append(
            {
                "file": f"C:/fake/treasury/t_{i}.pdf",
                "source": "department-of-the-treasury",
                "page": i + 1,
                "kind": "stats" if i < 7 else "chart",
                "p_pos": 0.9,
                "p_stats": 0.8 if i < 7 else 0.1,
                "p_chart": 0.1 if i < 7 else 0.8,
                "sha256": f"t_sha_{i}",
            }
        )
        rows.append(
            {
                "file": f"C:/fake/defence/d_{i}.pdf",
                "source": "department-of-defence",
                "page": i + 1,
                "kind": "stats" if i < 8 else "chart",
                "p_pos": 0.9,
                "p_stats": 0.8 if i < 8 else 0.1,
                "p_chart": 0.1 if i < 8 else 0.8,
                "sha256": f"d_sha_{i}",
            }
        )

    triage_path = tmp_path / "triage.json"
    triage_path.write_text(json.dumps(rows), encoding="utf-8")

    dedup, raw_n = r2.load_and_dedup_positives(
        triage_path, data_dir=tmp_path / "data", root=tmp_path, check_exists=False
    )
    assert raw_n == 22
    assert len(dedup) == 21  # mirror duplicate collapsed
    same_rec = next(d for d in dedup if d["triage_sha256"] == "same_sha_1")
    assert same_rec["canonical_agency_slug"] == "department-of-the-treasury"

    sampled = r2.stratified_sample_positives(
        dedup, max_pages=10, top_agencies=2, per_agency_cap=6, seed=42
    )
    assert len(sampled) == 10
    ag_counts = {}
    for s in sampled:
        ag_counts[s["canonical_agency_slug"]] = ag_counts.get(s["canonical_agency_slug"], 0) + 1
    assert ag_counts == {"department-of-defence": 5, "department-of-the-treasury": 5}

    # Determinism check
    sampled2 = r2.stratified_sample_positives(
        dedup, max_pages=10, top_agencies=2, per_agency_cap=6, seed=42
    )
    assert [(s["file"], s["page"]) for s in sampled] == [(s["file"], s["page"]) for s in sampled2]


def test_cache_and_export_parquet_and_summary(tmp_path: Path) -> None:
    p1 = r2.parse_decision_response(_make_fake_decision_response(story=2.9, redaction=0.05, in_tokens=1300))
    p2 = r2.parse_decision_response(
        _make_fake_decision_response(redaction=2.8, story=0.15, p_tbl=0.10, p_ts=0.05, in_tokens=1300)
    )
    item1 = {
        "file": "C:/fake/a.pdf",
        "rel_path": "data/raw/a.pdf",
        "doc_id": "doc1",
        "source": "department-of-the-treasury",
        "log_slug": "department-of-the-treasury",
        "canonical_agency_slug": "department-of-the-treasury",
        "canonical_agency": "Department of the Treasury",
        "reference": "FOI-1",
        "title": "Budget Time Series",
        "page": 3,
        "triage_kind": "stats",
        "triage_p_pos": 0.99,
        "triage_p_stats": 0.98,
        "triage_p_chart": 0.01,
        "triage_sha256": "sha1",
    }
    item2 = dict(item1, page=4, title="Redacted Table", triage_sha256="sha2")

    rec1 = r2.build_scored_record(item1, render_sha256="rsha1", img_size=(724, 1024), parsed=p1, latency_ms=820.0, cache_hit=False)
    rec2 = r2.build_scored_record(item2, render_sha256="rsha2", img_size=(724, 1024), parsed=p2, latency_ms=910.0, cache_hit=False)

    ckpt = tmp_path / "scores.jsonl"
    ckpt.write_text(json.dumps(rec1) + "\n" + json.dumps(rec2) + "\n{bad\n", encoding="utf-8")
    loaded = r2.load_cache(ckpt)
    assert len(loaded) == 2
    assert r2.make_cache_key("rsha1") in loaded

    summary = r2.export_pilot_outputs(
        [rec1, rec2],
        tmp_path,
        queue_parquet_name="phase2_clean_queue.parquet",
        min_agency_n=2,
        total_raw_positives=20,
        total_unique_positives=10,
        wall_seconds=1.5,
    )
    assert (tmp_path / "ranked_pilot_1000.parquet").exists()
    assert (tmp_path / "pilot_1000_summary.json").exists()
    assert (tmp_path / "phase2_clean_queue.parquet").exists()
    assert summary["pages_scored"] == 2
    assert summary["phase2_clean_queue_n"] == 1
    assert summary["total_input_tokens"] == 2600
    assert summary["routing"]["clean_extractable_n"] == 1
    assert summary["routing"]["filtered_out_n"] == 1
    assert summary["routing"]["heavily_redacted_n"] == 1
    assert len(summary["top_15_unredacted_multi_year_pages"]) == 1
    assert summary["top_15_unredacted_multi_year_pages"][0]["title"] == "Budget Time Series"

    import pyarrow.parquet as pq

    q_rows = pq.read_table(tmp_path / "phase2_clean_queue.parquet").to_pylist()
    assert len(q_rows) == 1
    assert q_rows[0]["queue_rank"] == 1
    assert q_rows[0]["overall_rank"] == 1
    assert q_rows[0]["is_clean_extractable"] is True
    assert q_rows[0]["title"] == "Budget Time Series"

    assert len(summary["federal_secrecy_data_yield_scorecard"]) == 1
    sc = summary["federal_secrecy_data_yield_scorecard"][0]
    assert sc["n"] == 2
    assert sc["pct_clean_extractable"] == 50.0
    assert sc["pct_heavily_redacted"] == 50.0
    assert sc["pct_illegible"] == 0.0
    assert sc["pct_high_value_tabular_ts"] == 50.0
    assert "net_phase2_savings_usd" in sc


def test_retryable_api_error_classification() -> None:
    assert r2._is_retryable_api_error(RuntimeError("429 RESOURCE_EXHAUSTED")) is True
    assert r2._is_retryable_api_error(RuntimeError("503 Service Unavailable")) is True
    assert r2._is_retryable_api_error(TimeoutError("Read timed out")) is True
    assert r2._is_retryable_api_error(RuntimeError("401 UNAUTHENTICATED: API key not valid")) is False
    assert r2._is_retryable_api_error(RuntimeError("400 INVALID_ARGUMENT")) is False

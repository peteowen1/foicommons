"""Unit tests for Phase 2 deduplication and structured vision table extraction."""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import dedup_triage_queue as dtq  # noqa: E402
import transcribe_vision as tv  # noqa: E402
import vision_tools as vt  # noqa: E402


def test_dedup_prefers_catalogue_canonical_and_skips_existing() -> None:
    raw_items = [
        # Duplicate in director-of-national-parks (not in catalogue)
        {"file": "C:/dev/foicommons/data/raw/director-of-national-parks/a.pdf", "source": "director-of-national-parks", "reference": "", "title": "Copy", "page": 3, "p_pos": 0.92, "p_stats": 0.90, "p_chart": 0.02, "sha256": "sha_same"},
        # Canonical copy in document_sources.csv
        {"file": "C:/dev/foicommons/data/raw/dcceew/A.PDF", "source": "dcceew", "reference": "FOI-99", "title": "Main", "page": 3, "p_pos": 0.91, "p_stats": 0.89, "p_chart": 0.02, "sha256": "sha_same"},
        # Legacy null-sha row caught via (doc_id, page)
        {"file": "C:/dev/foicommons/data/raw/dss/old1.pdf", "source": "dss", "reference": "R1", "title": "Old", "page": 2, "p_pos": 0.80, "p_stats": 0.78, "p_chart": 0.02, "sha256": None},
        {"file": "C:/dev/foicommons/data/raw/dss/old2.pdf", "source": "dss", "reference": "R1", "title": "Old", "page": 2, "p_pos": 0.80, "p_stats": 0.78, "p_chart": 0.02, "sha256": None},
        # Already vision-extracted page -> must be excluded
        {"file": "C:/dev/foicommons/data/raw/dss/done.pdf", "source": "dss", "reference": "R2", "title": "Done", "page": 1, "p_pos": 0.99, "p_stats": 0.99, "p_chart": 0.00, "sha256": "sha_done"},
    ]
    doc_sources = {
        "data/raw/dcceew/a.pdf": {"doc_id": "doc_dcceew", "local_path": "data/raw/dcceew/A.PDF", "source": "dcceew"},
        "data/raw/dss/old1.pdf": {"doc_id": "doc_old", "local_path": "data/raw/dss/old1.pdf", "source": "dss"},
        "data/raw/dss/done.pdf": {"doc_id": "doc_done", "local_path": "data/raw/dss/done.pdf", "source": "dss"},
    }
    manifest_ids = {
        "data/raw/dss/old2.pdf": "doc_old",
        "data/raw/director-of-national-parks/a.pdf": "doc_dcceew",
    }
    existing = {("doc_done", 1)}

    dedup, summary = dtq.deduplicate_records(
        raw_items=raw_items,
        scores_meta={},
        doc_sources=doc_sources,
        manifest_ids=manifest_ids,
        existing_vision=existing,
        hash_missing=False,
    )
    assert summary["raw_stats_pages"] == 5
    assert summary["unique_stats_pages"] == 3
    assert summary["already_vision_extracted"] == 1
    assert summary["remaining_to_transcribe"] == 2
    by_src = {r["source"]: r for r in dedup}
    assert "dcceew" in by_src
    assert by_src["dcceew"]["rel_path"] == "data/raw/dcceew/A.PDF"
    assert by_src["dcceew"]["duplicate_count"] == 2
    assert len(by_src["dcceew"]["aliases"]) == 1
    assert by_src["dss"]["duplicate_count"] == 2


def test_serialize_and_verify_roundtrip_with_vision_tools(tmp_path: Path) -> None:
    # Build a synthetic RapidOCR JSON containing every number in our table
    vision_dir = tmp_path / "vision"
    ocr_path = vision_dir / "ocr" / "ato" / "FOI-1" / "p0004.json"
    ocr_path.parent.mkdir(parents=True, exist_ok=True)
    ocr_tokens = [
        ([[0, 0], [50, 0], [50, 10], [0, 10]], "NSW 1,250 350 1,600", 0.99),
        ([[0, 20], [50, 20], [50, 30], [0, 30]], "VIC 900 400 1,300", 0.99),
        ([[0, 40], [50, 40], [50, 50], [0, 50]], "Total 2,150 750 2,900", 0.99),
    ]
    ocr_path.write_text(json.dumps(ocr_tokens), encoding="utf-8")

    tbl = tv.ExtractedTable(
        title="Tax filings by state, 2024-25",
        units="counts",
        notes="Printed total row omitted into col_totals",
        columns=["State", "Individual", "Company", "Total"],
        rows=[
            ["NSW", "1,250", "350", "$1,600"],
            ["VIC", "900", "400", "1,300"],
        ],
        row_sums=[tv.RowSumRule(parts=["Individual", "Company"], total="Total", tol=0.0)],
        col_totals=[
            tv.ColTotalRule(
                col="Total",
                group_by=None,
                totals=[tv.ColTotalEntry(group="all", value="2,900")],
                tol=0.0,
            )
        ],
    )
    item = {
        "source": "ato",
        "reference": "FOI-1",
        "title": "ATO filings",
        "page": 4,
        "rel_path": "data/raw/ato/file.pdf",
        "file": str(tmp_path / "missing_for_text_layer.pdf"),
        "page_sha256": "abc",
        "doc_id": "doc1",
    }
    fkey = tv.doc_folder_key(item, Counter({("ato", "FOI-1"): 1}))
    csv_path, meta_path = tv.serialize_table_artifacts(
        table=tbl,
        item=item,
        out_dir=vision_dir,
        folder_key=fkey,
        table_idx=1,
        model="gemini-4-hydrogen",
        ocr_rel_paths=[ocr_path.as_posix()],
    )
    assert csv_path.exists()
    assert meta_path.exists()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    # Point source_pdf to a nonexistent path so pdftotext returns empty (scanned mode)
    meta["source_pdf"] = str(tmp_path / "nonexistent.pdf")

    res = vt.check_table(csv_path.as_posix()[:-4], meta)
    assert res["ocr"] == "pass", res
    assert res["row_sums"] == "pass", res
    assert res["col_totals"] == "pass", res
    assert res["status"] == "pass", res


def test_watermark_text_layer_does_not_veto_ocr_pass(tmp_path: Path, monkeypatch) -> None:
    vision_dir = tmp_path / "vision"
    ocr_path = vision_dir / "ocr" / "asic" / "FOI-2" / "p0002.json"
    ocr_path.parent.mkdir(parents=True, exist_ok=True)
    ocr_path.write_text(json.dumps([([[0, 0], [10, 0], [10, 10], [0, 10]], "2023 125 275 400", 0.99)]), encoding="utf-8")

    tbl = tv.ExtractedTable(
        title="Sample",
        units="counts",
        columns=["year", "a", "b", "total"],
        rows=[["2023", "125", "275", "400"]],
        row_sums=[tv.RowSumRule(parts=["a", "b"], total="total", tol=0.0)],
    )
    item = {"source": "asic", "reference": "FOI-2", "title": "T", "page": 2, "rel_path": "data/raw/asic/f.pdf", "file": "f.pdf"}
    csv_path, meta_path = tv.serialize_table_artifacts(tbl, item, vision_dir, "FOI-2", 1, "gemini-4-hydrogen", [ocr_path.as_posix()])
    meta = json.loads(meta_path.read_text(encoding="utf-8"))

    # Simulate a scanned PDF with a >100-char FOI release watermark and no table numbers
    monkeypatch.setattr(vt, "page_text", lambda _pdf, _p: "Released under the Freedom of Information Act 1982 (Cth) " * 3)
    res = vt.check_table(csv_path.as_posix()[:-4], meta)
    assert res["ocr"] == "pass", res
    assert res["row_sums"] == "pass", res
    assert res["text_layer"].startswith("n/a"), res
    assert res["status"] == "pass", res


def test_public_explorer_html_and_manifest_exist() -> None:
    root = Path(__file__).resolve().parents[1]
    html = (root / "web" / "index.html").read_text(encoding="utf-8")
    assert "Australian FOI Data Commons" in html
    assert "explorer_index.json" in html
    assert "<dialog" in html


def test_cost_optimizations_flex_thinking_and_ocr_prefilter() -> None:
    # Flex is exactly 50% of standard tier
    std = tv.estimate_cost_usd("gemini-3.5-flash-lite", 1_000_000, 1_000_000, "standard")
    flx = tv.estimate_cost_usd("gemini-3.5-flash-lite", 1_000_000, 1_000_000, "flex")
    assert abs(std - 2.80) < 1e-6
    assert abs(flx - 1.40) < 1e-6

    # Minimal thinking supported on 3.5/3.6 flash, mapped to low on Gemini 4
    assert tv.resolve_thinking_level("gemini-3.5-flash-lite", "minimal") == "minimal"
    assert tv.resolve_thinking_level("gemini-3.6-flash", "minimal") == "minimal"
    assert tv.resolve_thinking_level("gemini-4-hydrogen", "minimal") == "low"

    # OCR numeric token counter skips non-numeric prose
    prose_ocr = [([[0, 0], [10, 0], [10, 10], [0, 10]], "Released under FOI Act 1982 page 1", 0.99)]
    table_ocr = [([[0, 0], [10, 0], [10, 10], [0, 10]], "2024 1,234 567 1,801 45.2% 99 100", 0.99)]
    assert tv.count_ocr_numeric_tokens(prose_ocr) == 2
    assert tv.count_ocr_numeric_tokens(table_ocr) >= 7


# --- raw model replies are saved before parsing (extraction review item 6, 11 Dec 2026) ---

class _FakeInteraction:
    def __init__(self, text):
        self.output_text = text
        self.usage = None

    def model_dump(self, mode="json"):
        return {"output_text": self.output_text, "id": "fake"}


class _FakeClient:
    def __init__(self, replies):
        self._replies = list(replies)
        self.interactions = self

    def create(self, **kwargs):
        r = self._replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return _FakeInteraction(r)


def _raw_files(folder):
    import gzip
    import json
    return [json.load(gzip.open(f, "rt", encoding="utf-8")) for f in sorted(folder.glob("*.json.gz"))]


_ITEM = {"source": "Agency", "reference": "R1", "title": "T", "page": 3, "dedup_key": "k", "rel_path": "a.pdf"}


def test_reply_is_saved_exactly_as_received(tmp_path, monkeypatch):
    text = '{"page_status": "no_tables"}'
    monkeypatch.setattr(tv, "_get_client", lambda api_key=None: _FakeClient([text]))
    parsed, _, _ = tv.call_gemini_extract(b"jpeg", _ITEM, "m", "high", raw_path=tmp_path / "p0003_extract")
    assert parsed.page_status == "no_tables"
    (rec,) = _raw_files(tmp_path)
    assert rec["output_text"] == text and rec["interaction"]["id"] == "fake"
    assert rec["request"]["page"] == 3 and rec["request"]["is_repair"] is False
    assert len(rec["request"]["image_sha256"]) == 64 and "jpeg" not in str(rec["request"].get("image"))


def test_reply_that_fails_to_parse_is_still_on_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(tv, "_get_client", lambda api_key=None: _FakeClient(["not json", "still not json"]))
    monkeypatch.setattr(tv.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError):
        tv.call_gemini_extract(b"jpeg", _ITEM, "m", "high", max_retries=2, raw_path=tmp_path / "p0003_extract")
    recs = _raw_files(tmp_path)
    assert [r["output_text"] for r in recs] == ["not json", "still not json"]   # one file per attempt, no extras
    assert [r["attempt"] for r in recs] == [1, 2]


def test_a_blocked_page_keeps_what_the_api_said(tmp_path, monkeypatch):
    monkeypatch.setattr(tv, "_get_client", lambda api_key=None: _FakeClient([ValueError("400 RECITATION block")]))
    parsed, _, _ = tv.call_gemini_extract(b"jpeg", _ITEM, "m", "high", raw_path=tmp_path / "p0003_extract")
    assert parsed.skip_reason == "gemini_recitation_block"
    assert parsed.page_status == tv.MODEL_REFUSED != "redacted_or_unreadable" and parsed.tables == []
    (rec,) = _raw_files(tmp_path)
    assert rec["error"] == "400 RECITATION block" and rec["error_type"] == "ValueError"


def test_a_failed_save_does_not_lose_the_page(tmp_path, monkeypatch, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setattr(tv, "_get_client", lambda api_key=None: _FakeClient(['{"page_status": "no_tables"}']))
    parsed, _, _ = tv.call_gemini_extract(b"jpeg", _ITEM, "m", "high", raw_path=blocker / "sub" / "p0003_extract")
    assert parsed.page_status == "no_tables"
    assert "raw model reply not saved" in capsys.readouterr().out


def test_both_calls_in_the_page_loop_pass_a_raw_path():
    src = Path(tv.__file__).read_text(encoding="utf-8")
    assert src.count("raw_path=raw_stem.with_name(") == 2 and src.count("call_gemini_extract(") == 3


def test_the_model_cannot_choose_the_refused_status():
    assert tv.MODEL_REFUSED not in str(tv.PageExtraction.model_json_schema())


def test_old_and_new_refused_rows_are_both_recognised():
    assert tv.is_refused({"page_status": "model_refused"})
    assert tv.is_refused({"page_status": "redacted_or_unreadable", "skip_reason": "gemini_recitation_block"})
    assert not tv.is_refused({"page_status": "redacted_or_unreadable", "skip_reason": "almost entirely redacted"})
    assert not tv.is_refused({"page_status": "tables"})


def test_the_repair_read_is_not_told_what_failed():
    src = Path(tv.__file__).read_text(encoding="utf-8")
    assert "hint = REPAIR_HINT" in src and src.count("extra_hint=hint") == 1
    assert "for x in issues" not in src          # the failing cells and sums are never joined into a prompt
    assert not any(ch.isdigit() for ch in tv.REPAIR_HINT) and "{" not in tv.REPAIR_HINT
    assert '"first_read_issues": first_read_issues' in src   # kept in the checkpoint instead


def test_the_repair_prompt_reaches_the_model_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(tv, "_get_client", lambda api_key=None: _FakeClient(['{"page_status": "no_tables"}']))
    tv.call_gemini_extract(b"jpeg", _ITEM, "m", "high", extra_hint=tv.REPAIR_HINT, raw_path=tmp_path / "p_repair")
    (rec,) = _raw_files(tmp_path)
    assert rec["request"]["is_repair"] is True and rec["request"]["prompt"].endswith(tv.REPAIR_HINT)

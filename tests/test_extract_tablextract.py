"""Offline unit tests and optional local integration tests for scripts/extract_tablextract.py."""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import extract_tablextract as tx  # noqa: E402


def test_filter_tables_keeps_nested_header_stats_and_drops_toc_colophon_and_dupes():
    stats_tbl = {
        "index": 0,
        "page": 2,
        "headers": ["Payment Type", "Calendar Year > 2019", "Calendar Year > 2020", "Calendar Year > 2021"],
        "rows": [
            ["ABSTUDY", "16", "14", "14"],
            ["Age Pension", "101,069", "100,491", "106,075"],
            ["Newstart/JobSeeker", "1,903", "2,567", "2,223"],
        ],
    }
    toc_tbl = {
        "index": 1,
        "page": 1,
        "headers": ["Contents", "Page"],
        "rows": [
            ["Overview", "3"],
            ["Tax strategy", "5"],
            ["Financial summary", "9"],
            ["Notes", "14"],
        ],
    }
    colophon_tbl = {
        "index": 2,
        "page": 2,
        "headers": ["Field", "Value"],
        "rows": [
            ["ISSN", "Online publication"],
            ["Publisher", "Commonwealth of Australia"],
            ["Contact", "media@agency.gov.au"],
        ],
    }
    dup_stats = {**stats_tbl, "index": 3}

    kept, dropped = tx.filter_tables([stats_tbl, toc_tbl, colophon_tbl, dup_stats])

    assert len(kept) == 1
    assert kept[0]["headers"][1] == "Calendar Year > 2019"
    assert kept[0]["metrics"]["numeric_share"] >= 0.7
    reasons = {d["index"]: d["drop_reason"] for d in dropped}
    assert reasons == {1: "toc_like", 2: "low_numeric", 3: "duplicate"}


def test_filter_tables_html_mode_keeps_text_disclosure_logs():
    log_tbl = {
        "index": 0,
        "page": None,
        "headers": ["Date", "Detail"],
        "rows": [
            ["12 Jan 2026", "Release of policy briefing on payment waits"],
            ["18 Jan 2026", "Release of correspondence regarding compliance review"],
        ],
    }
    kept, dropped = tx.filter_tables([log_tbl], require_numeric=False, drop_toc=False)
    assert len(kept) == 1
    assert dropped == []


def test_extract_file_parses_bridge_json_and_writes_csv(tmp_path):
    fake_payload = {
        "mode": "pdf",
        "file": str(tmp_path / "sample.pdf").replace("\\", "/"),
        "elapsed_ms": 24,
        "tables": [
            {
                "index": 0,
                "page": 1,
                "headers": ["Payment", "2021"],
                "rows": [["ABSTUDY", "14"], ["Age Pension", "106,075"]],
                "n_rows": 2,
                "n_cols": 2,
            }
        ],
    }

    class FakeProc:
        returncode = 0
        stdout = json.dumps(fake_payload)
        stderr = ""

    with patch("extract_tablextract.subprocess.run", return_value=FakeProc()) as mock_run:
        res = tx.extract_file(tmp_path / "sample.pdf", max_pages=5)

    assert mock_run.called
    assert res["elapsed_ms"] == 24
    assert len(res["tables"]) == 1
    written = tx.write_tables_csv(res, tmp_path / "out")
    assert len(written) == 1
    lines = written[0].read_text(encoding="utf-8").splitlines()
    assert lines[0] == "Payment,2021"
    assert lines[2] == 'Age Pension,"106,075"'


def test_extract_file_raises_on_bridge_error(tmp_path):
    class FakeFail:
        returncode = 1
        stdout = ""
        stderr = "boom"

    with patch("extract_tablextract.subprocess.run", return_value=FakeFail()):
        with pytest.raises(RuntimeError, match="boom"):
            tx.extract_file(tmp_path / "broken.pdf")


# Real local integration checks (skipped in CI where data/ or node_modules are absent)
_HAS_NODE = shutil.which("node") is not None
_HAS_TX_DEPS = (REPO_ROOT / "tools" / "tablextract" / "node_modules" / "@context-dot-dev" / "tablextract").exists() or bool(
    os.environ.get("TABLEXTRACT_NODE_PATH")
)
_DSS_PDF = REPO_ROOT / "data" / "inputs" / "jobseeker-deaths" / "dss-foi-2122-068.pdf"
_TAX_PDF = REPO_ROOT / "data" / "raw" / "airservices-australia" / "042168e3_Tax-Transparency-Report-2020-21.pdf"
_SA_HTML = REPO_ROOT / "data" / "probe" / "sa_log.html"


@pytest.mark.skipif(not (_HAS_NODE and _HAS_TX_DEPS and _DSS_PDF.exists()), reason="local tablextract deps or data/ missing")
def test_integration_dss_jobseeker_deaths_pdf():
    res = tx.extract_file(_DSS_PDF)
    assert res["mode"] == "pdf"
    assert len(res["tables"]) == 1
    tbl = res["tables"][0]
    assert tbl["metrics"]["n_rows"] == 8
    assert "Calendar Year > 2021" in tbl["headers"]
    by_payment = {r[0]: r for r in tbl["rows"]}
    assert any("JobSeeker" in k for k in by_payment)


@pytest.mark.skipif(not (_HAS_NODE and _HAS_TX_DEPS and _TAX_PDF.exists()), reason="local tablextract deps or data/ missing")
def test_integration_tax_transparency_pdf_drops_toc_and_dupes():
    res = tx.extract_file(_TAX_PDF)
    assert res["mode"] == "pdf"
    assert len(res["tables"]) >= 4
    drop_reasons = {d["drop_reason"] for d in res["dropped"]}
    assert "duplicate" in drop_reasons or "toc_like" in drop_reasons


@pytest.mark.skipif(not (_HAS_NODE and _HAS_TX_DEPS and _SA_HTML.exists()), reason="local tablextract deps or data/ missing")
def test_integration_services_australia_html_log():
    res = tx.extract_file(_SA_HTML)
    assert res["mode"] == "html"
    assert len(res["tables"]) >= 1
    assert sum(t["metrics"]["n_rows"] for t in res["tables"]) >= 100

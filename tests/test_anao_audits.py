"""Unit tests for ANAO Performance Audits harvester."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import fetch_anao_audits as faa


SAMPLE_HTML = """
<div class="views-row">
  <span>Performance audit</span>
  <span>(Auditor-General&nbsp;Report&nbsp;No.&hairsp;9 of 2026–27)</span>
  <span>Published: Thursday 3 December 2026</span>
  <h3><a href="/work/performance-audit/child-support-debt-recovery-enforcement-powers">Child Support Debt Recovery Enforcement Powers</a></h3>
  <p>The audit objective was to assess the effectiveness of Services Australia's use of its child support debt recovery enforcement powers.</p>
</div>
"""


def test_parse_listing_html():
    rows = faa.parse_listing_html(SAMPLE_HTML)
    assert len(rows) == 1
    r = rows[0]
    assert r["report_no"] == 9
    assert r["fy"] == "2026-27"
    assert r["published_date"] == "2026-12-03"
    assert r["title"] == "Child Support Debt Recovery Enforcement Powers"
    assert r["url"] == "https://www.anao.gov.au/work/performance-audit/child-support-debt-recovery-enforcement-powers"
    assert "Services Australia" in r["summary"]


def _page(n, start):
    return "".join(SAMPLE_HTML.replace("No.&hairsp;9", f"No.&hairsp;{start + i}").replace(
        "enforcement-powers", f"audit-{start + i}") for i in range(n))


def _run(monkeypatch, tmp_path, pages, argv):
    import pytest  # noqa: F401
    monkeypatch.setattr(faa, "PUBLIC_DIR", tmp_path)
    monkeypatch.setattr(faa.time, "sleep", lambda s: None)
    it = iter(pages)

    def fake(p):
        v = next(it)
        if isinstance(v, Exception):
            raise v
        return v

    monkeypatch.setattr(faa, "fetch_page_html", fake)
    return faa.main(argv)


def test_shorter_run_does_not_replace_a_longer_file(monkeypatch, tmp_path):
    import json
    import pytest
    assert _run(monkeypatch, tmp_path, [_page(10, 1), _page(10, 11)], ["--pages", "2"]) == 0
    assert len(json.loads((tmp_path / "anao_audits.json").read_text(encoding="utf-8"))["audits"]) == 20
    # 10 Dec 2026: a --pages 1 test wrote 10 audits over a 50-audit file
    with pytest.raises(RuntimeError, match="found 10 audits, the existing file has 20"):
        _run(monkeypatch, tmp_path, [_page(10, 1)], ["--pages", "1"])
    assert len(json.loads((tmp_path / "anao_audits.json").read_text(encoding="utf-8"))["audits"]) == 20
    assert _run(monkeypatch, tmp_path, [_page(10, 1)], ["--pages", "1", "--allow-shrink"]) == 0


def test_a_failed_page_writes_nothing(monkeypatch, tmp_path):
    import pytest
    with pytest.raises(TimeoutError):
        _run(monkeypatch, tmp_path, [_page(10, 1), TimeoutError("read timed out")], ["--pages", "3"])
    assert not (tmp_path / "anao_audits.json").exists() and not list(tmp_path.glob("*.tmp"))


def test_empty_first_page_is_an_error_not_an_empty_file(monkeypatch, tmp_path):
    import pytest
    with pytest.raises(RuntimeError, match="parsed to no audits"):
        _run(monkeypatch, tmp_path, ["<html></html>"], ["--pages", "2"])
    assert not (tmp_path / "anao_audits.json").exists()


def test_a_run_cut_short_after_the_first_page_writes_nothing(monkeypatch, tmp_path):
    import pytest
    # no earlier file to compare with, as on GitHub's runner
    with pytest.raises(RuntimeError, match="page 1 of 5 parsed to no audits"):
        _run(monkeypatch, tmp_path, [_page(10, 1), "<html></html>"], ["--pages", "5"])
    assert not (tmp_path / "anao_audits.json").exists()

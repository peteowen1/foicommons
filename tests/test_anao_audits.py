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

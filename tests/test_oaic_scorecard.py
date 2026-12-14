"""Unit tests for OAIC FOI agency scorecard parser."""

from __future__ import annotations

import io
import sys
from pathlib import Path

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import fetch_oaic_scorecard as mod


def _make_sample_wb() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Request numbers"
    ws.append(["Agency", "Total requests received", None, None])
    ws.append([None, "P", "O", "T"])
    ws.append(["Treasury Portfolio", None, None, None])
    ws.append(["Department of the Treasury", 5, 195, 200])
    ws.append(["Total", 5, 195, 200])

    ws2 = wb.create_sheet("Action on requests")
    ws2.append(["Agency", "Granted in Full", None, None, None, "Granted in Part", None, None, None, "Access refused", None, None, None])
    ws2.append([None, "P", "O", "T", "%", "P", "O", "T", "%", "P", "O", "T", "%"])
    ws2.append(["Department of the Treasury", 2, 18, 20, 20, 2, 48, 50, 50, 1, 29, 30, 30])

    ws3 = wb.create_sheet("Response times")
    ws3.append(["Agency", "Requests determined", None, None, "Response time within statutory time period", None, None, "Response time up to 30 days after statutory period", None, None, "Response time 31 - 60 days after statutory period", None, None])
    ws3.append([None, "P", "O", "T", "P", "O", "T", "P", "O", "T", "P", "O", "T"])
    ws3.append(["Department of the Treasury", 5, 95, 100, 5, 75, 80, 0, 12, 12, 0, 8, 8])

    ws4 = wb.create_sheet("Charges")
    ws4.append(["Agency", "Requests where charges notified", None, None, "Total charges notified ($)", None, None, "Total charges collected ($)", None, None])
    ws4.append([None, "P", "O", "T", "P", "O", "T", "P", "O", "T"])
    ws4.append(["Department of the Treasury", 0, 40, 40, 0, 12000, 12000, 0, 4000, 4000])

    ws5 = wb.create_sheet("FOI Summary of salary & admin c")
    ws5.append(["Agency", "Requests received", "Staff years", "Total costs ($)", "Average cost per request received ($)"])
    ws5.append(["Department of the Treasury", 200, 4.5, 800000, 4000])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_parse_agency_workbook_splits_other_vs_total():
    parsed = mod.parse_agency_workbook(_make_sample_wb(), fy="2024-25")
    assert parsed["agencies_count"] == 1
    ag = parsed["agencies"][0]
    assert ag["agency"] == "Department of the Treasury"
    assert ag["portfolio"] == "Treasury Portfolio"
    assert ag["received_total"] == 200
    assert ag["received_other"] == 195
    assert ag["refused_pct"] == 30.0
    assert ag["other_refused_pct"] == round(100.0 * 29 / 95, 1)
    assert ag["late_pct"] == 20.0
    assert ag["late_over_30_total"] == 8
    assert ag["charges_notified_pct"] == 20.0
    assert ag["admin_cost_aud"] == 800000.0
    assert ag["cost_per_request_aud"] == 4000.0


def _parsed(**over):
    ag = {"granted_full_total": 20, "granted_part_total": 50, "refused_total": 30, "refused_other": 29,
          "determined_total": 100, "determined_other": 95, "on_time_total": 80, "on_time_other": 75,
          "late_up_to_30_total": 12, "late_over_30_total": 8}
    ag.update(over)
    totals = {"requests_total": 200, "requests_personal": 5, "requests_other": 195, "determined_total": 100,
              "admin_cost_aud": 800000.0, "staff_years": 4.5}
    return {"fy": "2024-25", "agencies": [ag], "totals": totals}


def test_cross_checks_pass_on_a_workbook_that_adds_up():
    hist = [{"fy": f"{y}", "total_requests": 1, "estimated_cost_aud": 1.0} for y in range(1982, 2024)]
    hist.append({"fy": "2024-25", "total_requests": 200, "estimated_cost_aud": 800000.5})
    mod.check_scorecard(_parsed(), hist, full_year=True)
    mod.check_scorecard(mod.parse_agency_workbook(_make_sample_wb(), fy="2024-25"), None, full_year=True)


def test_a_renamed_column_stops_the_refresh_instead_of_publishing_zeros():
    import pytest
    # "Access refused" renamed: every refusal parses as 0
    with pytest.raises(mod.ScorecardCheckFailed, match="refused_total sums to 0"):
        mod.check_scorecard(_parsed(refused_total=0, refused_other=0), None)
    # "within statutory" renamed: on-time parses as 0, so every agency would publish as 100% late
    with pytest.raises(mod.ScorecardCheckFailed, match="on-time 0"):
        mod.check_scorecard(_parsed(on_time_total=0, on_time_other=0), None)
    # the history workbook disagrees with the agency workbook
    hist = [{"fy": f"{y}", "total_requests": 1, "estimated_cost_aud": 1.0} for y in range(1982, 2024)]
    hist.append({"fy": "2024-25", "total_requests": 43456, "estimated_cost_aud": 800000.0})
    with pytest.raises(mod.ScorecardCheckFailed, match="history says 43456"):
        mod.check_scorecard(_parsed(), hist)


def test_part_year_workbook_needs_no_cost_figures():
    p = _parsed()
    p["totals"].update(admin_cost_aud=0.0, staff_years=0.0)
    mod.check_scorecard(p, None, full_year=False)


def test_project_user_agent_and_delay():
    assert mod.UA == "foicommons-archiver/0.1 (personal research archive)"
    assert mod.MIN_DELAY_S >= 3

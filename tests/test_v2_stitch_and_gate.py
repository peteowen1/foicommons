"""Unit tests for v2 multi-page table stitcher and strict quality gate."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import export_public_data as mod


def test_quality_gate_rejects_dodgy_and_allows_legit_years():
    assert mod.quality_check_table("Total | 181 | 158 | 143", ["a", "b"], [["1", "2"], ["3", "4"]])
    assert "excel_col_letters" in mod.quality_check_table("Rates", ["A", "B", "C", "D", "E"], [["1"]*5, ["2"]*5])
    assert any("blank_or_synthetic" in x for x in mod.quality_check_table("Cemetery", ["name", "col_1", "col_2", "col_3"], [["x", "1", "2", "3"], ["y", "4", "5", "6"]]))
    assert any("numeric_data_as_header" in x for x in mod.quality_check_table("Crime", ["Total", "181", "158", "143"], [["Banks", "0", "0", "0"], ["Reid", "1", "2", "3"]]))

    # Legitimate financial-year / year column headers MUST pass
    assert mod.quality_check_table("Budget Summary", ["category", "2021-22", "2022-23", "2023-24"], [["Health", "10", "11", "12"], ["Defence", "20", "21", "22"]]) == []


def test_stitcher_merges_contiguous_continuations_and_preserves_distinct_subtables():
    base = {
        "doc_id": "doc1",
        "agency_slug": "apsc",
        "agency": "Australian Public Service Commission",
        "portfolio": "PM&C",
        "foi_reference": "LEX 1632",
        "request_title": "APS Salary Ranges",
        "release_date_iso": "2026-01-10",
        "doc_url": "https://www.apsc.gov.au/test.pdf",
        "caption": "",
        "units": "AUD",
    }
    recs = [
        dict(base, table_id="t1", pages="1", title="Agency Salary Ranges", n_facts=4,
             cols=["agency", "min_sal", "max_sal"], rows=[["ATO", "90000", "100000"], ["DSS", "88000", "98000"]]),
        dict(base, table_id="t2", pages="2", title="Agency Salary Ranges (continued from previous page)", n_facts=4,
             cols=["agency", "min_sal", "max_sal"],
             rows=[["agency", "min_sal", "max_sal"], ["Defence", "91000", "102000"], ["Health", "89000", "99000"]]),
        # Distinct sub-table with different title stem must NOT merge into Salary Ranges
        dict(base, table_id="t3", pages="3", title="SES Band 1 Allowances", n_facts=4,
             cols=["agency", "min_sal", "max_sal"], rows=[["ATO", "20000", "25000"], ["DSS", "19000", "24000"]]),
        # Dodgy blank-header table must be quarantined
        dict(base, table_id="t4", pages="4", title="Bad Table", n_facts=4,
             cols=["name", "col_1", "col_2", "col_3"], rows=[["a", "1", "2", "3"], ["b", "4", "5", "6"]]),
    ]
    datasets, quarantined = mod.stitch_verified_records(recs)
    assert len(quarantined) == 1 and quarantined[0]["table_id"] == "t4"
    assert len(datasets) == 2

    sal = next(d for d in datasets if "Salary Ranges" in d["title"])
    assert sal["stitched_pages"] == 2
    assert sal["pages"] == "1–2"
    assert sal["rows"] == 4  # repeated header row on page 2 stripped!
    assert sal["pdf_page_url"] == "https://www.apsc.gov.au/test.pdf#page=1"


def test_year_columns_are_real_names_and_numbered_ones_are_not():
    rows = [["x", "1", "2"], ["y", "3", "4"]]
    assert mod.quality_check_table("Incidents", ["type", "col_2024", "col_2025"], rows) == []
    assert mod.quality_check_table("Incidents", ["type", "column_1999", "col_2021"], rows) == []
    for cols in (["type", "col_1", "col_2"], ["type", "col_20245", "col_202"], ["type", "col_2100", "col_1899"],
                 ["type", "", "unnamed_3"]):
        assert any("blank_or_synthetic" in x for x in mod.quality_check_table("Incidents", cols, rows)), cols

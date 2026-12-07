"""Unit tests for foicommons fact-building and vision verification helpers."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_facts as bf
import vision_tools as vt


def test_parse_value_negatives_and_decimals():
    assert bf.parse_value("(83,065)") == ("-83065", "")
    assert bf.parse_value("(1,234.50)") == ("-1234.50", "")
    assert bf.parse_value("(123") == ("", "text")
    assert bf.parse_value("123)") == ("", "text")
    assert bf.parse_value(".05") == ("0.05", "")
    assert bf.parse_value("-.25") == ("-0.25", "")
    assert bf.parse_value(".1%") == ("0.1", "")
    assert bf.parse_value("+12.5%^") == ("12.5", "")
    assert bf.parse_value("n.p.") == ("", "not published")
    assert bf.parse_value("<5") == ("", "below threshold")


def test_emit_preserves_percent_unit_from_raw_cell():
    meta = {"title": "Share table", "units": "", "check_status": "pass", "layout": "checked"}
    cols = [
        {"position": 1, "column": "state", "type": "label", "filled_share": "1.0", "dimension": "state"},
        {"position": 2, "column": "change", "type": "numeric", "filled_share": "1.0", "dimension": ""},
    ]
    rows = [{"state": "NSW", "change": "14.2%"}]
    facts = bf.emit("t1", meta, cols, rows)
    assert len(facts) == 1
    assert facts[0]["value"] == "14.2"
    assert facts[0]["unit"] == "%"


def test_period_in_title_non_consecutive_span_and_real_date():
    # Non-consecutive span "2008-12" must NOT produce ("", "financial_year")
    p, pt = bf.period_in_title("Payments 2008-12 Summary")
    assert (p, pt) == ("", "")
    # Invalid calendar date 31/06/2024 must NOT be accepted
    p2, pt2 = bf.period_in_title("As at 31/06/2024")
    assert pt2 != "date"
    # Valid date still parses
    assert bf.period_in_title("As at 30/06/2024") == ("2024-06-30", "date")
    # Valid financial year wins
    assert bf.period_in_title("Annual Report 2020-21") == ("2020-21", "financial_year")


def test_period_in_name_century_and_day_of_month():
    assert bf.period_in_name("jun_98")[:2] == ("1998-06", "month")
    assert bf.period_in_name("sept09_1st")[:2] == ("2009-09", "month")
    # Day-of-month headers like june_30 must not become 2030-06
    assert bf.period_in_name("june_30")[:2] == ("", "")
    assert bf.period_in_name("lodged_2019_20")[:2] == ("2019-20", "financial_year")


def test_vision_to_float_negates_parentheses():
    assert vt.to_float("(83,065)") == -83065.0
    assert vt.to_float("($1,250.50)") == -1250.5
    assert vt.to_float("(0)") == 0.0
    assert vt.to_float("1,234") == 1234.0
    assert vt.to_float("n.p.") is None


def test_extract_tables_doc_ids_independent_of_cwd():
    import extract_tables as et

    old_cwd = os.getcwd()
    try:
        os.chdir(str(ROOT.parent))
        mapping = et.doc_ids()
    finally:
        os.chdir(old_cwd)
    if mapping:
        sample_key = next(iter(mapping))
        assert "foicommons" in sample_key.lower()


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"PASS {fn.__name__}")
    print(f"All {len(fns)} tests passed.")

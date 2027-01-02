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


def _counter_cols():
    return [
        {"position": 1, "column": "number", "type": "numeric", "filled_share": "1.0", "dimension": ""},
        {"position": 2, "column": "policy", "type": "label", "filled_share": "1.0", "dimension": ""},
        {"position": 3, "column": "score", "type": "numeric", "filled_share": "1.0", "dimension": ""},
    ]


def test_row_counter_column_is_not_published_as_a_statistic():
    # Treasury FOI 4416 p2 (10 Dec 2026): the "#" column was published as "score = 4" for a policy that scored 3
    meta = {"title": "HR policies", "units": "", "check_status": "pass", "layout": "checked"}
    rows = [{"number": str(i), "policy": f"Policy {i}", "score": s} for i, s in zip(range(1, 6), "22332")]
    bf.COUNTER_COLUMNS.clear()
    facts = bf.emit("t1", meta, _counter_cols(), rows)
    assert {f["column"] for f in facts} == {"score"}
    assert [f["value"] for f in facts] == list("22332")
    assert [f["category"] for f in facts] == [f"Policy {i}" for i in range(1, 6)]   # the counter did not become a label
    assert bf.COUNTER_COLUMNS == [("t1", "number", 5)]
    # the row's own number stays findable on the facts that remain
    assert [f["other_dims"] for f in facts] == [f"number={i}" for i in range(1, 6)]


def test_counter_that_identifies_the_row_is_kept_as_context():
    # an age column 22..26 beside a text label: dropped as a statistic, kept as "age=22" on the row's facts
    meta = {"title": "Factors", "units": "", "check_status": "pass", "layout": "checked"}
    cols = [{"position": 1, "column": "scheme", "type": "label", "filled_share": "1.0", "dimension": ""},
            {"position": 2, "column": "age", "type": "numeric", "filled_share": "1.0", "dimension": ""},
            {"position": 3, "column": "factor", "type": "numeric", "filled_share": "1.0", "dimension": ""}]
    rows = [{"scheme": "CSS", "age": str(a), "factor": f"1{a}.5"} for a in range(22, 27)]
    facts = bf.emit("t3", meta, cols, rows)
    assert {f["column"] for f in facts} == {"factor"}
    assert [(f["category"], f["other_dims"]) for f in facts] == [("CSS", f"age={a}") for a in range(22, 27)]


def test_row_counter_rule_leaves_real_numbers_alone():
    rows = lambda vals: [{"c": v} for v in vals]
    assert bf.is_row_counter(rows(["1173", "1174", "1175", "1176"]), "c")          # a running line number
    assert not bf.is_row_counter(rows(["1", "2", "3"]), "c")                       # too short to tell
    assert not bf.is_row_counter(rows(["1", "2", "4", "5"]), "c")                  # a gap
    assert not bf.is_row_counter(rows(["4", "3", "2", "1"]), "c")                  # counts down
    assert not bf.is_row_counter(rows(["1", "2", "", "4"]), "c")                   # a blank cell
    assert not bf.is_row_counter(rows(["2019", "2020", "2021", "2022"]), "c")      # calendar years
    assert not bf.is_row_counter(rows(["1.0", "2.0", "3.0", "4.0"]), "c")          # printed with decimals


def test_first_column_counter_with_no_label_still_names_the_rows():
    # no label column at all: the first column names the rows (existing rule); the next column must stay a value
    meta = {"title": "t", "units": "", "check_status": "pass", "layout": "checked"}
    cols = [{"position": 1, "column": "no", "type": "numeric", "filled_share": "1.0", "dimension": ""},
            {"position": 2, "column": "amount", "type": "numeric", "filled_share": "1.0", "dimension": ""}]
    rows = [{"no": str(i), "amount": str(i * 10)} for i in range(1, 6)]
    facts = bf.emit("t2", meta, cols, rows)
    assert [f["column"] for f in facts] == ["amount"] * 5
    assert [f["value"] for f in facts] == ["10", "20", "30", "40", "50"]


def test_a_span_or_quarter_in_a_column_name_is_not_one_period():
    for name in ("q2_2022", "jan_2019_to_dec_2019", "sep_2019_to_jun_2020", "2019_20_to_2021_22",
                 "population_growth_2021_2030", "actuals_to_feb_2010", "payments_up_to_and_including_2017_18_actual",
                 "under_50_years_1_jul_to_14_dec_2021", "2024_25_estimate_2025_26_budget", "march_quarter_2021",
                 "sep_2020_qtr", "to_date_2020", "ytd_2020", "jan_2019_2020", "2019_2020_2021"):
        assert bf.period_in_name(name) == ("", "", name), name
    assert bf.period_in_name("fy_2016_2017")[:2] == ("2016-17", "financial_year")
    assert bf.period_in_name("2020_2021_final_entitlement_roads")[:2] == ("2020-21", "financial_year")
    assert bf.period_in_name("2024_25_estimate_2024_25_budget")[:2] == ("2024-25", "financial_year")
    assert bf.period_in_name("total_2019")[:2] == ("2019", "year")
    assert bf.period_in_name("return_to_work_2019")[:2] == ("2019", "year")
    assert bf.period_in_name("quarterly_average_2020")[:2] == ("2020", "year")
    assert bf.period_in_name("as_at_30_june_2021")[:2] == ("2021-06-30", "date")
    assert bf.period_in_name("s03_24_jul_2024_13_02")[:2] == ("2024-07-24", "date")


def test_a_row_label_must_be_one_financial_year():
    for v in ("2019-20", "FY 2019/20", "2019-20*", "2019-20 (a)", " 2019–20 ", "2019-20p", "2019-20 r", "2019-20†",
              "2019-20:", "2019-20 total", "Total 2019-20", "2019-20 estimate", "Financial Year: 2019-20",
              "2019-20 ... 2019-20", "2019-2020", "FY 2019/2020", "2019 – 2020"):
        assert bf.row_period_value(v, "financial_year") == "2019-20", v
    for v in ("2019-20 to 2021-22", "2019-20 (YTD)", "2008-12", "Total 2019-20 and 2020-21", "Source",
              "2019-20 to date", "Q1 2019-20", "2019-20 first half", "2019-20 (from 2018)", "2001-2005"):
        assert bf.row_period_value(v, "financial_year") == "", v


def test_a_span_gets_no_period_rather_than_the_title_period():
    assert bf.unclear_period("2023-24 (YTD)", "") and bf.unclear_period("q1_2022", "")
    assert bf.unclear_period("2015-16 as percentage of 2009-10", "")
    assert not bf.unclear_period("2023-24", "2023-24") and not bf.unclear_period("Total", "")
    assert not bf.unclear_period("number_of_claims", "") and not bf.unclear_period("system_2010", "")


def test_a_model_year_range_column_is_not_the_period():
    assert bf.ITEM_YEARS.search("year_range") and bf.ITEM_YEARS.search("model_year")
    assert not bf.ITEM_YEARS.search("financial_year") and not bf.ITEM_YEARS.search("fy")
    assert not bf.ITEM_YEARS.search("years_end_of_life_model") and not bf.ITEM_YEARS.search("date_range")


def test_item_years_stay_on_the_row_as_context_not_as_the_period():
    # two rows for the same model that differ only by build years: the years must not be the period,
    # and must not vanish either (review nit, 14 Dec 2026: the value was dropped)
    meta = {"title": "Recalls by model", "units": "", "check_status": "pass", "layout": "checked"}
    cols = [{"position": 1, "column": "model", "type": "label", "filled_share": "1.0", "dimension": ""},
            {"position": 2, "column": "year_range", "type": "label", "filled_share": "1.0", "dimension": "year"},
            {"position": 3, "column": "vehicles", "type": "numeric", "filled_share": "1.0", "dimension": ""}]
    rows = [{"model": "Sedan", "year_range": "2012", "vehicles": "140"},
            {"model": "Sedan", "year_range": "2013-2015", "vehicles": "260"},
            {"model": "Wagon", "year_range": "", "vehicles": "75"}]
    facts = bf.emit("t4", meta, cols, rows)
    assert [(f["category"], f["value"]) for f in facts] == [("Sedan", "140"), ("Sedan", "260"), ("Wagon", "75")]
    assert [f["other_dims"] for f in facts] == ["year_range=2012", "year_range=2013-2015", ""]
    assert [f["period"] for f in facts] == ["", "", ""]   # "2012" alone would read as a year if the rule slipped


def test_commas_and_spaces_are_only_thousands_separators():
    for raw, want in (("1,234", "1234"), ("1,234,567.5", "1234567.5"), ("1 234 567", "1234567"), ("$ 1,234", "1234"),
                      ("- 5", "-5"), ("12 %", "12"), ("( 1,234 )", "-1234"), ("$ -5", "-5"), ("1234", "1234"), ("5,", "5"),
                      ("1,234,", "1234")):
        assert bf.parse_value(raw) == (want, ""), raw
    for raw in ("1,2", "2,3", "1,23,456", "12 34", "5, 6", "1234,567", "10,00"):
        assert bf.parse_value(raw) == ("", "text"), raw


def test_chart_axis_read_never_passes_verbatim_verification(tmp_path):
    base = tmp_path / "p0001_t1"
    (tmp_path / "p0001_t1.csv").write_text("year,rate\n2020,10\n2021,20\n", encoding="utf-8")
    meta = {"source_pdf": str(tmp_path / "missing.pdf"), "pages": [1], "source_kind": "chart_axis_read", "is_approximate": True}
    res = vt.check_table(base.as_posix(), meta)
    assert res["status"] == "na_approx"
    assert "approximate" in res["detail"]

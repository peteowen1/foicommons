"""What the public export says was checked on each table (`checks_run`)."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import export_public_data as ex  # noqa: E402

NUMS = [["NSW", "1,234", "56"], ["VIC", "2,345", "78"]]
PROSE = [["a. Keep the path", "Avoid new noise"], ["b. Move the path", "5"]]   # a lone digit is not tested


def vrow(**kw):
    return {"text_layer": "", "ocr": "", "ab_agree": "", "row_sums": "", "col_totals": "", "status": "pass", **kw}


def test_only_checks_that_ran_are_named():
    v = vrow(text_layer="n/a (ocr verified; incomplete/garbled text layer)", ocr="pass",
             row_sums="n/a (no rule)", col_totals="pass")
    assert ex.checks_for(v, NUMS) == ["OCR", "column totals"]


def test_ocr_that_tested_no_numbers_is_not_a_check():
    # Airservices prose table, 10 Dec 2026: verify row `pass,pass,,,,pass`, no numbers in the table
    assert ex.ocr_numbers_testable(PROSE) == 0
    assert ex.checks_for(vrow(ocr="pass"), PROSE) == []
    assert ex.checks_for(vrow(ocr="pass (confirmed 2)"), NUMS) == ["OCR"]


def test_number_rule_matches_the_ocr_check():
    # same cells vision_tools.ocr_missing counts: numeric, brackets and $ and % allowed, lone digits skipped
    assert ex.ocr_numbers_testable([["(12)", "$1,000", "14.2%", "7", "n.p.", "<5", "2019-20", ""]]) == 3


def test_verify_key_joins_report_path_to_catalogue_path():
    a = ex._verify_key("C:/dev/foicommons/data/extract/vision/agency-x/doc_1/p0018_t1")
    b = ex._verify_key("data\\extract\\vision\\agency-x\\doc_1\\p0018_t1.csv")
    assert a == b == "agency-x/doc_1/p0018_t1"


def test_missing_verify_report_stops_the_export(tmp_path):
    with pytest.raises(ex.ChecksMissing):
        ex.load_verify(tmp_path / "verify_report.csv")


def test_notice_no_longer_claims_every_dataset_was_arithmetic_checked():
    assert "Every dataset passed" not in ex.ATTRIBUTION_NOTICE
    assert "checks_run" in ex.ATTRIBUTION_NOTICE


def test_text_layer_that_tested_no_numbers_is_not_a_check():
    # vision_tools sets text_layer = "pass" when the page has text and the table has no numeric cell
    assert ex.checks_for(vrow(text_layer="pass"), [["Keep the path", "Avoid new noise"]]) == []
    # the text-layer check does test lone digits (the OCR check does not)
    assert ex.checks_for(vrow(text_layer="pass", ocr="pass"), PROSE) == ["text layer"]
    assert ex.checks_for(vrow(text_layer="pass"), NUMS) == ["text layer"]


def test_tier_names_in_the_export_source():
    # the web page reads these exact strings (foi-app.js tierBadge): keep "verified" and "vision_flagged" spelled so
    src = Path(ex.__file__).read_text(encoding="utf-8")
    assert '"tier": "verified" if ds_checks else "unchecked"' in src
    assert "THEN 'vision_unchecked'" in src and "THEN 'vision_flagged'" in src


def test_every_tier_the_export_writes_is_known_to_the_repo_web_page():
    page = (Path(ex.__file__).resolve().parent.parent / "web" / "index.html").read_text(encoding="utf-8")
    for tier in ("verified", "unchecked"):
        assert f't.tier === "{tier}"' in page and f"{tier}: " in page   # a badge and a sort rank
    assert "arithmetic sum checks;" not in page


def test_facts_file_says_per_fact_whether_a_check_ran():
    # verified_facts.parquet keeps its name (the blog reads it), so each row carries what was tested
    src = (Path(ex.__file__)).read_text(encoding="utf-8")
    assert "COALESCE(checks_run(table_id), '') AS checks_run" in src
    assert "COALESCE(checks_run(table_id), '') <> '' AS checked" in src
    assert '"checked_facts": n_checked_facts' in src


def _featured_tables(gp="115", total="1858.4"):
    yrs = lambda v: [["2023-2024", "1", "1"], ["2024-2025", "1", v]]
    return {
        ex._TOTAL: ex._Table(ex._TOTAL, ["fy", "x", "total_value_m"], yrs(total)),
        ex._FLAGGED: ex._Table(ex._FLAGGED, ["fy", "x", "total_value"], yrs("228.9")),
        ex._CHARGES: ex._Table(ex._CHARGES, [
            "agency", "rank", "requests_received", "requests_where_charges_notified",
            "total_charges_notified_dollars", "total_charges_collected_dollars"], [
            ["Department of Climate Change, Energy, the Environment and Water", "1", "403", "144", "40485", "19382"],
            ["Department of Health, Disability and Ageing", "2", "811", "105", "29812", "13440"],
            ["Department of Agriculture, Fisheries and Forestry", "3", "120", "34", "11215", "5860"]]),
        ex._MBS: ex._Table(ex._MBS, ["service", "percent_of_mbs_fee"], [
            ["GP consultations", gp], ["Out of hospital psychiatric specialist consultations", "145"]]),
    }


def test_featured_numbers_pass_on_the_figures_they_were_typed_from():
    assert ex.check_featured_claims(_featured_tables()) == len(ex.FEATURED_CHECKS) >= 11


@pytest.mark.parametrize("kw", [{"gp": "110"}, {"total": "1900.0"}, {"gp": "On average 115"}])
def test_a_changed_or_unreadable_figure_fails_the_export(kw):
    with pytest.raises(ex.FeaturedClaimWrong):
        ex.check_featured_claims(_featured_tables(**kw))


def test_a_featured_dataset_that_no_longer_matches_fails_the_export():
    tables = _featured_tables()
    del tables[ex._MBS]
    with pytest.raises(ex.FeaturedClaimWrong):
        ex.check_featured_claims(tables)


@pytest.mark.parametrize("name,unnamed", [
    ("col_2", True), ("column_5", True), ("col_a", True), ("c3", True), ("v3", True), ("Col 12", True),
    ("unnamed_1", True), ("field_4", True),
    ("colour", False), ("column_total", False), ("cost", False), ("c2c_payments", False), ("v8_engines", False),
    ("redacted_1", False), ("col_2_total", False), ("fields", False), ("2021_22", False),
])
def test_only_columns_the_extraction_could_not_name_are_flagged(name, unnamed):
    import duckdb
    got = duckdb.connect().execute(
        "SELECT regexp_full_match(lower(trim(?)), ?)", [name, ex.UNNAMED_COLUMN_RE]).fetchone()[0]
    assert got is unnamed
    assert bool(re.fullmatch(ex.UNNAMED_COLUMN_RE, name.strip().lower())) is unnamed


def test_facts_file_flags_unnamed_columns():
    src = Path(ex.__file__).read_text(encoding="utf-8")
    assert "AS unnamed_column" in src and '"unnamed_column_facts": n_unnamed_facts' in src


# ---- where on the page a number sits (OCR position), 12 December 2026 ----

def test_position_pass_is_named_and_not_confirmed_is_silent():
    assert ex.checks_for(vrow(ocr="pass", ocr_position="pass"), NUMS) == ["OCR", "OCR position"]
    assert ex.checks_for(vrow(ocr="pass", ocr_position="not confirmed (2/9 rows)"), NUMS) == ["OCR"]
    assert ex.checks_for(vrow(ocr="pass", ocr_position="n/a (table spans several pages)"), NUMS) == ["OCR"]

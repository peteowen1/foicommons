"""Personal-information screen: patterns, suppression list, and the exporter's fail-closed start."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import pii_screen as ps  # noqa: E402


def screen(**kw):
    return ps.PiiScreen(kw)


def test_personal_webmail_removed_office_email_kept():
    s = screen()
    out = s.clean_text("Contact jane.citizen@gmail.com or foi@finance.gov.au or info@acme.com.au")
    assert "jane.citizen" not in out and ps.EMAIL_MARK in out
    assert "foi@finance.gov.au" in out and "info@acme.com.au" in out
    assert s.counts["email_removed"] == 1


@pytest.mark.parametrize("addr", ["a@live.nsw.gov.au", "a@proton.gov.au", "a@outlook.health.gov.au", "a@mail.aol.example.org"])
def test_organisation_domains_that_start_like_webmail_are_kept(addr):
    assert screen().clean_text(addr) == addr


@pytest.mark.parametrize("addr", ["a@bigpond.net.au", "a@yahoo.com.au", "a@hotmail.co.uk", "a@proton.me", "a@outlook.com"])
def test_webmail_variants_removed(addr):
    assert screen().clean_text(addr) == ps.EMAIL_MARK


@pytest.mark.parametrize("text", [
    "0412 345 678", "0412-345-678", "0412345678", "+61 412 345 678", "+61412 345 678",
    "+61412345678", "04 1234 5678", "+61 4 1234 5678", "0412 345678", "61 412 345 678",
    "0412 34 56 78", "+61 412 34 56 78",
])
def test_mobile_removed(text):
    s = screen()
    assert s.clean_text(f"call {text} today") == f"call {ps.MOBILE_MARK} today"


@pytest.mark.parametrize("text", ["614123456", "1,041,234,567", "0.412 345 678", "(02) 6271 5111", "2040412345", "61 412 345", "61412345678", "1,0412345678", "2026-04-12 345 678",
    "04.11.2024 05.11.2024", "04/11/2024 05/11/2024", "04 11 2024 05 11 2024", "0412 3456 789"])
def test_statistics_and_landlines_untouched(text):
    s = screen()
    assert s.clean_text(text) == text
    assert not s.counts


def test_non_strings_and_empty_pass_through():
    s = screen()
    assert s.clean_text(None) is None and s.clean_text("") == "" and s.clean_text(42) == 42


def test_request_and_table_titles_withheld_by_id():
    s = screen(request_titles=["r1"], table_titles=["t1"])
    assert s.request_title("r1", "Documents about Mr Private Person") == ps.TITLE_MARK
    assert s.request_title("r2", "Budget tables") == "Budget tables"
    assert s.request_title("r2", None) is None
    assert s.table_title("t1", "Mr Private Person, 3 Home St") == ps.TITLE_MARK
    assert s.table_title("t1", None) is None  # an empty caption stays empty
    assert s.table_title("t2", "Table 4") == "Table 4"


def test_listed_cell_removed_from_header_rows_and_fact_text():
    secret = "12 Example Street SUBURB"
    s = screen(cells={"t1": [ps.cell_key(secret)]})
    rows = [["Canberra", secret], ["Sydney", "Parliament House"]]
    s.resolve_cells("t1", ["city", "to"], rows)
    assert s.clean_rows("t1", rows) == [["Canberra", ps.CELL_MARK], ["Sydney", "Parliament House"]]
    # the same value in another table is not on the list for that table
    assert s.clean_rows("t2", rows) == rows
    # a fact row carries the cell inside a longer string, in another case and spacing
    assert "example" not in s.clean_cell("t1", "from=Canberra; to=12  EXAMPLE street suburb; pax=1").lower()
    assert s.counts["cell_removed"] == 1 and s.counts["cell_removed_inside_longer_text"] == 1
    assert not s.unmatched()


def test_listed_cell_in_a_header_is_removed():
    s = screen(cells={"t1": [ps.cell_key("Mr Private Person")]})
    s.resolve_cells("t1", ["year", "Mr Private Person"], [["2024", "3"]])
    assert s.clean_rows("t1", [["year", "Mr Private Person"]]) == [["year", ps.CELL_MARK]]


def test_unresolved_cell_key_fails_the_export():
    s = screen(cells={"t1": [ps.cell_key("gone"), ps.cell_key("here")]})
    s.resolve_cells("t1", ["a"], [["here"]])  # one of two keys found: still a failure
    assert list(s.unmatched()) == ["cells"] and len(s.unmatched()["cells"]) == 1
    with pytest.raises(ps.SuppressionListUnmatched):
        s.require_all_matched()
    s2 = screen(cells={"t1": [ps.cell_key("x")]})
    s2.resolve_cells("t1", [], [])  # unreadable source CSV
    with pytest.raises(ps.SuppressionListUnmatched):
        s2.require_all_matched()


def test_cell_key_ignores_case_and_spacing_and_does_not_hold_the_value():
    assert ps.cell_key("12  Example street") == ps.cell_key("12 EXAMPLE STREET")
    assert "example" not in ps.cell_key("12 Example Street").lower()


def test_unmatched_ids_are_reported_but_never_in_the_public_report():
    s = screen(request_titles=["r1", "gone"], exclude_tables=["x"])
    s.request_title("r1", "a")
    assert s.unmatched() == {"request_titles": ["gone"], "exclude_tables": ["x"]}
    pub = s.public_report()
    assert pub["listed_entries_that_matched_nothing"] == 2
    assert "gone" not in json.dumps(pub) and '"x"' not in json.dumps(pub)
    with pytest.raises(ps.SuppressionListUnmatched):
        s.require_all_matched()


@pytest.mark.parametrize("bad", [
    {"request_titles": "abc123"},            # a string would become a set of characters
    {"cells": {"t1": "abc"}},
    {"cells": ["t1"]},
    {"table_titles": ["tab "]},              # trailing space never matches
    {"cells": {"t1": ["ABCDEF0123456789"]}},  # keys are lower-case hex
    {"exclude_tables": [None]},
])
def test_malformed_list_is_an_error(bad):
    with pytest.raises(ValueError):
        ps.PiiScreen(bad)


def test_list_must_be_an_object():
    with pytest.raises(ValueError):
        ps.PiiScreen(["r1"])


def test_unknown_key_in_list_is_an_error():
    with pytest.raises(ValueError):
        ps.PiiScreen({"request_title": ["typo"]})


def test_missing_list_stops_the_export(tmp_path):
    with pytest.raises(ps.SuppressionListMissing):
        ps.PiiScreen.load(tmp_path / "suppressions.json")
    p = tmp_path / "ok.json"
    p.write_text(json.dumps({}), encoding="utf-8")
    assert ps.PiiScreen.load(p).public_report()["list_sizes"]["request_titles"] == 0


def test_exporter_refuses_to_run_without_the_list(tmp_path):
    import export_public_data as mod

    with pytest.raises(ps.SuppressionListMissing):
        mod.export_public(tmp_path / "none.duckdb", tmp_path / "out", tmp_path / "missing.json")
    assert not (tmp_path / "out").exists()  # nothing written before the check


def test_prune_stale_removes_only_files_not_produced(tmp_path):
    import export_public_data as mod

    for n in ("keep", "old1", "old2"):
        (tmp_path / f"{n}.csv").write_text("a", encoding="utf-8")
    (tmp_path / "other.json").write_text("{}", encoding="utf-8")
    assert mod.prune_stale(tmp_path, ".csv", {"keep"}) == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == ["keep.csv", "other.json"]
    with pytest.raises(RuntimeError):  # an export with no datasets must not wipe the folder
        mod.prune_stale(tmp_path, ".csv", set())
    assert (tmp_path / "keep.csv").exists()


def test_sql_list_rejects_anything_but_plain_ids():
    import export_public_data as mod

    assert mod._sql_list({"b2", "a1"}) == "('a1', 'b2')"
    with pytest.raises(ValueError):
        mod._sql_list({"x'); DROP TABLE facts; --"})


# Forms the 11 December 2026 review found passing through unchanged.
@pytest.mark.parametrize("text", [
    "+61 (0)4 1234 5678", "+61(0)412345678", "(0412) 345 678", "04 12 345 678", "0412 345 678",
])
def test_more_mobile_forms_removed(text):
    assert screen().clean_text(f"call {text} today") == f"call {ps.MOBILE_MARK} today"


def test_mobile_after_a_label_and_the_second_of_a_pair():
    s = screen()
    assert s.clean_text("Mob-0412 345 678") == f"Mob-{ps.MOBILE_MARK}"
    assert s.clean_text("Ph.0412345678") == f"Ph.{ps.MOBILE_MARK}"
    assert s.clean_text("0412 345 678/0498 765 432") == f"{ps.MOBILE_MARK}/{ps.MOBILE_MARK}"
    assert s.clean_text("0412345678,0498765432") == f"{ps.MOBILE_MARK},{ps.MOBILE_MARK}"
    assert s.counts["mobile_removed"] == 6


@pytest.mark.parametrize("text", ["12/0412 345 678", "1,0412 345 678", "value 0.0412345678", "2004 12 345 678"])
def test_figures_that_look_like_a_mobile_after_a_digit_are_untouched(text):
    assert screen().clean_text(text) == text


@pytest.mark.parametrize("addr", [
    "a@tpg.com.au", "a@telstra.com", "a@dodo.com.au", "a@internode.on.net", "a@aussiebb.com.au",
    "a@iprimus.com.au", "a@y7mail.com", "a@rocketmail.com", "a@mac.com", "a@zoho.com", "a@mail.com",
])
def test_more_consumer_providers_removed(addr):
    assert screen().clean_text(f"write to {addr} please") == f"write to {ps.EMAIL_MARK} please"


def test_apostrophe_in_an_address_leaves_nothing_behind():
    assert screen().clean_text("o'brien@gmail.com") == ps.EMAIL_MARK


def test_listed_header_is_removed_from_the_measure_built_from_it():
    # build_facts turns the header "Zedname, A." into the measure "Zedname A"
    s = screen(cells={"t1": [ps.cell_key("Zedname, A.")]})
    s.resolve_cells("t1", ["year", "Zedname, A."], [["2024", "3"]])
    assert s.clean_cell("t1", "Zedname A") == ps.CELL_MARK
    assert "zedname" not in s.clean_cell("t1", "paid to zedname_a in 2024").lower()


def test_delete_script_refuses_another_prefix(tmp_path, capsys):
    import delete_stale_r2 as d
    keys = tmp_path / "k.json"
    keys.write_text('["datasets/x.json"]', encoding="utf-8")
    assert d.main([str(keys), "--prefix", "other"]) == 1
    assert "only deletes under foicommons/" in capsys.readouterr().err


def test_unfinished_marker_name_is_the_same_in_exporter_and_publisher():
    import export_public_data as e
    src = (Path(e.__file__).parent / "publish_public_r2.py").read_text(encoding="utf-8")
    assert f'UNFINISHED_MARKER = "{e.UNFINISHED_MARKER}"' in src

"""The OCR position rule: a row's numbers must sit on one printed line, in column order, rows running down."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import vision_tools as vt  # noqa: E402


def _box(x, y, text, w=60, h=20):
    return [[[x, y], [x + w, y], [x + w, y + h], [x, y + h]], text, 0.99]


def _page(tmp_path, boxes):
    p = tmp_path / "p0001.json"
    p.write_text(json.dumps(boxes), encoding="utf-8")
    return {"ocr": [str(p)]}


# a page printed as:   NSW  1,234  56
#                      VIC  2,345  78
PAGE = [_box(10, 100, "NSW"), _box(200, 100, "1,234"), _box(400, 100, "56"),
        _box(10, 140, "VIC"), _box(200, 140, "2,345"), _box(400, 140, "78")]
ROWS = [{"state": "NSW", "a": "1,234", "b": "56"}, {"state": "VIC", "a": "2,345", "b": "78"}]


def test_table_as_printed_passes(tmp_path):
    assert vt.ocr_position(_page(tmp_path, PAGE), ROWS) == "pass"


def test_two_cells_swapped_between_rows_is_not_confirmed(tmp_path):
    # every number is still on the page, so the plain OCR check passes this
    rows = [{"state": "NSW", "a": "2,345", "b": "56"}, {"state": "VIC", "a": "1,234", "b": "78"}]
    meta = _page(tmp_path, PAGE)
    assert vt.ocr_missing(meta, rows)[0] == []
    assert vt.ocr_position(meta, rows).startswith("not confirmed (")


def test_two_cells_swapped_within_a_row_is_not_confirmed(tmp_path):
    rows = [{"state": "NSW", "a": "56", "b": "1,234"}, ROWS[1]]
    assert vt.ocr_position(_page(tmp_path, PAGE), rows) == "not confirmed (1/2 rows)"


def test_rows_out_of_page_order_are_not_confirmed(tmp_path):
    assert vt.ocr_position(_page(tmp_path, PAGE), ROWS[::-1]) == "not confirmed (1/2 rows)"


def test_one_number_per_row_has_nothing_to_line_up(tmp_path):
    rows = [{"state": "NSW", "a": "1,234"}, {"state": "VIC", "a": "2,345"}]
    assert vt.ocr_position(_page(tmp_path, PAGE), rows).startswith("n/a")


def test_table_over_several_pages_is_not_scored(tmp_path):
    meta = _page(tmp_path, PAGE)
    meta["ocr"] = meta["ocr"] * 2
    assert vt.ocr_position(meta, ROWS).startswith("n/a")


def _table(tmp_path, rows, **meta_extra):
    """A table on disk the way check_table reads it: <base>.csv under a vision/ folder, OCR beside it."""
    d = tmp_path / "vision" / "src" / "doc"
    d.mkdir(parents=True)
    (d / "p0001_t1.csv").write_text(
        "state,a,b\n" + "".join(f'{r["state"]},"{r["a"]}",{r["b"]}\n' for r in rows), encoding="utf-8")
    meta = _page(tmp_path, PAGE)
    meta.update(meta_extra)
    return str(d / "p0001_t1").replace("\\", "/"), meta


def test_position_never_changes_a_tables_status(tmp_path, monkeypatch):
    monkeypatch.setattr(vt, "_CONFIRMED", {})
    base, meta = _table(tmp_path, [{"state": "NSW", "a": "2,345", "b": "56"}, {"state": "VIC", "a": "1,234", "b": "78"}])
    res = vt.check_table(base, meta)
    assert res["ocr"] == "pass" and res["ocr_position"].startswith("not confirmed")
    assert res["status"] == "pass"


def test_known_error_flags_a_table_that_passes_every_check(tmp_path, monkeypatch):
    monkeypatch.setattr(vt, "_CONFIRMED", {})
    base, meta = _table(tmp_path, ROWS)
    assert vt.check_table(base, meta)["status"] == "pass"
    meta["known_error"] = "one cell read wrong"
    res = vt.check_table(base, meta)
    assert res["status"] == "flag" and res["detail"].startswith("known error: one cell read wrong")


def test_one_printed_number_cannot_confirm_two_cells(tmp_path):
    page = [_box(200, 100, "12"), _box(200, 140, "30"), _box(400, 140, "40")]
    rows = [{"a": "12", "b": "12"}, {"a": "30", "b": "40"}]
    assert vt.ocr_position(_page(tmp_path, page), rows) == "not confirmed (1/2 rows)"


def test_a_box_merged_from_two_columns_confirms_neither_order(tmp_path):
    page = [_box(200, 100, "1,234 56", w=200), _box(200, 140, "2,345"), _box(400, 140, "78")]
    for first in ({"a": "56", "b": "1,234"}, {"a": "1,234", "b": "56"}):
        assert vt.ocr_position(_page(tmp_path, page), [first, ROWS[1] | {"state": ""}]) == "not confirmed (1/2 rows)"


def test_mostly_one_number_rows_are_not_scored(tmp_path):
    page = PAGE + [_box(200, 180 + 40 * i, str(500 + i)) for i in range(3)]
    rows = ROWS[:1] + [{"state": "x", "a": str(500 + i), "b": ""} for i in range(3)]
    assert vt.ocr_position(_page(tmp_path, page), rows).startswith("n/a (under half")


def test_known_error_flags_a_table_whose_ocr_has_not_run(tmp_path, monkeypatch):
    monkeypatch.setattr(vt, "_CONFIRMED", {})
    base, meta = _table(tmp_path, ROWS, known_error="one cell read wrong")
    meta["ocr"] = [str(tmp_path / "missing.json")]
    assert vt.check_table(base, meta)["status"] == "flag"


def test_one_printed_line_cannot_confirm_two_rows(tmp_path):
    # a slightly skewed scan: one line of three numbers, each box a few pixels lower than the last
    page = [_box(10, 100, "10"), _box(200, 103, "20"), _box(400, 106, "30")]
    rows = [{"a": "10", "b": "20"}, {"a": "20", "b": "30"}]
    assert vt.ocr_position(_page(tmp_path, page), rows) == "not confirmed (1/2 rows)"


def test_withheld_flags_a_correct_table(tmp_path, monkeypatch):
    monkeypatch.setattr(vt, "_CONFIRMED", {})
    base, meta = _table(tmp_path, ROWS, withheld="every row label is redacted")
    res = vt.check_table(base, meta)
    assert res["status"] == "flag" and res["detail"].startswith("withheld: every row label is redacted")

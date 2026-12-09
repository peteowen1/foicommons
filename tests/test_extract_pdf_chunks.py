"""Unit tests for v2 native multi-page PDF chunk extractor."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import extract_pdf_chunks as epc


def test_parse_page_spec():
    assert epc.parse_page_spec("25-26", 40) == [25, 26]
    assert epc.parse_page_spec("1,3-5,3", 10) == [1, 3, 4, 5]
    with pytest.raises(ValueError):
        epc.parse_page_spec("25-50", 40)


def test_check_dataset_quality_pass_verified():
    ds = epc.ExtractedDataset(
        title="ACT Burglary Shops by Suburb (2010 Q1-Q2)",
        takeaway="Quarterly burglary offences at commercial shops across ACT suburbs in early 2010.",
        topics=["crime", "act", "burglary"],
        pages="1-2",
        units="offences",
        columns=["suburb", "q1_2010", "q2_2010", "total"],
        rows=[
            ["BANKS", "1", "2", "3"],
            ["REID", "10", "5", "15"],
        ],
        row_sums=[epc.RowSumRule(parts=["q1_2010", "q2_2010"], total="total")],
        col_totals=[epc.ColTotalRule(col="q1_2010", totals=[epc.ColTotalEntry(group="all", value="11")])],
    )
    status, issues = epc.check_dataset_quality(ds)
    assert status == "pass_verified"
    assert issues == []


def test_check_dataset_quality_flags_bad_title_and_mismatch():
    ds = epc.ExtractedDataset(
        title="Total | 181 | 158 | 143",
        takeaway="Broken raw row title.",
        topics=["crime"],
        pages="1",
        columns=["col_1", "q1_2010"],
        rows=[["BANKS", "10"], ["REID", "5"]],
        col_totals=[epc.ColTotalRule(col="q1_2010", totals=[epc.ColTotalEntry(group="all", value="999")])],
    )
    status, issues = epc.check_dataset_quality(ds)
    assert status == "flagged"
    assert "bad_title" in issues
    assert any(x.startswith("generic_or_blank_cols") for x in issues)
    assert any(x.startswith("arithmetic_mismatch") for x in issues)

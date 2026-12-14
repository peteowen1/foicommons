"""Unit tests for scripts/triage_decisions_archive.py."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import triage_decisions_archive as tda  # noqa: E402


def _write_survey(path: Path, rows: list[dict]) -> None:
    cols = ["chars", "class", "ext", "file", "kind", "mb", "missing", "pages", "reference", "release_date", "scanned", "source", "table_lines", "title"]
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})


def test_load_survey_docs_filters_and_deduplicates(tmp_path: Path) -> None:
    s1 = tmp_path / "s1.csv"
    s2 = tmp_path / "s2.csv"
    _write_survey(
        s1,
        [
            {"class": "pdf: scanned/image only", "ext": ".pdf", "file": r"C:\foi\a.pdf", "missing": "0", "pages": "10", "scanned": "10", "source": "dss"},
            {"class": "pdf: text, no tables", "ext": ".pdf", "file": r"C:\foi\b.pdf", "missing": "0", "pages": "5", "scanned": "0", "source": "dss"},
            {"class": "pdf: some numbers", "ext": ".pdf", "file": r"C:\foi\mixed.pdf", "missing": "0", "pages": "8", "scanned": "3", "source": "dss"},
            {"class": "pdf: scanned/image only", "ext": ".pdf", "file": r"C:\foi\missing.pdf", "missing": "1", "pages": "4", "scanned": "4", "source": "dss"},
        ],
    )
    _write_survey(
        s2,
        [
            {"class": "pdf: scanned/image only", "ext": ".pdf", "file": "C:/foi/a.pdf", "missing": "0", "pages": "10", "scanned": "10", "source": "dss"},
            {"class": "pdf: scanned/image only", "ext": ".pdf", "file": "C:/foi/c.pdf", "missing": "0", "pages": "6", "scanned": "6", "source": "ato"},
        ],
    )

    docs = tda.load_survey_docs([s1, s2], check_exists=False)
    assert len(docs) == 2
    assert {d["source"] for d in docs} == {"ato", "dss"}

    docs_dss = tda.load_survey_docs([s1, s2], sources={"dss"}, include_mixed=True, check_exists=False)
    assert len(docs_dss) == 2


def test_checkpoint_resume_sha_dedup_and_export(tmp_path: Path) -> None:
    ckpt = tmp_path / "scores.jsonl"
    rows = [
        {"file": r"C:\foi\a.pdf", "source": "dss", "reference": "FOI-1", "title": "Stats", "page": 1, "p_stats": 0.91, "p_chart": 0.04, "p_none": 0.05, "p_pos": 0.95, "input_tokens": 1300, "output_tokens": 0, "sha256": "abc123"},
        {"file": r"C:\foi\a.pdf", "source": "dss", "reference": "FOI-1", "title": "Chart", "page": 2, "p_stats": 0.10, "p_chart": 0.65, "p_none": 0.25, "p_pos": 0.75, "input_tokens": 1200, "output_tokens": 0, "sha256": "def456"},
        {"file": r"C:\foi\a.pdf", "source": "dss", "reference": "FOI-1", "title": "Letter", "page": 3, "p_stats": 0.01, "p_chart": 0.02, "p_none": 0.97, "p_pos": 0.03, "input_tokens": 1100, "output_tokens": 0, "sha256": "ghi789"},
    ]
    ckpt.write_text("\n".join(json.dumps(r) for r in rows) + "\n{corrupt line\n", encoding="utf-8")

    loaded, by_sha = tda.load_checkpoint(ckpt)
    assert len(loaded) == 3
    assert tda.norm_key("C:/foi/a.pdf", 1) in loaded
    assert by_sha["abc123"]["p_pos"] == 0.95

    dedup = tda.make_dedup_record({"file": r"C:\foi\copy.pdf", "source": "dss", "page": 1}, by_sha["abc123"], "abc123")
    assert dedup["input_tokens"] == 0
    assert dedup["p_pos"] == 0.95
    assert dedup["skip_reason"] == "sha256_dedup"
    loaded[tda.norm_key(dedup["file"], 1)] = dedup

    blank = tda.make_blank_record({"file": r"C:\foi\a.pdf", "source": "dss", "page": 4}, "zzz")
    loaded[tda.norm_key(blank["file"], 4)] = blank

    summary = tda.export_triage_outputs(loaded, tmp_path, threshold=0.50)
    assert summary["pages_scored"] == 5
    assert summary["pages_positive"] == 3
    assert summary["pages_stats"] == 2
    assert summary["pages_chart"] == 1
    assert summary["pages_skipped_blank"] == 1
    assert summary["pages_skipped_dedup"] == 1
    assert summary["total_input_tokens"] == 3600
    assert summary["actual_cost_usd"] == round(3600 / 1_000_000 * 0.10, 4)


def test_blank_and_solid_page_detection() -> None:
    white = Image.new("L", (200, 200), 255)
    black = Image.new("L", (200, 200), 0)
    assert tda.is_blank_or_solid_gray(white) is True
    assert tda.is_blank_or_solid_gray(black) is True

    table_like = Image.new("L", (200, 200), 255)
    for y in range(20, 180, 10):
        for x in range(10, 190):
            table_like.putpixel((x, y), 20)
    assert tda.is_blank_or_solid_gray(table_like) is False

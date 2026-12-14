"""The apply step: every cell that holds a chosen value gets a key. All values here are invented."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import pii_name_batches as nb
import pii_screen as ps


def _setup(tmp_path, monkeypatch, csv_text, recs):
    pii, pub = tmp_path / "pii", tmp_path / "public"
    (pub / "verified_csv").mkdir(parents=True)
    pii.mkdir()
    (pub / "verified_csv" / "t1.csv").write_text(csv_text, encoding="utf-8", newline="")
    (pii / "suppressions.json").write_text(json.dumps(
        {"request_titles": [], "table_titles": [], "exclude_tables": [], "cells": {}}), encoding="utf-8")
    occ = pii / "occ.jsonl"
    occ.write_text("".join(json.dumps({"group": "csv", "file": "verified_csv/t1.csv", "table_id": "t1", **r}) + "\n"
                           for r in recs), encoding="utf-8")
    vk = pii / "vkeys.json"
    vk.write_text(json.dumps(sorted({r["vkey"] for r in recs})), encoding="utf-8")
    monkeypatch.setattr(nb, "PII", str(pii).replace("\\", "/"))
    monkeypatch.setattr(nb, "PUB", str(pub).replace("\\", "/"))
    return SimpleNamespace(occ=str(occ), vkeys=str(vk)), pii / "suppressions.json"


def test_two_names_in_one_header_row_both_get_a_key(tmp_path, monkeypatch):
    args, sup = _setup(tmp_path, monkeypatch, "region,Avery Quill,Blake Thorn\nNorth,1,2\n", [
        {"vkey": "a", "val": "Avery Quill", "loc": "header", "col": "(header)"},
        {"vkey": "b", "val": "Blake Thorn", "loc": "header", "col": "(header)"},
    ])
    assert nb.cmd_apply(args) == 0
    assert set(json.loads(sup.read_text(encoding="utf-8"))["cells"]["t1"]) == {
        ps.cell_key("Avery Quill"), ps.cell_key("Blake Thorn")}


def test_a_repeated_header_name_keys_the_cell_that_holds_the_value(tmp_path, monkeypatch):
    args, sup = _setup(tmp_path, monkeypatch, "officer,officer\nNorth team,Avery Quill\n", [
        {"vkey": "a", "val": "Avery Quill", "loc": "line 2", "col": "officer"},
    ])
    assert nb.cmd_apply(args) == 0
    assert json.loads(sup.read_text(encoding="utf-8"))["cells"]["t1"] == [ps.cell_key("Avery Quill")]


def test_a_value_no_longer_in_the_file_stops_the_apply(tmp_path, monkeypatch):
    args, sup = _setup(tmp_path, monkeypatch, "region,count\nNorth,1\n", [
        {"vkey": "a", "val": "Avery Quill", "loc": "line 2", "col": "region"},
    ])
    assert nb.cmd_apply(args) == 1
    assert json.loads(sup.read_text(encoding="utf-8"))["cells"] == {}

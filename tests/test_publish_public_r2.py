"""publish_public_r2.py: upload order, the upload record, and --force. No network: upload_one is patched."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import publish_public_r2 as pub  # noqa: E402


@pytest.fixture
def tree(tmp_path, monkeypatch):
    (tmp_path / "datasets").mkdir()
    (tmp_path / "verified_csv").mkdir()
    for rel, text in {"manifest.json": "{}", "catalog_slim.json": "{}", "datasets/a.json": "a",
                      "datasets/b.json": "b", "verified_csv/a.csv": "x"}.items():
        (tmp_path / rel).write_text(text, encoding="utf-8")
    monkeypatch.setattr(pub, "PUBLIC_DIR", tmp_path)
    monkeypatch.setattr(pub, "UPLOAD_STATE", tmp_path / ".r2_uploaded_sha256.json")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct")
    monkeypatch.setenv("CLOUDFLARE_R2_TOKEN", "tok")
    monkeypatch.setattr(pub.time, "sleep", lambda s: None)
    return tmp_path


def record(tree):
    return json.loads((tree / ".r2_uploaded_sha256.json").read_text(encoding="utf-8"))


def patch_upload(monkeypatch, fail=()):
    calls = []

    def fake(account_id, token, bucket, prefix, path, rel):
        calls.append(rel)
        if rel in fail:
            raise OSError("boom")
        return rel, path.stat().st_size

    monkeypatch.setattr(pub, "upload_one", fake)
    return calls


def test_index_files_go_up_after_every_data_file(tree, monkeypatch):
    calls = patch_upload(monkeypatch)
    assert pub.main([]) == 0
    first_index = min(calls.index("manifest.json"), calls.index("catalog_slim.json"))
    assert all(calls.index(r) < first_index for r in ("datasets/a.json", "datasets/b.json", "verified_csv/a.csv"))
    assert set(record(tree)) == set(calls)


def test_a_failed_data_file_holds_the_index_files_back(tree, monkeypatch):
    calls = patch_upload(monkeypatch, fail={"datasets/b.json"})
    assert pub.main([]) == 1
    assert calls.count("datasets/b.json") == 3                      # tried three times
    assert "manifest.json" not in calls and "catalog_slim.json" not in calls
    assert set(record(tree)) == {"datasets/a.json", "verified_csv/a.csv"}   # what worked is remembered
    calls2 = patch_upload(monkeypatch)                               # the rerun uploads only the rest
    assert pub.main([]) == 0
    assert sorted(calls2) == ["catalog_slim.json", "datasets/b.json", "manifest.json"]


def test_force_on_a_subset_keeps_the_rest_of_the_record(tree, monkeypatch):
    patch_upload(monkeypatch)
    assert pub.main([]) == 0
    full = record(tree)
    calls = patch_upload(monkeypatch)
    assert pub.main(["--no-csvs", "--force"]) == 0
    assert calls and all(not c.startswith(("datasets/", "verified_csv/")) for c in calls)
    assert record(tree) == full


def test_an_unfinished_export_is_never_uploaded(tree, monkeypatch, capsys):
    calls = patch_upload(monkeypatch)
    (tree / pub.UNFINISHED_MARKER).write_text("x", encoding="utf-8")
    assert pub.main([]) == 1
    assert calls == [] and "nothing was uploaded" in capsys.readouterr().err
    (tree / pub.UNFINISHED_MARKER).unlink()
    assert pub.main([]) == 0 and calls

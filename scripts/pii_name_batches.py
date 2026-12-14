"""Steps around scripts/pii_name_scan.py: cut its output into batches for classing, and
apply a decision to the suppression list. Holds no names; everything it reads and writes
is under data/pii/ (never in git).

  batch  names_occ_<date>.jsonl -> names_batches/<prefix>_<n>.json
         Every distinct candidate value not already classed in names_classes/*.json,
         minus text that cannot be a name (see is_noise). Each item carries up to 3
         examples with context. A classer writes names_classes/<prefix>_<n>.json:
         {vkey: {"class": ..., "note": ...}}.
  apply  a JSON list of vkeys -> suppressions.json
         Adds the request ids, table ids and cell keys of every occurrence of those
         values. Then run the export, rerun the scan, and check none are left.

Usage:
  python -P scripts/pii_name_batches.py batch data/pii/names_occ_<date>.jsonl --prefix rest --size 270
  python -P scripts/pii_name_batches.py apply data/pii/names_occ_<date>.jsonl data/pii/<vkeys>.json
"""

from __future__ import annotations

import argparse
import collections
import csv
import glob
import json
import os
import re
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pii_screen as ps  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))).replace("\\", "/")
PII = ROOT + "/data/pii"
PUB = ROOT + "/data/public"
csv.field_size_limit(10**9)


def is_noise(val: str) -> str | None:
    """Why this text cannot be a person's name, or None. Deliberately narrow: a real
    surname can be an ordinary word, so nothing is dropped for its vocabulary."""
    if "�" in val:
        return "garbled characters"
    toks = re.findall(r"[A-Za-z'’\-]+", val)
    if not toks:
        return "no letters"
    if any(len(t) >= 6 and re.fullmatch(r"(?:(.)\1)+", t, re.I) for t in toks):
        return "doubled-letter garble"
    if all(t.isupper() and len(t) <= 4 for t in toks):
        return "short capitals only (acronyms, units)"
    return None


def load_classed() -> set[str]:
    done: set[str] = set()
    for p in glob.glob(PII + "/names_classes/*.json"):
        if os.path.basename(p).startswith(("auto_", "noise_")) or "other_named" in p:
            continue
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
        if isinstance(d, dict):
            done |= set(d)
    return done


def read_occ(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


def cmd_batch(a: argparse.Namespace) -> int:
    recs = read_occ(a.occ)
    done = load_classed()
    by: dict[str, list[dict]] = collections.defaultdict(list)
    for r in recs:
        by[r["vkey"]].append(r)
    noise: dict[str, str] = {}
    items = []
    for k, rs in by.items():
        if k in done:
            continue
        why = is_noise(rs[0]["val"])
        if why:
            noise[k] = why
            continue
        seen: set[str] = set()
        ex = []
        for x in sorted(rs, key=lambda x: (x["group"] == "parquet", x["file"])):
            if x["file"] in seen:
                continue
            seen.add(x["file"])
            ex.append({"file": x["file"], "loc": x["loc"], "col": x["col"], "table_id": x["table_id"],
                       "ctx": x["ctx"][:400], "row_ctx": x["row_ctx"][:300]})
            if len(ex) == 3:
                break
        items.append({"vkey": k, "val": rs[0]["val"], "detectors": sorted({x["det"] for x in rs}),
                      "n_occ": len(rs), "n_files": len({x["file"] for x in rs}), "examples": ex})
    items.sort(key=lambda i: (i["examples"][0]["file"], i["examples"][0]["loc"]))
    os.makedirs(PII + "/names_batches", exist_ok=True)
    os.makedirs(PII + "/names_classes", exist_ok=True)
    n = 0
    for b in range(0, len(items), a.size):
        n += 1
        with open(f"{PII}/names_batches/{a.prefix}_{n}.json", "w", encoding="utf-8") as fh:
            json.dump(items[b:b + a.size], fh, ensure_ascii=False, indent=1)
    with open(f"{PII}/names_classes/noise_{a.prefix}.json", "w", encoding="utf-8") as fh:
        json.dump(noise, fh)
    print(f"distinct values {len(by)}; already classed {len(set(by) & done)}; "
          f"dropped as noise {len(noise)} {dict(collections.Counter(noise.values()))}; "
          f"to class {len(items)} in {n} batches of up to {a.size}")
    print("to class, by detector:", dict(collections.Counter(d for i in items for d in i["detectors"])))
    return 0


def cmd_apply(a: argparse.Namespace) -> int:
    with open(a.vkeys, encoding="utf-8") as fh:
        target = set(json.load(fh))
    recs = [r for r in read_occ(a.occ) if r["vkey"] in target]
    sup_path = PII + "/suppressions.json"
    with open(sup_path, encoding="utf-8") as fh:
        sup = json.load(fh)
    shutil.copy(sup_path, sup_path + ".before_apply")
    rt, tt = set(sup["request_titles"]), set(sup["table_titles"])
    cells = {k: set(v) for k, v in sup["cells"].items()}
    add = collections.Counter()
    derived = collections.Counter()
    cellfiles: dict[str, set[tuple[str, str, str]]] = collections.defaultdict(set)
    missed = 0
    for r in recs:
        if r["group"] == "parquet" and r["file"] == "requests.parquet":
            rid = r["loc"].split("id=")[1]
            add["request_titles"] += rid not in rt
            rt.add(rid)
        elif r["group"] == "parquet" and r["file"] == "tables.parquet" and r["col"] in ("title", "caption"):
            add["table_titles"] += r["table_id"] not in tt
            tt.add(r["table_id"])
        elif r["group"] == "csv":
            cellfiles[r["file"]].add((r["loc"], r["col"], r["val"]))
        else:
            derived[f"{r['group']}:{r['file'] if r['group'] == 'parquet' else ''}:{r['col'] if r['group'] == 'parquet' else ''}"] += 1
    for f, locs in cellfiles.items():
        stem = os.path.basename(f)[:-4]
        with open(f"{PUB}/{f}", encoding="utf-8", newline="") as fh:
            rows = list(csv.reader(fh))
        hdr = rows[0]
        for loc, col, name in locs:
            # every cell that holds this value: each header cell (two names in one header row used to give one
            # key), or, in a body row, each column with that header name (a repeated header used to pick the first)
            if loc == "header":
                found = [h for h in hdr if name in h]
            else:
                i = int(loc.split()[1]) - 1
                row = rows[i] if i < len(rows) else []   # a file shorter than its scan counts as missed
                found = [c for j, c in enumerate(row) if (hdr[j] if j < len(hdr) else f"col{j}") == col and name in c]
            missed += not found
            for val in found:
                k = ps.cell_key(val)
                add["cells"] += k not in cells.setdefault(stem, set())
                cells[stem].add(k)
    if missed:
        # nothing is written: a value that is in the scan but not in the file means the two are out of step
        print(f"STOPPED: {missed} occurrence(s) could not be found in the CSV they were scanned from. "
              f"Rerun pii_name_scan.py on the current export, then apply again. Nothing was changed.")
        return 1
    sup["request_titles"] = sorted(rt)
    sup["table_titles"] = sorted(tt)
    sup["cells"] = {k: sorted(v) for k, v in sorted(cells.items())}
    with open(sup_path, "w", encoding="utf-8") as fh:
        json.dump(sup, fh, indent=1)
    print(f"values {len(target)}; occurrences {len(recs)}; added {dict(add)}; "
          f"list sizes now request_titles={len(rt)} table_titles={len(tt)} cells={sum(len(v) for v in cells.values())}")
    print("occurrences in derived files (covered when their source is):", dict(derived))
    print("next: export, rerun pii_name_scan.py, confirm 0 occurrences of these vkeys, then publish")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("batch")
    b.add_argument("occ")
    b.add_argument("--prefix", default="batch")
    b.add_argument("--size", type=int, default=260)
    b.set_defaults(fn=cmd_batch)
    p = sub.add_parser("apply")
    p.add_argument("occ")
    p.add_argument("vkeys")
    p.set_defaults(fn=cmd_apply)
    a = ap.parse_args()
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())

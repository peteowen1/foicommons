"""Report only: how much the OCR check can miss, and how a positional rule would score.

The OCR check (vision_tools.ocr_missing) passes a cell when its number appears anywhere on the page.
This script measures that blind spot on published tables, and scores a candidate rule that also asks
where the number sits: every checked number of a row must be found in OCR boxes on one printed line,
left to right in column order, and the lines must run down the page in row order.

It changes nothing: no check status, no export. Run with the Windows Store Python (it opens the catalogue):
    python3 -P scripts/ocr_position_report.py [--sample-fails 20]
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import random
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vision_tools as vt  # noqa: E402


PER_TABLE = "data/review/ocr_position_tables.jsonl"


def box_tokens(s: str):
    """The numbers one OCR box holds, built exactly as vision_tools.ocr_missing builds them for a page."""
    tokens, runs = set(), set()
    for run in re.findall(r"\d[\d,.]*\d|\d", s):
        tail = len(re.split(r"[,.]", run)[-1]) if re.search(r"[,.]", run) else 0
        runs.add((re.sub(r"\D", "", run), tail))
    for t in vt.NUM_TOKEN.findall(s.replace(" ", "").replace(",.", ".")):
        t = t.replace(",", "").rstrip(".")
        tokens.add(t)
        if re.fullmatch(r"\d{1,3}\.\d{3}", t):
            tokens.add(t.replace(".", ""))
    tokens |= {(t.rstrip("0").rstrip(".") if "." in t else t) for t in tokens}
    return tokens, runs


def box_sees(box, v: str) -> bool:
    tokens, runs = box[4], box[5]
    dz = v.rstrip("0").rstrip(".") if "." in v else v
    if v in tokens or dz in tokens:
        return True
    d = re.sub(r"\D", "", v)
    dec = len(v.split(".")[1]) if "." in v else 0
    return any((d, t) in runs for t in ((dec,) if dec else (0, 3)))


def load_boxes(path: str):
    out = []
    for quad, s, _ in json.load(open(path, encoding="utf-8")):
        if not re.search(r"\d", s):
            continue
        xs, ys = [q[0] for q in quad], [q[1] for q in quad]
        out.append((min(xs), max(xs), (min(ys) + max(ys)) / 2, max(ys) - min(ys), *box_tokens(s)))
    return out


def checked_value(v: str):
    """The normalised number the OCR check would test for this cell, or None (text, or a lone digit)."""
    if not vt.NUM_CELL.match(v.strip().replace(" ", "")):
        return None
    nv = vt.norm(v).strip("()").lstrip("-")
    return None if re.fullmatch(r"\d", nv) else nv


_SEEN: dict = {}


def seen_in(boxes, v: str):
    """The boxes that hold this number. Remembered per page, because the tests ask for the same numbers many times."""
    if _SEEN.get("boxes") is not boxes:
        _SEEN.clear()
        _SEEN["boxes"] = boxes
    if v not in _SEEN:
        _SEEN[v] = [b for b in boxes if box_sees(b, v)]
    return _SEEN[v]


def row_line(vals: list[str], boxes, min_y: float):
    """The highest printed line at or below min_y holding every value of the row, left to right. None if none."""
    cands = [seen_in(boxes, v) for v in vals]
    if not all(cands):
        return None
    for b0 in sorted(cands[0], key=lambda b: b[2]):
        y0, tol = b0[2], max(b0[3], 8) * 0.7
        if y0 < min_y:
            continue
        x_prev, ok = -1.0, True
        for c in cands:
            on = [b for b in c if abs(b[2] - y0) <= tol and b[1] >= x_prev]   # same line, not left of the last cell
            if not on:
                ok = False
                break
            x_prev = min(b[0] for b in on)
        if ok:
            return y0
    return None


def score_table(rows_vals: list[list[str]], boxes):
    """Per row with a checked value: (does the positional rule hold, the lowest y the row was allowed to start at)."""
    res, floors, min_y = [], [], -1.0
    for vals in rows_vals:
        if not vals:
            continue
        y = row_line(vals, boxes, min_y)
        res.append(y is not None)
        floors.append(min_y)
        if y is not None:
            min_y = y + 1.0     # the next row must sit lower on the page
    return res, floors


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample-fails", type=int, default=0, help="print this many failing rows (local paths, values)")
    args = ap.parse_args()
    import duckdb
    os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    random.seed(12)
    pub = dict(duckdb.sql("select table_id, checks_run from 'data/public/tables.parquet' where checks_run like '%OCR%'").fetchall())
    nfacts = dict(duckdb.sql("select table_id, count(*) from 'data/public/verified_facts.parquet' group by 1").fetchall())
    con = duckdb.connect("data/catalogue/catalogue.duckdb", read_only=True)
    paths = {t: p for t, p in con.execute("select table_id, csv_path from tables where csv_path is not null").fetchall() if t in pub}
    rotated = {}
    for line in open("data/extract/vision/transcribe_ckpt.jsonl", encoding="utf-8"):
        if line.strip():
            r = json.loads(line)
            for t in r.get("tables") or []:
                rotated[t.replace("\\", "/").split("foicommons/")[-1]] = bool(r.get("rotated"))
    S = collections.defaultdict(collections.Counter)
    fails = []
    # one line per finished table, so a stopped run picks up where it left off (delete the file to start again)
    done = {}
    if os.path.exists(PER_TABLE):
        for line in open(PER_TABLE, encoding="utf-8"):
            try:
                r = json.loads(line)
            except ValueError:
                continue          # a half-written last line from a stopped run
            done[r["table_id"]] = r
    print(f"RESUME | {len(done)} of {len(paths)} tables already scored in {PER_TABLE}", flush=True)
    out = open(PER_TABLE, "a", encoding="utf-8")
    for n_done, (tid, p) in enumerate(sorted(paths.items())):
        if n_done % 250 == 0:
            print(f"... {n_done} of {len(paths)} tables", flush=True)
        if tid in done:
            continue
        random.seed(tid)
        grp = "OCR only" if pub[tid] == "OCR" else ("OCR + sums" if "sums" in pub[tid] or "totals" in pub[tid] else "OCR + text layer")
        s = collections.Counter()
        tfails = []
        done[tid] = {"table_id": tid, "group": grp, "counts": s, "fails": tfails}
        mp = p[:-4] + ".meta.json"
        if not (os.path.exists(mp) and os.path.exists(p)):
            s["no files"] += 1
            out.write(json.dumps(done[tid]) + "\n")
            continue
        meta = json.load(open(mp, encoding="utf-8"))
        ocr = meta.get("ocr") or []
        if len(ocr) != 1 or not os.path.exists(ocr[0]):
            s["tables skipped (0 or 2+ OCR pages)"] += 1
            out.write(json.dumps(done[tid]) + "\n")
            continue
        rows = vt.read_csv(p)
        boxes = load_boxes(ocr[0])
        s["tables"] += 1
        s["facts"] += nfacts.get(tid, 0)
        num = sum(1 for r in rows for v in r.values() if vt.NUM_CELL.match(v.strip().replace(" ", "")))
        rv_all = [[cv for v in r.values() if (cv := checked_value(v)) is not None] for r in rows]
        tested = sum(len(v) for v in rv_all)
        s["numeric cells"] += num
        s["lone-digit cells (never tested)"] += num - tested
        s["cells tested"] += tested
        if tested == 0:
            s["tables with 0 cells tested"] += 1
            out.write(json.dumps(done[tid]) + "\n")
            continue
        page_ok = lambda v: bool(seen_in(boxes, v))   # noqa: E731  the check as it is today
        base, floors = score_table(rv_all, boxes)
        rv = [v for v in rv_all if v]
        s["rows"] += len(base)
        s["rows failing position rule"] += base.count(False)
        tf = base.count(False) > 0
        s["tables with a failing row"] += tf
        s["facts in those tables"] += nfacts.get(tid, 0) if tf else 0
        rot = rotated.get(p.replace("\\", "/"))
        s[f"tables rotated={rot}"] += 1
        s[f"tables rotated={rot} with a failing row"] += tf
        if tf:
            tfails += [(grp, p, ocr[0], i, rv[i]) for i, ok in enumerate(base) if not ok][:20]
        # --- blind-spot tests, on rows that pass today so a survivor is a true miss ---
        for i, vals in enumerate(rv):
            if not base[i]:
                continue
            for j, v in enumerate(vals):
                pos = [k for k, ch in enumerate(v) if ch.isdigit()]
                k = random.choice(pos)
                new = random.choice([d for d in "0123456789" if d != v[k] and not (k == pos[0] and d == "0")])
                mut = v[:k] + new + v[k + 1:]
                s["digit: tried"] += 1
                if page_ok(mut):
                    s["digit: passes today's check"] += 1
                    trial = list(vals)
                    trial[j] = mut
                    s["digit: passes position rule"] += row_line(trial, boxes, floors[i]) is not None
                # swap with the cell above (same position in the previous row), where the values differ
                if i > 0 and base[i - 1] and j < len(rv[i - 1]) and rv[i - 1][j] != v:
                    up, lo = list(rv[i - 1]), list(vals)
                    up[j], lo[j] = lo[j], up[j]
                    y_up = row_line(up, boxes, floors[i - 1])
                    s["swap above: tried"] += 1          # today's check passes all of these by construction
                    s["swap above: passes position rule"] += (y_up is not None and row_line(lo, boxes, y_up + 1.0) is not None)
                # swap with the next column in the same row
                if j + 1 < len(vals) and vals[j + 1] != v:
                    trial = list(vals)
                    trial[j], trial[j + 1] = trial[j + 1], trial[j]
                    s["swap right: tried"] += 1
                    s["swap right: passes position rule"] += row_line(trial, boxes, floors[i]) is not None
        out.write(json.dumps(done[tid]) + "\n")
        out.flush()
    out.close()
    random.seed(12)
    for tid in sorted(done):
        if tid in paths:
            S[done[tid]["group"]].update(done[tid]["counts"])
            fails += [tuple(f) for f in done[tid]["fails"]]
    for grp, s in S.items():
        print(f"\n== {grp}")
        for k, v in s.items():
            print(f"  {v:8d}  {k}")
    if args.sample_fails:
        random.shuffle(fails)
        for f in fails[: args.sample_fails]:
            print("FAIL", f)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Fetch official OAIC Freedom of Information agency statistics from data.gov.au.

Downloads:
  - Agency FOI data 2024-25 (full latest financial year across all Commonwealth agencies & ministers)
  - FOI requests, costs and charges 1982-2025 (43-year national trend)

Produces:
  - `data/public/oaic_scorecard.json` (headline totals, 43-year history, per-agency scorecard
    splitting Public-Interest ("Other") vs Personal FOI requests, timeliness, charges,
    practical refusals, exemptions, and taxpayer admin cost)
  - `data/public/oaic_scorecard.parquet` (ZSTD Parquet of per-agency scorecard rows)
"""

from __future__ import annotations

import argparse
import io
import json
import re
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import openpyxl

ROOT = Path(__file__).resolve().parent.parent
PUBLIC_DIR = ROOT / "data" / "public"
RAW_DIR = PUBLIC_DIR.parent / "raw" / "oaic-scorecard"
# CLAUDE.md politeness rules: the project User-Agent, at most one request per 3 seconds per host
UA = "foicommons-archiver/0.1 (personal research archive)"
MIN_DELAY_S = 3.0

OAIC_2025_26_YTD_URL = (
    "https://data.gov.au/data/dataset/b0771c28-09cc-4c4e-9e61-9a96f6e3d040/"
    "resource/0438fe31-540c-47cd-8923-826fa13b30c2/download/agency-foi-data-2025-26-q1-to-q3-as-at-18-may-2026.xlsx"
)
OAIC_2024_25_URL = (
    "https://data.gov.au/data/dataset/b0771c28-09cc-4c4e-9e61-9a96f6e3d040/"
    "resource/f372d955-c5a4-4c60-b2ab-f252092f8978/download/agency-foi-data-202425.xlsx"
)
OAIC_HIST_URL = (
    "https://data.gov.au/data/dataset/b0771c28-09cc-4c4e-9e61-9a96f6e3d040/"
    "resource/8d4944cb-b4b1-49ea-ad85-3fcd5fff9054/download/foi-requests-costs-and-charges-1982-2025.xlsx"
)
DATASET_PAGE_URL = "https://data.gov.au/data/dataset/freedom-of-information-statistics"


def _num(v: Any) -> float:
    if v is None or isinstance(v, bool):
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace("$", "").replace("%", "")
    if not s or s.lower() in ("no data", "n/a", "-", "none"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _norm_agency(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip())


def _is_skip_agency(name: str) -> bool:
    low = name.lower()
    return (
        not name
        or low == "total"
        or low.startswith("x foistats")
        or low.startswith("xx ")
        or low.startswith("note")
    )


def _read_two_row_sheet(ws: Any) -> tuple[list[tuple[str, str]], list[tuple[str, str, list[Any]]]]:
    """Read an OAIC 2-row header sheet -> (col_specs, [(portfolio, agency, row_vals)])."""
    max_c = ws.max_column
    r1 = [ws.cell(1, c).value for c in range(1, max_c + 1)]
    r2 = [ws.cell(2, c).value for c in range(1, max_c + 1)]
    specs: list[tuple[str, str]] = []
    cur_grp = ""
    for g, sub in zip(r1, r2):
        if g is not None and str(g).strip():
            cur_grp = re.sub(r"\s+", " ", str(g).strip())
        sub_s = re.sub(r"\s+", " ", str(sub).strip()) if sub is not None else ""
        specs.append((cur_grp, sub_s))

    rows: list[tuple[str, str, list[Any]]] = []
    portfolio = ""
    for r in range(3, ws.max_row + 1):
        vals = [ws.cell(r, c).value for c in range(1, max_c + 1)]
        raw_name = vals[0]
        if raw_name is None:
            continue
        name = _norm_agency(str(raw_name))
        if _is_skip_agency(name):
            continue
        # Portfolio group banner rows have empty numeric cells across cols 2..max_c
        if all(v is None or str(v).strip() == "" for v in vals[1:]):
            portfolio = name
            continue
        rows.append((portfolio, name, vals))
    return specs, rows


SUB_ALIASES = {
    "p": {"p", "personal"},
    "o": {"o", "other"},
    "t": {"t", "total"},
}


def _find_col(specs: list[tuple[str, str]], group_substr: str, sub: str) -> int | None:
    gs = group_substr.lower()
    want = SUB_ALIASES.get(sub.lower(), {sub.lower()})
    for idx, (g, s) in enumerate(specs):
        if gs in g.lower() and s.lower() in want:
            return idx
    return None


def parse_agency_workbook(xlsx_bytes: bytes, fy: str = "2024-25") -> dict[str, Any]:
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True)
    agencies: dict[str, dict[str, Any]] = {}

    def get_ag(name: str, portfolio: str = "") -> dict[str, Any]:
        rec = agencies.get(name)
        if rec is None:
            rec = {
                "agency": name,
                "portfolio": portfolio,
                "fy": fy,
                "received_personal": 0,
                "received_other": 0,
                "received_total": 0,
                "granted_full_total": 0,
                "granted_part_total": 0,
                "refused_total": 0,
                "granted_full_other": 0,
                "granted_part_other": 0,
                "refused_other": 0,
                "determined_total": 0,
                "determined_other": 0,
                "on_time_total": 0,
                "on_time_other": 0,
                "late_up_to_30_total": 0,
                "late_over_30_total": 0,
                "charges_notified_n": 0,
                "charges_notified_aud": 0.0,
                "charges_collected_aud": 0.0,
                "practical_refusals": 0,
                "staff_years": 0.0,
                "admin_cost_aud": 0.0,
                "cost_per_request_aud": 0.0,
                "exemptions_total": 0,
                "exemptions_cabinet_s34": 0,
                "exemptions_natsec_s33": 0,
                "exemptions_deliberative_s47c": 0,
                "exemptions_privacy_s47f": 0,
                "exemptions_business_s47g": 0,
            }
            agencies[name] = rec
        elif portfolio and not rec["portfolio"]:
            rec["portfolio"] = portfolio
        return rec

    # 1. Request numbers
    specs, rows = _read_two_row_sheet(wb["Request numbers"])
    i_p = _find_col(specs, "Total requests received", "P")
    i_o = _find_col(specs, "Total requests received", "O")
    i_t = _find_col(specs, "Total requests received", "T")
    for port, name, vals in rows:
        rec = get_ag(name, port)
        rec["received_personal"] = int(round(_num(vals[i_p]))) if i_p is not None else 0
        rec["received_other"] = int(round(_num(vals[i_o]))) if i_o is not None else 0
        rec["received_total"] = int(round(_num(vals[i_t]))) if i_t is not None else 0

    # 2. Action on requests (Granted in Full / Part / Refused)
    specs, rows = _read_two_row_sheet(wb["Action on requests"])
    i_ft = _find_col(specs, "Granted in Full", "T")
    i_fo = _find_col(specs, "Granted in Full", "O")
    i_pt = _find_col(specs, "Granted in Part", "T")
    i_po = _find_col(specs, "Granted in Part", "O")
    i_rt = _find_col(specs, "Access refused", "T")
    i_ro = _find_col(specs, "Access refused", "O")
    for port, name, vals in rows:
        rec = get_ag(name, port)
        rec["granted_full_total"] = int(round(_num(vals[i_ft]))) if i_ft is not None else 0
        rec["granted_full_other"] = int(round(_num(vals[i_fo]))) if i_fo is not None else 0
        rec["granted_part_total"] = int(round(_num(vals[i_pt]))) if i_pt is not None else 0
        rec["granted_part_other"] = int(round(_num(vals[i_po]))) if i_po is not None else 0
        rec["refused_total"] = int(round(_num(vals[i_rt]))) if i_rt is not None else 0
        rec["refused_other"] = int(round(_num(vals[i_ro]))) if i_ro is not None else 0

    # 3. Response times
    specs, rows = _read_two_row_sheet(wb["Response times"])
    i_dt = _find_col(specs, "Requests determined", "T")
    i_do = _find_col(specs, "Requests determined", "O")
    i_ot = _find_col(specs, "within statutory", "T")
    i_oo = _find_col(specs, "within statutory", "O")
    i_l30 = _find_col(specs, "up to 30 days", "T")
    i_l60 = _find_col(specs, "31 - 60", "T")
    i_l90 = _find_col(specs, "61 - 90", "T")
    i_l90p = _find_col(specs, "more than 90", "T") or _find_col(specs, "over 90", "T")
    for port, name, vals in rows:
        rec = get_ag(name, port)
        rec["determined_total"] = int(round(_num(vals[i_dt]))) if i_dt is not None else 0
        rec["determined_other"] = int(round(_num(vals[i_do]))) if i_do is not None else 0
        rec["on_time_total"] = int(round(_num(vals[i_ot]))) if i_ot is not None else 0
        rec["on_time_other"] = int(round(_num(vals[i_oo]))) if i_oo is not None else 0
        rec["late_up_to_30_total"] = int(round(_num(vals[i_l30]))) if i_l30 is not None else 0
        over30 = 0
        for idx in (i_l60, i_l90, i_l90p):
            if idx is not None:
                over30 += int(round(_num(vals[idx])))
        rec["late_over_30_total"] = over30

    # 4. Charges (optional — YTD quarterly files omit Charges)
    if "Charges" in wb.sheetnames:
        specs, rows = _read_two_row_sheet(wb["Charges"])
        i_cn = _find_col(specs, "charges notified", "T")
        i_cna = _find_col(specs, "Total charges notified", "T")
        i_cca = _find_col(specs, "Total charges collected", "T")
        for port, name, vals in rows:
            rec = get_ag(name, port)
            rec["charges_notified_n"] = int(round(_num(vals[i_cn]))) if i_cn is not None else 0
            rec["charges_notified_aud"] = round(_num(vals[i_cna]), 2) if i_cna is not None else 0.0
            rec["charges_collected_aud"] = round(_num(vals[i_cca]), 2) if i_cca is not None else 0.0

    # 5. Practical refusal
    if "Practical refusal" in wb.sheetnames:
        specs, rows = _read_two_row_sheet(wb["Practical refusal"])
        # Pick final practical refusal decisions ("Practical refusal" or col 2/T)
        i_pr = _find_col(specs, "refusal", "T")
        if i_pr is None:
            for idx, (g, s) in enumerate(specs):
                if idx > 0 and s.lower() == "t":
                    i_pr = idx
                    break
        for port, name, vals in rows:
            rec = get_ag(name, port)
            rec["practical_refusals"] = int(round(_num(vals[i_pr]))) if i_pr is not None else 0

    # 6. Exemptions
    if "Exemptions" in wb.sheetnames:
        specs, rows = _read_two_row_sheet(wb["Exemptions"])
        i_s33 = _find_col(specs, "s 33", "T")
        i_s34 = _find_col(specs, "s 34", "T")
        i_s47c = _find_col(specs, "s 47C", "T")
        i_s47f = _find_col(specs, "s 47F", "T")
        i_s47g = _find_col(specs, "s 47G", "T")
        ex_t_cols = [idx for idx, (g, s) in enumerate(specs) if idx > 0 and s.lower() == "t" and "not claimed" not in g.lower()]
        for port, name, vals in rows:
            rec = get_ag(name, port)
            rec["exemptions_natsec_s33"] = int(round(_num(vals[i_s33]))) if i_s33 is not None else 0
            rec["exemptions_cabinet_s34"] = int(round(_num(vals[i_s34]))) if i_s34 is not None else 0
            rec["exemptions_deliberative_s47c"] = int(round(_num(vals[i_s47c]))) if i_s47c is not None else 0
            rec["exemptions_privacy_s47f"] = int(round(_num(vals[i_s47f]))) if i_s47f is not None else 0
            rec["exemptions_business_s47g"] = int(round(_num(vals[i_s47g]))) if i_s47g is not None else 0
            rec["exemptions_total"] = sum(int(round(_num(vals[c]))) for c in ex_t_cols)

    # 7. FOI Summary of salary & admin costs (1-row header!)
    cost_sheet = next((s for s in wb.sheetnames if s.startswith("FOI Summary of salary")), None)
    if cost_sheet:
        ws = wb[cost_sheet]
        headers = [str(ws.cell(1, c).value or "").strip().lower() for c in range(1, ws.max_column + 1)]
        def hidx(sub: str) -> int | None:
            for i, h in enumerate(headers):
                if sub in h:
                    return i
            return None
        i_sy = hidx("staff years")
        i_tot = hidx("total costs")
        i_avg = hidx("average cost per request")
        for r in range(2, ws.max_row + 1):
            vals = [ws.cell(r, c).value for c in range(1, ws.max_column + 1)]
            name = _norm_agency(str(vals[0] or ""))
            if _is_skip_agency(name):
                continue
            rec = get_ag(name)
            rec["staff_years"] = round(_num(vals[i_sy]), 2) if i_sy is not None else 0.0
            rec["admin_cost_aud"] = round(_num(vals[i_tot]), 2) if i_tot is not None else 0.0
            rec["cost_per_request_aud"] = round(_num(vals[i_avg]), 2) if i_avg is not None else 0.0

    # Derive clean percentages for every active agency
    out_rows: list[dict[str, Any]] = []
    for rec in agencies.values():
        if rec["received_total"] == 0 and rec["determined_total"] == 0 and rec["admin_cost_aud"] == 0:
            continue
        dec_all = rec["granted_full_total"] + rec["granted_part_total"] + rec["refused_total"]
        dec_oth = rec["granted_full_other"] + rec["granted_part_other"] + rec["refused_other"]
        rec["granted_full_pct"] = round(100.0 * rec["granted_full_total"] / dec_all, 1) if dec_all else None
        rec["granted_part_pct"] = round(100.0 * rec["granted_part_total"] / dec_all, 1) if dec_all else None
        rec["refused_pct"] = round(100.0 * rec["refused_total"] / dec_all, 1) if dec_all else None
        rec["other_full_pct"] = round(100.0 * rec["granted_full_other"] / dec_oth, 1) if dec_oth else None
        rec["other_part_pct"] = round(100.0 * rec["granted_part_other"] / dec_oth, 1) if dec_oth else None
        rec["other_refused_pct"] = round(100.0 * rec["refused_other"] / dec_oth, 1) if dec_oth else None
        rec["on_time_pct"] = round(100.0 * rec["on_time_total"] / rec["determined_total"], 1) if rec["determined_total"] else None
        rec["late_pct"] = round(100.0 - rec["on_time_pct"], 1) if rec["on_time_pct"] is not None else None
        rec["other_on_time_pct"] = round(100.0 * rec["on_time_other"] / rec["determined_other"], 1) if rec["determined_other"] else None
        rec["other_late_pct"] = round(100.0 - rec["other_on_time_pct"], 1) if rec["other_on_time_pct"] is not None else None
        rec["charges_notified_pct"] = (
            round(100.0 * rec["charges_notified_n"] / rec["received_total"], 1) if rec["received_total"] else 0.0
        )
        rec["other_charges_notified_pct"] = (
            round(100.0 * rec["charges_notified_n"] / rec["received_other"], 1) if rec["received_other"] else 0.0
        )
        if not rec["cost_per_request_aud"] and rec["received_total"] > 0 and rec["admin_cost_aud"] > 0:
            rec["cost_per_request_aud"] = round(rec["admin_cost_aud"] / rec["received_total"], 2)
        out_rows.append(rec)

    out_rows.sort(key=lambda r: (-r["received_total"], -r["admin_cost_aud"], r["agency"]))

    # Aggregate headline totals
    tot_req = sum(r["received_total"] for r in out_rows)
    tot_oth = sum(r["received_other"] for r in out_rows)
    tot_per = sum(r["received_personal"] for r in out_rows)
    tot_det = sum(r["determined_total"] for r in out_rows)
    tot_on = sum(r["on_time_total"] for r in out_rows)
    tot_det_o = sum(r["determined_other"] for r in out_rows)
    tot_on_o = sum(r["on_time_other"] for r in out_rows)
    tot_full = sum(r["granted_full_total"] for r in out_rows)
    tot_part = sum(r["granted_part_total"] for r in out_rows)
    tot_ref = sum(r["refused_total"] for r in out_rows)
    dec_sum = tot_full + tot_part + tot_ref
    tot_full_o = sum(r["granted_full_other"] for r in out_rows)
    tot_part_o = sum(r["granted_part_other"] for r in out_rows)
    tot_ref_o = sum(r["refused_other"] for r in out_rows)
    dec_sum_o = tot_full_o + tot_part_o + tot_ref_o
    tot_cost = round(sum(r["admin_cost_aud"] for r in out_rows), 2)
    tot_chg_not = round(sum(r["charges_notified_aud"] for r in out_rows), 2)
    tot_chg_col = round(sum(r["charges_collected_aud"] for r in out_rows), 2)
    tot_fte = round(sum(r["staff_years"] for r in out_rows), 1)

    return {
        "fy": fy,
        "agencies_count": len(out_rows),
        "totals": {
            "requests_total": tot_req,
            "requests_personal": tot_per,
            "requests_other": tot_oth,
            "determined_total": tot_det,
            "on_time_pct": round(100.0 * tot_on / tot_det, 1) if tot_det else None,
            "late_pct": round(100.0 * (tot_det - tot_on) / tot_det, 1) if tot_det else None,
            "other_on_time_pct": round(100.0 * tot_on_o / tot_det_o, 1) if tot_det_o else None,
            "other_late_pct": round(100.0 * (tot_det_o - tot_on_o) / tot_det_o, 1) if tot_det_o else None,
            "granted_full_pct": round(100.0 * tot_full / dec_sum, 1) if dec_sum else None,
            "granted_part_pct": round(100.0 * tot_part / dec_sum, 1) if dec_sum else None,
            "refused_pct": round(100.0 * tot_ref / dec_sum, 1) if dec_sum else None,
            "other_full_pct": round(100.0 * tot_full_o / dec_sum_o, 1) if dec_sum_o else None,
            "other_part_pct": round(100.0 * tot_part_o / dec_sum_o, 1) if dec_sum_o else None,
            "other_refused_pct": round(100.0 * tot_ref_o / dec_sum_o, 1) if dec_sum_o else None,
            "charges_notified_aud": tot_chg_not,
            "charges_collected_aud": tot_chg_col,
            "admin_cost_aud": tot_cost,
            "cost_per_request_aud": round(tot_cost / tot_req, 2) if tot_req else 0.0,
            "staff_years": tot_fte,
        },
        "agencies": out_rows,
    }


def parse_history_workbook(xlsx_bytes: bytes) -> list[dict[str, Any]]:
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True)
    ws = wb[wb.sheetnames[0]]
    hist: list[dict[str, Any]] = []
    for r in range(2, ws.max_row + 1):
        yr = str(ws.cell(r, 2).value or "").strip()
        if not yr or not re.match(r"^\d{4}-", yr):
            continue
        hist.append({
            "fy": yr,
            "personal": int(round(_num(ws.cell(r, 3).value))) if str(ws.cell(r, 3).value or "").lower() != "no data" else None,
            "other": int(round(_num(ws.cell(r, 4).value))) if str(ws.cell(r, 4).value or "").lower() != "no data" else None,
            "total_requests": int(round(_num(ws.cell(r, 5).value))),
            "charges_notified_aud": round(_num(ws.cell(r, 8).value), 2),
            "charges_collected_aud": round(_num(ws.cell(r, 9).value), 2),
            "estimated_cost_aud": round(_num(ws.cell(r, 11).value), 2),
        })
    return hist


class ScorecardCheckFailed(RuntimeError):
    """The parsed workbook does not add up, so nothing is written (a renamed column parses as zeros)."""


def check_scorecard(parsed: dict[str, Any], history: list[dict[str, Any]] | None = None, full_year: bool = True) -> None:
    """Cross-checks the workbook can answer about itself. Raise instead of publishing zeros.

    A column OAIC renames is not found and parses as 0 for every agency: "Access refused" renamed makes every
    refusal rate 0.0, "within statutory" renamed makes every late rate 100%. These catch that.
    """
    ag, t = parsed["agencies"], parsed["totals"]
    tot = lambda k: sum(a[k] for a in ag)  # noqa: E731
    problems = []
    if not ag or t["requests_total"] <= 0:
        problems.append("no agencies or no requests")
    if t["requests_personal"] + t["requests_other"] != t["requests_total"]:
        problems.append(f"personal {t['requests_personal']} + other {t['requests_other']} != total {t['requests_total']}")
    for k in ("requests_personal", "requests_other", "determined_total"):
        if t[k] <= 0:
            problems.append(f"{k} is {t[k]}")
    det, on, dec = tot("determined_total"), tot("on_time_total"), tot("granted_full_total") + tot("granted_part_total") + tot("refused_total")
    if not 0 < on < det:
        problems.append(f"on-time {on} is not between 0 and determined {det}")
    for k in ("granted_full_total", "granted_part_total", "refused_total", "refused_other", "determined_other", "on_time_other"):
        if tot(k) <= 0:
            problems.append(f"{k} sums to {tot(k)}")
    if det and abs(dec - det) > 0.02 * det:
        problems.append(f"granted + refused {dec} differs from determined {det} by more than 2%")
    late = tot("late_up_to_30_total") + tot("late_over_30_total")
    if det and abs(on + late - det) > 0.02 * det:
        problems.append(f"on-time {on} + late {late} differs from determined {det} by more than 2%")
    if full_year and (t["admin_cost_aud"] <= 0 or t["staff_years"] <= 0):
        problems.append(f"cost {t['admin_cost_aud']} or staff years {t['staff_years']} missing")
    if history is not None:
        if len(history) < 40:
            problems.append(f"history has {len(history)} years")
        same = [h for h in history if h["fy"] == parsed["fy"]]
        if same and same[0]["total_requests"] != t["requests_total"]:
            problems.append(f"history says {same[0]['total_requests']} requests for {parsed['fy']}, agencies sum to {t['requests_total']}")
        if same and same[0]["estimated_cost_aud"] and abs(same[0]["estimated_cost_aud"] - t["admin_cost_aud"]) > 0.01 * t["admin_cost_aud"]:
            problems.append(f"history cost {same[0]['estimated_cost_aud']} vs agencies {t['admin_cost_aud']}")
    if problems:
        raise ScorecardCheckFailed(f"OAIC {parsed['fy']}: " + "; ".join(problems))


def download(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=45) as resp:
        return resp.read()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fetch OAIC FOI agency scorecard + 1982-2025 history from data.gov.au")
    ap.add_argument("--out-dir", type=Path, default=PUBLIC_DIR)
    args = ap.parse_args(argv)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    b24 = download(OAIC_2024_25_URL)
    time.sleep(MIN_DELAY_S)
    b25 = download(OAIC_2025_26_YTD_URL)
    time.sleep(MIN_DELAY_S)
    bh = download(OAIC_HIST_URL)
    # keep the workbooks exactly as received, before any parsing (data/ is not in git)
    raw_dir = RAW_DIR / datetime.now(timezone.utc).strftime("%Y-%m-%d")
    raw_dir.mkdir(parents=True, exist_ok=True)
    for url, body in ((OAIC_2024_25_URL, b24), (OAIC_2025_26_YTD_URL, b25), (OAIC_HIST_URL, bh)):
        (raw_dir / url.rsplit("/", 1)[-1]).write_bytes(body)

    parsed = parse_agency_workbook(b24, fy="2024-25")
    parsed_ytd = parse_agency_workbook(b25, fy="2025-26 Q1-Q3")
    history = parse_history_workbook(bh)
    check_scorecard(parsed, history, full_year=True)
    check_scorecard(parsed_ytd, None, full_year=False)

    # Attach 2025-26 YTD snapshot fields onto matching agencies for quick YoY comparison
    ytd_by_ag = {a["agency"]: a for a in parsed_ytd["agencies"]}
    for a in parsed["agencies"]:
        y = ytd_by_ag.get(a["agency"])
        if y:
            a["ytd_2526_requests"] = y["received_total"]
            a["ytd_2526_other_refused_pct"] = y["other_refused_pct"]
            a["ytd_2526_late_pct"] = y["late_pct"]

    payload = {
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "Office of the Australian Information Commissioner (OAIC) via data.gov.au",
        "source_url": DATASET_PAGE_URL,
        "attribution": "Derived from OAIC Freedom of Information Statistics (data.gov.au). Source © Commonwealth of Australia (CC BY 3.0 AU).",
        "fy": parsed["fy"],
        "ytd_fy": parsed_ytd["fy"],
        "ytd_totals": parsed_ytd["totals"],
        "agencies_count": parsed["agencies_count"],
        "totals": parsed["totals"],
        "history": history,
        "agencies": parsed["agencies"],
    }
    import pyarrow as pa   # required: a JSON without its parquet is a half-published refresh
    import pyarrow.parquet as pq
    tmp_j, tmp_p = args.out_dir / "oaic_scorecard.json.tmp", args.out_dir / "oaic_scorecard.parquet.tmp"
    tmp_j.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    pq.write_table(pa.Table.from_pylist(parsed["agencies"]), tmp_p, compression="zstd")
    tmp_j.replace(args.out_dir / "oaic_scorecard.json")
    tmp_p.replace(args.out_dir / "oaic_scorecard.parquet")

    t = parsed["totals"]
    print(
        f"OAIC SCORECARD OK | fy={parsed['fy']} agencies={parsed['agencies_count']} "
        f"reqs={t['requests_total']:,} (other={t['requests_other']:,}) | "
        f"late={t['late_pct']}% refused={t['refused_pct']}% (other_refused={t['other_refused_pct']}%) | "
        f"cost=${t['admin_cost_aud']/1e6:.2f}M (${t['cost_per_request_aud']:,.0f}/req) | hist_yrs={len(history)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

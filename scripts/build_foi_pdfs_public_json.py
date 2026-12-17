"""Build public Multi-Agency Federal FOI Disclosure PDF Audit JSON (1,785 text-rich PDFs from 18,077-PDF corpus).

Combines:
- Full statutory FOI Act 1982 exemption regex audit across 1,785 extracted PDFs (30 Commonwealth agencies)
- Colab GPU Qwen2.5-7B-Instruct structured extraction across the 600 richest multi-agency FOI disclosures
  (topic, category, redaction severity, public-interest score 1-5, key AUD dollar amounts, plain-English finding)

Output: C:\\dev\\foicommons\\data\\public\\foi_pdfs_audit_2026.json
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
from collections import Counter, defaultdict
from pathlib import Path

RAW_IN = Path(r"C:\dev\foicommons\data\foi_pdfs_gpu_input.json.gz")
GPU_OUT = Path(r"C:\dev\foicommons\data\foi_pdfs_gpu_audited.json.gz")
OUT_JSON = Path(r"C:\dev\foicommons\data\public\foi_pdfs_audit_2026.json")

EXEMPT_LABELS = {
    "s22_irrelevant": ("s22", "Irrelevant / Out of Scope Deletions"),
    "s47F_privacy": ("s47F", "Personal Privacy"),
    "s47E_operations": ("s47E", "Agency Operations & Audits"),
    "s47C_deliberative": ("s47C", "Deliberative Processes (Internal Advice)"),
    "s47G_business": ("s47G", "Business & Commercial Affairs"),
    "s33_security": ("s33", "National Security, Defence & Foreign Relations"),
    "s45_confidence": ("s45", "Material Obtained in Confidence"),
    "s42_legal_priv": ("s42", "Legal Professional Privilege"),
    "s47_trade_secret": ("s47", "Trade Secrets & Commercial Value"),
    "s37_law_enf": ("s37", "Law Enforcement & Public Safety"),
    "s34_cabinet": ("s34", "Cabinet Documents (Absolute Exemption)"),
}

AGENCY_CLEAN = {
    "Australian Public Service Commission 48": "Australian Public Service Commission (APSC)",
    "Australian Public Service Commission Disclosure": "Australian Public Service Commission (APSC)",
    "Australian Transaction Reports And Analysis Centre": "AUSTRAC (Financial Intelligence)",
    "Australian Transaction Reports And Analysis Cent": "AUSTRAC (Financial Intelligence)",
    "Australian Radiation Protection And Nuclear Safety Agency": "ARPANSA (Radiation & Nuclear Safety)",
    "Australian Radiation Protection And Nuclear Safe": "ARPANSA (Radiation & Nuclear Safety)",
    "Department Of Veterans Affairs Foi Disclosure Log": "Dept of Veterans' Affairs (DVA)",
    "Department Of Veterans Affairs Foi Disclosure Lo": "Dept of Veterans' Affairs (DVA)",
    "Nbn Co Limited Disclosure Log": "NBN Co",
    "Office Of The Official Secretary To The Governor General": "Office of the Governor-General",
    "Office Of The Official Secretary To The Governor": "Office of the Governor-General",
}

CAT_CLEAN = {
    "Infrastructure & Transport": "Transport & Infra",
    "Finance & Economics": "Budget & Tax",
    "Finance & Economy": "Budget & Tax",
    "Environment & Land Management": "Climate & Energy",
    "Education & Universities": "Education & Training",
    "Agriculture & Food": "Governance & Policy",
    "Justice & Legal": "Governance & Policy",
}


def clean_agency(name: str) -> str:
    s = str(name or "").strip()
    for k, v in AGENCY_CLEAN.items():
        if s == k or s.startswith(k):
            return v
    return s


def main() -> None:
    with gzip.open(RAW_IN, "rt", encoding="utf-8") as f:
        raw = json.load(f)
    with gzip.open(GPU_OUT, "rt", encoding="utf-8") as f:
        gpu = json.load(f)

    # Deduplicate mirror folders (e.g. APSC 48 vs APSC Disclosure) by (clean_agency, filename)
    all_docs = []
    seen_raw = set()
    for d in raw["docs"]:
        d = dict(d)
        d["agency"] = clean_agency(d["agency"])
        key = (d["agency"], d.get("filename", ""))
        if key in seen_raw:
            continue
        seen_raw.add(key)
        all_docs.append(d)

    audited = []
    seen_aud = set()
    for d in gpu["docs"]:
        d = dict(d)
        d["agency"] = clean_agency(d["agency"])
        d["category"] = CAT_CLEAN.get(d.get("category", ""), d.get("category", "Governance & Policy"))
        key = (d["agency"], d.get("filename", ""))
        if key in seen_aud:
            continue
        seen_aud.add(key)
        audited.append(d)

    ag_totals: dict[str, int] = {}
    for k, v in raw.get("agency_pdf_totals", {}).items():
        ck = clean_agency(k)
        ag_totals[ck] = max(ag_totals.get(ck, 0), int(v))

    # Overall statutory exemption frequencies across all 1,785 text-rich PDFs
    ex_counts = Counter(e for d in all_docs for e in d.get("exemptions", []))
    exemptions_out = []
    for k, cnt in ex_counts.most_common():
        code, desc = EXEMPT_LABELS.get(k, (k, k))
        exemptions_out.append({
            "key": k,
            "code": code,
            "label": desc,
            "docs": cnt,
            "share_pct": round(100.0 * cnt / max(1, len(all_docs)), 1),
        })

    # Per-agency secrecy & exemption profile (across all 1,785 extracted PDFs + LLM redaction stats)
    ag_raw = defaultdict(lambda: {"n": 0, "any_ex": 0, "s47c": 0, "s34": 0, "s47g": 0, "s33": 0, "dollars_n": 0, "consultants_n": 0, "pages": 0})
    for d in all_docs:
        a = ag_raw[d["agency"]]
        a["n"] += 1
        a["pages"] += int(d.get("pages") or 0)
        ex = set(d.get("exemptions", []))
        if ex:
            a["any_ex"] += 1
        if "s47C_deliberative" in ex:
            a["s47c"] += 1
        if "s34_cabinet" in ex:
            a["s34"] += 1
        if "s47G_business" in ex or "s47_trade_secret" in ex:
            a["s47g"] += 1
        if "s33_security" in ex:
            a["s33"] += 1
        if (d.get("max_dollar_aud") or 0) > 0:
            a["dollars_n"] += 1
        if d.get("consultants"):
            a["consultants_n"] += 1

    ag_llm = defaultdict(lambda: {"n": 0, "heavy": 0, "pi_sum": 0, "max_aud": 0})
    for d in audited:
        a = ag_llm[d["agency"]]
        a["n"] += 1
        if str(d.get("redaction", "")).lower().startswith("heavy"):
            a["heavy"] += 1
        a["pi_sum"] += int(d.get("public_interest") or 3)
        a["max_aud"] = max(a["max_aud"], int(d.get("key_dollar_aud") or 0))

    agencies_out = []
    for ag, v in ag_raw.items():
        lm = ag_llm[ag]
        agencies_out.append({
            "agency": ag,
            "corpus_pdfs": int(ag_totals.get(ag, v["n"])),
            "sampled_pdfs": v["n"],
            "avg_pages": round(v["pages"] / max(1, v["n"]), 1),
            "any_exemption_pct": round(100.0 * v["any_ex"] / max(1, v["n"]), 1),
            "s47c_pct": round(100.0 * v["s47c"] / max(1, v["n"]), 1),
            "s34_pct": round(100.0 * v["s34"] / max(1, v["n"]), 1),
            "s47g_pct": round(100.0 * v["s47g"] / max(1, v["n"]), 1),
            "s33_pct": round(100.0 * v["s33"] / max(1, v["n"]), 1),
            "dollars_pct": round(100.0 * v["dollars_n"] / max(1, v["n"]), 1),
            "consultants_n": v["consultants_n"],
            "llm_audited": lm["n"],
            "heavy_redaction_pct": round(100.0 * lm["heavy"] / max(1, lm["n"]), 1) if lm["n"] else 0.0,
            "avg_pi": round(lm["pi_sum"] / max(1, lm["n"]), 2) if lm["n"] else 0.0,
        })
    agencies_out.sort(key=lambda z: z["any_exemption_pct"], reverse=True)

    # Category summary across audited docs
    cat_ctr = Counter(d["category"] for d in audited)
    cat_heavy = Counter(d["category"] for d in audited if str(d.get("redaction", "")).lower().startswith("heavy"))
    cats_out = [
        {
            "category": c,
            "docs": n,
            "heavy_pct": round(100.0 * cat_heavy[c] / max(1, n), 1),
        }
        for c, n in cat_ctr.most_common()
    ]

    # Sort audited docs by public_interest desc, then key_dollar_aud desc, then redaction_hits desc
    audited_sorted = sorted(
        audited,
        key=lambda z: (z["public_interest"], 1 if z["key_dollar_aud"] > 0 else 0, z["key_dollar_aud"], z["redaction_hits"]),
        reverse=True,
    )

    heavy_tot = sum(1 for d in audited if str(d.get("redaction", "")).lower().startswith("heavy"))
    high_pi = sum(1 for d in audited if int(d.get("public_interest") or 0) >= 4)

    out = {
        "built_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "source": f"FOI Commons Federal Disclosure Log Archive ({raw['total_corpus_pdfs']:,} PDFs across {raw['total_agencies_on_disk']} agencies; {len(all_docs):,} text-rich PDFs audited + {len(audited)} deep-extracted via Colab GPU {gpu['model']})",
        "summary": {
            "total_corpus_pdfs": raw["total_corpus_pdfs"],
            "agencies_on_disk": raw["total_agencies_on_disk"],
            "sampled_pdfs": len(all_docs),
            "llm_audited_pdfs": len(audited),
            "any_exemption_pct": round(100.0 * sum(1 for d in all_docs if d["exemptions"]) / max(1, len(all_docs)), 1),
            "heavy_redaction_pct": round(100.0 * heavy_tot / max(1, len(audited)), 1),
            "high_pi_docs": high_pi,
            "docs_with_dollars": sum(1 for d in all_docs if d["max_dollar_aud"] > 0),
            "docs_with_consultants": sum(1 for d in all_docs if d["consultants"]),
            "top_exemption": f"{exemptions_out[0]['code']} ({exemptions_out[0]['share_pct']}%)" if exemptions_out else "—",
            "gpu_model": gpu["model"],
        },
        "exemptions": exemptions_out,
        "categories": cats_out,
        "agencies": agencies_out,
        "docs": audited_sorted[:400],
    }

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")
    print(f"Wrote {OUT_JSON} ({OUT_JSON.stat().st_size/1024:.1f} KB)")
    print("SUMMARY:", json.dumps(out["summary"], indent=2))
    print("\nTOP 10 MOST-EXEMPTING AGENCIES:")
    for a in agencies_out[:10]:
        print(f"  {a['agency'][:40]:40s} | ex={a['any_exemption_pct']:5.1f}% | s47C={a['s47c_pct']:4.1f}% s34={a['s34_pct']:4.1f}% s47G={a['s47g_pct']:4.1f}% | heavy={a['heavy_redaction_pct']:4.1f}%")
    print("\nTOP 8 HIGH-PUBLIC-INTEREST FOI FINDINGS:")
    for d in audited_sorted[:8]:
        print(f"  [PI={d['public_interest']}|{d['redaction']:7s}] {d['agency'][:26]:26s} | {d['topic'][:42]:42s} | ${d['key_dollar_aud']/1e6:6.2f}M | {d['finding'][:90]}")


if __name__ == "__main__":
    main()

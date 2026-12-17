"""Stratified Multi-Agency Federal FOI Disclosure PDF Extractor (foicommons -> Colab GPU Qwen2.5 Audit).

Scans the 18,077 downloaded Commonwealth FOI disclosure PDFs across 107 agencies in C:\\dev\\foicommons\\data\\raw,
extracts full statutory FOI Act 1982 exemption citations (s22, s33, s34, s37, s42, s45, s47, s47C, s47E, s47F, s47G),
dollar mentions, page counts, and clean text excerpts across up to 1,600 stratified PDFs (up to 75 per top agency)
for zero-API-cost Colab L4 Qwen2.5 extraction.
"""
from __future__ import annotations

import glob
import gzip
import json
import os
import random
import re
from collections import Counter
from pathlib import Path

import fitz

RAW_DIR = Path(r"C:\dev\foicommons\data\raw")
OUT_GZ = Path(r"C:\dev\foicommons\data\foi_pdfs_gpu_input.json.gz")

# Map folder slug prefixes to clean canonical Commonwealth Agency names
AGENCY_MAP = {
    "department-of-the-treasury": "Department of the Treasury",
    "australian-national-audit-office-foi-disclosure-log": "Australian National Audit Office (ANAO)",
    "australian-national-audit-office-freedom-information-disclosure": "Australian National Audit Office (ANAO)",
    "department-of-infrastructure-transport-r-freedom-information-disclosure": "Dept of Infrastructure & Transport",
    "department-of-infrastructure-transport-r-foi-disclosure-log-previous-ye": "Dept of Infrastructure & Transport",
    "department-of-health-disability-and-agei-foi-disclosure-log": "Dept of Health & Aged Care",
    "department-of-climate-change-energy-the-environment-and-wate": "Dept of Climate Change & Energy (DCCEEW)",
    "australian-renewable-energy-agency-disclosure-log-2": "ARENA (Renewable Energy Agency)",
    "director-of-national-parks": "Director of National Parks",
    "national-offshore-petroleum-safety-and-environmental-managem": "NOPSEMA (Offshore Petroleum)",
    "department-of-agriculture-fisheries-and-forestry": "Dept of Agriculture, Fisheries & Forestry",
    "department-of-foreign-affairs-and-trade-foi-disclosure-log": "Dept of Foreign Affairs & Trade (DFAT)",
    "department-of-finance": "Department of Finance",
    "department-of-defence": "Department of Defence",
    "reserve-bank-of-australia-disclosure-log": "Reserve Bank of Australia (RBA)",
    "department-of-employment-and-workplace-r-foi-disclosure-log": "Dept of Employment & Workplace Relations",
    "australian-prudential-regulation-authori-freedom-information-disclosure": "APRA (Prudential Regulation)",
    "national-indigenous-australians-agency": "National Indigenous Australians Agency (NIAA)",
    "department-of-education-foi-disclosure-log": "Department of Education",
    "australian-federal-police": "Australian Federal Police (AFP)",
    "national-disability-insurance-agency": "NDIA (NDIS)",
    "australian-bureau-of-statistics-disclosure-log": "Australian Bureau of Statistics (ABS)",
    "airservices-australia": "Airservices Australia",
    "department-of-home-affairs": "Department of Home Affairs",
    "department-of-the-prime-minister-and-cab": "Dept of Prime Minister & Cabinet (PM&C)",
    "services-australia": "Services Australia",
    "attorney-generals-department": "Attorney-General's Department",
    "australian-taxation-office": "Australian Taxation Office (ATO)",
    "australian-securities-and-investments-co": "ASIC",
    "australian-competition-and-consumer-comm": "ACCC",
    "department-of-industry-science-and-resou": "Dept of Industry, Science & Resources",
}

EXEMPT_PATTERNS = {
    "s22_irrelevant": re.compile(r"\bs\.?\s*22\b|\bsection\s+22\b", re.I),
    "s33_security": re.compile(r"\bs\.?\s*33(?:\([a-z]\))?\b|\bsection\s+33\b", re.I),
    "s34_cabinet": re.compile(r"\bs\.?\s*34(?:\(\d\))?\b|\bsection\s+34\b", re.I),
    "s37_law_enf": re.compile(r"\bs\.?\s*37(?:\(\d\))?\b|\bsection\s+37\b", re.I),
    "s42_legal_priv": re.compile(r"\bs\.?\s*42\b|\bsection\s+42\b", re.I),
    "s45_confidence": re.compile(r"\bs\.?\s*45\b|\bsection\s+45\b", re.I),
    "s47_trade_secret": re.compile(r"\bs\.?\s*47(?:\(\d\))?(?!\s*[A-Z])\b|\bsection\s+47(?![A-Z])\b", re.I),
    "s47C_deliberative": re.compile(r"\bs\.?\s*47C\b|\bsection\s+47C\b", re.I),
    "s47E_operations": re.compile(r"\bs\.?\s*47E\b|\bsection\s+47E\b", re.I),
    "s47F_privacy": re.compile(r"\bs\.?\s*47F\b|\bsection\s+47F\b", re.I),
    "s47G_business": re.compile(r"\bs\.?\s*47G\b|\bsection\s+47G\b", re.I),
}

DOLLAR_RE = re.compile(r"(?:A\$|AU\$|\$)\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(million|billion|m|b|k)?\b", re.I)
CONSULTANT_RE = re.compile(r"\b(PwC|PricewaterhouseCoopers|Deloitte|KPMG|Ernst\s*&\s*Young|EY|McKinsey|Boston\s+Consulting|BCG|Bain\s+&\s+Company|Accenture|Capgemini|Synergies|Nous\s+Group|MinterEllison|Clayton\s+Utz|Ashurst|King\s*&\s*Wood)\b", re.I)


def canon_agency(slug: str) -> str:
    if slug in AGENCY_MAP:
        return AGENCY_MAP[slug]
    for k, v in AGENCY_MAP.items():
        if slug.startswith(k[:24]):
            return v
    return slug.replace("-", " ").title()[:48]


def extract_pdf(pdf_path: Path, agency: str, slug: str) -> dict | None:
    try:
        doc = fitz.open(pdf_path)
    except Exception:
        return None
    n_pages = len(doc)
    if n_pages == 0:
        doc.close()
        return None

    # Read up to first 14 pages (fast, captures decision letter + schedule + key tables)
    pages_txt = []
    for pno in range(min(14, n_pages)):
        try:
            t = doc[pno].get_text("text")
            if t and t.strip():
                pages_txt.append(re.sub(r"\s+", " ", t).strip())
        except Exception:
            continue
    doc.close()

    full = "\n".join(pages_txt)
    if len(full) < 180:
        return None  # scanned image-only PDF with no OCR text layer

    exempts = [k for k, pat in EXEMPT_PATTERNS.items() if pat.search(full)]
    redaction_hits = len(re.findall(r"\b(?:redacted|deleted|exempt|s\.?\s*47[A-G]|s\.?\s*22|s\.?\s*34|s\.?\s*33)\b", full, re.I))
    consultants = sorted({m.group(1) for m in CONSULTANT_RE.finditer(full)})
    dollar_matches = []
    for m in DOLLAR_RE.finditer(full):
        raw_num = m.group(1).replace(",", "")
        try:
            val = float(raw_num)
        except Exception:
            continue
        unit = (m.group(2) or "").lower()
        if unit in ("b", "billion"):
            val *= 1e9
        elif unit in ("m", "million"):
            val *= 1e6
        elif unit == "k":
            val *= 1e3
        if val >= 10_000 and val <= 5e11:
            dollar_matches.append(val)

    # Build smartest 1,800-char excerpt: page 1 + any page with $ or s47/s34/consultants
    best_pages = [pages_txt[0][:900]]
    for pt in pages_txt[1:]:
        if DOLLAR_RE.search(pt) or CONSULTANT_RE.search(pt) or any(p.search(pt) for p in EXEMPT_PATTERNS.values()):
            best_pages.append(pt[:600])
            if len("\n".join(best_pages)) >= 1900:
                break
    excerpt = "\n".join(best_pages)[:2000]

    return {
        "agency": agency,
        "slug": slug,
        "filename": pdf_path.name,
        "pages": n_pages,
        "text_chars": len(full),
        "exemptions": exempts,
        "redaction_hits": redaction_hits,
        "consultants": consultants,
        "max_dollar_aud": round(max(dollar_matches), 0) if dollar_matches else 0,
        "n_dollar_mentions": len(dollar_matches),
        "excerpt": excerpt,
    }


def main() -> None:
    rng = random.Random(202612)
    by_agency: dict[str, list[tuple[Path, str]]] = {}
    for d in sorted(RAW_DIR.iterdir()):
        if not d.is_dir():
            continue
        ag = canon_agency(d.name)
        pdfs = [Path(p) for p in glob.glob(str(d / "*.pdf"))]
        if pdfs:
            by_agency.setdefault(ag, []).extend((p, d.name) for p in pdfs)

    # Focus on top 28 agencies by PDF count (covering >92% of all 18,077 PDFs), sample up to 65 per agency
    ranked = sorted(by_agency.items(), key=lambda z: len(z[1]), reverse=True)
    print(f"Found {len(ranked)} canonical agencies ({sum(len(v) for _, v in ranked):,} total PDFs).", flush=True)

    extracted = []
    ag_counts = Counter()
    for ag, plist in ranked[:30]:
        rng.shuffle(plist)
        kept = 0
        for pdf_p, sl in plist:
            if kept >= 60:
                break
            rec = extract_pdf(pdf_p, ag, sl)
            if rec:
                extracted.append(rec)
                kept += 1
                ag_counts[ag] += 1
        print(f"  {ag:44s} | {len(plist):5d} total -> {kept:2d} text-rich PDFs extracted", flush=True)

    # Sort richest documents (with exemptions, dollars, or consultants) first for LLM extraction
    extracted.sort(
        key=lambda r: (
            (1 if r["exemptions"] else 0) * 3
            + (1 if r["max_dollar_aud"] > 0 else 0) * 3
            + (1 if r["consultants"] else 0) * 2
            + min(r["redaction_hits"], 10) * 0.2
        ),
        reverse=True,
    )

    OUT_GZ.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(OUT_GZ, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(
            {
                "total_corpus_pdfs": sum(len(v) for _, v in ranked),
                "total_agencies_on_disk": len(ranked),
                "agency_pdf_totals": {ag: len(pl) for ag, pl in ranked[:30]},
                "docs": extracted,
            },
            f,
            separators=(",", ":"),
        )
    ex_ctr = Counter(e for r in extracted for e in r["exemptions"])
    print(f"\nDONE: Extracted {len(extracted):,} text-rich federal FOI PDFs -> {OUT_GZ} ({OUT_GZ.stat().st_size/1024:.1f} KB)")
    print("Exemption hits across extracted corpus:", ex_ctr.most_common())
    print("Docs with $ mentions:", sum(1 for r in extracted if r["max_dollar_aud"] > 0), "| With Big-4/consultants:", sum(1 for r in extracted if r["consultants"]))


if __name__ == "__main__":
    main()

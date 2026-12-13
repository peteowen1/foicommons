#!/usr/bin/env python3
"""Harvest official ANAO Performance Audits from anao.gov.au/pubs/performance-audit.

Fetches structured metadata for Commonwealth Auditor-General performance audit reports
(report number, FY, published date, title, audit objective/summary, URL) across the
most recent listing pages (10 reports/page) and exports:
  - data/public/anao_audits.json
  - data/public/anao_audits.parquet
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
PUBLIC_DIR = ROOT / "data" / "public"
BASE_URL = "https://www.anao.gov.au"
LIST_URL = f"{BASE_URL}/pubs/performance-audit?page={{page}}"
# CLAUDE.md politeness rules: the project User-Agent (never a browser string), at most one
# request per 3 seconds per host, and stop the source on 403/429 instead of retrying.
UA = "foicommons-archiver/0.1 (personal research archive)"
MIN_DELAY_S = 3.0

REPORT_RE = re.compile(r"Auditor-General\s+Report\s+No\.?\s*(\d+)\s+of\s+(\d{4}[–-]\d{2})", re.I)
DATE_RE = re.compile(r"Published:\s*(?:[A-Za-z]+\s+)?(\d{1,2}\s+[A-Za-z]+\s+\d{4})", re.I)


def fetch_page_html(page: int) -> str:
    url = LIST_URL.format(page=page)
    for attempt in range(4):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 429):
                raise RuntimeError(f"ANAO returned HTTP {exc.code} for {url}: stopping this source (not retried)") from exc
            if attempt < 3:
                time.sleep(MIN_DELAY_S * (2**attempt))
                continue
            raise
        except Exception:
            if attempt < 3:
                time.sleep(MIN_DELAY_S * (2**attempt))
                continue
            raise
    raise RuntimeError(f"Failed fetching ANAO listing page {page}")


def _parse_au_date(s: str) -> str:
    try:
        return dt.datetime.strptime(s.strip(), "%d %B %Y").date().isoformat()
    except ValueError:
        return ""


def parse_listing_html(html: str) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    out: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for card in soup.select(".views-row"):
        link = None
        for a in card.find_all("a", href=True):
            if "/work/performance-audit/" in a["href"]:
                link = a
                if a.get_text(strip=True):
                    break
        if not link:
            continue
        href = link["href"].strip()
        full_url = href if href.startswith("http") else f"{BASE_URL}{href}"
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)

        raw_text = re.sub(r"[\u00a0\u200a\s]+", " ", card.get_text(" | ", strip=True)).strip()
        m_rep = REPORT_RE.search(raw_text)
        report_no = int(m_rep.group(1)) if m_rep else None
        fy = m_rep.group(2).replace("–", "-") if m_rep else ""

        m_date = DATE_RE.search(raw_text)
        pub_iso = _parse_au_date(m_date.group(1)) if m_date else ""

        # Title: prefer heading inside card, fallback to link text
        h = card.find(["h2", "h3", "h4"])
        title = re.sub(r"\s+", " ", h.get_text(" ", strip=True)) if h else re.sub(r"\s+", " ", link.get_text(" ", strip=True))
        if not title:
            parts = [p.strip() for p in raw_text.split(" | ") if p.strip()]
            title = next((p for p in parts if len(p) > 12 and not p.lower().startswith(("performance audit", "(auditor-general", "published", "new"))), "")

        # Objective / summary paragraph
        summary = ""
        for p in card.find_all("p"):
            txt = re.sub(r"\s+", " ", p.get_text(" ", strip=True))
            if len(txt) >= 35 and not txt.lower().startswith("published:"):
                summary = txt[:420]
                break

        out.append(
            {
                "report_no": report_no,
                "fy": fy,
                "published_date": pub_iso,
                "title": title,
                "summary": summary,
                "url": full_url,
            }
        )
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Harvest ANAO performance audit reports")
    ap.add_argument("--pages", type=int, default=8, help="Number of listing pages to fetch (10 audits/page)")
    ap.add_argument("--allow-shrink", action="store_true",
                    help="write even if this run found fewer audits than the file it replaces")
    args = ap.parse_args(argv)

    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)
    audits: list[dict[str, Any]] = []
    seen: set[str] = set()
    for p in range(args.pages):
        # a failed page stops the run with nothing written: a file cut short would replace a full one
        html = fetch_page_html(p)
        rows = parse_listing_html(html)
        if not rows:
            if p == 0:
                raise RuntimeError("ANAO listing page 0 parsed to no audits: the page layout has probably changed")
            if not args.allow_shrink:
                # GitHub's runner has no earlier file to compare with, so the shrink check below cannot catch a
                # run cut short by a block page or a layout change (review, 13 December 2026)
                raise RuntimeError(f"ANAO listing page {p} of {args.pages} parsed to no audits: not written "
                                   f"(use --allow-shrink if the listing really ends there)")
            break
        for r in rows:
            if r["url"] not in seen:
                seen.add(r["url"])
                audits.append(r)
        time.sleep(MIN_DELAY_S)

    audits.sort(key=lambda x: (x["published_date"] or "", x["report_no"] or 0), reverse=True)
    unparsed = [a["url"] for a in audits if not a["report_no"] or not a["published_date"]]
    if len(unparsed) > 0.2 * len(audits):
        raise RuntimeError(f"{len(unparsed)} of {len(audits)} audits have no report number or date: layout change?")
    target = PUBLIC_DIR / "anao_audits.json"
    if target.exists() and not args.allow_shrink:
        before = len(json.loads(target.read_text(encoding="utf-8")).get("audits", []))
        if len(audits) < before:
            # 10 Dec 2026: a --pages 1 test wrote 10 audits over a 50-audit file
            raise RuntimeError(f"this run found {len(audits)} audits, the existing file has {before}: not written "
                               f"(use more --pages, or --allow-shrink if the shorter list is intended)")
    by_fy: dict[str, int] = {}
    for a in audits:
        if a["fy"]:
            by_fy[a["fy"]] = by_fy.get(a["fy"], 0) + 1

    payload = {
        "built_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "source": "Australian National Audit Office (ANAO) Performance Audit Reports",
        "source_url": f"{BASE_URL}/pubs/performance-audit",
        "attribution": "Source: Australian National Audit Office (ANAO), © Commonwealth of Australia (CC BY-NC-ND 3.0 AU).",
        "total_harvested": len(audits),
        "by_fy": by_fy,
        "audits": audits,
    }
    tmp_j, tmp_p = PUBLIC_DIR / "anao_audits.json.tmp", PUBLIC_DIR / "anao_audits.parquet.tmp"
    tmp_j.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    pq.write_table(pa.Table.from_pylist(audits), tmp_p, compression="zstd")
    tmp_j.replace(target)
    tmp_p.replace(PUBLIC_DIR / "anao_audits.parquet")

    print(f"ANAO AUDITS OK | count={len(audits)} | by_fy={by_fy} | latest={audits[0]['published_date'] if audits else ''} ({audits[0]['title'][:60] if audits else ''})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

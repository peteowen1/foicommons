"""Second scan for personal names in the public export: names written WITHOUT an honorific.

The first scan (10 December 2026) matched Mr, Mrs, Ms, Miss and Dr only. This one reads
every published text value under data/public/ and lists candidate person names found by
three detectors:

  given    a listed first name followed by one or two capitalised words
           (given_strong: the first name is not also an ordinary word;
            given_weak: it is, e.g. Grant, May, so the surname must not be one)
  shape    "SURNAME, Given", "J. Smith", and runs of 2-3 capitalised words that are
           neither dictionary words nor agency/place words (catches names the list lacks)
  header   any name-shaped cell under a column whose header says name, applicant,
           officer, contact, author, recipient, complainant, client, patient, ...

Output: data/pii/names_occ_<date>.jsonl (one record per occurrence, HOLDS THE MATCHED
TEXT, so it stays under data/pii/ and never goes in git) and counts on stdout. Nothing
here changes the suppression list or the export: a person classes the candidates and
adds ids to data/pii/suppressions.json.

What this scan cannot see: a name given as one word; a name whose words are all ordinary
words and whose first name is not on the list; names in scripts other than Latin.
Passing it is not a clearance.

Needs the nltk `names` and `words` corpora (generic lists, fetched once with
`python -m nltk.downloader names words`). This file holds no names.

Usage:  python -P scripts/pii_name_scan.py [--recall] [--out data/pii/names_occ_<date>.jsonl]
"""

from __future__ import annotations

import argparse
import collections
import csv
import datetime as dt
import glob
import hashlib
import json
import os
import re
import sys

import pyarrow.parquet as pq
from nltk.corpus import names as _names
from nltk.corpus import words as _words

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))).replace("\\", "/")
PUB = ROOT + "/data/public"
PII = ROOT + "/data/pii"
csv.field_size_limit(10**9)

IDCOLS = {"doc_id", "table_id", "fact_id", "request_id", "log_slug", "agency_slug",
          "foi_reference", "doc_url", "id", "website", "foi_page_url", "source_url", "url", "pdf_page_url", "csv"}

GIVEN = {n.lower() for n in _names.words() if len(n) >= 3}
DICT = {w for w in _words.words() if w.islower()}
GIVEN_STRONG = GIVEN - DICT

# Words that make a capitalised run an office, organisation, place or heading, not a person.
STOP = set("""
department departments minister ministers ministry secretary agency agencies commission commissioner
office officer branch director directorate authority commonwealth government governments parliament
senator division secretariat tribunal court courts hospital hospitals university college school
council councils board inquiry audit centre center institute program programme unit units service
services australia australian australians new south north east west northern southern eastern western
wales queensland victoria tasmania territory capital zealand kingdom states united national federal
state total totals subtotal average number numbers street road avenue river island islands creek
hill hills valley point beach heights springs downs plains bay park lake mount port cape harbour
city town shire region regional district area areas zone group groups limited ltd pty inc company
corporation association society foundation trust fund bank insurance airways airlines airport
act bill regulation regulations policy report reports review table figure appendix attachment page
january february march april may june july august september october november december
monday tuesday wednesday thursday friday saturday sunday quarter year years month months week
team section committee panel taskforce force police army navy air defence health education
aboriginal torres strait indigenous islander first nations people peoples community communities
general manager assistant deputy chief executive senior acting principal head president chair
payment payments allowance pension benefit benefits support care aged disability veterans veteran
application applications request requests decision decisions document documents release
yes no not nil none other others unknown various and the for with from per
""".split())

PLACE_TAIL = re.compile(
    r"^\s*(University|Hospital|College|School|Highway|Street|Road|Avenue|Drive|Park|Springs|Island|"
    r"River|Creek|Bay|Institute|Foundation|Centre|Center|Building|House|Airport|Station|Bridge|"
    r"Pty|Ltd|Limited|Inc|Group|Trust|Award|Medal|Scholarship|Fellowship|Lecture|Memorial)\b")
OFFICE = re.compile(
    r"(?i)department|minister|secretary|agency|commission|office|branch|director|authority|commonwealth|"
    r"government|parliament|senator|\bMP\b|GPO|division|secretariat|tribunal|court|hospital|university|"
    r"council|board|inquiry|audit|\bhon\b|commissioner|centre|institute|program|unit")
PRIVATE = re.compile(
    r"(?i)applicant|complainant|deceased|defendant|patient|tenant|claimant|date of birth|\bDOB\b|victim|"
    r"offender|detainee|inmate|prisoner|next of kin|\bclient\b|recipient|customer|resident|appellant|"
    r"respondent|accused|witness|student|child|spouse|carer|\baged\s+\d|home address|residential")
NAME_HEADER = re.compile(
    r"(?i)\b(name|names|applicant|officer|contact|author|recipient|complainant|client|patient|claimant|"
    r"employee|staff member|delegate|decision[ -]?maker|signatory|traveller|passenger|attendee|"
    r"participant|person|individual|owner|licensee|holder|member)\b")
HONORIFIC_BEFORE = re.compile(r"(?:Mr|Mrs|Ms|Miss|Dr|Prof|Professor|Hon|Senator|Sir|Dame)\.?\s+$")

W = r"[A-Z][A-Za-z'’\-]+"
RX_GIVEN = re.compile(rf"(?<![A-Za-z])(?=(({W})\s+(?:[A-Z]\.?\s+)?({W})(?:\s+({W}))?))")
RX_COMMA = re.compile(rf"(?<![A-Za-z])({W}),\s+({W})(?:\s+[A-Z]\b\.?)?")
RX_INIT = re.compile(r"(?<![A-Za-z.])((?:[A-Z]\.\s?){1,2}|[A-Z]\s)([A-Z][a-z'’\-]{2,})(?![A-Za-z])")
RX_RUN = re.compile(rf"(?<![A-Za-z])({W}(?:\s+{W}){{1,2}})(?![A-Za-z])")
RX_CELLNAME = re.compile(rf"^\s*{W}(?:[ ,]+(?:{W}|[A-Z]\.?)){{1,3}}\s*$")


def _plain(tok: str) -> str:
    return tok.lower().replace("’", "'").strip("'-")


def _is_word(tok: str) -> bool:
    t = _plain(tok)
    return t in DICT or t in STOP or (t.endswith("s") and t[:-1] in DICT)


def detect(text: str, header: str = "") -> list[tuple[str, int, int]]:
    """(detector, start, end) for each candidate name in text. Spans may overlap across detectors."""
    out: list[tuple[str, int, int]] = []
    seen: set[tuple[int, int]] = set()

    def add(det: str, s: int, e: int) -> None:
        if (s, e) not in seen:
            seen.add((s, e))
            out.append((det, s, e))

    for m in RX_GIVEN.finditer(text):
        g, sur, third = m.group(2), m.group(3), m.group(4)
        gl = _plain(g)
        if gl not in GIVEN or _plain(sur) in STOP:
            continue
        end = m.start(3) + len(sur)
        if third and _plain(third) not in STOP and not _is_word(third):
            end = m.start(4) + len(third)
        if gl in GIVEN_STRONG:
            add("given_strong", m.start(2), end)
        elif not _is_word(sur):
            add("given_weak", m.start(2), end)
    for m in RX_COMMA.finditer(text):
        a, b = m.group(1), m.group(2)
        if _plain(b) in GIVEN and _plain(a) not in STOP and _plain(b) not in STOP:
            add("shape_comma", m.start(), m.end())
    for m in RX_INIT.finditer(text):
        if not _is_word(m.group(2)):
            add("shape_initial", m.start(), m.end())
    for m in RX_RUN.finditer(text):
        toks = m.group(1).split()
        if all(not _is_word(t) and _plain(t) not in GIVEN for t in toks):
            add("shape_run", m.start(), m.end())
    if header and NAME_HEADER.search(header) and RX_CELLNAME.match(text):
        toks = re.findall(W, text)
        if toks and not all(_plain(t) in STOP for t in toks) and sum(_is_word(t) for t in toks) < len(toks):
            add("header", 0, len(text))
    return out


def vkey(s: str) -> str:
    return hashlib.sha1(s.lower().encode("utf-8")).hexdigest()[:10]


def tier(ctx: str, row_ctx: str, header: str, tail: str) -> str:
    if PRIVATE.search(ctx) or PRIVATE.search(row_ctx) or PRIVATE.search(header):
        return "high"
    if PLACE_TAIL.match(tail):
        return "place_or_org"
    if OFFICE.search(ctx) or OFFICE.search(row_ctx):
        return "office"
    return "plain"


def iter_public():
    """Yield (group, file, locator, column, text, row_context, table_id) for every published string."""
    for p in sorted(glob.glob(PUB + "/*.parquet")):
        fn = os.path.basename(p)
        for i, row in enumerate(pq.read_table(p).to_pylist()):
            tid = row.get("table_id")
            ident = next((row[c] for c in ("table_id", "request_id", "fact_id", "agency_slug", "report_no")
                          if row.get(c) is not None), None)
            strs = {k: v for k, v in row.items() if isinstance(v, str) and v and k not in IDCOLS}
            for c, v in strs.items():
                rowc = " | ".join(f"{k}={x[:80]}" for k, x in strs.items() if k != c)
                yield "parquet", fn, f"row {i} id={ident}", c, v, rowc, tid

    def walk(node, path):
        if isinstance(node, dict):
            sib = " | ".join(f"{k}={v[:80]}" for k, v in node.items() if isinstance(v, str) and v and k not in IDCOLS)
            for k, v in node.items():
                if isinstance(v, str):
                    if v and k not in IDCOLS:
                        yield f"{path}.{k}", k, v, sib
                else:
                    yield from walk(v, f"{path}.{k}")
        elif isinstance(node, list):
            sib = " | ".join(x[:80] for x in node if isinstance(x, str) and x)
            for i, v in enumerate(node):
                if isinstance(v, str):
                    if v:
                        yield f"{path}[{i}]", path.rsplit(".", 1)[-1], v, sib
                else:
                    yield from walk(v, f"{path}[{i}]")

    for p in sorted(glob.glob(PUB + "/*.json")):
        fn = os.path.basename(p)
        with open(p, encoding="utf-8") as fh:
            for path, key, v, sib in walk(json.load(fh), ""):
                yield "top_json", fn, path, key, v, sib, None
    for p in sorted(glob.glob(PUB + "/datasets/*.json")):
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
        fn = "datasets/" + os.path.basename(p)
        cols = d.get("cols") if isinstance(d.get("cols"), list) else None
        for path, key, v, sib in walk(d, ""):
            col = key
            m = re.search(r"\.rows\[\d+\]\[(\d+)\]$", path)
            if m and cols and int(m.group(1)) < len(cols) and isinstance(cols[int(m.group(1))], str):
                col = cols[int(m.group(1))]
            yield "dataset_json", fn, path, col, v, sib, d.get("id")
    for p in sorted(glob.glob(PUB + "/verified_csv/*.csv")):
        stem = os.path.basename(p)[:-4]
        with open(p, encoding="utf-8", errors="replace", newline="") as fh:
            rd = csv.reader(fh)
            hdr = next(rd, [])
            for j, v in enumerate(hdr):
                if v:
                    yield "csv", f"verified_csv/{stem}.csv", "header", "(header)", v, " | ".join(hdr), stem
            for i, row in enumerate(rd, start=2):
                rowc = " | ".join(x[:80] for x in row if x)
                for j, v in enumerate(row):
                    if v:
                        yield "csv", f"verified_csv/{stem}.csv", f"line {i}", hdr[j] if j < len(hdr) else f"col{j}", v, rowc, stem


def recall() -> None:
    """How many names the first scan found WITH an honorific would this scan find without it?"""
    recs = [json.loads(line) for line in open(PII + "/occ.jsonl", encoding="utf-8")]
    classes = json.load(open(PII + "/classes.json", encoding="utf-8"))["honorific"]
    tot = collections.Counter()
    hit = collections.Counter()
    for r in recs:
        if r["pat"] != "honorific":
            continue
        cls = classes.get(r["vkey"], {}).get("class", "not classed")
        pre, post = r["ctx"].split(" [[MATCH]] ", 1)
        bare = re.sub(r"^(?:Mr|Mrs|Ms|Miss|Dr)\.?\s+", "", r["val"])
        text = pre + bare + post
        s, e = len(pre), len(pre) + len(bare)
        found = any(a < e and b > s for _, a, b in detect(text, r.get("col") or ""))
        one_word = not re.match(rf"\s+(?:[A-Z]\.?\s+)?{W}", post) and not re.search(rf"{W}\s+$", pre)
        for key in (cls, "ALL"):
            tot[key] += 1
            hit[key] += found
            tot[key + " (two+ words on page)"] += not one_word
            hit[key + " (two+ words on page)"] += found and not one_word
    print("RECALL on the first scan's honorific hits, honorific removed (found / total):")
    for k in sorted(tot):
        print(f"  {k}: {hit[k]} / {tot[k]}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--recall", action="store_true")
    ap.add_argument("--out", default=f"{PII}/names_occ_{dt.date.today().isoformat()}.jsonl")
    a = ap.parse_args()
    print(f"name list {len(GIVEN)} ({len(GIVEN_STRONG)} not also ordinary words); dictionary {len(DICT)}")
    if a.recall:
        recall()
        return
    n_str = 0
    by_group = collections.Counter()
    occ = collections.Counter()
    distinct: dict[str, set[str]] = collections.defaultdict(set)
    tiers = collections.Counter()
    dtier: dict[str, set[str]] = collections.defaultdict(set)
    cache: dict[tuple[str, bool], list[tuple[str, int, int]]] = {}
    with open(a.out, "w", encoding="utf-8") as fo:
        for group, fn, loc, col, text, rowc, tid in iter_public():
            n_str += 1
            by_group[group] += 1
            hdr = col if group in ("csv", "dataset_json") else ""
            key = (text, bool(hdr and NAME_HEADER.search(hdr)))
            hits = cache.get(key)
            if hits is None:
                hits = cache[key] = detect(text, hdr)
            for det, s, e in hits:
                val = text[s:e]
                pre = text[max(0, s - 120):s]
                post = text[e:e + 120]
                t = tier(pre + " " + post, rowc, hdr, post)
                rec = {"det": det, "vkey": vkey(val), "val": val, "group": group, "file": fn, "loc": loc,
                       "col": col, "table_id": tid, "tier": t,
                       "after_honorific": bool(HONORIFIC_BEFORE.search(pre)),
                       "ctx": pre + " [[MATCH]] " + post, "row_ctx": rowc[:600]}
                fo.write(json.dumps(rec, ensure_ascii=False) + "\n")
                occ[det] += 1
                distinct[det].add(rec["vkey"])
                tiers[(det, t)] += 1
                dtier[t].add(rec["vkey"])
                distinct["ALL"].add(rec["vkey"])
    print(f"strings read {n_str:,} by group {dict(by_group)}; distinct strings {len(cache):,}")
    print("occurrences by detector", dict(occ))
    print("distinct values by detector", {k: len(v) for k, v in distinct.items()})
    print("distinct values by context tier", {k: len(v) for k, v in dtier.items()})
    print("occurrences by detector x tier", {f"{d}/{t}": n for (d, t), n in sorted(tiers.items())})
    print("written", a.out)


if __name__ == "__main__":
    sys.exit(main())

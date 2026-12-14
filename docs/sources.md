# Sources

Checked 7 October 2026. User-Agent: `foicommons-archiver/0.1 (personal research archive)`.

## 1. Department of Social Services (DSS) disclosure log
- URL: https://www.dss.gov.au/access-information/freedom-information/our-freedom-information-disclosure-log (paged with `?page=N`, 20 per page, page 0 to 15).
- robots.txt (www.dss.gov.au): no crawl-delay. Disallows `/search`, `/admin/`, `/taxonomy/` etc. The log and `/system/files/` are not disallowed. No terms page about automated access was found on the FOI pages; we apply 3s between requests.
- Structure: each item is a "card" with Reference number (e.g. FOI LEX 56747), Release date, Publication date (some cards), Decision (e.g. Partial release; some cards lack it), Summary of request, and a list of PDF links with size labels. Files live under `/system/files/documents/YYYY-MM/`. Every label/value pair is kept in `extra_json`.
- Items found: 349 item-document rows across 16 pages (about 315 unique reference numbers; some items have several PDFs).
- Oddities: two other DSS logs, `portfolio-agencies-freedom-information-disclosure-log` and `portfolio-ministers-freedom-information-disclosure-log`, were archived by the all-agency harvest (`dss-portfolio-agencies`, `dss-portfolio-ministers`, complete 8 October 2026). The older log that pre-dates the card layout was recovered from the Internet Archive (see below). Some PDFs are very large (up to ~160 MB).

- Internet Archive (checked 7 October 2026, CDX API, 5 queries 3s apart, project User-Agent; web.archive.org
  has no robots.txt, it returns 404). The current log URL only exists from December 2024 (15 monthly
  snapshots to October 2026), and its `/system/files/foi-attachments/` files were first captured in 2025 (29).
  The history sits under DSS's OLD layout: log at `www.dss.gov.au/about-the-department/freedom-of-information/disclosure-log`
  (captures from 2014; `?page=N` and per-financial-year views, e.g. `/disclosure-log-2014-15-financial-year`,
  `?field_financial_year_tid=1286`), files under `/sites/default/files/documents/...`. 741 archived files
  with "foi" in the path returned 200 (731 PDF), first captured 2014-2023, going back to FOI 11/12-034
  (2012). About 154 match a filename we already hold, so roughly 587 are new. FOI 2122-068 is there:
  `/sites/default/files/documents/foi/02_2022/foi-2122-068-document.pdf`, captured 4 July 2022.
  The 741 is a floor: files whose path lacks "foi" were not counted.

## 2. Services Australia disclosure log
- URL: https://www.servicesaustralia.gov.au/freedom-information-disclosure-log (single page, one table).
- robots.txt: `Crawl-delay: 10`, which we obey (one request per 10 seconds). Disallows `/search/`, `/admin/`, `/minister/`, `/sites/default/files/job-packs/` etc. The log and `/sites/default/files/` documents are allowed. No terms page about automated access found.
- Structure: table of Date and Detail. Detail has description with LEX number, counts of documents released in full/part, link to a PDF, "Sections of the Act" and "Exemptions". No decision or applicant column. Full text kept in `detail_text`.
- Items found: 167 rows, covering roughly October 2024 to October 2026 only (older entries are not on the page).
- Oddities: some rows say "available upon request" with no online document (recorded with an empty `doc_url` and a note). Titles sometimes include bullet lists. Reference format is "LEX nnnnn".

## 3. Right to Know (righttoknow.org.au)
**Right to Know: automated access paused pending permission from OpenAustralia Foundation (house rules ban unapproved automation).**
- robots.txt allows `.json` pages and `*/request/*/response/*/attach/*` but disallows search, feed, and response pages.
- Before the pause: automated requests to `/body/department_of_social_services.json` and `/body/services_australia.json` both returned 403 with a Cloudflare "Just a moment" challenge. Not bypassed.
- The scraper was deleted. Nothing was crawled beyond the four requests above (robots.txt, two body .json, one help page). Saved only in gitignored `data/probe/` (two challenge pages and the help page).
- Next step: Pete asks OpenAustralia Foundation for permission (Pro/API route). Do not resume without it.

---

# Phase 1b: all Commonwealth agencies (generic harvester), added 7 October 2026

## Method
1. **Registry** (`R/build_registry.R`, then `R/discover_fallback.R`). Entity list = Australian Government Organisations Register (AGOR, 30 June 2026 edition, CSV from data.gov.au dataset `australian-government-organisations-register`; same data as directory.gov.au; saved at `data/registry/source/agor-2026-06-30.csv`; robots.txt on directory.gov.au allows this). Scope: the 195 "primary bodies" (non-corporate entities, corporate entities, Commonwealth companies). Secondary bodies, committees, joint ventures and subsidiaries (1,191 more AGOR rows) are not included, so their own logs (if any) are not covered unless linked from a parent. Every AGOR field is kept as an `agor_*` column. Ministers' offices are not in AGOR; only DSS's ministers log is covered (seeded).
2. **Discovery**: homepage, then a link whose text/URL mentions freedom of information, then links on that page mentioning a disclosure log (one row per log). Fallback pass: `/sitemap.xml` URL matches, then ~16 guessed paths. Results in `data/registry/discovery.csv` (resumable), assembled into `data/registry/agencies.csv`. Found logs are NOT verified by a fetch at discovery time; the harvester reports empty or wrong pages. Some "logs" are a direct file (e.g. APRA zip) and are downloaded as documents.
3. **Harvest** (`R/harvest_log.R`, helpers in `R/harvest_helpers.R`): saves raw HTML of each listing page (pagination found from rel=next, "next" links, `?page=` style links, year/archive sub-pages; sort/filter variants ignored), follows detail pages one level deep, downloads every linked document of any type (streamed to disk), logs mailto/external/other links to the manifest. Items are found as repeated blocks (cards, table rows, list entries), so items without any link are kept too (`link_type = none`). HTML goes to `data/raw_html/<log_slug>/<date>/` (`pages_index.csv` maps files to URLs), documents to `data/raw/<log_slug>/<hash>_<name>`, manifest `data/manifest_<log_slug>.csv`. Detected fields (reference, date, decision) are best-effort regexes; the full item text is always kept in `item_text`.
4. **Politeness**: robots.txt per host (Disallow and Crawl-delay), 3 s minimum per host (Services Australia 10 s), User-Agent as phase 1, redirects followed one hop at a time with robots and throttle on every hop. 429 or a challenge page marks the host blocked at once; 403 on a listing/detail page marks it blocked; 403 on documents blocks the host after 3 in a row. Blocked hosts are written to `data/registry/blocked_hosts.csv` and never retried.

## Registry stats (after the first discovery pass; the fallback pass is still adding logs)
- 195 agencies in scope. 92 have at least one disclosure log URL (155 log rows in total, some agencies have several, e.g. ATSB one page per year, DSS three).
- Not found yet: 41 no FOI page found, 21 FOI page found but no log link detected, 11 no website in AGOR, 4 unreachable, 3 homepage disallowed by robots.txt, 1 error. The fallback pass targets the no-FOI and FOI-page-only groups.
- Blocked (403 or challenge page from our User-Agent, not bypassed): armyholidays.com.au, aafcans.gov.au, asc.com.au, aciar.gov.au, accc.gov.au, humanrights.gov.au, aifs.gov.au, aspi.org.au, csc.gov.au, aph.gov.au, fwc.gov.au, fedcourt.gov.au, frdc.com.au, futurefund.gov.au, grdc.com.au, hsra.gov.au, mdba.gov.au, nfsa.gov.au, nga.gov.au, nma.gov.au, ombudsman.gov.au, moadoph.gov.au, agedcarequality.gov.au, casa.gov.au (CASA blocked mid-test on its listing page 5). The current list is always `data/registry/blocked_hosts.csv`.
- `run_order` in the registry follows AGOR staffing level, but that field is blank for most agencies, so order is effectively alphabetical.

## Test results
Tested with small caps on AFP, ASIC, ATSB (2025-26 page), ARC, APRA and the DSS portfolio-agencies and portfolio-ministers logs. Manifests had reference, date, decision (where the site gives them) and PDFs/zips downloaded with sha256. CASA returned 403 and was marked blocked. Resume tested on AFP (existing documents skipped, listing pages reused).

## DSS notes
- `dss-portfolio-agencies` log is empty ("There are no disclosure log entries at this time"); `dss-portfolio-ministers` has a few entries.
- Raw HTML of the DSS main log is in `data/raw_html/dss-main/` (manifest `data/manifest_dss-main.csv`, HTML only) and Services Australia in `data/raw_html/servicesaustralia-log/` (HTML only). Phase 1 manifests were not touched. The generic harvester found 4 more DSS document links than phase 1 (218 vs 214 unique), e.g. FOI LEX 46667.
- Of phase 1's 135 DSS rows with no document link: 1 (FOI LEX 46667, a 69 MB PDF) did have a document on the listing page that phase 1 missed (now in `data/manifest_dss_detail.csv`); 2 have an inline link to a normal DSS page (FOI LEX 55078 to the 1800RESPECT evaluation page, FOI 2122-125 to an ILC research summary whose 4 document links return 404); the other 132 are cards with a summary only. The page says "For documents released before November 2025, email FOI@dss.gov.au", which explains most of them; the DSS page does not say this per item, so treat "on request" as likely, not confirmed.

## Known limits
JavaScript-rendered logs are not handled (they show up as pages with no items). Detail pages are followed one level only. Search-form-only logs and logs behind blocked hosts are missing. Discovery picks the first FOI page it finds and can pick a wrong page.

## Australian National Audit Office (checked 8 October 2026)

No disclosure log found, and probably none exists. robots.txt allows the site (no crawl-delay). Homepage,
`/about`, `/about/accountability-and-reporting` and four guessed FOI paths (all 404) show no FOI page; the
only FOI link is the performance audit "Administration of the Freedom of Information Act 1982 by Selected
Entities" (Report No. 32 of 2025-26), which links to the PMC, Treasury and Infrastructure logs. Discovery
took those as ANAO's own (fixed in `R/build_registry.R`, `d203ba5`). Search summaries say the Auditor-General
and ANAO are exempt from the FOI Act: UNVERIFIED against the Act text (Schedule 2).

## All-agency harvest: what is recorded where (8 October 2026)

The all-agency run (`run_full.sh`) checks robots.txt for every log before harvesting and records the result per
log in `data/registry/agencies.csv` (`robots_ok`) and in the catalogue (`data/catalogue/logs.csv`). Those columns
are the per-source record for the ~150 logs that have no section here; a source gets its own section when it
needs a judgement call (terms, blocks, oddities). Every block is in `data/registry/blocked_hosts.csv` and the
harvester never retries a blocked host.

Blocks not described elsewhere in this file:

- `www.acara.edu.au`: HTTP 403 on 2026-10-07 (challenge / access denied page); first URL `https://www.acara.edu.au/online-enquiry`
- `parlinfo.aph.gov.au`: HTTP 403 on 2026-10-07 (3 consecutive 403 on documents); first URL `https://parlinfo.aph.gov.au/parlInfo/download/committees/estimate/28521/toc_pdf/Finance%20`
- `service02.afca.org.au`: HTTP 403 on 2026-10-07 (challenge / access denied page); first URL `https://service02.afca.org.au/CaseFiles/FOSSIC/629909.pdf`
- `www.awm.gov.au`: HTTP 429 on 2026-10-07 (429 rate limited); first URL `https://www.awm.gov.au/sites/default/files/2025-26-21-combined_0.pdf`
- `www.ndis.gov.au`: HTTP 403 on 2026-10-08 (challenge / access denied page); first URL `https://www.ndis.gov.au/olddisability-related-health-supports`

## ANAO performance audit listing (`scripts/fetch_anao_audits.py`), checked 10 December 2026

- `https://www.anao.gov.au/robots.txt` (HTTP 200): the standard Drupal file. No `Crawl-delay`, and nothing
  disallows `/pubs/performance-audit`. Terms of use page not read: UNVERIFIED.
- The listing answered HTTP 200 to the project User-Agent from the laptop on 10 December. The same day a
  GitHub Actions runner got a read timeout on the first request (run 48495456522), when the script still
  sent a browser User-Agent and waited 0.8 s between pages. Both fixed that day: project User-Agent, 3 s
  between requests, stop on 403 or 429.

## OAIC FOI statistics on data.gov.au (`scripts/fetch_oaic_scorecard.py`), checked 10 December 2026

- `https://data.gov.au/robots.txt` (HTTP 200) reads `User-agent: *`, `Disallow: /`, `Allow: /data/api/`.
  The three workbooks the script downloads are under `/data/dataset/.../download/`, which that file
  disallows. The script was written and run (9 December locally, 10 December from GitHub Actions) without
  this check. Pete allowed these three downloads as an exception on 10 December (`docs/DECISIONS.md`).
  The API (`/data/api/3/action/package_show`) lists the workbooks but does not serve their contents.
- Terms of use not read: UNVERIFIED. The dataset page states CC BY 3.0 AU.
- Fixed 10 December: project User-Agent, 3 s between the three downloads, workbooks saved as received
  under `data/raw/oaic-scorecard/<date>/`, and the refresh stops if the workbook does not add up.

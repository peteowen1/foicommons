# NEXT-STEPS

Living queue for foicommons. Read this first. Last updated 11 December 2026. History: `docs/backlog/journal-2026-10.md`
(7-9 October sessions), `docs/backlog/journal-2026-11.md` (check-squad and naming detail). Decisions and things deliberately not done: `docs/DECISIONS.md`.

## Where it stands

- **Phase 1 archive: done.** All-agency run finished 8 October 20:43 (170/170 logs; NDIS 403 recorded).
  Survey: 19,310 files, 14,312 unique documents (count from `documents`, never raw folders; `docs/data-model.md`).
- **Phase 2 extraction.** Counted 10 December from `catalogue.duckdb`: 141,323 tables (134,177 pdfplumber;
  7,146 vision, 5,940 of them check-passed), `facts` 1,327,593 (after row-counter columns were dropped). The 8-10 December
  run used Gemini triage and vision over the scanned archive (commits `856cb41` to `b5d1022`).
  Rebuild: `python -P scripts/build_catalogue.py` then `python -P scripts/build_facts.py`.
- **Phase 3 publish: live.** `scripts/export_public_data.py` (verified tables only, personal-information
  screen) then `scripts/publish_public_r2.py`; 5,723 datasets and 221,314 verified facts on
  data.inthegame.blog/foicommons (10 December). The repo is public.
- **Backup: local only.** `data/backup/foicommons_extract_2026-12-10.tar.gz` (extract + catalogue). The
  GitHub release `extract-backup` is an empty draft: its archives were publicly downloadable once the repo
  went public, so they were deleted on 10 December (Pete) and saved to `data/backup/`. Do not upload an
  archive to a release on this repo (`docs/rights.md`).
- **Analysis**: `analyses/jobseeker-deaths/` (`rebuild.py`, 20 asserted figures).
- **Checks**: Haiku check squad after each chunk of work (see `CLAUDE.md`). Last run: seed 19, 10 December,
  on the 8-10 December extraction.

## Needs Pete

- [ ] OPEN **Lodge the DSS FOI request**: `analyses/jobseeker-deaths/foi-request-draft.md`. Fill in the reply
  email; send direct to DSS or via Right to Know. Check `FOI@dss.gov.au` on the DSS FOI page first.
  No sign of it in Gmail or Hotmail as of 10 December.
- [ ] OPEN **Send the Right to Know permission request**: `docs/righttoknow-permission-request.md`, via their
  contact form. Until they say yes, no automated access to righttoknow.org.au. No reply or sent copy
  in Gmail or Hotmail as of 10 December.
- [ ] OPEN **Jericho post prose**: `C:\dev\inthegame-blog\blog\2026-10-07-jobseeker-deaths\index.qmd`
  (`draft: true`). Preview: `quarto preview --no-browser --port 4848 -M draft:false`.

## Queue (ranked)

1. OPEN **Naming pass: one restore.** Pass done and loaded 11 November (`docs/data-model.md`); measures publish
   as machine labels (`docs/DECISIONS.md`). The 510 columns with no measure stay `context needed` by design.
   Dropped "not statistics" tables checked twice (24 by Sonnet: 21 right, 2 borderline, 1 wrong;
   `data/reviews/naming_check/notstats_1114.json`), so ~5% of the 2,137 may hold real numbers: keep the drop.
   Item 8051 restored (`KEEP_TABLES` in `build_facts.py`). Left: re-extract naming item 4752's page (contract
   values in the page text, grid misread; `data/naming/tables.json` has its PDF and page). Done when: done.
2. OPEN **Check-squad seed 15 leads** (`data/reviews/haiku_*_15.md`; Haiku's reading, not verified unless
   marked). Fixed 11 November: identifier columns counted as facts (items 12, 16; 1,785 facts). Left: item 10
   units are the table-level note ("recipients"; "Ave" columns are averages); periods null where the page header gives a date ("As at 26/12/2025",
   items 5 and 8). Scripts: the 4 new ones fixed 11 November (one blocked-host writer, wayback skip by request +
   name, `kept_groups` errors logged, dead `.hv$fail` removed); 15 older ones still open. Catalogue: 52 logs with 0 requests, 239 raw dates not parsed.
   Done when: each is verified against the page or code and fixed or struck.
   Seeds 17 and 18 and the Sonnet naming pilot: `docs/backlog/journal-2026-11.md`. Text-layer measures are
   leads, not labels; they publish as unchecked machine labels (`docs/DECISIONS.md`) and the public explorer
   shows verified vision tables only.
3. OPEN **Act on the 10 December extraction review** (`docs/reviews/2026-12-10-extraction-review.md`).
   Reviewed and check squad seed 19 run; fixed that day: `checks_run` on every public table, honest notice,
   row-counter columns, publisher. Open, in order: (a) the web page still says "100% OCR + arithmetic checked" and badges every row Verified:
   see item 16 (`verified_datasets` now means the 5,140 checked ones);
   (b) OCR check is not positional and is the only check on about 2,844 datasets; (c) repair prompt shows the
   failing sum; (d) save raw model responses; (e) placeholder-header tables; (f) DONE 10 December: harvester floors and cross-checks (ANAO, OAIC);
   (g) hand-typed featured numbers. Done when: each is fixed or dropped with a reason in `docs/DECISIONS.md`.
4. OPEN **Small data fixes**:
   WGEA registry URL points at its IPS page
   (62 "documents" are mostly annual reports): point it at the disclosure-log section; open from squad run 12:
   545 requests with no document row (10 December; 601 at squad run 12), 18/19-045 p35 column shift.
5. OPEN **DSS wayback leftovers** (detail in the journal): blind re-read for flags, rounding tol on wave-1
   tables, `10/11-015 doc7 p13` copy of doc5 p11, `10/11-015 doc4 p10`, `10/11-041 document5`,
   `12_13-044 Document_2008 p41` and `p35`, `12_13-007 doc_72 p17`.
6. OPEN **Internet Archive for other agencies**: `data/wayback/sizing.csv` (11,108 foi-named PDFs; ANAO, DFAT,
   OAIC, IP Australia, AGD lead). Retry the 27 failed queries with `Rscript R/wayback.R size`; large domains
   need CDX paging.
7. OPEN **Speed**: `table_captions.py` took 50 minutes on one process; give it the `--workers` pool from
   `extract_tables.py` before the next run.
8. OPEN **Jericho follow-ups**: interactive SVG flow chart (current one is a mermaid placeholder); Newstart
   totals for 2007-2012 to turn FOI 19/20-073 partial-capacity counts into shares.
9. OPEN **Chart-reading pass**: NDIS survey charts (FOI 2021-064), 1800RESPECT stats (16/17-082), up to 274
   wayback chart pages (kind "chart" in `scanned_wayback/triage.json`).
10. OPEN **Research-table sweep** (deferred by Pete 8 October): D520, 2 `out_of_scope` maybes, 5 tables in
    `scanned_wayback/skipped/*.csv`. ~0.6M Sonnet tokens.
11. OPEN **First PR to `main`**: no `main` branch yet, and `dev` is the default branch of a public repo
    whose data is already live. Second review done 11 December (screen, publisher, harvesters; findings fixed
    the same day, fix commit not re-reviewed). Done when: `main` exists via a reviewed PR.
12. OPEN **ANAO audits refresh: run from the laptop.** anao.gov.au does not answer GitHub's runners: three
    manual runs on 10 December timed out on the first request, the last on `04c20cd` with the project
    User-Agent and 3 s delay (run 48498059062), while the laptop gets HTTP 200. The workflow is switched off
    (`gh workflow enable anao_audits.yml` turns it back on). Never work around the block. To refresh:
    `python -P scripts/fetch_anao_audits.py --pages 5` then `python3 -P scripts/publish_public_r2.py --no-csvs`.
    Use `--pages 5` every time: the script overwrites the file with only the pages fetched. Feed last
    refreshed 9 December (50 audits). Done when: Pete decides between a laptop scheduled task and leaving
    it manual.
13. OPEN **Tests do not run anywhere on push.** Both workflows are scheduled only. Three test files need
    `pydantic`, `pdfplumber` and `bs4`, which no single local Python has. Done when: a push workflow runs
    `pytest tests` with the needed packages and is green.
14. OPEN **Personal information: second name scan run 11 December, awaiting Pete's call on what to withhold.**
    `scripts/pii_name_scan.py` (first-name list, name shapes, name-like column headers) read all 11,458
    published files: 2,079 candidate values classed by Sonnet (one pass, not re-checked): 35 likely private,
    112 unclear, the rest officials, public figures, organisations or not names. Recall on the first scan's
    hits with the honorific removed: 477 of 514 where two or more name words are on the page. It cannot see
    one-word names or names made only of ordinary words. Row-level answers: `data/pii/names_classes/`.
    Also 11 December: review of the screen found and fixed missed mobile forms, missed email providers (one
    address in 4 table titles is public until the next export), and a failed export leaving unscreened
    files that the publisher would upload (`.export_unfinished` marker now blocks it).
    Done when: Pete's choice is applied, exported and uploaded, and `data/pii/REMOVED-*.md` records it.
15. OPEN **Published names still say "verified" for everything** (10 December): the file
    `verified_facts.parquet` and the total `verified_facts` (221,314) include facts from the 583 unchecked
    datasets and 75 quality-gated tables. Renaming breaks the blog page. Done when: agreed with the ITG
    session and renamed, or a `checked` flag is added per fact.
16. OPEN **Blog FOI wording is merged to inthegame-blog `dev` (PR 1556, `ccb18ed`) but not deployed.** The
    live page still says "100% OCR + arithmetic checked" until Pete promotes `dev`. Done when: the live page
    shows the new text; check then that OAIC and Royal Australian Mint (0 verified) still appear.

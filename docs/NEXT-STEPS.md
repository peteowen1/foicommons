# NEXT-STEPS

Living queue for foicommons. Read this first. Last updated 14 December 2026. History: `docs/backlog/journal-2026-10.md`
(7-9 October sessions), `docs/backlog/journal-2026-11.md` (check-squad and naming detail). Decisions and things deliberately not done: `docs/DECISIONS.md`.

## Where it stands

- **Phase 1 archive: done.** All-agency run finished 8 October 20:43 (170/170 logs; NDIS 403 recorded).
  Survey: 19,310 files, 14,312 unique documents (count from `documents`, never raw folders; `docs/data-model.md`).
- **Phase 2 extraction.** Counted 10 December from `catalogue.duckdb`: 141,323 tables (134,177 pdfplumber;
  7,146 vision, 5,940 of them check-passed), `facts` 1,327,593 (after row-counter columns were dropped). The 8-10 December
  run used Gemini triage and vision over the scanned archive (commits `856cb41` to `b5d1022`).
  Rebuild: `python -P scripts/build_catalogue.py` then `python -P scripts/build_facts.py`.
- **Phase 3 publish: live.** `scripts/export_public_data.py` (verified tables only, personal-information
  screen) then `scripts/publish_public_r2.py`; 5,724 datasets and 221,336 facts (215,791 from a table where a check ran, `checked` column; 6,674 from a column with no real name, `unnamed_column` column) on
  data.inthegame.blog/foicommons (10 December). The repo is public.
- **Backup: local only.** `data/backup/foicommons_extract_2026-12-10.tar.gz` (extract + catalogue). The
  GitHub release `extract-backup` is an empty draft: its archives were publicly downloadable once the repo
  went public, so they were deleted on 10 December (Pete) and saved to `data/backup/`. Do not upload an
  archive to a release on this repo (`docs/rights.md`).
- **Analysis**: `analyses/jobseeker-deaths/` (`rebuild.py`, 20 asserted figures).
- **Tests**: `.github/workflows/tests.yml` runs `pytest tests` on every push and pull request (186 pass,
  14 December; `Rscript tests/r/test_helpers.R` checks the fetch rules offline and is not in CI).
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
   DONE 11 December: live page reworded (inthegame-blog PR 1558);
   (b) DONE 12 December: OCR check measured (a one-digit change passes 15.0%, 12,373 of 82,521; swaps always) and an `OCR position` check added to `checks_run` for the 3,254 tables that pass it, never failing a table (`docs/DECISIONS.md`); one wrong table found by eye and withheld (`known_error`, 8 facts); left: lone-digit cells are untested, and a fresh `vision_tools.py verify` differs from the stored report on 51 tables' text-layer result (copy at `data/extract/vision/verify_report.fresh_rerun_2026-12-12.csv`): the 2 that turn from flag to pass were checked by eye, one published (the header gate held it for `col_2024`-style column names; fixed 12 December, 2 of the 76 set-aside tables released, `docs/DECISIONS.md`) and one held with `withheld` in its meta (`docs/DECISIONS.md`); the other 49 keep their status and only the stored wording differs, so the next full `verify` will rewrite them; (c) DONE 12 December for new runs: the repair read is told only that a check flagged the page (640 published tables, 20,166 facts, passed after the old kind of repair; 623 of them also passed a digit check against OCR or the text layer, 17 tables with 290 facts did not, and those 17 were checked by eye against their pages on 12 December: no wrong digit); (d) DONE 11 December for new runs: every model reply and API error is saved gzipped under `data/extract/vision/raw_responses/` before parsing (tested with a fake client, not a paid call; past replies cannot be recovered). The 258 pages the API refused now carry `model_refused`, not redacted (208 of them sit in 68 documents that have transcribed tables; `--retry-refused` sends them again, which costs money and is Pete's call); (e) DONE 11 December: no ID columns found among unnamed columns; their 6,674 facts are flagged `unnamed_column`; (f) DONE 10 December: harvester floors and cross-checks (ANAO, OAIC);
   (g) DONE 11 December: the export checks all 11 typed featured numbers against their rows and fails if one is wrong. Done when: each is fixed or dropped with a reason in `docs/DECISIONS.md`.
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
   `extract_tables.py` before the next run. `build_catalogue.py` takes about 24 minutes and uses under 3
   minutes of processor time (14 December): it opens about 140,000 small table files one by one. Keep each
   table's column summary keyed on the file's size and time so an unchanged file is not reopened. Done when:
   a rebuild after a one-table change takes under 5 minutes and gives the same catalogue.
8. OPEN **Jericho follow-ups**: interactive SVG flow chart (current one is a mermaid placeholder); Newstart
   totals for 2007-2012 to turn FOI 19/20-073 partial-capacity counts into shares.
9. OPEN **Chart-reading pass**: NDIS survey charts (FOI 2021-064), 1800RESPECT stats (16/17-082), up to 274
   wayback chart pages (kind "chart" in `scanned_wayback/triage.json`).
10. OPEN **Research-table sweep** (deferred by Pete 8 October): D520, 2 `out_of_scope` maybes, 5 tables in
    `scanned_wayback/skipped/*.csv`. ~0.6M Sonnet tokens.
11. OPEN **First PR to `main`**: no `main` branch yet, and `dev` is the default branch of a public repo
    whose data is already live. Second review done 11 December (screen, publisher, harvesters; findings fixed
    the same day, fix commit not re-reviewed). Whole-repo review 13 December
    (`docs/reviews/2026-12-13-pre-main-review.md`): 10 findings, 9 fixed 14 December and 1 settled by
    changing the rule; 2,638 published facts got a corrected or removed period. The three late fixes
    were reviewed 14 December: 0 important findings, 3 nits (a `year_range` value is dropped rather than
    kept as a label; the item-year rule would skip a column named like `financial_year_range`; no
    end-to-end test of the new period wiring). `main` created at the first commit and
    [PR 1](https://github.com/peteowen1/foicommons/pull/1) merged 14 December (merge commit
    `18185c3`, tests passed on `main`, `dev` kept as the default branch). Nit 1 fixed 17 December
    (`aa13da4`: the value stays in `other_dims`; 509 facts in 12 of 7,146 vision tables gain the label at
    the next rebuild, which has not been run). Left: the `financial_year_range` rule and a fuller
    end-to-end test. Done when: each is fixed or dropped.
12. OPEN **ANAO audits refresh: run from the laptop.** anao.gov.au does not answer GitHub's runners: three
    manual runs on 10 December timed out on the first request, the last on `04c20cd` with the project
    User-Agent and 3 s delay (run 48498059062), while the laptop gets HTTP 200. The workflow is switched off
    (`gh workflow enable anao_audits.yml` turns it back on). Never work around the block. To refresh:
    `python -P scripts/fetch_anao_audits.py --pages 5` then `python3 -P scripts/publish_public_r2.py --no-csvs`.
    Use `--pages 5` every time: the script overwrites the file with only the pages fetched. Feed last
    refreshed 9 December (50 audits). Done when: Pete decides between a laptop scheduled task and leaving
    it manual.
13. OPEN **Personal information: what the two name scans cannot see.** Second scan done 11 December
    (`scripts/pii_name_scan.py` then `scripts/pii_name_batches.py`; 4,058 values classed, 67 withheld and
    uploaded; record in `data/pii/REMOVED-2026-12-11.md`, decision in `docs/DECISIONS.md`). Still unseen:
    one-word names, a first name and surname in separate columns, SURNAME/GIVEN ticket strings, names made
    only of ordinary words. Both classing passes were single Sonnet passes, not re-checked. Rerun the scan
    after any export that adds tables: rerun 13 December after the 12 December exports (4,283 candidate values, 0 not
    already classed, 0 withheld values back in the public files, 0 candidates in the 2 newly listed tables). Done when: a different method (a tagger over the source page text,
    or a hand sample of 200 published titles) has been run once and its misses counted.
14. OPEN **Scanned-page triage: benchmark not rerun on the new model.** `5ec763f` (16 December) switched
    `scripts/triage_decisions_archive.py` and `scripts/benchmark_decisions_triage.py` from
    `gemini-decision-1` to `gemini-decision-2`. The figures in the archive script's docstring (0.9991
    ROC-AUC, 0 of 80 positives missed, 4 of 80 false alarms, n = 160 pages) were measured on
    `gemini-decision-1`; no rerun on the new model was found (only the diff was read). Both scripts make
    paid model calls, so running them is Pete's call. Done when: the benchmark has been rerun on
    `gemini-decision-2` and the docstring carries its figures, or the switch is reverted.

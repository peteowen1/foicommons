Status as at 2026-12-10: live. Section D lists what was fixed the same day; everything else is open.

# Review of the 8-10 December extraction code (10 December 2026)

Two Sonnet reviewers (read-only) plus the Haiku check squad, seed 19. Scope: commits `323818c..ee27daa`,
which reached `dev` unreviewed. Lines marked [confirmed] were re-checked by the main session against the
code or data; the rest are single-reviewer findings.

## A. What "verified" requires (`scripts/vision_tools.py`, `scripts/transcribe_vision.py`)

Checks that ran on the 5,940 check-passed vision tables (more checks is better) [confirmed]:

| Checks that ran | Tables |
|---|---|
| OCR only | 3,471 |
| OCR + column totals | 1,022 |
| Text layer + OCR | 652 |
| OCR + row sums | 443 |
| OCR + row sums + column totals | 149 |
| Text layer + OCR + column totals | 118 |
| Other combinations | 85 |
| Any arithmetic check | 1,813 |
| No arithmetic check | 4,127 |
| Two reads compared (`ab_agree`) | 0 |

Source: `data/extract/vision/verify_report.csv`, rows with `status == "pass"`, counting check columns that
are non-blank and do not start with `n/a`.

1. A table passes when every check that ran passed (`vision_tools.py:466`) [confirmed]. One weak check is enough.
2. The OCR check passes on zero tested cells (`vision_tools.py:401-414`, filter at `:338-345`) [confirmed in
   code and on one prose-only table]. Reviewer count: 701 passed tables with 0 numeric cells tested, 588 of
   them with no other check; 1,018 more with 1 to 4 cells tested.
3. The OCR check is not positional: a cell passes if its digits appear anywhere on the page
   (`vision_tools.py:310-346`). Sole check on 3,471 tables.
   MEASURED 12 December (`python3 -P scripts/ocr_position_report.py --sample-fails 25`): on the 2,963
   public tables whose only check is OCR, a one-digit change to a cell still passes 15.0% of the time
   (12,373 of 82,521); a swap of two cells passes every time; 16,213 of 102,655 numeric cells (15.8%) are
   lone digits the check never tests. Under the position rule 0.8% of the digit changes pass (701), 1.3% of
   swaps with the cell above (792 of 59,653) and 0.5% of swaps with the next number in the row (269 of
   50,268). The 3,471 here was not reproduced: the count on 12 December is 2,963.
   FIXED 12 December, as an addition only: `ocr_position` in `vision_tools.py` asks that each row's numbers
   sit on one printed line in column order. Tables that pass gain `OCR position` in `checks_run` (3,254
   tables). Tables that do not are left as they were, because the rule also fails about 10% of upright
   tables the sums check confirms (125 of 1,248). Lone digits are still untested by either rule.
   CHECKED 12 December: 14 rows failing a looser first version of the rule were compared by eye with their pages. 12 correct, 1 a
   merged cell copied down each row (faithful), 1 wrong (table `66a09bbc26b0`, now withheld).
4. The repair call is given the failing sums in its prompt (`transcribe_vision.py:664-671`) [confirmed],
   replaces the first read and deletes it (`:685-692`). Reviewer count: 640 passed tables carry the repair model.
   FIXED 12 December for new runs: the repair prompt is a fixed text with no failing cell or sum (`REPAIR_HINT`).
   Count confirmed: 640 published tables, 20,166 facts; 17 of those tables (290 facts) have no OCR or text-layer check.
   CHECKED 12 December: those 17 tables were compared by eye with their PDF pages. 15 tables (278 facts):
   every published cell matches the page. 2 tables (12 facts): every value cell is the word "redacted", so
   there is no number to check; pages not opened. No wrong digit found. Page images and the list:
   `data/review/repaired17/` (local, not in git). One of the 15 prints a row total (6) that its own row
   (2 + 2 + 1) does not add to; the table copies the page correctly.
5. Arithmetic rules, tolerance and skip pattern are chosen by the transcribing model with no cap
   (`transcribe_vision.py:95-100, 222-252`; `vision_tools.py:424-459`). Reviewer counts: 756 passed tables
   with a tolerance above 0, 126 rules above 1, 238 tables with a skip pattern, 105 row-sum rules that tested one row.
6. Raw model responses are not saved before parsing (`transcribe_vision.py:435-441`). 258 checkpoint rows
   are `gemini_recitation_block`, stored as if the page were redacted.
   FIXED 11 December (first half): `call_gemini_extract` saves each reply and each API error before parsing.
   FIXED 11 December (second half): refused pages get the status `model_refused`; the 258 checkpoint rows
   were relabelled (backup beside the checkpoint). 258 pages in 106 documents; 208 pages in 68 documents with tables.
7. Smaller: `to_float` accepts `nan`; a resumed page is sent un-rotated (`:360-372`); 4 tables on disk have
   no checkpoint row; `verify_report.csv` joins by path with no content hash.

Not shown: that any published number is wrong. No page image was compared with its CSV by the reviewers.

## B. Harvesters, triage, publisher, workflows

OAIC headline figures (agencies 228; requests 43,456; other 11,347; late 27.4%; refused 24.8%; other refused
37.3%; cost $97.99M; $2,255 per request; 43-year history) are computed correctly from the workbooks, and
requests and cost agree with the separate history workbook. "Refused" is the "Access refused" column only.

1. `fetch_anao_audits.py:129-166` writes whatever it fetched: fewer pages, a run cut short by an error, or
   zero rows, and exits 0. Workflow switched off 10 December.
2. `fetch_oaic_scorecard.py` (`:175-212`) turns a missing column into zeros. None of the available
   cross-checks is asserted.
3. `FEATURED_SPECS` (`export_public_data.py:67-140`) headline numbers are typed literals matched to a table
   by title substring. DCCEEW figures and the two fact counts match the data; Finance and DVA figures not checked.
4. Politeness: `fetch_oaic_scorecard.py:30` wrong User-Agent, `:396-398` no delay between three downloads,
   no `docs/sources.md` entry for data.gov.au. ANAO terms of use not read.
5. `publish_public_r2.py`: index files can go live before the files they point to; the upload record is
   keyed by file name only, so a deleted object looks unchanged until `--force`.
6. Triage: a "no table" decision is final (`triage_decisions_archive.py:381-403`); the benchmark behind it
   was 80 positive pages with 0 misses. Cost cap works ($17.30 spent of $35).
7. Workflows: actions pinned to major tags, pip unpinned, no `permissions:` block.

## C. Check squad, seed 19 (Haiku; leads, not verdicts)

Reports: `data/reviews/haiku_*_19.md` (not in git). 20 check-passed facts compared with the page:
value right 13, wrong 2, could not read the page 5. 40 text-layer facts: value right 39, wrong 1.
Measure labels are mostly vague in both groups. Catalogue: 631 blank titles, 237 unparsed release dates,
52 logs with no requests.

## D. Fixed on 10 December (commit `eac5c72` and the one after it; live on the public site)

Public data before and after (counts; fewer unsupported claims is better):

| Measure | Before | After |
|---|---|---|
| Verified facts published | 223,161 | 221,314 |
| Row-counter facts published as statistics | 1,847 in 100 tables | 0 |
| Datasets stating which checks ran | 0 | 5,723 |
| Datasets with an arithmetic check on every page | not stated | 1,771 |
| Datasets where no check tested anything | not stated | 583 |

Source: `data/public/quality_audit.json` (`datasets_by_checks_run`, `datasets_with_an_arithmetic_check`,
`row_counter_columns_left_out_of_facts`) after `python3 -P scripts/build_facts.py` and
`python3 -P scripts/export_public_data.py`; the before column is the copy in
`data/pii/before_checksrun_2026-12-10/`.

1. Check squad seed 19 found two "verified" facts that were row numbers (Treasury FOI 4416 p2 published
   "score = 4" for item 4; a Sport Integrity log published its line number). `build_facts.py` now leaves out
   a column whose cells each equal the one above plus 1 (4+ rows, not calendar years) and keeps the number
   on the row's other facts as `column=value` in `other_dims`. Diff against the previous build: 6,424 facts
   removed (all in logged columns, `data/catalogue/counter_columns.csv`), 13,964 gained only that text, no
   other change.
2. The public notice no longer says every dataset passed arithmetic checks. Each table and dataset carries
   `checks_run`; a presence check with no numbers to test is not counted (A2, and the same gap in the
   text-layer check, `vision_tools.py:381-392`).
3. `publish_public_r2.py`: saves its record every 200 files, retries a failed upload, uploads index files
   only after every data file is up (B5), and `--force` no longer shrinks the record. The first upload of
   the day failed 230 of 5,729 files; the rerun passed all. Bucket compared with local afterwards by
   checksum: 11,458 of 11,458 equal.
4. ANAO harvester User-Agent and delay (B4, part).

Still open from this work:
- 583 datasets are listed as "verified" with no check that tested anything. Delisting is Pete's call.
- Tables with placeholder headers (`col_a`, `col_2`): ID columns in them still publish as statistics.
  CHECKED 11 December: 6,674 facts in 86 tables; no ID column found; facts now flagged `unnamed_column`.
- FIXED 10 December: the catalogue showed `rows * (cols - 1)` as a dataset's fact count when it had no
  facts. 431 datasets showed 17,770 invented facts; they now show 0. The "verified" totals
  (`verified_datasets`, `explorer_verified_tables`, per-agency counts) now count only the 5,140 checked
  datasets; `listed_datasets` is all 5,723. `web/index.html` knows the "unchecked" tier.
- Of the 583 no-check datasets, 568 are single tables and 371 of those have no facts; the other 197 carry
  4,432 facts. None is on the featured shelf.
- The 230 failed uploads: cause unknown (the FAIL lines were cut off by `tail`). The publisher change was
  pushed without a review; it has offline tests (`tests/test_publish_public_r2.py`) and is in the queued
  second review.
- The blog repeats the old claim: `inthegame-blog/foi/foi-app.js:254` and the 9 December consultancy post,
  `index.qmd:15` (found by the ITG session; not changed).
- A1, A3 to A7 and B1 to B3, B6, B7 are untouched.


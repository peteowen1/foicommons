Status as at 2026-12-10: live. Findings open; nothing here is fixed yet unless a line says so.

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
4. The repair call is given the failing sums in its prompt (`transcribe_vision.py:664-671`) [confirmed],
   replaces the first read and deletes it (`:685-692`). Reviewer count: 640 passed tables carry the repair model.
5. Arithmetic rules, tolerance and skip pattern are chosen by the transcribing model with no cap
   (`transcribe_vision.py:95-100, 222-252`; `vision_tools.py:424-459`). Reviewer counts: 756 passed tables
   with a tolerance above 0, 126 rules above 1, 238 tables with a skip pattern, 105 row-sum rules that tested one row.
6. Raw model responses are not saved before parsing (`transcribe_vision.py:435-441`). 258 checkpoint rows
   are `gemini_recitation_block`, stored as if the page were redacted.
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

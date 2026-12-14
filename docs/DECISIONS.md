# DECISIONS

Decisions for foicommons, newest first. Queue: `docs/NEXT-STEPS.md`.

## November 2026

- **Text-layer measures publish as machine labels** (11 November). Text-layer digits check out (seeds 17-18: 96 of 100 confirmed, none wrong), but their measure names do not: seed 18 found 2 of 20 right for column-name measures and 2 of 20 for Haiku's guesses; a blind Opus judgement of 100 tables put Sonnet at 59 right / 7 wrong against Haiku's 42 / 8. Pete chose not to spend ~38M Sonnet tokens on a re-name: every text-layer measure (`labelled`, `inferred`, `captioned`, `context needed`) is published as an unchecked machine label beside its grid and a link to the PDF page. Only vision `checked` facts carry their measure as a checked statement. Revisit if a use needs reliable measures for one agency's tables (re-name those with Sonnet: `naming-pass.js` with `model: sonnet`, ~4.3k tokens per table).

- **Director of National Parks folded into DCCEEW** (Pete, 11 November): it lists DCCEEW's log, which was
  harvested twice. `SHARED_LOGS` in `scripts/build_catalogue.py` counts it once; 855 duplicate requests gone
  (13,175 -> 12,320), documents unchanged at 14,312. A new shared log stops the build until it gets an owner.

## Deliberately not done

- **Right to Know scraping**: house rules ban unapproved automation; paused pending permission
  (`docs/righttoknow-permission-request.md`). Its JSON endpoints also returned Cloudflare challenges.
  4 requests were made before the pause.
- **Republishing full PDFs**: release under FOI gives no licence to republish; see `docs/rights.md`.
- **Tesseract OCR**: not installed; vision transcription with code checks replaced it.
- **Line-detection pre-filter** (`scripts/table_filter.py`): kept 162/170 table pages on DSS batch 1 but only
  ~14/22 on other documents, so not used (8 October).

## October 2026

- **Haiku 5.5 for page triage** (8 October): pilot of 70 known table pages, 69 caught with 1 false positive.
- **Research/regression tables out of scope for now** (Pete, 8 October): later sweep, queued.
- **Facts rules** agreed with Pete on real tables (8 October): `docs/data-model.md`, "facts".
- **Registry drops logs on another agency's host** (8 October, `d203ba5`). ANAO has no log of its own, so its
  `foreign_logs_only` row is correct.
- **`11_12-044__52 p17` Grants Unexpended**: (83,065) as printed (Pete); the total not reconciling is the source.
- **Personal information is screened at export, and retired files are deleted from R2** (Pete, 10 December 2026).
  The id list stays under `data/pii/` and never goes in git or a published file. 612 files the exporter no
  longer produced were deleted from the bucket; values classed UNCLEAR stay published until a second pass
  classes them. Local record: `data/pii/REMOVED-2026-12-10.md`.
- **The public site says which checks ran, not that every table was verified** (Pete, 10 December 2026).
  A table is listed when every automated check that could run on it passed; `checks_run` names them and a
  presence check with no numbers to test does not count. Columns that only number the rows are not
  published as statistics; the number stays on the row as `column=value`. Evidence and counts:
  `docs/reviews/2026-12-10-extraction-review.md`.
- **No data on GitHub releases** (Pete, 10 December 2026). The `extract-backup` archives were publicly
  downloadable once the repo went public; both were deleted and backups are local
  (`data/backup/`, plus a copy in OneDrive Documents).
- **ANAO refresh runs from the laptop** (10 December 2026). anao.gov.au times out for GitHub's runners with
  the project User-Agent and a 3 s delay; the weekly workflow is switched off, not worked around. Pete has
  still to choose between a scheduled task and running it by hand.
- **Datasets no check tested stay public as "unchecked"** (Pete, 10 December 2026). 583 of 5,723; not
  delisted, because 197 of them carry 4,432 facts. `tier` is "unchecked" in the catalogue and
  'vision_unchecked' in `tables.parquet`.
- **OAIC scorecard downloads from data.gov.au continue, as a stated exception to the robots.txt rule**
  (Pete, 10 December 2026). robots.txt there disallows every path but `/data/api/`, and the API lists the
  three workbooks without serving their contents. The exception covers these three CC BY files only,
  four times a year, with the project User-Agent and 3 s between requests. It is not a precedent for any
  other source.
- **Names found without an honorific: withhold the private and the still-unclear** (Pete, 11 December 2026).
  A second scan classed 4,058 candidate values in the published files. The 35 that looked like private
  people in the first round were withheld at once; unclear ones got a second look against the source
  page, and those still private or unclear after it were withheld too. In total 74 values: 37 request
  titles, 36 table titles and 11 cell values replaced by a marker; no rows or tables dropped. Officials,
  public figures and organisations stay. Named athletes count as public figures (Pete, same day), so 7
  of the 74 (5 request titles from the anti-doping agency's log) were restored: 67 stay withheld.
  Counts and method: `data/pii/REMOVED-2026-12-11.md` (local, not
  in git).
- **An export that stops part-way cannot be published** (11 December 2026). The exporter writes
  `data/public/.export_unfinished` until every check has passed and the publisher refuses to upload while
  it exists. Found by the second code review: a mistyped suppression id used to fail the export only after
  the unscreened files were written.
- **A refused document stops a site after 3 in a row, not 1** (Pete, 14 December 2026). The review before the
  first PR to `main` found the harvester (`R/harvest_helpers.R`) at odds with the hard rule "on 403, record it
  and stop that source". Pete kept the code and changed the rule in `CLAUDE.md`: one dead or restricted file
  link is common. A 403 on a page or on robots.txt, any 429, or a challenge page still stops the site at once.
- **The other findings of that review were fixed** (14 December 2026; `docs/reviews/2026-12-13-pre-main-review.md`):
  robots.txt refusals now stop a host, every retry and redirect hop waits and is robots-checked, a short ANAO
  run writes nothing, a span or quarter in a column name gives no period, a received or decision date is never
  a release date, and commas and spaces in a number count only as thousands separators.

- **A year column is a real column name** (Pete, 12 December 2026). The export set a table aside when 40% or
  more of its columns looked like placeholders, and counted `col_2024` as one. Of the 76 tables set aside, 2
  were there only for year names (44 facts); 61 have numbered names like `col_1` (5,659 facts) and stay set
  aside. `col_` or `column_` plus a year from 1900 to 2099 now counts as a name. One of the 2 (`a8200de70399`,
  14 facts) is a company's results slide inside a foreign affairs release; Pete chose to publish it as a
  dataset, against the "leave out third-party tables" line in `docs/rights.md`, so that line is not absolute.

- **Where a number sits on the page is an extra check, never a gate** (Pete, 12 December 2026). The OCR
  check passes a number found anywhere on the page: a one-digit change to a published cell still passed
  15.0% of the time (12,373 of 82,521) and two swapped cells always did. A rule that wants each row's
  numbers on one printed line, each in its own OCR box, in column order, rows running down the page, let
  0.8% of those digit changes through (701 of 82,521). It also fails about 10% of upright tables that the
  sums check confirms (125 of 1,248), and 12 of 14 failing rows looked at by eye were correct (stacked
  cells, wrapped rows, merged cells). So a table that passes gains `OCR position` in `checks_run` (3,254
  tables, 129,342 facts) and a table that does not keeps the label it had. "Leave the check alone" and
  "demote tables that fail" (then 218 tables, 12,390 facts, mostly correct) were the other options. The
  by-eye look and the 218 used a looser first version of the rule; two code reviews tightened it the same day. Measured by `scripts/ocr_position_report.py`.
- **A correct table whose rows cannot be told apart stays unpublished** (Pete, 12 December 2026). A fresh
  run of the checks passed two tables the stored report had flagged; both match their pages by eye. One (a
  police count of incidents by type, 30 facts, table `1b9b1ba3f0ed`) is published in `verified_facts.parquet`;
  the header gate still keeps it off the dataset list because its columns are named `col_2024` and `col_2025`. The other has every row label redacted on
  the page, so its meta file carries `withheld` and `check_table` keeps it flagged. "Publish both" and
  "publish neither" were the other options.
- **A table with a cell known to be wrong is withheld until re-transcribed** (Pete, 12 December 2026). The
  by-eye look found one: table `66a09bbc26b0` publishes a ranking as 11 where the scanned page shows one
  digit. Its meta file carries `known_error`, which makes `check_table` flag it whatever the other checks
  say; its 8 facts left the public data. "Fix the cell by hand" and "leave it" were the other options.
- **The repair read is blind** (Pete, 12 December 2026). When a table's first transcription fails a check,
  the second read is told only that a check flagged the page: no cell, no value, no sum. It used to get the
  failing cells and sums. "Say where, not what" and "leave as is" were the other options. The first read's
  check messages now go in the checkpoint row (`first_read_issues`) and its raw reply is saved.
- **Facts from columns with no real name stay published, flagged** (Pete, 11 December 2026). 6,674 of
  221,314 facts in 86 tables come from a column the extraction could not name (`col_2`, `column_5`, `c3`).
  They keep their place in `verified_facts.parquet` with `unnamed_column` true, and the totals gained
  `unnamed_column_facts`. Dropping them was the other option. The review's worry that ID columns hide
  among them did not hold: the two tables whose values looked like IDs hold dollars and daily counts.
- **`verified_facts.parquet` keeps its name; each fact says whether a check ran** (Pete, 11 December 2026).
  Renaming the file or the `verified_facts` total would break the blog page, so the file gained two
  columns, `checks_run` and `checked` (true when at least one check tested the fact's source table), and
  the totals gained `checked_facts` (215,769 of 221,314; the other 5,545 are in 227 tables no check could
  test). The flag is per source table; a dataset's tier uses the checks common to all its pages, so the
  two counts differ slightly (5,217 facts sit in "unchecked" datasets).

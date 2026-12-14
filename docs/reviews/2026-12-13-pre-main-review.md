# Review before the first PR to `main`

Status as at 14 December 2026: done. 9 findings fixed in `6099506` and the commit after it; finding 3 settled by
changing the written rule (`docs/DECISIONS.md`). Outcome at the end of this file. Queue: `docs/NEXT-STEPS.md` item 11.

`dev` at `367569d` (79 tracked files, 124 commits, no `main` branch). Three Sonnet reviewers read the code
that no earlier review covered. Each finding below was then checked against the lines it names, and
counted against real data where a count was possible. Earlier reviews: `2026-12-10-extraction-review.md`
and the 11 December second review of the screen, publisher and harvesters.

## Mechanical checks

Counts of hits in tracked files and in the whole git history. 0 is good.

| Check | Tracked files | Git history |
|---|---|---|
| Secret-shaped strings (keys, tokens, passwords) | 0 | 0 |
| The 67 name values withheld on 11 December | 0 | 0 |
| The 114 entries of the suppression list | 0 | 0 |

How: a pattern search over every file in `git ls-files` and over `git log -p --all`, read against
`data/pii/suppressions.json` and `data/pii/names_withheld_all_2026-12-11.json`. Not saved as a script.

Tracked files hold 29 email addresses in 4 files: 26 invented ones in `tests/test_pii_screen.py` and the
DSS FOI mailbox 3 times. Every commit carries the owner's personal address as author; that is already
public and only a history rewrite would change it. `tests.yml` runs on every pull request.

## Findings

Live means the public site or a running job is affected today.

### Personal-information tools

1. **`apply` can leave a second header cell unsuppressed.** `scripts/pii_name_batches.py`, `cmd_apply`
   (lines 128 to 148). All header hits in one CSV collapse to one entry, and only the first header cell that
   holds any chosen value gets a key. A body cell under a repeated header name is keyed from the wrong
   column (`hdr.index(col)`). Nothing warns. Not live: the 13 December rescan found 0 of the 67 withheld
   values in the public files. Fix: key each chosen value on its own, and make `apply` fail if a chosen
   value is still present after the keys are added.

### Web fetching (none live: no crawl is running and the ANAO workflow is switched off)

2. **A block on `robots.txt` reads as "allow everything".** `R/helpers.R` lines 28 to 35: any status other
   than 200, or an error, gives empty rules, with no block recorded. Fix: on 403 or 429 record the block and
   stop the host.
3. **A 403 on a document stops the host only on the third in a row.** `R/harvest_helpers.R` lines 64 to 71.
   `docs/sources.md` describes this as deliberate; it contradicts the hard rule in `CLAUDE.md`. Fix: block
   on the first, or change the written rule. Owner's call.
4. **`fc_get` retries a 5xx without the per-host wait.** `R/helpers.R` line 97 (`req_retry` inside one
   `req_perform`). The retry wait is httr2's own, not the 3 or 10 seconds. Not confirmed: httr2's default
   wait. Fix: retry through the throttled loop as `hv_get` does.
5. **`fc_get` follows redirects to another host unchecked.** `R/helpers.R` lines 96 to 98. The second host
   gets no robots check and no wait. Callers: `scrape_dss.R`, `scrape_servicesaustralia.R`, `wayback.R`.
   Fix: route `fc_get` through `hv_get`.
6. **The ANAO refresh on GitHub can overwrite the public file with a short list.**
   `scripts/fetch_anao_audits.py` lines 138 to 158: an empty page after the first ends the loop quietly, and
   the only shrink guard compares with a local file the GitHub runner never has. Fix: fail when fewer pages
   were read than asked for.

### Catalogue and facts builders

How often each one shows up in real data. Lower is better.

| # | Finding | Affected | Out of |
|---|---|---|---|
| 7 | Period read from a column name that is a range or a quarter | 1,388 facts in 77 tables | 221,336 published facts |
| 8 | Release date read from a received or application date field | 94 log rows in 3 logs | 18,791 log rows with parsed fields |
| 9 | A financial-year range in a row label read as one year | not counted | 12,047 facts with a row-label financial year |
| 10 | Digits joined across a stray comma or space ("1,2" read as 12) | 0 facts | 221,336 published facts |

How: rows 7 and 10 are queries over `data/public/verified_facts.parquet` (`period_from` is the column name
and the column matches `_to_`, a `q1` to `q4` token or two years; `value_raw` has a comma or inner space
that is not a thousands separator). Row 8 reads `fields_json` in every `data/manifest_*.csv` with the date
pattern from `FIELD_RULES`. Not saved as scripts.

7. **Live.** `scripts/build_facts.py`, `period_in_name` (lines 116 to 145). `q2_2022` becomes year 2022,
   `2021_2022_estimates` becomes 2021, a date range becomes its first date. The number is right; the period
   beside it is not. Fix: return no period when the name holds more than one period, a "to" or a quarter.
8. **Live.** `scripts/build_catalogue.py`, `FIELD_RULES` and `pick_fields` (lines 85 to 125). The first field
   starting with "date" wins, so "Date of application" beats "Date of release" (52 rows), and "Date
   received" (30) and "Date of FOI decision" (12) are taken as release dates. The same 12 rows lose their
   decision. Fix: prefer release, publication, disclosure and access fields; never take a received,
   application or decision date.
9. **Not counted.** `scripts/build_facts.py`, `fy` (lines 83 to 89) takes the first financial year in the
   cell. "2019-20 to 2021-22" becomes 2019-20. Fix: require the whole cell to be one financial year.
10. **No case today.** `scripts/build_facts.py` line 202 strips every comma and space. Fix: accept commas and
    spaces only as thousands separators; otherwise flag the cell as text.

### Checked and clear

- `withheld` and `known_error` flag a table on every path of `check_table`. The two held tables are
  `vision_flagged` in `tables.parquet` with 0 facts published (checked 13 December).
- The export writes `.export_unfinished` first and the publisher refuses to upload while it exists.
- A missing check result gives "not verified", never a pass. Table ids are stable hashes of the CSV path.
- The User-Agent is the project one everywhere; no email, browser string, proxy or parallel fetching.

### Smaller points (not blocking)

- Both builders exit 0 if `duckdb` cannot be imported, leaving an old database for the export to read.
- `build_facts.py` lines 529 to 542: a clean-table row with no matching raw table is written with an empty
  table id and a hard-coded pass.
- Discovery pages are saved to fixed file names, so a later response overwrites the raw copy of an earlier one.
- `throttle()` keys on the exact host, so `example.gov.au` and `www.example.gov.au` wait separately.

## Outcome, 14 December 2026

One Sonnet reviewer read the fixes and found 2 regressions (a release field that also said "decision" lost
its date; a financial-year row label with a letter or word after it lost its period). Both were fixed. Three
more changes came from comparing the rebuilt export with the copy before it, and no reviewer has read them:
a span row or column no longer takes the table title's period, a "2021-2022" row label is read as a
financial year, and a `year_range` or `model_year` column is not a period.

What changed in the public files, rebuilt export against the copy in `data/review/before_premain_2026-12-14/`.
Counts of facts; the first four rows should be 0 or unchanged.

| | Before | After |
|---|---|---|
| Facts | 221,336 | 221,336 |
| Facts from a table where a check ran | 215,791 | 215,791 |
| Rows changed in `tables.parquet` | | 0 |
| Fact ids gone | | 0 |
| Facts with a period | 113,084 | 112,007 |
| Facts whose period changed (148 tables) | | 2,638 |
| Facts whose value changed | | 2 |
| Requests whose release date changed | | 2 |

How: joins on `fact_id`, `table_id` and `request_id` between the two copies of `verified_facts.parquet`,
`tables.parquet` and `requests.parquet`. Not saved as a script.

The 2,638 period changes, by kind:

| Kind | Facts | Tables |
|---|---|---|
| Span or quarter column: period removed | 1,301 | 98 |
| Row label "2021-2022" now a financial year (583 had the title's month, 252 had none) | 835 | 33 |
| Two years side by side: year corrected to a financial year | 459 | 12 |
| Row label is a span: period removed | 28 | 6 |
| Span column: row label's month used | 15 | 1 |

- Finding 8 was smaller than first counted: 94 log rows matched the pattern, but only 2 requests in one log
  changed their release date, because the other rows already took their date from another field.
- Finding 10: the 2 changed values are one table's cells that begin with a comma (a number cut off on the
  left). They were published as 99.00 and 109.00 and are now marked as text.
- Not done: a quarter column gets no period, where a quarter label ("2022 Q2") would be better.
- Slow step: `build_catalogue.py` took about 24 minutes of the rebuild and used under 3 minutes of processor
  time; it waits on the disk while it opens about 140,000 small table files. `build_facts.py` plus the
  export take 3.5 minutes. `docs/NEXT-STEPS.md` item 7.

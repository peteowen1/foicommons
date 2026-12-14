Status as at 2026-12-10: done. Detail moved out of `docs/NEXT-STEPS.md` word for word on 10 December 2026.

# Journal, November 2026

## Check-squad seeds 17 and 18, and the Sonnet naming pilot (from queue item 2)

   **Seed 17** (11 November, `data/reviews/haiku_*_17.md`; seed 16 checked nothing, sampler fixed): values
   57 of 60 right, 3 unverified, 0 wrong. Fixed: leading "+", trailing "^" and dash runs (1,682 facts gained a
   value, 5,897 became nil). Left: measures vague in 21 of 40 labelled facts and wrong in 3 (26 and 40 are
   rule-based column names, 36 is a naming-pass guess); item 5 and 13 periods (as-at date on a sibling
   tile; day dropped); items 18 and 20 lose wave/age dims; sampler never draws `inferred` facts and does not
   record `named_by`; 2 new script notes (`table_filter.py` docstring `run` mode, `merge_triage.py:51` comment).
   **Seed 18** (first check of `inferred`; Haiku's verdicts, not re-verified): text-layer values 39 of 40
   right. Measures, 20 each: `labelled` 2 right / 13 vague / 5 wrong (column-name rule: "trainee pay" for
   points, "dyna mustang 525i" from other rows' cells); `inferred` 2 / 11 / 7 (5 of the 7 wrong had the answer
   printed on the page). Vision `checked` facts: measures 18 of 20 right. So text-layer measures are leads,
   not labels, whichever route named them: decide with Pete how they are published (queue item 3b).
   **Sonnet pilot** (11 November; bundles 33 70 75 261 289 441 539 770 835 846, same brief; Opus judged one
   column per table blind, `scripts/naming_compare.py`, `data/reviews/naming_compare/`): of 100, Sonnet right 59
   / vague 18 / wrong 7 / not statistics 16; Haiku 42 / 32 / 8 / 18. ~10 of Sonnet's vague have no meaning on
   the page at all. Cost 434k Sonnet tokens per 100 tables, so a full pass is ~38M.

## Scale vision sizing (queue item 3, superseded 8-10 December when the Gemini run went ahead)

3. OPEN **Scale vision: decide with Pete.** Counted 11 November: 6,476 scanned files = 4,355 unique PDFs,
   171,891 pages (166 documents over 200 pages hold 73,103 of them; median 8 pages). At DSS wayback rates
   (triage ~350 Haiku tokens/page; 10% of pages flagged; ~20k Sonnet tokens per transcribed page): triage
   ~60M Haiku tokens, transcription ~17,000 pages ~340M Sonnet tokens. The 10% is DSS-only (unverified for
   other agencies): pilot triage on one agency's 1,000 pages first. Batch API halves the cost but is API
   billing, not session quota.

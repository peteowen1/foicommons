"""Personal-information screen for the public export.

docs/rights.md: "Leave out personal information and third-party tables."
export_public_data.py runs the text it publishes through this module: titles,
captions, units, column headers, table cells, fact text and dataset takeaways.
Ids, agency names, FOI references and document URLs are not screened.

Two layers:

1. Patterns, applied to all of that text: personal webmail addresses and
   Australian mobile numbers are replaced with a marker. Government and
   organisation email addresses are kept.

2. A suppression list, `data/pii/suppressions.json` (under data/, so it is
   NOT in git: the repo is public and the list points at the rows). It holds
   ids only, never the personal detail itself:

     {
       "request_titles": ["<request_id>", ...],   title replaced with a marker
       "table_titles":   ["<table_id>", ...],     title and caption replaced
       "cells":          {"<table_id>": ["<cell_key>", ...]},
                                                  any header, cell or fact text
                                                  of that table holding this
                                                  value has it replaced
                                                  (key = cell_key(value), a hash,
                                                  so the value is not stored)
       "exclude_tables": ["<table_id>", ...]      table left out of every file
     }

   Names and addresses cannot be judged by a pattern, so a person reads the
   candidates (scan script: vault/reviews/agy-review-2026-12-10/scripts/
   foi-classify/build_occ.py) and adds ids here.

The exporter refuses to run when the list is missing or malformed, and fails
at the end when a listed id or cell key matched nothing (a typo protects
nothing). Counts go to quality_audit.json; ids never do. A pattern scan cannot
see a name written without an honorific: passing this screen is not a
clearance.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

EMAIL_MARK = "[email removed]"
MOBILE_MARK = "[mobile removed]"
CELL_MARK = "[removed: personal information]"
TITLE_MARK = "[title withheld: personal information]"

_EMAIL_RE = re.compile(r"(?<![\w.'])[A-Za-z0-9._%+'-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
# the provider name must be the registered domain (gmail.com, bigpond.net.au), so an
# organisation such as live.nsw.gov.au is not treated as webmail
_WEBMAIL_RE = re.compile(
    r"(?:^|\.)(?:(?:gmail|googlemail|hotmail|outlook|live|msn|yahoo|ymail|y7mail|rocketmail|icloud|"
    r"bigpond|optusnet|iinet|internode|westnet|ozemail|protonmail|fastmail|aol|gmx|tpg|telstra|dodo|"
    r"aussiebb|iprimus|netspace|adam|exemail|zoho|mail|mac)"
    r"\.(?:com|net|co|fm)(?:\.[a-z]{2})?|internode\.on\.net|proton\.me|pm\.me|me\.com)$",
    re.I,
)
# Only the groupings people write phone numbers in (04xx xxx xxx, 04xx xx xx xx,
# 04 xxxx xxxx, 04 xx xxx xxx, (04xx) xxx xxx, unspaced, and the +61 forms with or
# without "(0)"). A looser "any separators" rule turned the date range
# "04.11.2024 05.11.2024" into a mobile; statistics never start 04 or +61.
# A number may follow a label ("Mob-", "Ph.") but not a digit and a separator
# ("1,0412..." is a figure); clean_text() repeats the pass so the second number of
# a pair ("0412 345 678/0498 765 432") goes once the first has become a marker.
_S = r"[ .\-   ]"
_MOBILE_RE = re.compile(
    rf"(?<![\w+])(?<!\d[.,/\-])(?:\+61{_S}?(?:\(0\){_S}?)?|0)4"
    rf"(?:\d{{2}}{_S}?\d{{3}}{_S}?\d{{3}}|\d{{2}}{_S}\d{{2}}{_S}\d{{2}}{_S}\d{{2}}|{_S}?\d{{4}}{_S}?\d{{4}}"
    rf"|{_S}\d{{2}}{_S}\d{{3}}{_S}\d{{3}})(?!\w)"
    rf"|(?<![\w+])(?<!\d[.,/\-])61{_S}4\d{{2}}{_S}\d{{3}}{_S}\d{{3}}(?!\w)"
    rf"|\(04\d{{2}}\){_S}?\d{{3}}{_S}?\d{{3}}(?!\w)"
)

_KEYS = ("request_titles", "table_titles", "cells", "exclude_tables")
_ID_RE = re.compile(r"[A-Za-z0-9_\-]+")
_CELL_KEY_RE = re.compile(r"[0-9a-f]{16}")


def cell_key(value: str) -> str:
    """Key for one cell value: sha1 of the lower-cased, whitespace-collapsed text."""
    return hashlib.sha1(" ".join(value.lower().split()).encode("utf-8")).hexdigest()[:16]


class SuppressionListMissing(RuntimeError):
    pass


class SuppressionListUnmatched(RuntimeError):
    pass


def _id_list(name: str, value: Any, pattern: re.Pattern[str] = _ID_RE) -> set[str]:
    if value is None:
        return set()
    if not isinstance(value, list) or not all(isinstance(i, str) for i in value):
        raise ValueError(f"suppression list: {name} must be a list of strings")
    bad = [i for i in value if not pattern.fullmatch(i)]
    if bad:
        raise ValueError(f"suppression list: {name} has {len(bad)} entries that are not plain ids or keys")
    return set(value)


class PiiScreen:
    def __init__(self, suppressions: dict[str, Any]):
        if not isinstance(suppressions, dict):
            raise ValueError("suppression list must be a JSON object")
        unknown = set(suppressions) - set(_KEYS) - {"_comment"}
        if unknown:
            raise ValueError(f"unknown keys in suppression list: {sorted(unknown)}")
        self.request_titles = _id_list("request_titles", suppressions.get("request_titles"))
        self.table_titles = _id_list("table_titles", suppressions.get("table_titles"))
        self.exclude_tables = _id_list("exclude_tables", suppressions.get("exclude_tables"))
        cells = suppressions.get("cells") or {}
        if not isinstance(cells, dict):
            raise ValueError("suppression list: cells must be an object of table_id -> list of cell keys")
        _id_list("cells (table ids)", list(cells))
        self.cells = {k: _id_list(f"cells[{k}]", v, _CELL_KEY_RE) for k, v in cells.items()}
        # text of the listed cells, found at run time by resolve_cells(); never written out
        self._cell_res: dict[str, list[re.Pattern[str]]] = {}
        self.counts: Counter[str] = Counter()
        # what on the list matched something, so a stale or mistyped entry is caught
        self._matched: set[tuple[str, str]] = set()

    @classmethod
    def load(cls, path: Path) -> "PiiScreen":
        if not path.exists():
            raise SuppressionListMissing(
                f"{path} not found. The public export will not run without the "
                "personal-information suppression list (see scripts/pii_screen.py). "
                "To publish with patterns only, create it containing {}."
            )
        return cls(json.loads(path.read_text(encoding="utf-8")))

    # -- layer 1: patterns ---------------------------------------------------
    def clean_text(self, value: Any) -> Any:
        """Replace personal webmail addresses and mobile numbers. Non-strings pass through."""
        if not isinstance(value, str) or not value:
            return value

        def _email(m: re.Match[str]) -> str:
            if _WEBMAIL_RE.search(m.group(1).rstrip(".")):
                self.counts["email_removed"] += 1
                return EMAIL_MARK
            return m.group(0)

        out = value
        if "@" in out:
            out = _EMAIL_RE.sub(_email, out)
        if "4" in out:
            while True:  # again: a marker in front frees the second number of a pair
                out, n = _MOBILE_RE.subn(MOBILE_MARK, out)
                if not n:
                    break
                self.counts["mobile_removed"] += n
        return out

    # -- layer 2: suppression list -------------------------------------------
    def request_title(self, request_id: str | None, title: Any) -> Any:
        if request_id in self.request_titles:
            self.counts["request_title_withheld"] += 1
            self._matched.add(("request_titles", request_id))
            return TITLE_MARK
        return self.clean_text(title)

    def table_title(self, table_id: str | None, text: Any) -> Any:
        """For a table's title and caption."""
        if table_id in self.table_titles:
            self._matched.add(("table_titles", table_id))
            if isinstance(text, str) and text:
                self.counts["table_title_withheld"] += 1
                return TITLE_MARK
            return text
        return self.clean_text(text)

    def is_excluded(self, table_id: str | None) -> bool:
        if table_id in self.exclude_tables:
            self._matched.add(("exclude_tables", table_id))
            return True
        return False

    def is_listed_table(self, table_id: str | None) -> bool:
        """True when the table has a withheld title or listed cells."""
        return table_id in self.table_titles or table_id in self.cells

    def resolve_cells(self, table_id: str, cols: list[str], rows: list[list[str]]) -> None:
        """Find the text of this table's listed cells in its source header and rows. Call
        before anything derived from the table (its fact rows) is screened: a fact can carry
        the cell inside a longer string, where a whole-cell key cannot match."""
        keys = self.cells.get(table_id)
        if not keys:
            return
        pats = []
        for v in [*cols, *(c for row in rows for c in row)]:
            if isinstance(v, str) and v.strip() and cell_key(v) in keys:
                self._matched.add(("cells", f"{table_id}:{cell_key(v)}"))
                # same text in any case and with any run of whitespace
                # and with any punctuation or underscore between its words: build_facts
                # turns a header "Smith, J." into the measure "Smith J"
                words = [w for w in re.split(r"[\W_]+", v) if w]
                if words:
                    pats.append(re.compile(r"[\W_]+".join(re.escape(w) for w in words), re.I))
        self._cell_res[table_id] = pats

    def clean_cell(self, table_id: str | None, value: Any) -> Any:
        """One header, body cell or fact text value of a table."""
        if table_id in self.cells and isinstance(value, str) and value:
            k = cell_key(value)
            if k in self.cells[table_id]:
                self.counts["cell_removed"] += 1
                self._matched.add(("cells", f"{table_id}:{k}"))
                return CELL_MARK
            for pat in self._cell_res.get(table_id, ()):
                value, n = pat.subn(CELL_MARK, value)
                if n:
                    self.counts["cell_removed_inside_longer_text"] += n
        return self.clean_text(value)

    def clean_rows(self, table_id: str, rows: list[list[str]]) -> list[list[str]]:
        """Screen the header or body of one source table (before stitching)."""
        return [[self.clean_cell(table_id, v) for v in row] for row in rows]

    # -- reporting -----------------------------------------------------------
    def unmatched(self) -> dict[str, list[str]]:
        """Listed ids and cell keys that matched nothing in this export. Holds ids:
        for the console and local files only, never a published file."""
        listed = {("request_titles", i) for i in self.request_titles}
        listed |= {("table_titles", i) for i in self.table_titles}
        listed |= {("exclude_tables", i) for i in self.exclude_tables}
        listed |= {("cells", f"{t}:{k}") for t, ks in self.cells.items() for k in ks}
        out: dict[str, list[str]] = {}
        for group, ident in sorted(listed - self._matched):
            out.setdefault(group, []).append(ident)
        return out

    def require_all_matched(self) -> None:
        missing = self.unmatched()
        if missing:
            raise SuppressionListUnmatched(
                "suppression list entries matched nothing, so they protect nothing "
                f"(typo, stale id, or unreadable source CSV): {missing}"
            )

    def public_report(self) -> dict[str, Any]:
        """Counts only. Safe to publish: no ids."""
        return {
            "list_sizes": {
                "request_titles": len(self.request_titles),
                "table_titles": len(self.table_titles),
                "cells": sum(len(v) for v in self.cells.values()),
                "exclude_tables": len(self.exclude_tables),
            },
            "applied": dict(sorted(self.counts.items())),
            "listed_entries_that_matched_nothing": sum(len(v) for v in self.unmatched().values()),
        }

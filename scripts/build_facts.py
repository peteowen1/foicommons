"""Build data/catalogue/facts.csv: one row per number in the checked (vision) tables, with its breakdowns.

Rules agreed with Pete, 8 October 2026 (docs/data-model.md, "facts"):
  1. a period not in any column is taken from the table title, and marked period_from=title
  2. derived numbers the agency printed (% of total, % change, differences) are kept, marked stat/derived
  3. suppressed or nil cells ("<1%", "<20", "-", "n.p.", "redacted") get a blank value, the printed text in
     value_raw, and a flag; never 0
  4. breakdowns use shared names where a column was tagged (state, electorate, lga, payment_type, ...), the
     table's own column name otherwise (category_type)
  5. modelled or illustrative numbers (worked examples, projections) are kept with kind=modelled
Run after build_catalogue.py:  python -P scripts/build_facts.py
"""
import csv, datetime, os, re, sys
from collections import Counter, defaultdict

csv.field_size_limit(sys.maxsize)
ROOT = "C:/dev/foicommons"
CAT = f"{ROOT}/data/catalogue"

FY = r"(?:19|20)\d\d[-/–_ ]?\d\d(?!\d)"
MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec"
MONTH_NUM = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
ID_COL = re.compile(r"^(.*_)?(code|id|cohort|postcode|abn|item_no|item_number)$")
MODELLED = re.compile(r"projection|projected|hypothetical|illustrative|worked example|example famil|scenario|"
                      r"20\d\d system|modelled|modeled", re.I)
SHARED = {"state", "lga", "electorate", "payment_type", "age_group", "sex", "financial_year", "year", "month"}
GEO = {"state", "lga", "electorate"}
PERIOD = {"financial_year", "year", "month"}


# Cleaned tables (scripts/clean_*.py) that replace their raw page tables in facts.
CLEAN = {"data/extract/clean/foi_lex_55799_student_recipients.csv": {
    "values": ["abstudy_non_living", "abstudy_living", "abstudy_total", "aic", "austudy", "youth_allowance"],
    "derived": ["abstudy_total"], "period": "report_date", "dims": ["sector", "group", "category"],
    "measure": "current and suspended student payment recipients", "unit": "people (rounded to 5)"}}


# FOI LEX 55799 pages whose tables print no date (checked by hand, 11 November 2026). Documents 1-8 are Senate
# Estimates briefs: the snapshot month is the one on the brief's own TRANSFERS table ("Comparing August 2025 to
# August 2024"), and each brief's payment-rate total matches the clean table's total for that month (142,760 v
# 142,765 March; 163,635 August; 165,680 September; 125,675 v 125,670 December). Documents 19, 29, 33, 34 print
# "As at dd/mm/yyyy" in the page header, which the OCR missed or the transcription dropped.
# (pdf part, first page, last page) -> (period, period_type, period_from)
UNDATED_55799 = [
    ("part-1", 1, 4, "2025-03", "month", "brief's transfers table"),
    ("part-1", 5, 7, "2025-08", "month", "brief's transfers table"),
    ("part-1", 8, 11, "2025-09", "month", "brief's transfers table"),
    ("part-1", 12, 15, "2025-12", "month", "brief's transfers table"),
    ("part-1", 16, 19, "2025-03", "month", "brief's transfers table"),
    ("part-1", 20, 23, "2025-08", "month", "brief's transfers table"),
    ("part-1", 24, 27, "2025-09", "month", "brief's transfers table"),
    ("part-1", 28, 31, "2025-12", "month", "brief's transfers table"),
    ("part-1", 77, 77, "2025-06-27", "date", "page header"),
    ("part-2", 28, 28, "2025-11-28", "date", "page header"),
    ("part-2", 48, 50, "2025-12-26", "date", "page header"),
    ("part-2", 51, 53, "2025-09-26", "date", "page header"),
]


def date_55799(facts, tables):
    """Give undated FOI LEX 55799 facts the date their document prints elsewhere (UNDATED_55799)."""
    n = 0
    for f in facts:
        t = tables.get(f["table_id"])
        if f["period"] or not t:
            continue
        m = re.search(r"foi-lex-55799-(part-\d)/p(\d{4})_", t["csv_path"])
        if not m:
            continue
        for part, lo, hi, period, ptype, src in UNDATED_55799:
            if m[1] == part and lo <= int(m[2]) <= hi:
                f["period"], f["period_type"], f["period_from"] = period, ptype, src
                n += 1
    print(f"  FOI LEX 55799: {n} undated facts given their document's date")
    return facts


def rel(p):
    p = (p or "").replace("\\", "/")
    return p.split("foicommons/", 1)[1] if "foicommons/" in p else p


def fy(s):
    """A financial year only when the second part is the following year (2019-20, 2019/20): "2008-12" is a
    four-year span and "2026-06" part of a date (Haiku squad, 8 October 2026)."""
    for m in re.finditer(r"((?:19|20)\d\d)[-/–_ ]?(\d\d)(?!\d)", s):
        if int(m.group(2)) == (int(m.group(1)) + 1) % 100:
            return f"{m.group(1)}-{m.group(2)}"
    return ""


# beside the one financial year in a row label, these words or another year make it a span or a part-year
NOT_ONE_FY = re.compile(r"\b(?:to|ytd|year to date|until|since|q[1-4]|qtr|quarter|half|h[12])\b|(?:19|20)\d\d", re.I)


def row_period_value(v, dim):
    """A row label's period in standard form, or "" for anything that is not one ("Last updated", "Source")."""
    v = v.strip()
    if dim == "financial_year":
        # the whole label must be one year: "2019-20 to 2021-22" and "2019-20 (YTD)" were read as 2019-20
        # (review, 13 December 2026)
        m = re.fullmatch(r"(?:fy\s*)?((?:19|20)\d\d)\s*[-/–]\s*((?:19|20)\d\d)", v, re.I)   # "2021-2022"
        if m:
            return f"{m.group(1)}-{m.group(2)[2:]}" if int(m.group(2)) == int(m.group(1)) + 1 else ""
        years = {fy(x) for x in re.findall(FY, v)} - {""}
        if len(years) != 1 or NOT_ONE_FY.search(re.sub(FY, " ", v)):
            return ""
        return years.pop()
    if dim == "year":
        return v if re.fullmatch(r"(19|20)\d\d", v) else ""
    m = re.fullmatch(rf"(?:\d{{1,2}}[\s/-]+)?({MONTHS})[a-z]*\.?[\s,/-]*((?:19|20)?\d\d)", v, re.I)
    if m:
        y = m.group(2)
        y = y if len(y) == 4 else ("20" if int(y) < 50 else "19") + y
        return f"{y}-{MONTH_NUM[m.group(1).lower()[:3]]:02d}"
    return ""


def real_date(y, m, d):
    """True for a calendar date; 2,589 facts once carried periods like 2024-13-02 (Haiku check, 9 Oct 2026)."""
    try:
        datetime.date(y, m, d)
        return True
    except ValueError:
        return False


def period_in_name(name):
    """(period, period_type, name with the period removed) for a value column like lodged_2019_20 or sept09_1st."""
    n = name.lower()
    p, t, rest = _period_in_name(n)
    # A span, a running total or a quarter is not one period: q2_2022 was read as the year 2022,
    # jan_2019_to_dec_2019 as January 2019 (1,388 published facts; review, 13 December 2026). Leave it blank.
    if p and (SPAN_IN_NAME.search(n) or re.search(r"(?<![a-z0-9])(?:19|20)\d\d(?!\d)", rest)):
        return "", "", n
    return p, t, rest


# "to" joins two periods only beside a number, a month or "date": return_to_work_2019 is one year
SPAN_IN_NAME = re.compile(rf"(?:\d|(?:^|_)(?:{MONTHS})[a-z]*)_to_|_to_(?:\d|(?:{MONTHS})|date|present)|^to_|(?:^|_)up_to(?:_|$)|"
                          r"(?:^|_)(?:ytd|until|since|between|q[1-4]|qtr|quarter)(?:_|$)")


ITEM_YEARS = re.compile(r"(?:^|_)(?:year_range|model_years?|build_years?|years?_(?:built|manufactured))(?:_|$)", re.I)


def unclear_period(text, found):
    """True when a label or column name mentions a year but gave no single period ("2023-24 (YTD)",
    q1_2022, "2015-16 as percentage of 2009-10"). Such a fact gets no period at all: the table title's period
    is not its period (18 facts took a title's 2009-10 on the first run of the span rules, 14 December 2026)."""
    return not found and bool(re.search(r"(?<![a-z0-9])(?:19|20)\d\d(?!\d)", text.lower())) and "system" not in text.lower()


def _period_in_name(n):
    m = re.search(r"(?<!\d)((?:19|20)\d\d)_((?:19|20)\d\d)(?!\d)", n)   # fy_2016_2017: two years side by side
    if m:
        # two years in a row are a financial year, unless a month is named too (jan_2019_2020: unclear)
        if int(m.group(2)) == int(m.group(1)) + 1 and not re.search(rf"(?:^|_)(?:{MONTHS})[a-z]*(?:_|$)", n):
            return f"{m.group(1)}-{m.group(2)[2:]}", "financial_year", n.replace(m.group(0), " ")
        return "", "", n   # growth_2021_2030: a span
    m = re.search(rf"(?<!\d)(\d{{1,2}})_({MONTHS})[a-z]*_((?:19|20)\d\d)(?!\d)", n)   # s03_24_jul_2024_13_02: 24 July 2024 (13:02 is a time)
    if m and real_date(int(m.group(3)), MONTH_NUM[m.group(2)[:3]], int(m.group(1))):
        return f"{m.group(3)}-{MONTH_NUM[m.group(2)[:3]]:02d}-{int(m.group(1)):02d}", "date", n.replace(m.group(0), " ")
    m = re.search(r"(?<!\d)((?:19|20)\d\d)_(\d\d)_(\d\d)(?!\d)", n)   # d_2026_06_22: a full date, not a year
    if m and real_date(int(m.group(1)), int(m.group(2)), int(m.group(3))):
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}", "date", n.replace(m.group(0), " ")
    m = re.search(r"(?<!\d)((?:19|20)\d\d)_(\d\d)(?!\d)", n)
    if m and int(m.group(2)) == (int(m.group(1)) + 1) % 100:
        return f"{m.group(1)}-{m.group(2)}", "financial_year", n.replace(m.group(0), " ")
    m = re.search(rf"\b({MONTHS})[a-z]*_?(\d\d|(?:19|20)\d\d)(?!\d)", n)
    if m:
        raw_y = m.group(2)
        if len(raw_y) == 4:
            y = raw_y
        else:
            yi = int(raw_y)
            # Avoid misparsing day-of-month headers like june_30 / mar_31 as years 2030/2031
            if 30 <= yi <= 69:
                y = ""
            else:
                y = f"{1900 + yi if yi >= 70 else 2000 + yi}"
        if y:
            return f"{y}-{MONTH_NUM[m.group(1)[:3]]:02d}", "month", n.replace(m.group(0), " ")
    m = re.search(r"(?:(?<![a-z0-9])|(?<=\by)|(?<=\bfy))(?<!system_)((?:19|20)\d\d)(?!\d)", n)   # 2010, y2010, fy2010
    if m and not re.search(r"system", n):
        return m.group(1), "year", n.replace(m.group(0), " ")
    return "", "", n


def period_in_title(title):
    # A dd/mm/yyyy date ("as at 16/07/2010") is a DATE period, never a bare year: read as a year it made a
    # 2010-11 budget dated July 2010 into "2010" (Haiku re-check, 8 October 2026). For a count "as at
    # 30/06/2011" the date is the right period; for a budget it at least says "dated", not "the year 2010".
    # A financial year anywhere in the title still wins.
    dates = {(int(d), int(m), int(y) + (2000 if int(y) < 50 else 1900) if len(y) == 2 else int(y))
             for d, m, y in re.findall(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4}|\d{2})\b", title)}
    title = re.sub(r"\b\d{1,2}[/.-]\d{1,2}[/.-](\d{4}|\d{2})\b", " ", title)
    if not re.search(FY, title) and len(dates) == 1:
        d, m, y = dates.pop()
        if 1982 <= y <= 2030 and real_date(y, m, d):
            return f"{y}-{m:02d}-{d:02d}", "date"
    t = title.lower()
    m = re.search(rf"\b({MONTHS})[a-z]*\.?\s+((?:19|20)\d\d)\b", t)
    raw_fys = re.findall(FY, title)
    fys = {fy(x) for x in raw_fys if fy(x)}
    if len(fys) == 1:   # the same year printed twice ("2020-21 ... Annual Report 2020-21") is still one period
        return fys.pop(), "financial_year"
    if m and len(re.findall(rf"\b({MONTHS})[a-z]*\.?\s+(?:19|20)\d\d", t)) == 1:
        return f"{m.group(2)}-{MONTH_NUM[m.group(1)[:3]]:02d}", "month"
    ys = re.findall(r"\b((?:19|20)\d\d)\b", t)
    if len(set(ys)) == 1 and not raw_fys:
        return ys[0], "year"
    return "", ""   # none, or several (a range is the table's span, not one fact's period)


def stat_of(name):
    n = name.lower()
    if re.search(r"pct_change|percent_change|change_pct|pct_chg|growth", n):
        return "pct change", "%", True
    if re.search(r"pct_of_total|share|proportion|_pct$|^pct_|percent|_per_cent|rate_pct", n):
        return "percent", "%", re.search(r"of_total|share", n) is not None
    if re.search(r"(^|_)difference($|_)|(^|_)diff($|_)|variance", n):
        return "difference", "", True
    return "value", "", False


NIL = {"-", "–", "—", "nil", "n/a", "na", "", "..", "—"}


def parse_value(raw):
    """(value or '', flag)"""
    r = raw.strip()
    low = r.lower()
    if low in NIL or re.fullmatch(r"\$?[\s\-–—‐]+", r):   # "$ -", "---", "‐": a printed dash is nil (5,700 facts were "text")
        return "", "nil" if r else "blank"
    if low in ("redacted", "s22", "s47f", "s47g") or low.startswith("redacted"):
        return "", "redacted"
    if low in ("n.p.", "np", "n.p", "not published", "not available", "n.a."):
        return "", "not published"
    if re.match(r"^[<>≤≥]\s*\d", r):
        return "", "below threshold" if r[0] in "<≤" else "above threshold"
    # a leading "+" (a printed change, "+1", "+12.5%") and a trailing "^" footnote mark are not part of the number
    # (Haiku catalogue scan, seed 17: 299 and 1,136 facts were flagged "text")
    v = r.replace("$", "").replace("%", "").rstrip("^ ,")
    v = re.sub(r"(?<!\d) | (?!\d)", "", v)   # spaces beside a sign, bracket or symbol; one between digits stays
    v = re.sub(r"^\+(?=[\d.])", "", v)
    neg = v.startswith("(") and v.endswith(")")
    if neg:
        v = v[1:-1]
    # commas and spaces count only as thousands separators: "1,2" and "12 34" are two numbers, not 12 and 1234
    # (review, 13 December 2026; no published fact had this shape)
    if re.fullmatch(r"-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|-?\d{1,3}(?: \d{3})+(?:\.\d+)?", v):
        v = v.replace(",", "").replace(" ", "")
    if re.fullmatch(r"-?(?:\d+(?:\.\d+)?|\.\d+)", v):
        if v.startswith("."):
            v = "0" + v
        elif v.startswith("-."):
            v = "-0" + v[1:]
        return ("-" + v if neg and not v.startswith("-") else v), ""
    return "", "text"


PAYMENT_COL = re.compile(r"jobseeker|newstart|youth_allowance|austudy|abstudy|\baic\b|^aic|age_pension|\bdsp\b|"
                         r"disability_support|carer_payment|carer_allowance|parenting_payment|ftb|family_tax|"
                         r"rent_assistance|special_benefit|sickness_allowance|widow|partner_allowance|"
                         r"mobility_allowance|newstart|pension|allowance|supplement", re.I)
GENERIC = {"", "measure", "value", "amount", "total", "number", "count", "pct", "percent", "per cent", "rate"}


def measure_from_units(units):
    """The measure when the column name does not carry one: from the table's units ("number of recipients
    (rounded to 5); ..." -> "recipients", "$ million (...)" -> "amount")."""
    if not (units or "").strip():
        return "unknown"   # no units and no measure in the column name: say so rather than guess
    u = re.split(r"[;(]", units or "")[0].strip().lower()
    u = re.sub(r"^(the\s+)?(number|count|no\.?)\s+of\s+", "", u)
    if not u or re.match(r"^\$|^(a)?\$|dollars|^\$?'?000|million|^aud", u):
        return "amount"
    if re.match(r"^(%|per ?cent|percent)", u):
        return "percent"
    return u[:60]


def measure_of(rest):
    words = [w for w in re.split(r"[_\W]+", rest) if w and w not in
             {"no", "num", "number", "count", "pct", "of", "total", "change", "share", "percent", "value", "amount",
              "fy", "y", "yr", "and"}]
    return " ".join(words)


COUNTER_COLUMNS = []   # (table_id, column, rows): row-counter columns left out of the facts, written by main()


def is_row_counter(rows, column):
    """True when a column only numbers the rows: every cell a whole number, each one the cell above plus 1.

    Such a column (#, row_number, item, rank, age-in-a-lookup-table) labels the row; it is not a statistic.
    Two were published as statistics ("score = 4" for item 4 of a list; check squad seed 19, 10 Dec 2026).
    Needs 4 or more rows, and every cell filled. A run of calendar years (2019, 2020, ...) is left alone.
    """
    cells = [(r.get(column) or "").strip() for r in rows]
    if len(cells) < 4 or not all(re.fullmatch(r"\d{1,7}\.?", c) for c in cells):
        return False
    v = [int(c.rstrip(".")) for c in cells]
    if any(b - a != 1 for a, b in zip(v, v[1:])):
        return False
    return not (v[0] >= 1900 and v[-1] <= 2100)


def emit(tid, t, cs, rows):
    """Facts for one table: cs = column descriptions (build_catalogue.describe_column), rows = dicts."""
    out = []
    if not cs:
        return out
    # a label column holds text; a column that is all nil ("-") is an empty VALUE column, not a label
    # an identifier column (cohort 1996, activity_code 59626, abn, sa2_code) names the row even though its cells
    # are digits; ~2,000 facts were such IDs (Haiku check seed 15, 11 Nov 2026)
    label = [c for c in cs if c["dimension"] or (c["type"] == "label" and float(c["filled_share"] or 0) > 0)
             or (ID_COL.search(c["column"].lower()) and not re.search(r"_(of|the)_", c["column"].lower()))]
    value = [c for c in cs if c not in label]
    if not label and value:          # no label column: the first column names the rows
        label, value = [value[0]], value[1:]
    # after the fallback above, so a counter in the first column is used as the row name and nothing else moves;
    # a counter elsewhere is left out of the facts and is not made a label (it would become the row's category).
    # Its value stays on the row's other facts as "column=value" in other_dims: in some tables (age 22..46,
    # year_of_permit_term 1..5) the counter is the only thing that says which row a number belongs to.
    counters = [c for c in value if is_row_counter(rows, c["column"])]
    if counters:
        value = [c for c in value if c not in counters]
        COUNTER_COLUMNS.extend((tid, c["column"], len(rows)) for c in counters)
    # a financial year printed in the units ("$ (2010/11)") beats a bare year in the title ("as at ... 2010")
    up, upt = period_in_title(t["units"])
    tp, tpt = (up, upt) if upt == "financial_year" else period_in_title(t["title"])
    tsrc = "units" if upt == "financial_year" else "title"
    if tpt == "year":
        ctx = (t["title"] + " " + t["units"]).lower()
        if re.search(r"year (ended|ending|to) 30 june", ctx):
            tp, tpt = f"{int(tp) - 1}-{int(tp) % 100:02d}", "financial_year"
    modelled = bool(MODELLED.search(t["title"] + " " + t["units"]))
    unit_default = t["units"].split(";")[0].split("(")[0].strip()[:60]
    for i, row in enumerate(rows, start=2):
        dims = {"geography": "", "geography_type": "", "category": "", "category_type": "", "other_dims": ""}
        row_period, row_ptype, row_unclear = "", "", False
        other = []
        for c in label:
            v = (row.get(c["column"]) or "").strip()
            d = c["dimension"]
            if d in GEO and not dims["geography"]:
                dims["geography"], dims["geography_type"] = v, d
            elif d in PERIOD and ITEM_YEARS.search(c["column"]):
                # year_range, model_year: years that describe the item (a car's build years), not when the number is
                # from. Kept as "column=value" context so two rows that differ only by build years stay distinct.
                if v:
                    other.append(f"{c['column']}={v}")
            elif d in PERIOD and not row_period:
                row_period = row_period_value(v, d)
                row_ptype = d if row_period else ""
                row_unclear = row_unclear or unclear_period(v, row_period)
            elif not dims["category"]:
                # a column the agents called payment / payment_name / payment_type is the shared payment_type
                ct = d if d in SHARED else ("payment_type" if re.fullmatch(r"payment(_name|_type)?", c["column"].lower()) else c["column"])
                dims["category"], dims["category_type"] = v, ct
            elif v:
                other.append(f"{d if d in SHARED else c['column']}={v}")
        other += [f"{c['column']}={(row.get(c['column']) or '').strip()}" for c in counters]
        dims["other_dims"] = "; ".join(other)
        row_label = " ".join((row.get(c["column"]) or "") for c in label).lower()
        for c in value:
            raw = row.get(c["column"]) or ""
            val, flag = parse_value(raw)
            p, pt, rest = period_in_name(c["column"])
            if pt == "year":
                # A bare year column means different things by the table's June wording (Haiku spot-check, 8 Oct 2026):
                # "year ended 30 June 2010" -> 2009-10; "at 30 June 2006" -> the date 2006-06-30. Never guess forward.
                ctx = (t["title"] + " " + t["units"]).lower()
                if re.search(r"year (ended|ending|to) 30 june", ctx):
                    p, pt = f"{int(p) - 1}-{int(p) % 100:02d}", "financial_year"
                elif re.search(r"\bas at 30 june|\bat 30 june", ctx):
                    p, pt = f"{p}-06-30", "date"
            stat, unit, derived = stat_of(c["column"])
            if not unit and val and "%" in raw:
                unit = "%"
            if p:
                period, ptype, pfrom = p, pt, "column name"
            elif row_period:
                period, ptype, pfrom = row_period, row_ptype, "row label"
            elif tp and not row_unclear and not unclear_period(c["column"], p):
                period, ptype, pfrom = tp, tpt, tsrc
            else:
                period, ptype, pfrom = "", "", ""
            if stat == "pct change" and not p and re.findall(FY, t["title"]):
                period, ptype, pfrom = " to ".join(fy(x) for x in re.findall(FY, t["title"])[:2]), "change", "title"
            scen = re.search(r"((?:19|20)\d\d)_?system|system_((?:19|20)\d\d)", c["column"].lower())
            cat, cat_type = dims["category"], dims["category_type"]
            extra = dims["other_dims"]
            measure = "amount" if scen else measure_of(rest)
            if not scen and PAYMENT_COL.search(c["column"]) and cat_type != "payment_type":
                # the column is a payment (austudy, youth_allowance_total): a breakdown, not the measure
                if cat:
                    extra = "; ".join(x for x in (f"{cat_type}={cat}", extra) if x)
                cat, cat_type = c["column"].replace("_", " "), "payment_type"   # "other pension deemed", not the code name
                measure = ""
            if measure in GENERIC or re.fullmatch(r"[\d\s]+|col \d+", measure or ""):
                measure = measure_from_units(t["units"])
            if scen:   # 12/13-037 style: the column is a policy scenario, not a period
                other_s = f"scenario={(scen.group(1) or scen.group(2))} system"
            else:
                other_s = ""
            out.append({
                "fact_id": f"{tid}:{i}:{c['position']}", "table_id": tid, "csv_line": i, "column": c["column"],
                "measure": measure, "stat": stat,
                "derived": "yes" if derived else "",
                "is_total": "yes" if re.search(r"\btotal\b", row_label) or re.search(r"(^|_)total($|_)", c["column"].lower()) else "",
                "period": period, "period_type": ptype, "period_from": pfrom,
                "geography": dims["geography"], "geography_type": dims["geography_type"],
                "category": cat, "category_type": cat_type,
                "other_dims": "; ".join(x for x in (extra, other_s) if x),
                "value": val, "value_raw": raw, "flag": flag, "unit": unit or unit_default,
                "kind": "modelled" if modelled or scen else "reported", "check_status": t["check_status"],
                # how much to trust the MEANING of this number (its digits are a separate question, check_status):
                # checked = vision table with title and units; labelled = text-layer table whose header was found
                # and whose measure is known; context needed = digits right, but what they count is not on record
                "layout": t.get("layout") or "checked",
            })
    return out


NUMCELL = re.compile(r"^\(?-?\$?\d[\d,]*(\.\d+)?%?\)?$")


def row_numeric(row):
    """Share of a row's filled cells that are numbers. Years and financial years ("2009", "2019-20") count as
    text: a row of years is a header, not data."""
    f = [c for c in row if c.strip() and not re.fullmatch(r"(19|20)\d\d([-/–](\d\d|(19|20)\d\d))?", c.strip())]
    return sum(bool(NUMCELL.match(c.replace(" ", ""))) for c in f) / len(f) if f else 0


def snake(s):
    s = re.sub(r"[^a-z0-9]+", "_", s.lower().replace("\n", " ")).strip("_")
    return s[:50] or ""


def pdfplumber_facts():
    """Text-layer tables: keep only real statistical tables (3+ rows, 2+ columns, 30%+ numeric cells), find the
    header (leading mostly-text rows, up to 3, merged per column), then the same rules as vision tables.
    The numbers are characters from the PDF's text layer, not readings, but nothing checks their sums."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from build_catalogue import describe_column
    idx = {rel(r["csv_path"]): r for r in csv.DictReader(open(f"{ROOT}/data/extract/tables_index.csv", encoding="utf-8"))}
    cat = {t["csv_path"]: t for t in csv.DictReader(open(f"{CAT}/tables.csv", encoding="utf-8")) if t["method"] == "pdfplumber"}
    out, kept, no_header = [], 0, 0
    for path, t in cat.items():
        x = idx.get(path)
        if not x or int(x["n_rows"]) < 3 or int(x["n_cols"]) < 2 or float(x["numeric_share"] or 0) < 0.3:
            continue
        with open(f"{ROOT}/{path}", encoding="utf-8", errors="replace") as fh:
            recs = [(n, r) for n, r in enumerate(csv.reader(fh), 1) if any(c.strip() for c in r)]
        grid, rec_no = [r for _, r in recs], [n for n, _ in recs]   # rec_no: the row's record number in the CSV file
        if len(grid) < 2:
            continue
        width = max(len(r) for r in grid)
        grid = [r + [""] * (width - len(r)) for r in grid]
        h = 0
        while h < min(3, len(grid) - 1) and row_numeric(grid[h]) <= 0.3:
            h += 1
        if h == 0:
            no_header += 1
            names = [f"col_{j + 1}" for j in range(width)]
        else:
            # a header row of bare spreadsheet letters (A, B, C ... AA) sits above the real heading in some
            # exported tables; merged in, it made columns "o" and "k" instead of "3 yrs" (Haiku re-check, 8 Oct 2026)
            letters = lambda r: all(re.fullmatch(r"[A-Z]{1,2}", c.strip()) for c in r if c.strip()) and any(c.strip() for c in r)
            hdr = [r for r in range(h) if not letters(grid[r])]
            names = [snake(" ".join(grid[r][j] for r in hdr if grid[r][j].strip())) or f"col_{j + 1}" for j in range(width)]
        seen = Counter()
        for j, n in enumerate(names):   # duplicate header text ("2019", "2019") must stay separate columns
            seen[n] += 1
            if seen[n] > 1:
                names[j] = f"{n}_{seen[n]}"
        data = grid[h:]
        rows = [dict(zip(names, r)) for r in data]
        cs = [{"position": j + 1, "column": n, **describe_column(n, [r[j] for r in data])} for j, n in enumerate(names)]
        cap = t.get("caption", "")
        meta = {"title": cap or (" ".join(grid[0])[:200] if h else ""), "units": "", "check_status": "text layer (no check)",
                "layout": "labelled" if h else "context needed"}
        facts = [f for f in emit(t["table_id"], meta, cs, rows) if f["flag"] != "blank"]   # empty grid cells are not printed values
        for f in facts:
            if f["measure"] == "unknown":
                # a printed "Table N: ..." title says what the table is, though not what each column measures
                f["layout"] = "captioned" if cap else "context needed"
        for f in facts:
            # emit counts the first data row as line 2; map back to the CSV's own record number, which differs when
            # empty rows were dropped above it (6% of text-layer facts pointed at the wrong row; Haiku check, 9 Oct 2026)
            new_line = rec_no[h + int(f["csv_line"]) - 2]
            f["csv_line"] = new_line
            col_pos = f["fact_id"].rsplit(":", 1)[1]
            f["fact_id"] = f"{t['table_id']}:{new_line}:{col_pos}"
        out += facts
        kept += 1
    print(f"  pdfplumber: {kept} tables kept of {len(cat)} ({no_header} with no header row), {len(out)} facts")
    return out


NAMES = f"{ROOT}/data/naming/names.csv"
NO_UNIT = {"", "unknown", "none", "n/a", "code"}
# tables the naming pass called "not statistics" that a check found are statistics: keep their facts
# (Sonnet check of 20 drops, 11 November 2026: eeaf8870a81f holds ESS outcome fees, new against old)
KEEP_TABLES = {"eeaf8870a81f"}


def named_period(s):
    """One period from the naming pass's free text, or ("", ""). Anything that reads as a span or a list is
    refused: period_in_title took "Jan - Mar 2012" for March and "2021-22 and 2022-23 (to 31 March 2023)" for
    March 2023 (11 November 2026). "Year ended 30 June 2020" is the financial year 2019-20. Quarters
    are refused rather than widened to a year."""
    s = s.replace("�", "-").strip()
    m = re.fullmatch(r"(?:for the )?(?:financial )?year end(?:ed|ing) 30 june ((?:19|20)\d\d)", s.lower())
    if m:
        y = int(m.group(1))
        return f"{y - 1}-{y % 100:02d}", "financial_year"
    no_fy = re.sub(FY, " ", s)
    if re.search(r"\b(to|and|since|from|until|between|through|vs|versus|or|by|current|present|ongoing|date|q[1-4])\b|[;,&]|\s[-–]\s|[a-z][-–][a-z]", no_fy, re.I):
        return "", ""
    return period_in_title(s)


def apply_names(facts):
    """Name `context needed` facts from the Haiku naming pass (data/naming/names.csv; scripts/naming_load.py).

    Names read off printed headings make a fact `labelled`; guessed names make it `inferred` (they flip between
    runs, pilot item 35, so never pass them off as printed); a table Haiku judged not statistics (codes, forms,
    registers) loses its unnamed facts; "unknown" stays `context needed`. Every named fact records `named_by`.
    """
    if not os.path.exists(NAMES):
        print(f"  naming pass: {NAMES} missing, no names applied")
        return facts
    names = {(r["table_id"], r["column"]): r for r in csv.DictReader(open(NAMES, encoding="utf-8"))}
    out, n = [], Counter()
    for f in facts:
        f["named_by"] = ""
        r = names.get((f["table_id"], f["column"])) if f["layout"] == "context needed" else None
        if r is None:
            out.append(f)
            continue
        if r["is_statistics"] == "False" and f["table_id"] not in KEEP_TABLES:
            n["dropped, not statistics"] += 1
            continue
        if r["source"] in ("printed", "inferred") and r["measure"]:
            f["measure"] = r["measure"]
            if not f["unit"] and r["units"].strip().lower() not in NO_UNIT:
                f["unit"] = r["units"]
            f["layout"] = "labelled" if r["source"] == "printed" else "inferred"
            if not f["period"]:
                # one period only: a range ("2018-19 to 2022-23") is the table's span, not this fact's period
                p, ptype = named_period(r["period"])
                if p:
                    f["period"], f["period_type"], f["period_from"] = p, ptype, "naming pass"
                    n["period from naming pass"] += 1
            f["named_by"] = f"naming pass ({r['model_id']})"
            n[f["layout"]] += 1
        else:
            n["still context needed"] += 1
        out.append(f)
    print(f"  naming pass: {dict(n)}")
    return out


def main():
    tables = {t["table_id"]: t for t in csv.DictReader(open(f"{CAT}/tables.csv", encoding="utf-8")) if t["method"] == "vision"}
    cols = defaultdict(list)
    for c in csv.DictReader(open(f"{CAT}/columns.csv", encoding="utf-8")):
        if c["table_id"] in tables:
            cols[c["table_id"]].append(c)
    out = []
    # Tables that have a cleaned, identity-checked version: facts come from the clean table, not the raw pages.
    by_csv = {t["csv_path"]: tid for tid, t in tables.items()}
    replaced = set()
    for clean, spec in CLEAN.items():
        with open(f"{ROOT}/{clean}", encoding="utf-8") as fh:
            crows = list(csv.DictReader(fh))
        for i, r in enumerate(crows, start=2):
            src = by_csv.get(rel(r["raw_table"]) + ".csv", "")
            replaced.add(src)
            for col in spec["values"]:
                val, flag = parse_value(r[col])
                p_raw = (r[spec["period"]] or "").strip()
                p_type = "date" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p_raw) else "month"
                out.append({"fact_id": f"clean:{os.path.basename(clean)}:{i}:{col}", "table_id": src, "csv_line": i,
                    "column": col, "measure": spec["measure"], "stat": "value", "derived": "yes" if col in spec.get("derived", ()) else "",
                    "is_total": "yes" if "total" in (r["category"] + col).lower() else "",
                    "period": p_raw if p_type == "date" else p_raw[:7], "period_type": p_type, "period_from": "clean table",
                    "geography": "", "geography_type": "", "category": col, "category_type": "payment_type",
                    "other_dims": "; ".join(f"{k}={r[k]}" for k in spec["dims"] if r[k]),
                    "value": val, "value_raw": r[col], "flag": flag, "unit": spec["unit"], "kind": "reported",
                    "check_status": "pass (clean table identities)", "layout": "checked"})
    for tid, t in tables.items():
        if tid in replaced:
            continue
        with open(f"{ROOT}/{t['csv_path']}", encoding="utf-8", errors="replace") as fh:
            rows = list(csv.DictReader(fh))
        out += emit(tid, t, sorted(cols[tid], key=lambda c: int(c["position"])), rows)
    out = apply_names(date_55799(out, tables) + pdfplumber_facts())
    fields = list(out[0])
    with open(f"{CAT}/facts.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(out)
    with open(f"{CAT}/counter_columns.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["table_id", "column", "rows"])
        w.writerows(sorted(set(COUNTER_COLUMNS)))
    print(f"row-counter columns left out: {len(set(COUNTER_COLUMNS))} columns, "
          f"{sum(n for _, _, n in set(COUNTER_COLUMNS))} cells (data/catalogue/counter_columns.csv)")
    print(f"facts.csv: {len(out)} facts from {len({f['table_id'] for f in out})} tables ({len(tables)} vision tables in the catalogue)")
    print("  value parsed:", sum(bool(f["value"]) for f in out), " flags:", dict(Counter(f["flag"] for f in out if f["flag"])))
    print("  period from:", dict(Counter(f["period_from"] or "none" for f in out)))
    print("  kind:", dict(Counter(f["kind"] for f in out)), " derived:", sum(bool(f["derived"]) for f in out))
    try:
        import duckdb
        con = duckdb.connect(f"{CAT}/catalogue.duckdb")
        con.execute(f"CREATE OR REPLACE TABLE facts AS SELECT * FROM read_csv('{CAT}/facts.csv', all_varchar = true, header = true)")
        con.close()
        print("  loaded into catalogue.duckdb as facts")
    except ImportError:
        pass


if __name__ == "__main__":
    main()

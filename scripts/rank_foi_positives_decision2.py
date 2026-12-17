# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "google-genai>=3.2.0",
#   "pypdfium2",
#   "pillow",
#   "pyarrow",
# ]
# ///
"""Surgical redaction, topic, and time-series ranking of triaged FOI positives via gemini-decision-2.

Reads the triaged positive pages from `data/extract/vision/decisions_triage/triage_decisions.json`,
deduplicates identical pages by SHA-256 while resolving canonical federal agencies, and evaluates
10 calibrated questions in a single `client.decisions.create()` (`v1beta`) forward pass per page
($0 output tokens, $0.10 / 1M input tokens).

Features:
- Append-only disk cache `scores.jsonl` keyed by `sha256|model|schema_version` so no page is ever
  billed twice across reruns or full-archive sweeps.
- Stratified sampling across top federal agencies (`--max-pages 1000 --top-agencies 12 --per-agency-cap 90`)
  or full `--all` mode for the entire deduplicated positive corpus.
- Hard USD budget cap (`--max-cost-usd`), thread-local keep-alive `genai.Client`, bounded concurrency,
  and consecutive-error circuit breaker.
- Exports Snappy-compressed Parquet (`ranked_pilot_1000.parquet` or custom `--parquet-name`) and
  comprehensive JSON summary (`pilot_1000_summary.json`) including Agency Yield & Redaction Scorecard,
  Topic breakdown, Phase 2 waste/savings estimates, and Top 15 Unredacted Multi-Year Data Pages.

Examples:
  # Dry run stratified 1,000-page pilot plan
  uv run scripts/rank_foi_positives_decision2.py --dry-run

  # Live 1,000-page pilot capped at $0.15 USD
  uv run scripts/rank_foi_positives_decision2.py --max-pages 1000 --max-cost-usd 0.15 --workers 12

  # Full deduplicated corpus run later
  uv run scripts/rank_foi_positives_decision2.py --all --max-cost-usd 2.50 --workers 16
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import hashlib
import io
import json
import math
import random
import statistics
import sys
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

csv.field_size_limit(min(sys.maxsize, 50_000_000))

DEFAULT_ROOT = Path(r"C:\dev\foicommons")
DEFAULT_TRIAGE_JSON = (
    DEFAULT_ROOT / "data" / "extract" / "vision" / "decisions_triage" / "triage_decisions.json"
)
DEFAULT_OUT_DIR = DEFAULT_ROOT / "data" / "extract" / "vision" / "decisions_v2_rank"

MODEL_NAME = "gemini-decision-2"
SCHEMA_VERSION = "v2_rank_10q_v1"
PRICE_PER_MILLION_INPUT_USD = 0.10
EST_TOKENS_PER_PAGE = 1390.0
# Estimated Phase 2 multimodal LLM table transcription cost per page (e.g. Flash/Vision OCR + JSON)
EST_PHASE2_COST_PER_PAGE_USD = 0.0025

# Shared mirror log slugs that duplicate primary department disclosures under the same SHA-256.
MIRROR_SOURCES = {
    "director-of-national-parks",
    "australian-renewable-energy-agency-disclosure-log-2",
    "australian-national-audit-office-foi-disclosure-log",
    "australian-national-audit-office-freedom-information-disclosure",
}

TOPICS = (
    "budget_consultancy_spend",
    "health_hospitals",
    "housing_infrastructure",
    "defence_national_security",
    "welfare_social_services",
    "environment_agriculture",
    "education_workforce",
    "ministerial_admin_diary",
    "other",
)

DECISION_QUESTIONS: dict[str, dict[str, Any]] = {
    "redaction_severity": {
        "type": "score",
        "instructions": "Redaction severity on this FOI page.",
        "criteria": [
            "None: no redactions.",
            "Minor: names/emails/phones only; data intact.",
            "Substantial: major text or some figures redacted.",
            "Severe: core numeric cells/dollars blacked out.",
        ],
    },
    "table_legibility": {
        "type": "score",
        "instructions": "Visual legibility of tables, charts, and numbers.",
        "criteria": [
            "Illegible: blurry or unreadable.",
            "Poor: faded or heavy noise.",
            "Fair: mostly readable.",
            "Crisp: sharp clean readable numbers.",
        ],
    },
    "public_interest_topic": {
        "type": "choice",
        "instructions": "Primary policy topic of this Australian FOI page.",
        "criteria": {
            "budget_consultancy_spend": "Budgets, contracts, consultancies, grants, audits.",
            "health_hospitals": "Health, hospitals, Medicare, aged care, pharma.",
            "housing_infrastructure": "Housing, transport, aviation, roads, rail, infrastructure.",
            "defence_national_security": "Defence, military, veterans, policing, security.",
            "welfare_social_services": "Welfare, pensions, Centrelink, NDIS, social services.",
            "environment_agriculture": "Environment, climate, energy, water, parks, agriculture.",
            "education_workforce": "Schools, universities, employment, APS workforce.",
            "ministerial_admin_diary": "Ministerial diaries, travel, FOI schedules, admin.",
            "other": "Other topics.",
        },
    },
    "has_multi_year_time_series": {
        "type": "noul",
        "instructions": "Compares metrics across >=2 years, quarters, or months?",
    },
    "has_extractable_numeric_table": {
        "type": "noul",
        "instructions": "Genuine intact numeric table with unredacted figures for CSV extraction?",
    },
    "has_clean_statistical_chart": {
        "type": "noul",
        "instructions": "Clean readable chart/graph with quantitative values or trends?",
    },
    "is_boilerplate_or_schedule_only": {
        "type": "noul",
        "instructions": "FOI document schedule, exemption log, cover letter, or index only?",
    },
    "contains_personal_pii_risk": {
        "type": "noul",
        "instructions": "Unredacted private individual names, addresses, medical, or case details?",
    },
    "exemption_stamp_visible": {
        "type": "noul",
        "instructions": "Explicit FOI exemption stamps (s22, s34, s42, s47C, s47E, s47F, s47G) visible?",
    },
    "story_value_score": {
        "type": "score",
        "instructions": "Public-interest journalism/research value of unredacted data on this page.",
        "criteria": [
            "None: boilerplate, redacted, or trivial admin.",
            "Low: narrow internal counts or minor figures.",
            "Medium: useful program stats or financials.",
            "High: rich unredacted multi-year or policy-significant data.",
        ],
    },
}

_THREAD_LOCAL = threading.local()


def _get_thread_client():
    client = getattr(_THREAD_LOCAL, "client", None)
    if client is None:
        from google import genai

        client = genai.Client(http_options={"api_version": "v1beta"})
        _THREAD_LOCAL.client = client
    return client


def norm_path(p: str) -> str:
    return p.replace("\\", "/").strip().lower()


def rel_path(p: str, root: Path = DEFAULT_ROOT) -> str:
    s = p.replace("\\", "/").strip()
    r = root.as_posix().rstrip("/") + "/"
    if s.lower().startswith(r.lower()):
        return s[len(r) :]
    return s


def make_cache_key(
    sha256_hex: str,
    model: str = MODEL_NAME,
    schema_version: str = SCHEMA_VERSION,
) -> str:
    return f"{sha256_hex}|{model}|{schema_version}"


def estimate_cost_usd(total_input_tokens: int) -> float:
    return (total_input_tokens / 1_000_000.0) * PRICE_PER_MILLION_INPUT_USD


def load_canonical_agencies(data_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Map log_slug -> canonical agency_slug, and agency_slug -> display name."""
    log_to_agency: dict[str, str] = {}
    agency_names: dict[str, str] = {}
    cat_dir = data_dir / "catalogue"
    ag_p = cat_dir / "agencies.csv"
    logs_p = cat_dir / "logs.csv"
    if ag_p.exists():
        with ag_p.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            for row in csv.DictReader(fh):
                slug = (row.get("agency_slug") or "").strip()
                name = (row.get("agency") or "").strip()
                if slug:
                    agency_names[slug] = name or slug
    if logs_p.exists():
        with logs_p.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            for row in csv.DictReader(fh):
                ls = (row.get("log_slug") or "").strip()
                ag = (row.get("agency_slug") or "").strip()
                if ls and ag:
                    log_to_agency[ls] = ag
    return log_to_agency, agency_names


def load_doc_sources(path: Path, root: Path = DEFAULT_ROOT) -> dict[str, dict[str, str]]:
    """Map normalized relative/absolute path -> {doc_id, local_path, log_slug}."""
    by_norm: dict[str, dict[str, str]] = {}
    if not path.exists():
        return by_norm
    with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        for row in csv.DictReader(fh):
            lp = (row.get("local_path") or "").replace("\\", "/").strip()
            did = (row.get("doc_id") or "").strip()
            ls = (row.get("log_slug") or row.get("source") or "").strip()
            if not lp or not did:
                continue
            rec = {"doc_id": did, "local_path": lp, "log_slug": ls}
            by_norm[lp.lower()] = rec
            by_norm[norm_path(str(root / lp))] = rec
    return by_norm


def choose_canonical_positive(group: list[dict[str, Any]]) -> dict[str, Any]:
    """Select the primary non-mirror record from a duplicate SHA-256 group."""
    return min(
        group,
        key=lambda x: (
            1 if (x.get("source") or "").lower() in MIRROR_SOURCES else 0,
            0 if x.get("in_catalogue") else 1,
            0 if (x.get("reference") or "").strip() else 1,
            0 if (x.get("title") or "").strip() else 1,
            -float(x.get("p_pos") or 0.0),
            x.get("canonical_agency_slug", ""),
            x.get("file", ""),
            int(x.get("page", 0)),
        ),
    )


def load_and_dedup_positives(
    triage_json: Path,
    *,
    data_dir: Path | None = None,
    root: Path = DEFAULT_ROOT,
    check_exists: bool = True,
) -> tuple[list[dict[str, Any]], int]:
    """Load `triage_decisions.json`, enrich canonical agencies, and deduplicate by SHA-256."""
    raw = json.loads(triage_json.read_text(encoding="utf-8"))
    d_dir = data_dir if data_dir is not None else (root / "data")
    log_to_agency, agency_names = load_canonical_agencies(d_dir)
    doc_sources = load_doc_sources(d_dir / "catalogue" / "document_sources.csv", root=root)

    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in raw:
        fp = (r.get("file") or "").replace("\\", "/").strip()
        if not fp:
            continue
        if check_exists and not Path(fp).exists():
            continue
        pg = int(r["page"])
        rp = rel_path(fp, root=root)
        ds = doc_sources.get(rp.lower()) or doc_sources.get(norm_path(fp))
        log_slug = ds["log_slug"] if ds and ds.get("log_slug") else (r.get("source") or "unknown")
        ag_slug = log_to_agency.get(log_slug, log_slug)
        ag_name = agency_names.get(ag_slug, ag_slug)
        item = {
            "file": fp,
            "rel_path": ds["local_path"] if ds else rp,
            "doc_id": ds["doc_id"] if ds else "",
            "in_catalogue": bool(ds),
            "source": r.get("source") or "unknown",
            "log_slug": log_slug,
            "canonical_agency_slug": ag_slug,
            "canonical_agency": ag_name,
            "reference": (r.get("reference") or "").strip(),
            "title": (r.get("title") or "").strip(),
            "page": pg,
            "triage_kind": r.get("kind") or "stats",
            "triage_p_pos": float(r.get("p_pos") or 0.0),
            "triage_p_stats": float(r.get("p_stats") or 0.0),
            "triage_p_chart": float(r.get("p_chart") or 0.0),
            "triage_sha256": r.get("sha256"),
        }
        key = f"sha:{item['triage_sha256']}" if item["triage_sha256"] else f"path:{norm_path(fp)}#{pg}"
        groups[key].append(item)

    dedup = [choose_canonical_positive(g) for g in groups.values()]
    dedup.sort(key=lambda x: (x["canonical_agency_slug"], norm_path(x["file"]), x["page"]))
    return dedup, len(raw)


def stratified_sample_positives(
    items: list[dict[str, Any]],
    *,
    max_pages: int = 1000,
    top_agencies: int = 12,
    per_agency_cap: int = 90,
    seed: int = 42,
    select_all: bool = False,
) -> list[dict[str, Any]]:
    """Deterministically sample positive pages stratified by top federal agencies and kind (stats/chart)."""
    if select_all or max_pages <= 0 or max_pages >= len(items):
        return list(items)

    rng = random.Random(seed)
    by_ag: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items:
        by_ag[it["canonical_agency_slug"]].append(it)

    ranked_ags = sorted(by_ag.keys(), key=lambda a: (-len(by_ag[a]), a))
    chosen_ags = ranked_ags[: max(1, top_agencies)] if top_agencies > 0 else ranked_ags

    # Balanced allocation across chosen agencies with per-agency cap
    avail = {ag: len(by_ag[ag]) for ag in chosen_ags}
    cap = per_agency_cap if per_agency_cap > 0 else max_pages
    quotas: dict[str, int] = {ag: 0 for ag in chosen_ags}

    # Water-filling round-robin so every top agency gets near-equal statistical power up to cap/avail
    remaining = min(max_pages, sum(min(cap, avail[ag]) for ag in chosen_ags))
    active = [ag for ag in chosen_ags if avail[ag] > 0]
    while remaining > 0 and active:
        share = max(1, remaining // len(active))
        next_active = []
        for ag in active:
            if remaining <= 0:
                break
            room = min(cap, avail[ag]) - quotas[ag]
            if room <= 0:
                continue
            add = min(share, room, remaining)
            quotas[ag] += add
            remaining -= add
            if quotas[ag] < min(cap, avail[ag]):
                next_active.append(ag)
        if len(next_active) == len(active) and remaining > 0:
            # Top off one-by-one when remaining < len(active)
            for ag in next_active:
                if remaining <= 0:
                    break
                if quotas[ag] < min(cap, avail[ag]):
                    quotas[ag] += 1
                    remaining -= 1
            break
        active = next_active

    # If still short of max_pages (e.g. tight cap across small agencies), spill over to next agencies
    if remaining > 0:
        for ag in ranked_ags[len(chosen_ags) :]:
            if remaining <= 0:
                break
            take = min(cap, len(by_ag[ag]), remaining)
            if take > 0:
                quotas[ag] = take
                remaining -= take

    selected: list[dict[str, Any]] = []
    for ag in sorted(quotas.keys()):
        q = quotas[ag]
        if q <= 0:
            continue
        pool = list(by_ag[ag])
        stats_pool = [r for r in pool if r["triage_kind"] == "stats"]
        chart_pool = [r for r in pool if r["triage_kind"] != "stats"]
        rng.shuffle(stats_pool)
        rng.shuffle(chart_pool)

        if len(pool) <= q:
            picked = pool
        else:
            frac_stats = len(stats_pool) / len(pool)
            n_stats = min(len(stats_pool), int(round(q * frac_stats)))
            n_chart = min(len(chart_pool), q - n_stats)
            # Fill any rounding residual
            while n_stats + n_chart < q:
                if n_stats < len(stats_pool):
                    n_stats += 1
                elif n_chart < len(chart_pool):
                    n_chart += 1
                else:
                    break
            picked = stats_pool[:n_stats] + chart_pool[:n_chart]
        selected.extend(picked)

    # Stable execution order grouped by PDF file so rendering is cache-friendly
    selected.sort(key=lambda x: (norm_path(x["file"]), x["page"]))
    return selected


def render_page_image(
    file_path: str,
    page_1based: int,
    *,
    dpi: int = 96,
    max_dim: int = 1024,
    jpeg_quality: int = 82,
    grayscale: bool = True,
) -> tuple[bytes, str, tuple[int, int]]:
    """Render a single PDF page with pypdfium2 to a crisp JPEG and return (bytes, sha256, (w, h))."""
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(file_path)
    try:
        n_pages = len(pdf)
        if page_1based < 1 or page_1based > n_pages:
            raise IndexError(f"Page {page_1based} out of range (1..{n_pages}) for {file_path}")
        page = pdf[page_1based - 1]
        bmp = page.render(scale=dpi / 72.0)
        img = bmp.to_pil().convert("L" if grayscale else "RGB")
        img.thumbnail((max_dim, max_dim))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=jpeg_quality)
        raw = buf.getvalue()
        sha = hashlib.sha256(raw).hexdigest()
        return raw, sha, img.size
    finally:
        pdf.close()


def render_pdf_group(
    pdf_path: str,
    items: list[dict[str, Any]],
    *,
    dpi: int = 96,
    max_dim: int = 1024,
    jpeg_quality: int = 82,
    grayscale: bool = True,
) -> tuple[list[tuple[dict[str, Any], bytes, str, tuple[int, int]]], list[tuple[str, int, str]]]:
    """Open a PDF once and render all requested pages for that file."""
    import pypdfium2 as pdfium

    rendered: list[tuple[dict[str, Any], bytes, str, tuple[int, int]]] = []
    errors: list[tuple[str, int, str]] = []
    try:
        pdf = pdfium.PdfDocument(pdf_path)
    except Exception as exc:
        for it in items:
            errors.append((pdf_path, int(it["page"]), repr(exc)))
        return rendered, errors

    try:
        n_pages = len(pdf)
        for it in items:
            pg = int(it["page"])
            if pg < 1 or pg > n_pages:
                errors.append((pdf_path, pg, f"Page {pg} out of range 1..{n_pages}"))
                continue
            try:
                page = pdf[pg - 1]
                bmp = page.render(scale=dpi / 72.0)
                img = bmp.to_pil().convert("L" if grayscale else "RGB")
                img.thumbnail((max_dim, max_dim))
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=jpeg_quality)
                raw = buf.getvalue()
                sha = hashlib.sha256(raw).hexdigest()
                rendered.append((it, raw, sha, img.size))
            except Exception as exc:
                errors.append((pdf_path, pg, repr(exc)))
    finally:
        pdf.close()
    return rendered, errors


def compute_derived_metrics(scores: dict[str, Any]) -> dict[str, Any]:
    """Compute Phase 2 filter flags, skip reasons, and composite story ranking score."""
    red_sev = float(scores["redaction_severity"])
    legib = float(scores["table_legibility"])
    p_ts = float(scores["p_multi_year_time_series"])
    p_tbl = float(scores["p_extractable_numeric_table"])
    p_cht = float(scores["p_clean_statistical_chart"])
    p_bp = float(scores["p_boilerplate_or_schedule_only"])
    p_pii = float(scores["p_personal_pii_risk"])
    p_ex = float(scores["p_exemption_stamp_visible"])
    story = float(scores["story_value_score"])

    is_heavily_redacted = red_sev >= 2.0
    is_severely_redacted = red_sev >= 2.5
    is_boilerplate = p_bp >= 0.50
    is_illegible = legib < 1.50
    is_pii_risk = p_pii >= 0.50
    has_usable_data = (p_tbl >= 0.50) or (p_cht >= 0.50)
    is_multi_year = p_ts >= 0.50
    has_exemption_stamp = p_ex >= 0.50

    skip_reasons: list[str] = []
    if is_heavily_redacted:
        skip_reasons.append("heavy_redaction")
    if is_boilerplate:
        skip_reasons.append("boilerplate_schedule")
    if is_illegible:
        skip_reasons.append("low_legibility")
    if is_pii_risk:
        skip_reasons.append("pii_risk")
    if not has_usable_data:
        skip_reasons.append("no_extractable_data")

    is_clean_extractable = len(skip_reasons) == 0

    # Composite ranking score (0..100 scale) prioritizing clean, unredacted, high-story-value multi-year data
    raw_rank = (
        35.0 * (story / 3.0)
        + 20.0 * (legib / 3.0)
        + 15.0 * max(p_tbl, p_cht)
        + 15.0 * p_ts
        + 15.0 * max(0.0, 1.0 - (red_sev / 3.0))
        - 35.0 * p_bp
        - 25.0 * p_pii
    )
    composite_rank_score = round(max(0.0, min(100.0, raw_rank)), 3)

    return {
        "is_heavily_redacted": is_heavily_redacted,
        "is_severely_redacted": is_severely_redacted,
        "is_boilerplate": is_boilerplate,
        "is_illegible": is_illegible,
        "is_pii_risk": is_pii_risk,
        "has_usable_data": has_usable_data,
        "is_multi_year": is_multi_year,
        "has_exemption_stamp": has_exemption_stamp,
        "is_clean_extractable": is_clean_extractable,
        "skip_reasons": skip_reasons,
        "primary_skip_reason": skip_reasons[0] if skip_reasons else "none",
        "composite_rank_score": composite_rank_score,
    }


def parse_decision_response(res: Any) -> dict[str, Any]:
    """Extract all 10 question outputs + token usage from a Decisions API response."""
    ans = res.answers
    usage = res.usage.model_dump(exclude_none=True) if getattr(res, "usage", None) else {}

    topic_ans = ans["public_interest_topic"]
    topic_probs = {k: round(float(v), 6) for k, v in (topic_ans.probabilities or {}).items()}

    scores = {
        "redaction_severity": round(float(ans["redaction_severity"].score), 6),
        "redaction_severity_conf": round(float(ans["redaction_severity"].confidence), 6),
        "table_legibility": round(float(ans["table_legibility"].score), 6),
        "table_legibility_conf": round(float(ans["table_legibility"].confidence), 6),
        "public_interest_topic": str(topic_ans.choice),
        "public_interest_topic_conf": round(float(topic_ans.confidence), 6),
        "public_interest_topic_probs": topic_probs,
        "p_multi_year_time_series": round(float(ans["has_multi_year_time_series"].noul), 6),
        "p_extractable_numeric_table": round(float(ans["has_extractable_numeric_table"].noul), 6),
        "p_clean_statistical_chart": round(float(ans["has_clean_statistical_chart"].noul), 6),
        "p_boilerplate_or_schedule_only": round(float(ans["is_boilerplate_or_schedule_only"].noul), 6),
        "p_personal_pii_risk": round(float(ans["contains_personal_pii_risk"].noul), 6),
        "p_exemption_stamp_visible": round(float(ans["exemption_stamp_visible"].noul), 6),
        "story_value_score": round(float(ans["story_value_score"].score), 6),
        "story_value_conf": round(float(ans["story_value_score"].confidence), 6),
        "input_tokens": int(usage.get("total_input_tokens", 0)),
        "output_tokens": int(usage.get("total_output_tokens", 0)),
    }
    scores.update(compute_derived_metrics(scores))
    return scores


def _is_retryable_api_error(exc: Exception) -> bool:
    """Return True for transient 429/5xx/network errors; False for permanent 4xx client/auth errors."""
    status = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status == 429 or status >= 500
    msg = repr(exc).lower()
    if any(tok in msg for tok in ("429", "resource_exhausted", "rate limit", "too many requests")):
        return True
    if any(tok in msg for tok in ("500", "502", "503", "504", "unavailable", "internal", "deadline", "timeout", "timed out", "connection", "remoteprotocol", "readerror", "connecterror")):
        return True
    if any(tok in msg for tok in ("400", "401", "403", "404", "invalid_argument", "permission_denied", "unauthenticated", "api key not valid")):
        return False
    return True


def score_page_decision2(
    img_bytes: bytes,
    *,
    model: str = MODEL_NAME,
    resolution: str = "medium",
    max_retries: int = 6,
) -> tuple[dict[str, Any], float]:
    """Call `gemini-decision-2` with all 10 batched questions and return (parsed_scores, latency_ms)."""
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            client = _get_thread_client()
            t0 = time.perf_counter()
            res = client.decisions.create(
                model=model,
                input=[
                    {
                        "type": "image",
                        "data": img_bytes,
                        "mime_type": "image/jpeg",
                        "resolution": resolution,
                    }
                ],
                questions=DECISION_QUESTIONS,
            )
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            parsed = parse_decision_response(res)
            return parsed, latency_ms
        except Exception as exc:
            last_exc = exc
            if not _is_retryable_api_error(exc):
                break
            if attempt + 1 < max_retries:
                backoff_s = min(30.0, 1.5 * (2.0**attempt)) + random.uniform(0.1, 0.75)
                time.sleep(backoff_s)
    raise RuntimeError(f"gemini-decision-2 failed after {max_retries} attempts: {last_exc!r}")


def load_cache(jsonl_path: Path) -> dict[str, dict[str, Any]]:
    """Load append-only JSONL cache keyed by `cache_key` (`sha256|model|schema_version`)."""
    cache: dict[str, dict[str, Any]] = {}
    if not jsonl_path.exists():
        return cache
    with jsonl_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            ck = rec.get("cache_key")
            if ck:
                cache[ck] = rec
    return cache


def build_scored_record(
    item: dict[str, Any],
    *,
    render_sha256: str,
    img_size: tuple[int, int] | None,
    parsed: dict[str, Any],
    latency_ms: float,
    cache_hit: bool,
    model: str = MODEL_NAME,
    schema_version: str = SCHEMA_VERSION,
) -> dict[str, Any]:
    """Assemble a flat, Parquet-friendly scored record."""
    rec = {
        "cache_key": make_cache_key(render_sha256, model=model, schema_version=schema_version),
        "model": model,
        "schema_version": schema_version,
        "render_sha256": render_sha256,
        "triage_sha256": item.get("triage_sha256") or "",
        "img_width": int(img_size[0]) if img_size else 0,
        "img_height": int(img_size[1]) if img_size else 0,
        "file": item["file"],
        "rel_path": item.get("rel_path", ""),
        "doc_id": item.get("doc_id", ""),
        "source": item.get("source", ""),
        "log_slug": item.get("log_slug", ""),
        "canonical_agency_slug": item.get("canonical_agency_slug", ""),
        "canonical_agency": item.get("canonical_agency", ""),
        "reference": item.get("reference", ""),
        "title": item.get("title", ""),
        "page": int(item["page"]),
        "triage_kind": item.get("triage_kind", "stats"),
        "triage_p_pos": float(item.get("triage_p_pos", 0.0)),
        "triage_p_stats": float(item.get("triage_p_stats", 0.0)),
        "triage_p_chart": float(item.get("triage_p_chart", 0.0)),
        "cache_hit": bool(cache_hit),
        "latency_ms": float(latency_ms),
        "scored_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    rec.update(parsed)
    if cache_hit:
        rec["billed_input_tokens"] = 0
    else:
        rec["billed_input_tokens"] = int(parsed.get("input_tokens", 0))
    return rec


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * (pct / 100.0)
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return round(s[int(k)], 2)
    return round(s[lo] + (s[hi] - s[lo]) * (k - lo), 2)


def export_pilot_outputs(
    records: list[dict[str, Any]],
    out_dir: Path,
    *,
    parquet_name: str = "ranked_pilot_1000.parquet",
    summary_name: str = "pilot_1000_summary.json",
    queue_parquet_name: str | None = None,
    min_agency_n: int = 20,
    total_raw_positives: int = 0,
    total_unique_positives: int = 0,
    wall_seconds: float = 0.0,
    error_count: int = 0,
) -> dict[str, Any]:
    """Export Snappy Parquet, optional Phase 2 clean queue Parquet, and rich JSON scorecard/summary."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    out_dir.mkdir(parents=True, exist_ok=True)
    ranked = sorted(
        records,
        key=lambda r: (
            0 if r.get("is_clean_extractable") else 1,
            -float(r.get("composite_rank_score", 0.0)),
            -float(r.get("story_value_score", 0.0)),
            r.get("canonical_agency_slug", ""),
            r.get("file", ""),
            int(r.get("page", 0)),
        ),
    )

    # Flatten nested dict/list fields for crisp Parquet schema
    pq_rows = []
    queue_rows = []
    for rank_idx, r in enumerate(ranked, start=1):
        row = dict(r)
        row["rank"] = rank_idx
        row["skip_reasons"] = ",".join(r.get("skip_reasons") or [])
        row["public_interest_topic_probs"] = json.dumps(
            r.get("public_interest_topic_probs") or {}, sort_keys=True
        )
        pq_rows.append(row)
        if r.get("is_clean_extractable"):
            qrow = dict(row)
            qrow["queue_rank"] = len(queue_rows) + 1
            qrow["overall_rank"] = rank_idx
            queue_rows.append(qrow)

    parquet_path = out_dir / parquet_name
    if pq_rows:
        table = pa.Table.from_pylist(pq_rows)
        pq.write_table(table, parquet_path, compression="snappy")

    if queue_parquet_name and queue_rows:
        q_table = pa.Table.from_pylist(queue_rows)
        pq.write_table(q_table, out_dir / queue_parquet_name, compression="snappy")

    n = len(ranked)
    n_clean = sum(1 for r in ranked if r.get("is_clean_extractable"))
    n_skipped = n - n_clean
    n_heavy_red = sum(1 for r in ranked if r.get("is_heavily_redacted"))
    n_severe_red = sum(1 for r in ranked if r.get("is_severely_redacted"))
    n_boilerplate = sum(1 for r in ranked if r.get("is_boilerplate"))
    n_illegible = sum(1 for r in ranked if r.get("is_illegible"))
    n_pii = sum(1 for r in ranked if r.get("is_pii_risk"))
    n_no_data = sum(1 for r in ranked if not r.get("has_usable_data"))
    n_multi_year = sum(1 for r in ranked if r.get("is_multi_year"))
    n_clean_multi_year = sum(
        1 for r in ranked if r.get("is_clean_extractable") and r.get("is_multi_year")
    )
    n_exemption = sum(1 for r in ranked if r.get("has_exemption_stamp"))

    primary_skip_counts = Counter(
        r.get("primary_skip_reason", "none") for r in ranked if not r.get("is_clean_extractable")
    )

    total_in_tokens = sum(int(r.get("input_tokens") or 0) for r in ranked)
    billed_in_tokens = sum(int(r.get("billed_input_tokens", r.get("input_tokens") or 0)) for r in ranked)
    total_out_tokens = sum(int(r.get("output_tokens") or 0) for r in ranked)
    api_latencies = [float(r["latency_ms"]) for r in ranked if not r.get("cache_hit") and r.get("latency_ms")]

    # Agency Yield & Redaction Scorecard
    by_ag: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in ranked:
        by_ag[r.get("canonical_agency_slug") or "unknown"].append(r)

    agency_scorecard = []
    for ag_slug, rows in sorted(by_ag.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        cnt = len(rows)
        clean_cnt = sum(1 for r in rows if r.get("is_clean_extractable"))
        red_cnt = sum(1 for r in rows if r.get("is_heavily_redacted"))
        sev_red_cnt = sum(1 for r in rows if r.get("is_severely_redacted"))
        bp_cnt = sum(1 for r in rows if r.get("is_boilerplate"))
        illeg_cnt = sum(1 for r in rows if r.get("is_illegible"))
        my_cnt = sum(1 for r in rows if r.get("is_clean_extractable") and r.get("is_multi_year"))
        hv_tab_ts_cnt = sum(
            1
            for r in rows
            if r.get("is_clean_extractable")
            and (float(r.get("story_value_score", 0.0)) >= 2.0 or r.get("is_multi_year"))
        )
        ex_cnt = sum(1 for r in rows if r.get("has_exemption_stamp"))
        ag_in_tokens = sum(int(r.get("input_tokens") or 0) for r in rows)
        ag_d2_cost = estimate_cost_usd(ag_in_tokens)
        ag_p2_unfiltered = cnt * EST_PHASE2_COST_PER_PAGE_USD
        ag_p2_filtered = clean_cnt * EST_PHASE2_COST_PER_PAGE_USD
        ag_p2_net_savings = ag_p2_unfiltered - ag_p2_filtered - ag_d2_cost
        agency_scorecard.append(
            {
                "canonical_agency_slug": ag_slug,
                "canonical_agency": rows[0].get("canonical_agency") or ag_slug,
                "n": cnt,
                "clean_extractable_n": clean_cnt,
                "pct_clean_extractable": round(100.0 * clean_cnt / cnt, 1),
                "heavily_redacted_n": red_cnt,
                "pct_heavily_redacted": round(100.0 * red_cnt / cnt, 1),
                "severely_redacted_n": sev_red_cnt,
                "pct_severely_redacted": round(100.0 * sev_red_cnt / cnt, 1),
                "boilerplate_n": bp_cnt,
                "pct_boilerplate": round(100.0 * bp_cnt / cnt, 1),
                "illegible_n": illeg_cnt,
                "pct_illegible": round(100.0 * illeg_cnt / cnt, 1),
                "clean_multi_year_n": my_cnt,
                "pct_clean_multi_year": round(100.0 * my_cnt / cnt, 1),
                "high_value_tabular_ts_n": hv_tab_ts_cnt,
                "pct_high_value_tabular_ts": round(100.0 * hv_tab_ts_cnt / cnt, 1),
                "exemption_stamp_n": ex_cnt,
                "pct_exemption_stamp": round(100.0 * ex_cnt / cnt, 1),
                "decision2_cost_usd": round(ag_d2_cost, 4),
                "phase2_unfiltered_usd": round(ag_p2_unfiltered, 2),
                "phase2_filtered_usd": round(ag_p2_filtered, 2),
                "net_phase2_savings_usd": round(ag_p2_net_savings, 2),
                "mean_redaction_severity": round(
                    statistics.fmean(float(r["redaction_severity"]) for r in rows), 3
                ),
                "mean_table_legibility": round(
                    statistics.fmean(float(r["table_legibility"]) for r in rows), 3
                ),
                "mean_story_value": round(
                    statistics.fmean(float(r["story_value_score"]) for r in rows), 3
                ),
                "mean_composite_rank_score": round(
                    statistics.fmean(float(r["composite_rank_score"]) for r in rows), 2
                ),
            }
        )
    agency_scorecard.sort(key=lambda x: (-x["pct_clean_extractable"], -x["mean_story_value"]))
    federal_secrecy_scorecard = [a for a in agency_scorecard if a["n"] >= min_agency_n]

    # Topic breakdown
    by_topic: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in ranked:
        by_topic[r.get("public_interest_topic") or "other"].append(r)

    topic_breakdown = []
    for topic, rows in sorted(by_topic.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        cnt = len(rows)
        clean_cnt = sum(1 for r in rows if r.get("is_clean_extractable"))
        my_cnt = sum(1 for r in rows if r.get("is_clean_extractable") and r.get("is_multi_year"))
        topic_breakdown.append(
            {
                "topic": topic,
                "n": cnt,
                "pct_of_pilot": round(100.0 * cnt / max(1, n), 1),
                "clean_extractable_n": clean_cnt,
                "pct_clean_extractable": round(100.0 * clean_cnt / cnt, 1),
                "clean_multi_year_n": my_cnt,
                "mean_story_value": round(
                    statistics.fmean(float(r["story_value_score"]) for r in rows), 3
                ),
                "mean_redaction_severity": round(
                    statistics.fmean(float(r["redaction_severity"]) for r in rows), 3
                ),
            }
        )

    # Top 15 Highest-Value Unredacted Multi-Year Data Pages
    top_multi_year_candidates = [
        r
        for r in ranked
        if r.get("is_clean_extractable")
        and r.get("is_multi_year")
        and float(r.get("redaction_severity", 3.0)) < 1.25
    ]
    top_multi_year_candidates.sort(
        key=lambda r: (
            -float(r.get("story_value_score", 0.0)),
            -float(r.get("composite_rank_score", 0.0)),
            float(r.get("redaction_severity", 3.0)),
            -float(r.get("table_legibility", 0.0)),
        )
    )
    top_15 = [
        {
            "rank": idx,
            "canonical_agency": r.get("canonical_agency"),
            "canonical_agency_slug": r.get("canonical_agency_slug"),
            "file": r.get("file"),
            "rel_path": r.get("rel_path"),
            "page": r.get("page"),
            "title": r.get("title"),
            "reference": r.get("reference"),
            "triage_kind": r.get("triage_kind"),
            "public_interest_topic": r.get("public_interest_topic"),
            "story_value_score": r.get("story_value_score"),
            "composite_rank_score": r.get("composite_rank_score"),
            "redaction_severity": r.get("redaction_severity"),
            "table_legibility": r.get("table_legibility"),
            "p_multi_year_time_series": r.get("p_multi_year_time_series"),
            "p_extractable_numeric_table": r.get("p_extractable_numeric_table"),
            "p_clean_statistical_chart": r.get("p_clean_statistical_chart"),
        }
        for idx, r in enumerate(top_multi_year_candidates[:15], start=1)
    ]

    # Phase 2 savings extrapolation across full 21,725 raw / 14,363 unique positive pool
    skip_rate = n_skipped / max(1, n)
    pilot_spend_usd = estimate_cost_usd(total_in_tokens)
    billed_spend_usd = estimate_cost_usd(billed_in_tokens)
    full_pool_n = total_unique_positives or n
    est_full_decision2_usd = round((full_pool_n / max(1, n)) * pilot_spend_usd, 4)
    est_phase2_baseline_usd = round(full_pool_n * EST_PHASE2_COST_PER_PAGE_USD, 2)
    est_phase2_filtered_usd = round(full_pool_n * (1.0 - skip_rate) * EST_PHASE2_COST_PER_PAGE_USD, 2)
    est_phase2_net_savings_usd = round(
        est_phase2_baseline_usd - est_phase2_filtered_usd - est_full_decision2_usd, 2
    )

    summary = {
        "model": MODEL_NAME,
        "schema_version": SCHEMA_VERSION,
        "total_raw_positives": total_raw_positives,
        "total_unique_positives": total_unique_positives,
        "pages_scored": n,
        "pages_api_calls": sum(1 for r in ranked if not r.get("cache_hit")),
        "pages_cache_hits": sum(1 for r in ranked if r.get("cache_hit")),
        "errors": int(error_count),
        "phase2_clean_queue_n": len(queue_rows),
        "phase2_clean_queue_parquet": queue_parquet_name if (queue_parquet_name and queue_rows) else None,
        "high_value_tabular_ts_definition": "is_clean_extractable AND (story_value_score >= 2.0 OR p_multi_year_time_series >= 0.50)",
        "total_input_tokens": total_in_tokens,
        "billed_input_tokens": billed_in_tokens,
        "total_output_tokens": total_out_tokens,
        "mean_input_tokens_per_page": round(total_in_tokens / max(1, n), 1),
        "exact_cost_usd": round(pilot_spend_usd, 6),
        "billed_this_run_usd": round(billed_spend_usd, 6),
        "wall_seconds": round(wall_seconds, 2),
        "latency_ms": {
            "mean": round(statistics.fmean(api_latencies), 2) if api_latencies else 0.0,
            "p50": _percentile(api_latencies, 50),
            "p95": _percentile(api_latencies, 95),
            "min": round(min(api_latencies), 2) if api_latencies else 0.0,
            "max": round(max(api_latencies), 2) if api_latencies else 0.0,
        },
        "routing": {
            "clean_extractable_n": n_clean,
            "pct_clean_extractable": round(100.0 * n_clean / max(1, n), 2),
            "filtered_out_n": n_skipped,
            "pct_filtered_out": round(100.0 * n_skipped / max(1, n), 2),
            "heavily_redacted_n": n_heavy_red,
            "pct_heavily_redacted": round(100.0 * n_heavy_red / max(1, n), 2),
            "severely_redacted_n": n_severe_red,
            "pct_severely_redacted": round(100.0 * n_severe_red / max(1, n), 2),
            "boilerplate_schedule_n": n_boilerplate,
            "pct_boilerplate_schedule": round(100.0 * n_boilerplate / max(1, n), 2),
            "low_legibility_n": n_illegible,
            "pct_low_legibility": round(100.0 * n_illegible / max(1, n), 2),
            "pii_risk_n": n_pii,
            "pct_pii_risk": round(100.0 * n_pii / max(1, n), 2),
            "no_extractable_data_n": n_no_data,
            "pct_no_extractable_data": round(100.0 * n_no_data / max(1, n), 2),
            "multi_year_time_series_n": n_multi_year,
            "clean_multi_year_n": n_clean_multi_year,
            "high_value_tabular_ts_n": sum(a["high_value_tabular_ts_n"] for a in agency_scorecard),
            "pct_high_value_tabular_ts": round(
                100.0 * sum(a["high_value_tabular_ts_n"] for a in agency_scorecard) / max(1, n), 2
            ),
            "exemption_stamp_visible_n": n_exemption,
            "pct_exemption_stamp_visible": round(100.0 * n_exemption / max(1, n), 2),
            "primary_skip_reason_counts": dict(primary_skip_counts.most_common()),
        },
        "phase2_economics": {
            "assumed_phase2_cost_per_page_usd": EST_PHASE2_COST_PER_PAGE_USD,
            "full_unique_pool_pages": full_pool_n,
            "est_full_decision2_ranking_usd": est_full_decision2_usd,
            "est_phase2_unfiltered_usd": est_phase2_baseline_usd,
            "est_phase2_filtered_usd": est_phase2_filtered_usd,
            "est_phase2_net_savings_usd": est_phase2_net_savings_usd,
            "phase2_waste_avoided_pct": round(100.0 * skip_rate, 2),
        },
        "min_agency_n_scorecard": min_agency_n,
        "federal_secrecy_data_yield_scorecard": federal_secrecy_scorecard,
        "agency_scorecard": agency_scorecard,
        "topic_breakdown": topic_breakdown,
        "top_15_unredacted_multi_year_pages": top_15,
    }

    summary_path = out_dir / summary_name
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Surgical 10-question gemini-decision-2 ranking pilot for triaged FOI positive pages"
    )
    ap.add_argument("--triage-json", type=Path, default=DEFAULT_TRIAGE_JSON)
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    ap.add_argument("--max-pages", type=int, default=1000, help="Stratified sample size (default 1000)")
    ap.add_argument("--top-agencies", type=int, default=12, help="Top canonical agencies to stratify across")
    ap.add_argument("--per-agency-cap", type=int, default=90, help="Max sampled pages per agency")
    ap.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed")
    ap.add_argument("--all", dest="select_all", action="store_true", help="Score all unique positive pages")
    ap.add_argument("--workers", type=int, default=12, help="Concurrent API worker threads (default 12)")
    ap.add_argument("--dpi", type=int, default=96, help="PDFium render DPI (default 96)")
    ap.add_argument("--max-dim", type=int, default=1024, help="Max image dimension in px (default 1024)")
    ap.add_argument(
        "--resolution",
        choices=("low", "medium", "high"),
        default="medium",
        help="Decisions API image resolution (default medium = 532 image tokens)",
    )
    ap.add_argument("--max-cost-usd", type=float, default=0.15, help="Hard USD budget cap (default 0.15)")
    ap.add_argument("--parquet-name", default=None, help="Output ranked Parquet filename")
    ap.add_argument("--summary-name", default=None, help="Output JSON summary filename")
    ap.add_argument(
        "--queue-parquet-name",
        default=None,
        help="Optional filtered Phase 2 clean queue Parquet filename (auto-set to phase2_clean_queue.parquet with --all)",
    )
    ap.add_argument(
        "--min-agency-n",
        type=int,
        default=20,
        help="Minimum positive pages per agency for the Federal Secrecy & Data-Yield Scorecard (default 20)",
    )
    ap.add_argument("--dry-run", action="store_true", help="Print sampling & cost plan without API calls")
    ap.add_argument("--export-only", action="store_true", help="Re-export Parquet & summary from cache only")
    args = ap.parse_args(argv)

    parquet_name = args.parquet_name or (
        "ranked_all_positives.parquet" if args.select_all else "ranked_pilot_1000.parquet"
    )
    summary_name = args.summary_name or (
        "all_positives_summary.json" if args.select_all else "pilot_1000_summary.json"
    )
    queue_parquet_name = args.queue_parquet_name or (
        "phase2_clean_queue.parquet" if args.select_all else None
    )

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_path = out_dir / "scores.jsonl"
    err_path = out_dir / "errors.jsonl"

    dedup, raw_count = load_and_dedup_positives(args.triage_json, check_exists=True)
    sample = stratified_sample_positives(
        dedup,
        max_pages=args.max_pages,
        top_agencies=args.top_agencies,
        per_agency_cap=args.per_agency_cap,
        seed=args.seed,
        select_all=args.select_all,
    )

    cache = load_cache(cache_path)
    ag_dist = Counter(r["canonical_agency_slug"] for r in sample)
    kind_dist = Counter(r["triage_kind"] for r in sample)
    est_usd = (len(sample) * EST_TOKENS_PER_PAGE / 1_000_000.0) * PRICE_PER_MILLION_INPUT_USD

    print(f"Loaded {raw_count:,} raw positives -> {len(dedup):,} unique canonical positives")
    print(
        f"Selected {len(sample):,} pages across {len(ag_dist)} agencies "
        f"(kinds={dict(kind_dist)} | est=${est_usd:.4f} | cap=${args.max_cost_usd:.4f})"
    )
    for ag, cnt in ag_dist.most_common():
        print(f"  {ag:62s} {cnt:4d}")
    print(f"Existing cache entries in {cache_path}: {len(cache):,}")

    if args.dry_run:
        return 0

    if args.export_only:
        records = list(cache.values())
        summary = export_pilot_outputs(
            records,
            out_dir,
            parquet_name=parquet_name,
            summary_name=summary_name,
            queue_parquet_name=queue_parquet_name,
            min_agency_n=args.min_agency_n,
            total_raw_positives=raw_count,
            total_unique_positives=len(dedup),
        )
        print(
            json.dumps(
                {
                    k: v
                    for k, v in summary.items()
                    if k
                    not in (
                        "agency_scorecard",
                        "federal_secrecy_data_yield_scorecard",
                        "top_15_unredacted_multi_year_pages",
                    )
                },
                indent=2,
            )
        )
        return 0

    # Group selected pages by PDF path so each PDF is opened only once during CPU rendering
    by_pdf: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in sample:
        by_pdf[it["file"]].append(it)

    t_start = time.perf_counter()
    lock = threading.Lock()
    stop_event = threading.Event()
    results: list[dict[str, Any]] = []
    seen_in_run: set[str] = set()
    inflight_events: dict[str, threading.Event] = {}

    progress_step = 250 if len(sample) > 2000 else 100
    state = {
        "billed_tokens": 0,
        "in_flight_api_calls": 0,
        "processed": 0,
        "api_calls": 0,
        "cache_hits": 0,
        "errors": 0,
        "consecutive_errors": 0,
        "budget_halted": False,
        "error_halted": False,
        "next_progress": progress_step,
    }

    ckfh = cache_path.open("a", encoding="utf-8")
    erfh = err_path.open("a", encoding="utf-8")

    def log_error(stage: str, fp: str, pg: int, emsg: str) -> None:
        with lock:
            erfh.write(json.dumps({"stage": stage, "file": fp, "page": pg, "err": emsg}) + "\n")
            erfh.flush()
            state["errors"] += 1
            if stage == "api":
                state["consecutive_errors"] += 1
                if state["consecutive_errors"] >= 25:
                    state["error_halted"] = True
                    stop_event.set()

    def _emit_progress_locked() -> None:
        if state["processed"] >= state["next_progress"]:
            elapsed = max(0.1, time.perf_counter() - t_start)
            rate = state["processed"] / elapsed
            rem_s = (len(sample) - state["processed"]) / max(0.1, rate)
            print(
                f"[progress] {state['processed']:,}/{len(sample):,} pages "
                f"({rate:.1f} pg/s | eta={rem_s/60.0:.1f}m | api={state['api_calls']:,} "
                f"cache={state['cache_hits']:,} err={state['errors']} | "
                f"spend=${estimate_cost_usd(state['billed_tokens']):.5f})",
                flush=True,
            )
            while state["processed"] >= state["next_progress"]:
                state["next_progress"] += progress_step

    def _record_cache_hit(
        item: dict[str, Any], cached: dict[str, Any], sha: str, img_size: tuple[int, int]
    ) -> None:
        parsed = {
            k: cached[k]
            for k in (
                "redaction_severity",
                "redaction_severity_conf",
                "table_legibility",
                "table_legibility_conf",
                "public_interest_topic",
                "public_interest_topic_conf",
                "public_interest_topic_probs",
                "p_multi_year_time_series",
                "p_extractable_numeric_table",
                "p_clean_statistical_chart",
                "p_boilerplate_or_schedule_only",
                "p_personal_pii_risk",
                "p_exemption_stamp_visible",
                "story_value_score",
                "story_value_conf",
                "input_tokens",
                "output_tokens",
            )
        }
        parsed.update(compute_derived_metrics(parsed))
        rec = build_scored_record(
            item,
            render_sha256=sha,
            img_size=img_size,
            parsed=parsed,
            latency_ms=0.0,
            cache_hit=True,
        )
        with lock:
            results.append(rec)
            state["processed"] += 1
            state["cache_hits"] += 1
            _emit_progress_locked()

    def process_rendered_page(
        item: dict[str, Any], img_bytes: bytes, sha: str, img_size: tuple[int, int]
    ) -> None:
        if stop_event.is_set():
            return
        ck = make_cache_key(sha, model=MODEL_NAME, schema_version=SCHEMA_VERSION)

        # Deduplicate both disk-cached pages and concurrent identical renders in flight
        while True:
            wait_ev: threading.Event | None = None
            with lock:
                cached = cache.get(ck)
                if cached is not None:
                    break
                existing_ev = inflight_events.get(ck)
                if existing_ev is not None:
                    wait_ev = existing_ev
                else:
                    if stop_event.is_set():
                        return
                    projected_tokens = state["billed_tokens"] + int(
                        (state["in_flight_api_calls"] + 1) * EST_TOKENS_PER_PAGE
                    )
                    if estimate_cost_usd(projected_tokens) > args.max_cost_usd:
                        state["budget_halted"] = True
                        stop_event.set()
                        return
                    state["in_flight_api_calls"] += 1
                    my_ev = threading.Event()
                    inflight_events[ck] = my_ev
                    cached = None
                    break
            if wait_ev is not None:
                wait_ev.wait()
                if stop_event.is_set():
                    with lock:
                        cached = cache.get(ck)
                    if cached is not None:
                        break
                    return

        if cached is not None:
            _record_cache_hit(item, cached, sha, img_size)
            return

        try:
            parsed, latency_ms = score_page_decision2(
                img_bytes,
                model=MODEL_NAME,
                resolution=args.resolution,
            )
        except Exception as exc:
            with lock:
                state["in_flight_api_calls"] = max(0, state["in_flight_api_calls"] - 1)
                ev = inflight_events.pop(ck, None)
                if ev is not None:
                    ev.set()
            log_error("api", item["file"], item["page"], repr(exc))
            return

        rec = build_scored_record(
            item,
            render_sha256=sha,
            img_size=img_size,
            parsed=parsed,
            latency_ms=latency_ms,
            cache_hit=False,
        )
        with lock:
            state["in_flight_api_calls"] = max(0, state["in_flight_api_calls"] - 1)
            if ck not in cache:
                ckfh.write(json.dumps(rec) + "\n")
                ckfh.flush()
                cache[ck] = rec
            ev = inflight_events.pop(ck, None)
            if ev is not None:
                ev.set()
            results.append(rec)
            state["processed"] += 1
            state["api_calls"] += 1
            state["consecutive_errors"] = 0
            state["billed_tokens"] += int(parsed.get("input_tokens") or 0)
            if estimate_cost_usd(state["billed_tokens"]) >= args.max_cost_usd:
                state["budget_halted"] = True
                stop_event.set()
            _emit_progress_locked()

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            inflight: set[concurrent.futures.Future] = set()
            max_inflight = max(args.workers * 4, 32)
            for pdf_path, items_for_pdf in by_pdf.items():
                if stop_event.is_set():
                    break
                rendered, rerrs = render_pdf_group(
                    pdf_path,
                    items_for_pdf,
                    dpi=args.dpi,
                    max_dim=args.max_dim,
                    grayscale=True,
                )
                for fp, pg, emsg in rerrs:
                    log_error("render", fp, pg, emsg)
                for item, raw, sha, img_size in rendered:
                    if stop_event.is_set():
                        break
                    # Avoid duplicate submission within the same run
                    run_key = f"{norm_path(item['file'])}#{item['page']}"
                    if run_key in seen_in_run:
                        continue
                    seen_in_run.add(run_key)
                    fut = pool.submit(process_rendered_page, item, raw, sha, img_size)
                    inflight.add(fut)
                    if len(inflight) >= max_inflight:
                        done, inflight = concurrent.futures.wait(
                            inflight, return_when=concurrent.futures.FIRST_COMPLETED
                        )
                        for df in done:
                            df.result()
            if inflight:
                for df in concurrent.futures.as_completed(inflight):
                    df.result()
    finally:
        ckfh.close()
        erfh.close()

    wall_s = time.perf_counter() - t_start
    summary = export_pilot_outputs(
        results,
        out_dir,
        parquet_name=parquet_name,
        summary_name=summary_name,
        queue_parquet_name=queue_parquet_name,
        min_agency_n=args.min_agency_n,
        total_raw_positives=raw_count,
        total_unique_positives=len(dedup),
        wall_seconds=wall_s,
        error_count=state["errors"],
    )
    flag = (
        " [HALTED AT BUDGET CAP]"
        if state["budget_halted"]
        else (" [HALTED ON CONSECUTIVE ERRORS]" if state["error_halted"] else "")
    )
    print(
        f"\nDONE in {wall_s:.1f}s ({len(results)/max(0.1, wall_s):.1f} pg/s) | "
        f"scored={len(results):,} (api={state['api_calls']:,}, cache={state['cache_hits']:,}, "
        f"err={state['errors']}) | exact_cost=${summary['exact_cost_usd']:.5f} "
        f"(billed_this_run=${summary['billed_this_run_usd']:.5f}, "
        f"tokens={summary['total_input_tokens']:,}){flag}"
    )
    print(
        f"Routing: clean_extractable={summary['routing']['clean_extractable_n']:,} "
        f"({summary['routing']['pct_clean_extractable']}%) | "
        f"filtered_out={summary['routing']['filtered_out_n']:,} "
        f"({summary['routing']['pct_filtered_out']}%)"
    )
    extra = f" and {out_dir / queue_parquet_name}" if queue_parquet_name else ""
    print(f"Wrote {out_dir / parquet_name}, {out_dir / summary_name}{extra}")
    return 1 if state["error_halted"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

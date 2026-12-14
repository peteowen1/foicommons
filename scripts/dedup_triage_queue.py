#!/usr/bin/env python3
"""Deduplicate triaged statistical table pages by rendered page SHA-256 and PDF doc_id.

Produces a canonical Phase 2 transcription queue that:
  1. Joins `to_transcribe_decisions.json` with `scores.jsonl` (for `sha256`),
     `data/catalogue/document_sources.csv` (preferred canonical `local_path` + `doc_id`),
     and `data/manifest_*.csv` (fallback `doc_id` for non-catalogue PDFs).
  2. Optionally hashes the 711 legacy rows whose `sha256` was null in `scores.jsonl`
     using local PDFium rendering at 72 DPI / 768px grayscale (zero API cost).
  3. Deduplicates by `page_sha256` (falling back to `(doc_id, page)` if unhashing),
     preferring canonical copies present in `document_sources.csv` (exact casing so
     `build_catalogue.py` resolves `doc_id`) and avoiding duplicate shared logs
     (e.g., `director-of-national-parks`).
  4. Excludes `(doc_id, page)` pairs already transcribed in `data/extract/vision/**/*.meta.json`.
  5. Writes:
     - `data/extract/vision/decisions_triage/to_transcribe_dedup.json`
     - `data/extract/vision/decisions_triage/dedup_summary.json`
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

csv.field_size_limit(min(sys.maxsize, 50_000_000))

ROOT = Path("C:/dev/foicommons")
DATA = ROOT / "data"
DEFAULT_TRIAGE_DIR = DATA / "extract" / "vision" / "decisions_triage"
DEFAULT_DOC_SOURCES = DATA / "catalogue" / "document_sources.csv"
DEFAULT_VISION_DIR = DATA / "extract" / "vision"

SHARED_DUPLICATE_SOURCES = {"director-of-national-parks"}


def norm_path(p: str) -> str:
    return p.replace("\\", "/").strip().lower()


def rel_path(p: str, root: Path = ROOT) -> str:
    s = p.replace("\\", "/").strip()
    r = root.as_posix().rstrip("/") + "/"
    if s.lower().startswith(r.lower()):
        return s[len(r):]
    return s


def load_canonical_agencies(data_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Map log_slug -> canonical agency_slug, and agency_slug -> agency name."""
    log_to_agency: dict[str, str] = {}
    agency_names: dict[str, str] = {}
    cat_dir = data_dir / "catalogue"
    logs_p = cat_dir / "logs.csv"
    ag_p = cat_dir / "agencies.csv"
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


def load_doc_sources(path: Path) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    """Return (norm_full_or_rel_path -> {doc_id, local_path, log_slug}, norm_rel -> exact local_path)."""
    by_norm: dict[str, dict[str, str]] = {}
    exact_rel: dict[str, str] = {}
    if not path.exists():
        return by_norm, exact_rel
    with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        for row in csv.DictReader(fh):
            lp = (row.get("local_path") or "").replace("\\", "/").strip()
            did = (row.get("doc_id") or "").strip()
            ls = (row.get("log_slug") or row.get("source") or "").strip()
            if not lp or not did:
                continue
            rec = {"doc_id": did, "local_path": lp, "log_slug": ls}
            n_rel = lp.lower()
            n_abs = norm_path(str(ROOT / lp))
            by_norm[n_rel] = rec
            by_norm[n_abs] = rec
            exact_rel[n_rel] = lp
    return by_norm, exact_rel


def load_manifest_doc_ids(data_dir: Path) -> dict[str, str]:
    """Fallback map of normalized local path -> PDF sha256 (`doc_id`) from data/manifest_*.csv."""
    out: dict[str, str] = {}
    for mf in sorted(data_dir.glob("manifest_*.csv")):
        with mf.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            for row in csv.DictReader(fh):
                lp = (row.get("local_path") or row.get("file") or "").replace("\\", "/").strip()
                sha = (row.get("sha256") or row.get("doc_id") or "").strip()
                if not lp or not sha:
                    continue
                out[lp.lower()] = sha
                out[norm_path(str(ROOT / lp))] = sha
    return out


def load_existing_vision_pages(vision_dir: Path, doc_sources: dict[str, dict[str, str]], manifest_ids: dict[str, str]) -> set[tuple[str, int]]:
    """Collect (doc_id, page) pairs already transcribed in data/extract/vision/**/*.meta.json."""
    done: set[tuple[str, int]] = set()
    if not vision_dir.exists():
        return done
    for mf in vision_dir.rglob("*.meta.json"):
        norm_mf = mf.as_posix().lower()
        if "/pilot/" in norm_mf or "/decisions_triage/" in norm_mf:
            continue
        try:
            meta = json.loads(mf.read_text(encoding="utf-8"))
        except Exception:
            continue
        sp = (meta.get("source_pdf") or "").replace("\\", "/").strip()
        if not sp:
            continue
        ds = doc_sources.get(sp.lower()) or doc_sources.get(norm_path(sp))
        did = ds["doc_id"] if ds else manifest_ids.get(sp.lower()) or manifest_ids.get(norm_path(sp)) or ""
        if not did:
            continue
        for pg in meta.get("pages") or []:
            try:
                done.add((did, int(pg)))
            except (TypeError, ValueError):
                pass
    return done


def load_scores_sha(scores_path: Path) -> dict[tuple[str, int], dict[str, Any]]:
    """Map (norm_path, page) -> {sha256, skip_reason, dedup_from} from scores.jsonl."""
    out: dict[tuple[str, int], dict[str, Any]] = {}
    if not scores_path.exists():
        return out
    with scores_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            f = r.get("file")
            pg = r.get("page")
            if not f or pg is None:
                continue
            out[(norm_path(f), int(pg))] = {
                "sha256": r.get("sha256"),
                "skip_reason": r.get("skip_reason"),
                "dedup_from": r.get("dedup_from"),
            }
    return out


def compute_missing_page_hashes(items: list[dict[str, Any]], dpi: int = 72, max_dim: int = 768) -> int:
    """Compute exact 72-DPI 768px grayscale JPEG SHA-256 for rows missing sha256 (matching triage script)."""
    by_pdf: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items:
        if not it.get("page_sha256"):
            by_pdf[it["file"]].append(it)
    if not by_pdf:
        return 0

    import pypdfium2 as pdfium
    from PIL import Image

    computed = 0
    scale = dpi / 72.0
    for pdf_path, rows in by_pdf.items():
        if not Path(pdf_path).exists():
            continue
        try:
            doc = pdfium.PdfDocument(pdf_path)
            n_pages = len(doc)
            for it in rows:
                p = int(it["page"])
                if p < 1 or p > n_pages:
                    continue
                page = doc[p - 1]
                bm = page.render(scale=scale)
                img = bm.to_pil().convert("L")
                if max(img.size) > max_dim:
                    img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=85)
                it["page_sha256"] = hashlib.sha256(buf.getvalue()).hexdigest()
                computed += 1
            doc.close()
        except Exception:
            continue
    return computed


def choose_canonical(group: list[dict[str, Any]]) -> dict[str, Any]:
    """Select the canonical record from a duplicate group.

    Priority:
      1. Present in `document_sources.csv` (so `build_catalogue.py` resolves `doc_id`).
      2. Not in `SHARED_DUPLICATE_SOURCES` (`director-of-national-parks`).
      3. Non-empty `reference` and non-empty `title`.
      4. Highest `p_stats`, then stable `(source, file, page)` tie-break.
    """
    def rank_key(r: dict[str, Any]) -> tuple[int, int, int, int, float, str, str, int]:
        return (
            0 if r.get("in_catalogue") else 1,
            1 if (r.get("source") or "").lower() in SHARED_DUPLICATE_SOURCES else 0,
            0 if (r.get("reference") or "").strip() else 1,
            0 if (r.get("title") or "").strip() else 1,
            -float(r.get("p_stats") or 0.0),
            (r.get("source") or "").lower(),
            r.get("file", ""),
            int(r.get("page", 0)),
        )

    return min(group, key=rank_key)


def deduplicate_records(
    raw_items: list[dict[str, Any]],
    scores_meta: dict[tuple[str, int], dict[str, Any]],
    doc_sources: dict[str, dict[str, str]],
    manifest_ids: dict[str, str],
    existing_vision: set[tuple[str, int]],
    hash_missing: bool = False,
    log_to_agency: dict[str, str] | None = None,
    agency_names: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    log_to_agency = log_to_agency or {}
    agency_names = agency_names or {}
    enriched: list[dict[str, Any]] = []
    for r in raw_items:
        f_orig = (r.get("file") or "").replace("\\", "/").strip()
        pg = int(r["page"])
        nk = (norm_path(f_orig), pg)
        sm = scores_meta.get(nk, {})
        rp = rel_path(f_orig)
        ds = doc_sources.get(rp.lower()) or doc_sources.get(norm_path(f_orig))
        if ds:
            canon_rel = ds["local_path"]
            canon_abs = (ROOT / canon_rel).as_posix()
            did = ds["doc_id"]
            in_cat = True
            log_slug = ds.get("log_slug") or r.get("source", "")
        else:
            canon_rel = rp
            canon_abs = f_orig
            did = manifest_ids.get(rp.lower()) or manifest_ids.get(norm_path(f_orig)) or ""
            in_cat = False
            log_slug = r.get("source", "")
        ag_slug = log_to_agency.get(log_slug, log_slug)
        ag_name = agency_names.get(ag_slug, ag_slug)
        enriched.append({
            "file": canon_abs,
            "rel_path": canon_rel,
            "source": r.get("source", ""),
            "log_slug": log_slug,
            "canonical_agency_slug": ag_slug,
            "canonical_agency": ag_name,
            "reference": r.get("reference", ""),
            "title": r.get("title", ""),
            "page": pg,
            "kind": r.get("kind", "stats"),
            "p_pos": float(r.get("p_pos") or 0.0),
            "p_stats": float(r.get("p_stats") or 0.0),
            "p_chart": float(r.get("p_chart") or 0.0),
            "doc_id": did,
            "in_catalogue": in_cat,
            "page_sha256": r.get("sha256") or sm.get("sha256"),
        })

    hashed_now = compute_missing_page_hashes(enriched) if hash_missing else 0

    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in enriched:
        sha = it.get("page_sha256")
        if sha:
            key = f"sha:{sha}"
        elif it["doc_id"]:
            key = f"doc:{it['doc_id']}#p{it['page']}"
        else:
            key = f"path:{norm_path(it['file'])}#p{it['page']}"
        groups[key].append(it)

    dedup_all: list[dict[str, Any]] = []
    already_done = 0
    for key, grp in groups.items():
        canon = choose_canonical(grp)
        # Check if ANY copy in the duplicate group was already vision-extracted
        done_hit = any((g["doc_id"], g["page"]) in existing_vision for g in grp if g["doc_id"])
        if done_hit:
            already_done += 1
            continue
        aliases = [
            {"file": g["rel_path"], "source": g["source"], "page": g["page"], "doc_id": g["doc_id"]}
            for g in grp
            if not (g["rel_path"] == canon["rel_path"] and g["page"] == canon["page"])
        ]
        dedup_all.append({
            "dedup_key": key,
            "page_sha256": canon["page_sha256"],
            "doc_id": canon["doc_id"],
            "file": canon["file"],
            "rel_path": canon["rel_path"],
            "in_catalogue": canon["in_catalogue"],
            "source": canon["source"],
            "log_slug": canon["log_slug"],
            "canonical_agency_slug": canon["canonical_agency_slug"],
            "canonical_agency": canon["canonical_agency"],
            "reference": canon["reference"],
            "title": canon["title"],
            "page": canon["page"],
            "p_pos": canon["p_pos"],
            "p_stats": canon["p_stats"],
            "p_chart": canon["p_chart"],
            "duplicate_count": len(grp),
            "aliases": aliases,
        })

    dedup_all.sort(key=lambda r: (r["canonical_agency_slug"], r["rel_path"], r["page"]))

    by_source = Counter(r["source"] for r in dedup_all)
    by_agency = Counter(r["canonical_agency_slug"] for r in dedup_all)
    bands = {
        "p_stats_ge_0.50": sum(1 for r in dedup_all if r["p_stats"] >= 0.50),
        "p_stats_ge_0.70": sum(1 for r in dedup_all if r["p_stats"] >= 0.70),
        "p_stats_ge_0.80": sum(1 for r in dedup_all if r["p_stats"] >= 0.80),
        "p_stats_ge_0.90": sum(1 for r in dedup_all if r["p_stats"] >= 0.90),
        "p_stats_ge_0.95": sum(1 for r in dedup_all if r["p_stats"] >= 0.95),
    }
    summary = {
        "raw_stats_pages": len(raw_items),
        "hashed_legacy_null_pages": hashed_now,
        "unique_stats_pages": len(groups),
        "duplicates_removed": len(raw_items) - len(groups),
        "already_vision_extracted": already_done,
        "remaining_to_transcribe": len(dedup_all),
        "remaining_unique_pdfs": len({r["doc_id"] or r["rel_path"] for r in dedup_all}),
        "in_catalogue_count": sum(1 for r in dedup_all if r["in_catalogue"]),
        "missing_page_sha256": sum(1 for r in dedup_all if not r["page_sha256"]),
        "score_bands": bands,
        "by_canonical_agency": dict(by_agency.most_common()),
        "by_source": dict(by_source.most_common()),
    }
    return dedup_all, summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Deduplicate triaged FOI stats pages by SHA-256 and doc_id")
    ap.add_argument("--triage-dir", type=Path, default=DEFAULT_TRIAGE_DIR)
    ap.add_argument("--doc-sources", type=Path, default=DEFAULT_DOC_SOURCES)
    ap.add_argument("--vision-dir", type=Path, default=DEFAULT_VISION_DIR)
    ap.add_argument("--no-hash-missing", action="store_true", help="Skip computing PDFium page sha256 for null-hash rows")
    args = ap.parse_args(argv)

    raw_path = args.triage_dir / "to_transcribe_decisions.json"
    scores_path = args.triage_dir / "scores.jsonl"
    raw_items = json.loads(raw_path.read_text(encoding="utf-8"))
    scores_meta = load_scores_sha(scores_path)
    doc_sources, _ = load_doc_sources(args.doc_sources)
    log_to_agency, agency_names = load_canonical_agencies(DATA)
    manifest_ids = load_manifest_doc_ids(DATA)
    existing_vision = load_existing_vision_pages(args.vision_dir, doc_sources, manifest_ids)

    dedup, summary = deduplicate_records(
        raw_items=raw_items,
        scores_meta=scores_meta,
        doc_sources=doc_sources,
        manifest_ids=manifest_ids,
        existing_vision=existing_vision,
        hash_missing=not args.no_hash_missing,
        log_to_agency=log_to_agency,
        agency_names=agency_names,
    )

    out_queue = args.triage_dir / "to_transcribe_dedup.json"
    out_summary = args.triage_dir / "dedup_summary.json"
    out_queue.write_text(json.dumps(dedup, indent=1), encoding="utf-8")
    out_summary.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(
        f"DEDUP COMPLETE | raw={summary['raw_stats_pages']} -> unique={summary['unique_stats_pages']} "
        f"(-{summary['duplicates_removed']} dups) -> remaining={summary['remaining_to_transcribe']} "
        f"across {summary['remaining_unique_pdfs']} PDFs "
        f"(already_extracted={summary['already_vision_extracted']}, "
        f"hashed_legacy={summary['hashed_legacy_null_pages']}, "
        f"in_catalogue={summary['in_catalogue_count']}/{summary['remaining_to_transcribe']})"
    )
    print(f"Wrote {out_queue} and {out_summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

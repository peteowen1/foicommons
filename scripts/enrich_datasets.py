#!/usr/bin/env python3
"""Batched ultra-cheap Gemini 3.5 Flash-Lite (Flex) dataset enricher for v2 FOI datasets.

Reads `data/public/catalog_slim.json` + first 3 rows of each dataset JSON, batches 25
datasets per `gemini-3.5-flash-lite` Flex call (~$0.00004/dataset, ~$0.08 for 2,000 datasets!),
and appends structured plain-English `takeaway` (1 concise factual sentence grounded ONLY in the
visible headers/sample rows) + `topics` (2-4 short tags) into:
  `data/extract/vision/dataset_enrichments.jsonl` (resumable checkpoint).

Usage:
  uv run --with google-genai --with pydantic python scripts/enrich_datasets.py --limit 25  # smoke-test!
  uv run --with google-genai --with pydantic python scripts/enrich_datasets.py             # full batch
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent.parent
PUBLIC_DIR = ROOT / "data" / "public"
CKPT_PATH = ROOT / "data" / "extract" / "vision" / "dataset_enrichments.jsonl"

MODEL = "gemini-3.5-flash-lite"
FLEX_IN_PER_M = 0.15
FLEX_OUT_PER_M = 1.25


class DatasetNote(BaseModel):
    id: str = Field(description="Exact dataset id from input")
    takeaway: str = Field(description="One crisp plain-English phrase/sentence (<=130 chars) explaining what the table measures, starting directly with the subject (NEVER start with 'This table shows' or 'This dataset provides'). Strictly grounded in title/columns/sample rows.")
    topics: list[str] = Field(description="2 to 4 short lowercase topic tags (e.g. 'medicare', 'consultancies', 'welfare', 'defence', 'housing')")


class BatchEnrichment(BaseModel):
    items: list[DatasetNote]


def load_ckpt(path: Path) -> dict[str, dict[str, Any]]:
    done: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return done
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            if rec.get("id"):
                done[rec["id"]] = rec
        except Exception:
            continue
    return done


def build_batch_prompt(batch: list[dict[str, Any]]) -> str:
    lines = [
        "For each Australian Government FOI statistical dataset below, write:",
        "1. `takeaway`: ONE crisp plain-English sentence (<=140 chars) explaining what the table shows so a reader immediately knows if it's relevant. Ground ONLY in the given title, agency, columns, and sample rows; never invent figures.",
        "2. `topics`: 2-4 concise lowercase topic tags.",
        "",
        "Datasets:",
    ]
    for item in batch:
        lines.append(json.dumps(item, ensure_ascii=False))
    return "\n".join(lines)


def enrich_batch(batch: list[dict[str, Any]], api_key: str | None = None) -> tuple[list[dict[str, Any]], float]:
    from google import genai

    client = genai.Client(api_key=api_key) if api_key else genai.Client()
    prompt = build_batch_prompt(batch)
    for attempt in range(4):
        try:
            resp = client.interactions.create(
                model=MODEL,
                input=prompt,
                service_tier="flex",
                generation_config={"thinking_level": "minimal"},
                response_format=BatchEnrichment.model_json_schema(),
                store=False,
            )
            txt = getattr(resp, "output_text", None) or ""
            if not txt and getattr(resp, "outputs", None):
                txt = "\n".join(getattr(o, "text", "") or "" for o in resp.outputs)
            parsed = BatchEnrichment.model_validate_json(txt)
            usage = getattr(resp, "usage", None)
            in_tok = int(getattr(usage, "total_input_tokens", 0) or getattr(usage, "input_tokens", 0) or 0)
            out_tok = int(getattr(usage, "total_output_tokens", 0) or getattr(usage, "output_tokens", 0) or 0)
            cost = (in_tok * FLEX_IN_PER_M + out_tok * FLEX_OUT_PER_M) / 1e6
            return [x.model_dump() for x in parsed.items], cost
        except Exception:
            if attempt < 3:
                time.sleep(2 * (2**attempt))
                continue
            raise
    return [], 0.0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Enrich v2 FOI datasets with plain-English takeaways & topic tags")
    ap.add_argument("--limit", type=int, default=0, help="Max new datasets to enrich (0 = all)")
    ap.add_argument("--batch-size", type=int, default=25)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--max-cost-usd", type=float, default=1.00)
    args = ap.parse_args(argv)

    cat_path = PUBLIC_DIR / "catalog_slim.json"
    if not cat_path.exists():
        print("ERROR: data/public/catalog_slim.json missing. Run scripts/export_public_data.py first.", file=sys.stderr)
        return 1

    cat = json.loads(cat_path.read_text(encoding="utf-8"))
    done = load_ckpt(CKPT_PATH)
    todo: list[dict[str, Any]] = []
    for t in cat.get("tables", []):
        if t["id"] in done:
            continue
        ds_p = PUBLIC_DIR / t["dataset_json"]
        cols, sample_rows = [], []
        if ds_p.exists():
            ds = json.loads(ds_p.read_text(encoding="utf-8"))
            cols = (ds.get("cols") or [])[:10]
            sample_rows = [r[:10] for r in (ds.get("rows") or [])[:3]]
        todo.append({
            "id": t["id"],
            "agency": t["agency"],
            "date": t["date"],
            "title": t["title"][:160],
            "units": t.get("units", "")[:60],
            "rows": t["rows"],
            "cols": cols,
            "sample": sample_rows,
        })
        if args.limit and len(todo) >= args.limit:
            break

    print(f"ENRICH QUEUE | todo={len(todo)} (already_done={len(done)}) | batch_size={args.batch_size} | model={MODEL} (flex)")
    if not todo:
        return 0

    CKPT_PATH.parent.mkdir(parents=True, exist_ok=True)
    batches = [todo[i : i + args.batch_size] for i in range(0, len(todo), args.batch_size)]
    total_cost = 0.0
    written = 0
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")

    with CKPT_PATH.open("a", encoding="utf-8") as fh:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = [pool.submit(enrich_batch, b, api_key) for b in batches]
            for idx, fut in enumerate(as_completed(futs), 1):
                items, cost = fut.result()
                total_cost += cost
                for rec in items:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    written += 1
                fh.flush()
                if idx % 5 == 0 or idx == len(batches):
                    print(f"  BATCH {idx}/{len(batches)} | enriched={written} | cost=${total_cost:.4f}")
                if total_cost >= args.max_cost_usd:
                    print(f"STOP: reached --max-cost-usd ${args.max_cost_usd:.2f}")
                    break

    print(f"ENRICH DONE | newly_enriched={written} | total_ckpt={len(done)+written} | run_cost=${total_cost:.4f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

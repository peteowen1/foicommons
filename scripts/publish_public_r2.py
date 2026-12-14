"""Publish foicommons data/public/ artifacts to Cloudflare R2 (inthegame-data/foicommons/).

Never uploads raw PDFs or private caches — strictly uploads the curated
data/public/ release bundle (manifest.json, explorer_index.json, *.parquet,
and verified_csv/*.csv) via the Cloudflare R2 REST API using CLOUDFLARE_R2_TOKEN
(falling back to CLOUDFLARE_API_TOKEN) and CLOUDFLARE_ACCOUNT_ID.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PUBLIC_DIR = ROOT / "data" / "public"
UNFINISHED_MARKER = ".export_unfinished"  # written by export_public_data.py; same name there
UPLOAD_STATE = ROOT / "data" / "public" / ".r2_uploaded_sha256.json"

CONTENT_TYPES = {
    ".json": "application/json; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".parquet": "application/vnd.apache.parquet",
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_files(public_dir: Path, include_csvs: bool = True) -> list[tuple[Path, str]]:
    files: list[tuple[Path, str]] = []
    for name in (
        "manifest.json",
        "catalog_slim.json",
        "explorer_index.json",
        "quality_audit.json",
        "oaic_scorecard.json",
        "oaic_scorecard.parquet",
        "anao_audits.json",
        "anao_audits.parquet",
        "agencies.parquet",
        "requests.parquet",
        "tables.parquet",
        "verified_facts.parquet",
    ):
        p = public_dir / name
        if p.exists() and p.is_file():
            files.append((p, name))
    if include_csvs:
        csv_dir = public_dir / "verified_csv"
        if csv_dir.exists():
            for p in sorted(csv_dir.glob("*.csv")):
                files.append((p, f"verified_csv/{p.name}"))
        ds_dir = public_dir / "datasets"
        if ds_dir.exists():
            for p in sorted(ds_dir.glob("*.json")):
                files.append((p, f"datasets/{p.name}"))
    return files


def upload_one(
    account_id: str,
    token: str,
    bucket: str,
    prefix: str,
    path: Path,
    rel_key: str,
) -> tuple[str, int]:
    key = f"{prefix.strip('/')}/{rel_key}"
    quoted_key = urllib.parse.quote(key, safe="/")
    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/r2/buckets/{bucket}/objects/{quoted_key}"
    ctype = CONTENT_TYPES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    cache_ctrl = "public, max-age=300" if path.suffix.lower() == ".json" else "public, max-age=3600"
    data = path.read_bytes()
    for attempt in range(5):
        req = urllib.request.Request(
            url,
            data=data,
            method="PUT",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": ctype,
                "Cache-Control": cache_ctrl,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                resp.read()
                return rel_key, len(data)
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and attempt < 4:
                time.sleep(1.5 * (2**attempt))
                continue
            raise
        except Exception:
            if attempt < 4:
                time.sleep(1.5 * (2**attempt))
                continue
            raise


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Upload data/public/ to Cloudflare R2")
    ap.add_argument("--bucket", default="inthegame-data")
    ap.add_argument("--prefix", default="foicommons")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--force", action="store_true", help="Upload even if local SHA-256 cache matches")
    ap.add_argument("--no-csvs", action="store_true", help="Skip verified_csv/*.csv (upload core bundle only)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    token = (os.environ.get("CLOUDFLARE_R2_TOKEN") or os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    if not args.dry_run and (not account_id or not token):
        print("ERROR: CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_R2_TOKEN (or CLOUDFLARE_API_TOKEN) are required", file=sys.stderr)
        return 2

    if (PUBLIC_DIR / UNFINISHED_MARKER).exists():
        print(f"ERROR: {PUBLIC_DIR / UNFINISHED_MARKER} exists: the last export stopped part-way or failed its "
              "personal-information check, so these files may be unscreened. Rerun scripts/export_public_data.py "
              "until it completes; nothing was uploaded.", file=sys.stderr)
        return 1
    files = collect_files(PUBLIC_DIR, include_csvs=not args.no_csvs)
    if not files:
        print("ERROR: no public artifacts found in data/public/. Run scripts/export_public_data.py first.", file=sys.stderr)
        return 1

    prev_hashes: dict[str, str] = {}
    # Always load the record, also under --force: --force decides what to upload, not what is remembered.
    # (Before 10 December 2026 `--no-csvs --force` rewrote the record with only the 12 files it uploaded,
    # so the next full run wanted to upload all 11,458 again.)
    if UPLOAD_STATE.exists():
        try:
            prev_hashes = json.loads(UPLOAD_STATE.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"WARNING: upload record {UPLOAD_STATE} unreadable ({exc}); every file will be uploaded", file=sys.stderr)
            prev_hashes = {}

    to_upload: list[tuple[Path, str, str]] = []
    new_hashes = dict(prev_hashes)
    for path, rel_key in files:
        digest = sha256_file(path)
        if args.force or prev_hashes.get(rel_key) != digest:
            to_upload.append((path, rel_key, digest))

    total_bytes = sum(p.stat().st_size for p, _, _ in to_upload)
    print(f"Found {len(files)} public files; {len(to_upload)} to upload ({total_bytes / 1e6:.2f} MB) -> r2://{args.bucket}/{args.prefix}/")
    if args.dry_run or not to_upload:
        return 0

    uploaded = 0
    failed = 0

    def save_state() -> None:
        tmp = UPLOAD_STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(new_hashes, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(UPLOAD_STATE)

    def upload_retry(p: Path, rel: str) -> tuple[str, int]:
        # 230 of 5,729 uploads failed on the first try on 10 December 2026 and all passed on a rerun
        for attempt in range(3):
            try:
                return upload_one(account_id, token, args.bucket, args.prefix, p, rel)
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(2 * (attempt + 1))
        raise AssertionError("unreachable")

    # Data files first, then the index files that point at them (manifest, catalogue, parquet), and the
    # index files only if every data file went up: a reader never sees an index ahead of its data.
    is_data = lambda rel: rel.startswith(("verified_csv/", "datasets/"))  # noqa: E731
    phases = [[t for t in to_upload if is_data(t[1])], [t for t in to_upload if not is_data(t[1])]]
    for n_phase, batch in enumerate(phases):
        if n_phase == 1 and failed:
            print(f"  {failed} data files failed: index files NOT uploaded ({len(batch)} held back). Rerun to finish.",
                  file=sys.stderr)
            break
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futs = {pool.submit(upload_retry, p, rel): (rel, dig) for p, rel, dig in batch}
            for fut in concurrent.futures.as_completed(futs):
                rel, dig = futs[fut]
                try:
                    _, nbytes = fut.result()
                    new_hashes[rel] = dig
                    uploaded += 1
                    if uploaded % 100 == 0 or uploaded == len(to_upload) or not rel.startswith("verified_csv/"):
                        print(f"  [{uploaded}/{len(to_upload)}] OK {rel} ({nbytes:,} B)")
                    if uploaded % 200 == 0:
                        save_state()   # a killed run keeps what it finished; the rerun uploads only the rest
                except Exception as exc:
                    failed += 1
                    print(f"  FAIL {rel}: {exc}", file=sys.stderr)

    save_state()
    print(f"Done: {uploaded} uploaded, {failed} failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

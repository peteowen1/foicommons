"""Delete keys from r2://inthegame-data/foicommons/ that the public export no longer produces.

publish_public_r2.py only uploads, so a table that stops qualifying stays public until it is
deleted here. Destructive: needs a key list written by a person (see data/pii/), refuses a key
the current data/public still holds, and does nothing without --yes.

  python -P scripts/delete_stale_r2.py data/pii/r2_stale_keys_<date>.json          (dry run)
  python -P scripts/delete_stale_r2.py data/pii/r2_stale_keys_<date>.json --yes
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PUBLIC_DIR = ROOT / "data" / "public"
UPLOAD_STATE = PUBLIC_DIR / ".r2_uploaded_sha256.json"
DELETABLE = ("verified_csv/", "datasets/")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("key_list", type=Path, help="JSON list of keys relative to the prefix")
    ap.add_argument("--bucket", default="inthegame-data")
    ap.add_argument("--prefix", default="foicommons")
    ap.add_argument("--yes", action="store_true", help="actually delete")
    args = ap.parse_args(argv)

    keys = json.loads(args.key_list.read_text(encoding="utf-8"))
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        print("ERROR: key list must be a JSON list of strings", file=sys.stderr)
        return 2
    bad = [k for k in keys if not k.startswith(DELETABLE) or ".." in k]
    still_local = [k for k in keys if (PUBLIC_DIR / k).exists()]
    if bad:
        print(f"ERROR: {len(bad)} keys are outside {DELETABLE}; refusing (first: {bad[0]})", file=sys.stderr)
        return 2
    if still_local:
        print(f"ERROR: {len(still_local)} keys are still in data/public, so the export still produces them "
              f"(first: {still_local[0]}). Run the export first; refusing.", file=sys.stderr)
        return 2
    if args.prefix.strip("/") != "foicommons":
        print("ERROR: this script only deletes under foicommons/", file=sys.stderr)
        return 1
    print(f"{len(keys)} keys to delete from r2://{args.bucket}/{args.prefix}/")
    if not args.yes:
        print("dry run: pass --yes to delete")
        return 0

    account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    token = (os.environ.get("CLOUDFLARE_R2_TOKEN") or os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    if not account_id or not token:
        print("ERROR: CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_R2_TOKEN are required", file=sys.stderr)
        return 2
    state = json.loads(UPLOAD_STATE.read_text(encoding="utf-8")) if UPLOAD_STATE.exists() else {}
    deleted, failed = 0, 0
    for k in keys:
        key = urllib.parse.quote(f"{args.prefix.strip('/')}/{k}", safe="/")
        url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/r2/buckets/{args.bucket}/objects/{key}"
        req = urllib.request.Request(url, method="DELETE", headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                resp.read()
            deleted += 1
            state.pop(k, None)
        except urllib.error.HTTPError as exc:
            failed += 1
            print(f"  FAIL {k}: HTTP {exc.code}", file=sys.stderr)
        except Exception as exc:  # network error: report it and carry on with the rest
            failed += 1
            print(f"  FAIL {k}: {exc}", file=sys.stderr)
        if deleted and deleted % 100 == 0:
            UPLOAD_STATE.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
            print(f"  {deleted} deleted")
    UPLOAD_STATE.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    print(f"Done: {deleted} deleted, {failed} failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

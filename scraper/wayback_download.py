"""Download every archived mdswim.org upload (PDFs + zips) from Wayback
as a local source-of-truth archive, with a sha256 manifest.

Layout: data/raw/wayback/archive/<uploads/YYYY/MM/filename>
Manifest: data/raw/wayback/manifest.json (resumable).
"""
import hashlib
import json
import os
import time

import requests

ROOT = os.path.join(os.path.dirname(__file__), "..", "data", "raw", "wayback")
ARCHIVE = os.path.join(ROOT, "archive")
MANIFEST = os.path.join(ROOT, "manifest.json")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}


def inventory():
    rows = []
    for name in ("wayback_cdx_pdfs.json", "wayback_cdx_zips.json"):
        path = os.path.join(ROOT, "..", "calendar", name)
        rows += json.load(open(path))[1:]
    return rows


def main():
    os.makedirs(ARCHIVE, exist_ok=True)
    manifest = {}
    if os.path.exists(MANIFEST):
        manifest = json.load(open(MANIFEST))
    rows = inventory()
    print(f"{len(rows)} files in inventory, {len(manifest)} already in manifest",
          flush=True)
    ok = skip = fail = 0
    for ts, orig, *_ in rows:
        rel = orig.split("wp-content/uploads/")[-1]
        dest = os.path.join(ARCHIVE, rel)
        if rel in manifest and os.path.exists(dest):
            skip += 1
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        url = f"https://web.archive.org/web/{ts}id_/{orig}"
        got = False
        for attempt in range(3):
            try:
                r = requests.get(url, timeout=180, headers=UA)
                if r.status_code == 200 and len(r.content) > 100:
                    with open(dest, "wb") as f:
                        f.write(r.content)
                    manifest[rel] = {
                        "original": orig, "capture": ts,
                        "bytes": len(r.content),
                        "sha256": hashlib.sha256(r.content).hexdigest(),
                    }
                    ok += 1
                    got = True
                else:
                    print("BAD", r.status_code, rel, flush=True)
                break
            except Exception as e:
                if attempt == 2:
                    print("FAIL", rel, type(e).__name__, flush=True)
                time.sleep(5)
        if not got:
            fail += 1
        if (ok + fail) % 25 == 0:
            json.dump(manifest, open(MANIFEST, "w"), indent=1)
            print(f"progress ok={ok} skip={skip} fail={fail}", flush=True)
        time.sleep(1)
    json.dump(manifest, open(MANIFEST, "w"), indent=1)
    print(f"DONE downloaded={ok} skipped={skip} failed={fail} "
          f"manifest={len(manifest)}", flush=True)


if __name__ == "__main__":
    main()

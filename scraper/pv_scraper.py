"""Potomac Valley (PVS) results scraper + bundle builder.

Source: https://www.pvswim.org/results-2526 / results-2627 (Wix table:
date | meet name | Results PDF | TM Results zip). TM zips contain a
Hy-Tek CL2 (no birthdates; hashed USS IDs; team codes PV-prefixed,
lsc=PV). Downloads are cached under data/raw/pv/<season>/ (gitignored).

Usage:
    python -m scraper.pv_scraper scrape 2025-2026   # download + parse + report
    python -m scraper.pv_scraper bundle 2025-2026   # write bundle JSON + zip
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import zipfile

import requests

from swim_parser.cl2_parser import parse_cl2_file

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PV_DIR = os.path.join(ROOT, "data", "raw", "pv")
SEASON_SLUGS = {"2025-2026": "results-2526", "2026-2027": "results-2627"}
HEADERS = {"User-Agent": "Mozilla/5.0"}


def fetch(session: requests.Session, url: str, dest: str) -> bool:
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        return True
    for attempt in range(5):
        try:
            r = session.get(url, timeout=90)
            if r.status_code == 200 and len(r.content) > 100:
                with open(dest, "wb") as f:
                    f.write(r.content)
                return True
            print(f"  HTTP {r.status_code} {url}")
            return False
        except Exception as e:
            print(f"  retry {attempt} {url}: {e}")
            time.sleep(3)
    return False


def parse_season_page(html: str) -> list[dict]:
    """Extract meet rows: date text, name, results-pdf url, tm-zip url."""
    meets = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        if len(cells) < 3:
            continue

        def text(cell: str) -> str:
            return re.sub(r"<[^>]+>", "", cell).strip()

        def href(cell: str) -> str | None:
            m = re.search(r'href="([^"]+)"', cell)
            return m.group(1) if m else None

        date_text, name = text(cells[0]), text(cells[1])
        if not name or name.lower() in ("meet", "meet name"):
            continue
        links = [href(c) for c in cells[2:]]
        tm = next((u for u in links if u and u.endswith(".zip")), None)
        pdf = next((u for u in links if u and u.endswith("-results.pdf")), None)
        meets.append({"date_text": date_text, "name": name, "tm_url": tm, "pdf_url": pdf})
    return meets


def scrape(season: str) -> list[dict]:
    slug = SEASON_SLUGS[season]
    season_dir = os.path.join(PV_DIR, season)
    os.makedirs(season_dir, exist_ok=True)
    session = requests.Session()
    session.headers.update(HEADERS)

    page_path = os.path.join(PV_DIR, f"{slug}.html")
    if not fetch(session, f"https://www.pvswim.org/{slug}", page_path):
        raise SystemExit(f"could not fetch {slug}")
    meets = parse_season_page(open(page_path, encoding="utf-8").read())
    print(f"{season}: {len(meets)} meet rows on page")

    manifest = []
    for i, m in enumerate(meets, 1):
        entry = dict(m, status="no-file", results=0, cl2=None)
        url = m["tm_url"] or m["pdf_url"]
        if url:
            fname = url.split("/")[-1]
            dest = os.path.join(season_dir, fname)
            if fetch(session, url, dest):
                entry["file"] = fname
                entry["status"] = "downloaded"
            else:
                entry["status"] = "download-failed"
            time.sleep(1)  # gentle: ~1 req/s
        manifest.append(entry)
        print(f"[{i}/{len(meets)}] {m['date_text']} {m['name'][:45]} -> {entry['status']}")

    with open(os.path.join(season_dir, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=1)
    return manifest


def parse_meets(season: str) -> tuple[list[dict], list[dict]]:
    """Parse downloaded files into ingest-format meet dicts."""
    season_dir = os.path.join(PV_DIR, season)
    manifest = json.load(open(os.path.join(season_dir, "manifest.json")))
    parsed, problems = [], []
    seen_files = set()
    for entry in manifest:
        if entry["status"] != "downloaded":
            problems.append(entry)
            continue
        if entry["file"] in seen_files:  # page lists some meets twice
            problems.append(dict(entry, status="duplicate-row-skipped"))
            continue
        seen_files.add(entry["file"])
        path = os.path.join(season_dir, entry["file"])
        try:
            if path.endswith(".zip"):
                with zipfile.ZipFile(path) as z:
                    cl2_names = [n for n in z.namelist() if n.lower().endswith(".cl2")]
                    if not cl2_names:
                        raise ValueError(f"no CL2 in zip: {z.namelist()}")
                    extract_dir = os.path.join(season_dir, "cl2")
                    os.makedirs(extract_dir, exist_ok=True)
                    z.extract(cl2_names[0], extract_dir)
                    cl2_path = os.path.join(extract_dir, cl2_names[0])
                data = parse_cl2_file(cl2_path)
            else:  # PDF-only meet
                from swim_parser.pdf_parser import parse_pdf_file

                data = parse_pdf_file(path)
        except Exception as e:
            entry = dict(entry, status=f"parse-failed: {e}")
            problems.append(entry)
            continue
        data["meet"]["lsc"] = "PV"
        data["source_file"] = entry["file"]
        entry["results"] = data["total_results"]
        entry["parsed_name"] = data["meet"]["name"]
        entry["start_date"] = data["meet"]["start_date"]
        entry["course"] = data["meet"]["course"]
        parsed.append(data)
    return parsed, problems


def bundle(season: str) -> str:
    """Write ingest bundle JSON + zip under data/raw/pv/bundles/."""
    parsed, problems = parse_meets(season)
    out_dir = os.path.join(PV_DIR, "bundles")
    os.makedirs(out_dir, exist_ok=True)
    su = season.replace("-", "_")
    json_path = os.path.join(out_dir, f"pv_{su}.json")
    with open(json_path, "w") as f:
        json.dump(parsed, f)
    zip_path = os.path.join(out_dir, f"pv_{su}.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(json_path, arcname=f"pv_{su}.json")
    total = sum(p["total_results"] for p in parsed)
    print(f"{season}: bundle {len(parsed)} meets, {total} results -> {zip_path}")
    for p in problems:
        print("  PROBLEM:", p["date_text"], p["name"], p["status"])
    return zip_path


if __name__ == "__main__":
    cmd, season = sys.argv[1], sys.argv[2]
    if cmd == "scrape":
        scrape(season)
    elif cmd == "bundle":
        bundle(season)
    elif cmd == "parse":
        parsed, problems = parse_meets(season)
        total = sum(p["total_results"] for p in parsed)
        print(f"{season}: {len(parsed)} meets parsed, {total} results")
        for p in problems:
            print("  PROBLEM:", p["date_text"], p["name"], p["status"])
    else:
        raise SystemExit(__doc__)

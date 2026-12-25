from __future__ import annotations

"""
Build per-season JSON bundles from web-found Hy-Tek results PDFs
(data/raw/webfound/, downloaded 2026-12-24 from host-club sites,
mostly NAAC's upload area, after a SwimmerStats comparison showed
these meets missing from the DB).

All 20 PDFs were parsed and fuzzy-matched against DB meets
(name tokens within 5 days); none duplicate an existing meet,
including the 3 extras found incidentally. Output:
data/raw/webfound/bundles/pdf_<season>.zip, uploaded to GitHub
Release tag pdf-results-v2; ingested by
.github/workflows/pdf_ingest.yml (bundle_tag input), seasons in
chronological order.
"""
import glob
import json
import os
import sys
import zipfile
from collections import defaultdict

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from swim_parser.pdf_parser import parse_pdf_file, _norm_name
from swim_parser.cl2_parser import parse_cl2_file
from scraper.pdf_results_bundle import _season

SRC = "data/raw/webfound"
OUT = "data/raw/webfound/bundles"

# Headers carry a sanction number but no date range; dates from
# SwimmerStats meet listing (verified 2026-12-24).
OVERRIDE = {
    f"{SRC}/2019-02-28_MD_14U_Championships_results.pdf":
        ("2019 Maryland LSC 14 & U Championships",
         "2019-02-28", "2019-03-03"),
    f"{SRC}/2019-12-06_NBAC_RAC_Holiday_results.pdf":
        ("2019 NBAC/RAC Holiday Meet", "2019-12-06", "2019-12-08"),
    f"{SRC}/2019-12-12_NBAC_Christmas_Invitational_results.pdf":
        ("2019 NBAC 46th Annual Christmas Invitational",
         "2019-12-12", "2019-12-15"),
}


def build_team_map():
    team_map = {}
    for t in json.load(open(f"{SRC}/work/db_teams.json")):
        team_map.setdefault(_norm_name(t["name"]), (t["code"], t["lsc"]))
    for f in glob.glob("data/raw/wayback/cl2/*.cl2"):
        for t in parse_cl2_file(f)["teams"]:
            team_map.setdefault(_norm_name(t["name"]),
                                (t["code"], t["lsc"]))
    return team_map


def build_first_name_candidates():
    """last_name.lower() -> {first names} from DB swimmers (anon
    read-only key, same one embedded in web/index.html). Lets the
    parser expand truncated first-name fragments in overflow lines
    (e.g. 'Call' -> 'Callum') instead of creating duplicate
    swimmer rows at ingest."""
    key = ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFz"
           "ZSIsInJlZiI6Im5mdWxrcmJ5YXF0dWlmdnJscWZoIiwicm9sZSI6ImFub24i"
           "LCJpYXQiOjE3NzgzODMzNjQsImV4cCI6MjA5Mzk1OTM2NH0.Z2T3VD_YAJ"
           "btGH-wV5Dj3AkZ10tRRXyqsD3_I3Np8-4")
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    url = "https://nfulkrbyaqtuifvrlqfh.supabase.co/rest/v1/swimmers"
    candidates = defaultdict(set)
    offset = 0
    while True:
        resp = requests.get(
            url, headers=headers, timeout=60,
            params={"select": "first_name,last_name",
                    "limit": 1000, "offset": offset})
        resp.raise_for_status()
        rows = resp.json()
        for r in rows:
            if r["first_name"] and r["last_name"]:
                candidates[r["last_name"].lower()].add(r["first_name"])
        if len(rows) < 1000:
            return candidates
        offset += 1000


def main():
    # Optional argv: PDF basenames to bundle (default: all). Used
    # for the pdf-results-v3 rebuild of just the 3 meets affected
    # by the overflow-name / unmapped-team parser fixes.
    only = set(sys.argv[1:])
    team_map = build_team_map()
    candidates = build_first_name_candidates()
    by_season = defaultdict(list)
    for path in sorted(glob.glob(f"{SRC}/*.pdf")):
        if only and os.path.basename(path) not in only:
            continue
        name = start = end = None
        if path in OVERRIDE:
            name, start, end = OVERRIDE[path]
        parsed = parse_pdf_file(path, team_map=team_map, meet_name=name,
                                start_date=start, end_date=end,
                                first_name_candidates=candidates)
        meet = parsed["meet"]
        assert meet["name"] and meet["start_date"], path
        assert parsed["total_results"] > 0, path
        parsed.pop("parse_meta", None)
        by_season[_season(meet["start_date"])].append(parsed)
        print(meet["start_date"], meet["name"], parsed["total_results"])
    os.makedirs(OUT, exist_ok=True)
    for season in sorted(by_season):
        meets = sorted(by_season[season],
                       key=lambda p: p["meet"]["start_date"])
        total = sum(p["total_results"] for p in meets)
        su = season.replace("-", "_")
        json_path = f"{OUT}/pdf_{su}.json"
        with open(json_path, "w") as f:
            json.dump(meets, f)
        zip_path = f"{OUT}/pdf_{su}.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(json_path, arcname=f"pdf_{su}.json")
        print(season, len(meets), "meets", total, "results",
              os.path.getsize(zip_path), "bytes zip")


if __name__ == "__main__":
    main()

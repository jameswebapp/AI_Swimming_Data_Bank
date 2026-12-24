from __future__ import annotations

"""
Build per-season JSON bundles from Wayback-archived Hy-Tek results
PDFs (data/raw/wayback/archive/, the old mdswim.org uploads).

Selection (2026-12-24): every archive PDF whose filename contains
"result" (plus two typo'd names) was parsed with
swim_parser.pdf_parser and classified against the meets already in
the DB (fuzzy name match within 5 days). 53 PDFs duplicate meets
already ingested from CL2, 11 are excluded below, and the remaining
178 meets (340k results) fill the 2015-16..2019-20 gap, mostly
2017-03..2019-12 where the calendar/CL2 sources have nothing.

Output: data/raw/wayback/pdf_bundles/pdf_<season>.zip containing
pdf_<season>.json (list of parsed-meet dicts for backend.ingest).
Uploaded to GitHub Release tag pdf-results-v1; ingested by
.github/workflows/pdf_ingest.yml, seasons in chronological order.
"""
import glob
import json
import os
import re
import sys
import zipfile
from collections import defaultdict
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from swim_parser.pdf_parser import parse_pdf_file, _norm_name
from swim_parser.cl2_parser import parse_cl2_file

ARCHIVE = "data/raw/wayback/archive"
WORK = "data/raw/wayback/pdf_work"
OUT = "data/raw/wayback/pdf_bundles"

EXCLUDE_PATH = {
    f"{ARCHIVE}/2016/03/Observed-Meets-Check-List-For-Results.pdf":
        "checklist, not results",
    f"{ARCHIVE}/2018/11/results.pdf": "corrupted/truncated PDF",
    f"{ARCHIVE}/2017/10/2018-miaa-full-results.pdf": "high school (MIAA)",
    f"{ARCHIVE}/2017/10/iaam-2018-a-and-b-conference-results.pdf":
        "high school (IAAM)",
    f"{ARCHIVE}/2017/10/iaam-2018-c-conference-results.pdf":
        "high school (IAAM)",
    f"{ARCHIVE}/2017/10/2018-cmc-fcps-swimming-diving-championship-"
    "results-for-md-swimming.pdf": "high school (CMC/FCPS)",
    f"{ARCHIVE}/2018/01/bcpss-swim-champ_meetresults.pdf":
        "high school (District IX/BCPSS)",
    f"{ARCHIVE}/2018/02/2018jrmacresults.pdf":
        "Junior Maccabi Games, not MD LSC",
    f"{ARCHIVE}/2019/02/2019_Open_Water_Results.pdf":
        "Eastern Zone/CT open water, not MD LSC",
    f"{ARCHIVE}/2017/07/mm6results3colnotstdhfr.pdf":
        "duplicate of Harvest Festival 2017",
    f"{ARCHIVE}/2018/08/gtd-results.pdf":
        "subset duplicate of Go The Distance 2018",
}

# PDFs whose header carries a sanction number but no dates; dates
# from the meet notices in the same archive (NBAC/RAC Holiday 2017
# and 2018 confirmed from the host's pre-meet info).
OVERRIDE = {
    f"{ARCHIVE}/2016/08/2016-nbacrac-holiday-meet-final-results.pdf":
        ("2016 NBAC/RAC Holiday Meet", "2016-12-16", "2016-12-18"),
    f"{ARCHIVE}/2016/08/2016nbacchristmasinvitational-finalresults.pdf":
        ("2016 NBAC Christmas Invitational", "2016-12-08", "2016-12-11"),
    f"{ARCHIVE}/2016/08/2017-md-lsc-14-u-championships-final-results.pdf":
        ("2017 Maryland LSC 14 & U Championships", "2017-03-02",
         "2017-03-05"),
    f"{ARCHIVE}/2017/07/2017-nbac-christmas-invitational-meet-results-"
    "corrected-121417-pdf.pdf":
        ("2017 NBAC Christmas Invitational", "2017-12-07", "2017-12-10"),
    f"{ARCHIVE}/2017/07/2017-nbac-rac-holiday-meet-results.pdf":
        ("2017 NBAC/RAC Holiday Meet", "2017-12-15", "2017-12-17"),
    f"{ARCHIVE}/2018/08/2018-nbac-christmas-meet-final-results-pdf.pdf":
        ("2018 NBAC Christmas Invitational", "2018-12-13", "2018-12-16"),
    f"{ARCHIVE}/2018/08/2018-nbac-rac-holiday-meet-final-results.pdf":
        ("2018 NBAC/RAC Holiday Meet", "2018-12-07", "2018-12-09"),
    f"{ARCHIVE}/2018/08/mm6results3colnotstd-1.pdf":
        ("Freestyle Meet 2018", "2018-10-07", "2018-10-07"),
}

# Already in DB from CL2 although fuzzy name score is low
# (championship names collapse under stopword removal).
IN_DB_PATH = {
    f"{ARCHIVE}/2016/03/2016-Sr-Champs-PDF-results.pdf",
    f"{ARCHIVE}/2016/03/2016-CBAC-Jr-Champs-PDF-Results.pdf",
    f"{ARCHIVE}/2016/08/results.pdf",  # 2017 Jr Champs, CBAC site
    f"{ARCHIVE}/2016/08/2017-maryland-swimming-lsc-senior-champs-"
    "full-results.pdf",
    f"{ARCHIVE}/2016/03/2015-ASC-Frenzy-PDF-Results.pdf",
}

# New meets that fuzzy-match a different same-weekend meet.
NEW_DESPITE_SCORE = {
    f"{ARCHIVE}/2016/03/2016-NAAC-IMX-PDF-Results.pdf",
    f"{ARCHIVE}/2016/07/mm6results3colnotstd.pdf",
}

STOP = {"meet", "invitational", "championship", "championships",
        "memorial", "annual", "swim", "swimming", "maryland", "md",
        "lsc", "results", "the", "of", "and", "a", "classic", "open",
        "age", "group", "senior", "junior", "jr", "sr"}


def _toks(name):
    if not name:
        return set()
    s = _norm_name(re.sub(r"\b20\d\d\b", "", name))
    return {w for w in s.split() if w not in STOP and len(w) > 1}


def _season(start):
    y, m = int(start[:4]), int(start[5:7])
    return f"{y}-{y + 1}" if m >= 9 else f"{y - 1}-{y}"


def build_team_map():
    team_map = {}
    for t in json.load(open(f"{WORK}/db_teams.json")):
        team_map.setdefault(_norm_name(t["name"]), (t["code"], t["lsc"]))
    for f in glob.glob("data/raw/wayback/cl2/*.cl2"):
        for t in parse_cl2_file(f)["teams"]:
            team_map.setdefault(_norm_name(t["name"]),
                                (t["code"], t["lsc"]))
    return team_map


def candidates():
    out = []
    for root, _dirs, files in os.walk(ARCHIVE):
        for fn in files:
            low = fn.lower()
            if low.endswith(".pdf") and (
                    "result" in low or "reult" in low or "rewult" in low
                    or "rersult" in low
                    or fn in ("2016-EST-IMX-PDF-revised.pdf",
                              "ASC-Freestyle-Meet.pdf")):
                out.append(os.path.join(root, fn))
    return sorted(out)


def main():
    team_map = build_team_map()
    db_meets = json.load(open(f"{WORK}/db_meets.json"))
    by_season = defaultdict(list)
    counts = {"new": 0, "in_db": 0, "excluded": 0}
    for path in candidates():
        if path in EXCLUDE_PATH:
            counts["excluded"] += 1
            continue
        name = start = end = None
        if path in OVERRIDE:
            name, start, end = OVERRIDE[path]
        parsed = parse_pdf_file(path, team_map=team_map, meet_name=name,
                                start_date=start, end_date=end)
        meet = parsed["meet"]
        # Fuzzy-match against DB meets within 5 days.
        score = 0.0
        if meet["start_date"]:
            sd = date.fromisoformat(meet["start_date"])
            rt = _toks(meet["name"])
            for m in db_meets:
                if abs((date.fromisoformat(m["start_date"]) - sd).days) <= 5:
                    mt = _toks(m["name"])
                    union = len(rt | mt) or 1
                    score = max(score, len(rt & mt) / union)
        if path in IN_DB_PATH or (score >= 0.5
                                  and path not in NEW_DESPITE_SCORE):
            counts["in_db"] += 1
            continue
        parsed.pop("parse_meta", None)
        by_season[_season(meet["start_date"])].append(parsed)
        counts["new"] += 1
    print(counts)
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

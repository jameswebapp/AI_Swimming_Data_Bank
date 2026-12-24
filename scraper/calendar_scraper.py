"""
Scrape historical meets from the Maryland Swimming GoMotion calendar
"Past & Archived" events via its JSON API (no browser needed).

Verified 2026-12-23:
- The calendar holds events from 2015-09-11 onward. The web UI date
  picker is misleading (setting a 2017 start still showed Dec 2019
  first), but the API honors startDate as a lower bound; endDate is
  ignored, so we filter the upper bound here.
- POST /rest/ondeck/v2/meetfile/<eventId>/teamEventFile/list returns
  attachments [{id, name, url}]; results are "Meet Results-....zip"
  at /md/__eventform__/<id>_<uuid>.zip.

Usage:
    python -m scraper.calendar_scraper list       # fetch + save event list
    python -m scraper.calendar_scraper download   # fetch Meet Results zips

Working files live in data/raw/calendar/ (gitignored):
    events.json    - normalized event list (id, title, start, end)
    manifest.json  - per-event download status (resumable)
    zips/          - downloaded Meet Results zip files
"""
import json
import os
import re
import sys
import time
from datetime import date

import requests

BASE_URL = "https://www.gomotionapp.com"
WORK_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data", "raw", "calendar",
)
EVENTS_FILE = os.path.join(WORK_DIR, "events.json")
MANIFEST_FILE = os.path.join(WORK_DIR, "manifest.json")
ZIP_DIR = os.path.join(WORK_DIR, "zips")

# Seasons to fill: 2015-2016 through 2022-2023 (2023+ via season pages).
RANGE_START = date(2015, 9, 1)
RANGE_END = date(2023, 8, 31)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
REQUEST_DELAY = 1.0  # seconds between requests

# Titles that are clearly not swim meets; skipped without an API call.
# Anything ambiguous is checked and kept only if it has a Meet Results zip.
NON_MEET_KEYWORDS = [
    "meeting", "webinar", "committee", "governance", "finance",
    "safe sport", "clinic", "workshop", "seminar", "town hall",
    "office hours", "board of", "house of delegates", "training for",
]


def make_session():
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    # Establish cookies (JSESSIONID etc.) like a browser visit would.
    request(session, "GET", "/team/md/page/calendar")
    return session


def request(session, method, path, **kwargs):
    kwargs.setdefault("timeout", 60)
    last_exc = None
    for attempt in range(4):
        try:
            resp = session.request(method, BASE_URL + path, **kwargs)
            resp.raise_for_status()
            return resp
        except Exception as exc:  # proxy flakes are common; retry
            last_exc = exc
            time.sleep(3 * (attempt + 1))
    raise last_exc


def season_of(d):
    return f"{d.year}-{d.year + 1}" if d.month >= 9 else f"{d.year - 1}-{d.year}"


def in_range(iso_date):
    return iso_date and RANGE_START.isoformat() <= iso_date <= RANGE_END.isoformat()


def fetch_events():
    os.makedirs(WORK_DIR, exist_ok=True)
    session = make_session()
    payload = {
        "isPastMeet": True,
        "isDeletedMeet": False,
        "timezone": "America/New_York",
        "startDate": "2015-09-01T00:00:00.000Z",
        "endDate": "2023-08-31T00:00:00.000Z",
    }
    resp = request(session, "POST", "/rest/teamevent/rawData", json=payload)
    raw = resp.json()

    events = []
    for item in raw:
        def val(field):
            v = item.get(field) or {}
            return v.get("value") if isinstance(v, dict) else v

        start = val("startDate") or ""
        end = val("endDate") or ""
        events.append({
            "id": val("id"),
            "title": (val("title") or "").strip(),
            "start": start[:10] or None,
            "end": end[:10] or None,
            "location": (val("location") or "").strip(),
        })
    events = [e for e in events if e["id"]]
    events.sort(key=lambda e: (e["start"] or "9999", e["id"]))

    with open(EVENTS_FILE, "w") as f:
        json.dump(events, f, indent=2)

    ranged = [e for e in events if in_range(e["start"])]
    print(f"Fetched {len(events)} events total; "
          f"{len(ranged)} in {RANGE_START}..{RANGE_END}.")
    if events:
        print(f"Earliest: {events[0]['start']}  {events[0]['title'][:70]}")
        print(f"Latest:   {events[-1]['start']}  {events[-1]['title'][:70]}")
    by_season = {}
    for e in ranged:
        s = season_of(date.fromisoformat(e["start"]))
        by_season[s] = by_season.get(s, 0) + 1
    for season in sorted(by_season):
        print(f"  {season}: {by_season[season]} events")
    print(f"Saved {EVENTS_FILE}")
    return events


def load_manifest():
    if os.path.exists(MANIFEST_FILE):
        with open(MANIFEST_FILE) as f:
            return json.load(f)
    return {}


def save_manifest(manifest):
    with open(MANIFEST_FILE, "w") as f:
        json.dump(manifest, f, indent=2)


def is_result_zip(name):
    low = name.lower()
    return (low.endswith(".zip") and "result" in low
            and "backup" not in low and "bkup" not in low)


def download_results():
    os.makedirs(ZIP_DIR, exist_ok=True)
    with open(EVENTS_FILE) as f:
        events = json.load(f)
    candidates, skipped = [], 0
    for e in events:
        if not in_range(e["start"]):
            continue
        if any(k in e["title"].lower() for k in NON_MEET_KEYWORDS):
            skipped += 1
            continue
        candidates.append(e)
    print(f"{len(candidates)} candidate events "
          f"({skipped} skipped as non-meets)")

    manifest = load_manifest()
    session = make_session()

    for i, e in enumerate(candidates, 1):
        key = str(e["id"])
        if manifest.get(key, {}).get("status") in ("downloaded", "no_results"):
            continue
        print(f"[{i}/{len(candidates)}] {e['start']} {e['title'][:70]}")
        entry = {"title": e["title"], "start": e["start"], "end": e["end"]}
        try:
            resp = request(
                session, "POST",
                f"/rest/ondeck/v2/meetfile/{e['id']}/teamEventFile/list")
            docs = resp.json()
            entry["attachments"] = [
                {"name": d.get("name"), "url": d.get("url")} for d in docs]
            result_zips = [d for d in docs if is_result_zip(d.get("name") or "")]
            if not result_zips:
                entry["status"] = "no_results"
                print("    no Meet Results zip")
            else:
                entry["files"] = []
                for doc in result_zips:
                    fname = re.sub(r"[^A-Za-z0-9._-]+", "_", doc["name"])
                    save_path = os.path.join(ZIP_DIR, f"{e['id']}_{fname}")
                    if not os.path.exists(save_path):
                        time.sleep(REQUEST_DELAY)
                        data = request(session, "GET", doc["url"]).content
                        with open(save_path, "wb") as fh:
                            fh.write(data)
                    entry["files"].append(os.path.basename(save_path))
                    print(f"    -> {os.path.basename(save_path)} "
                          f"({os.path.getsize(save_path)} bytes)")
                entry["status"] = "downloaded"
        except Exception as exc:
            entry["status"] = "error"
            entry["error"] = str(exc)
            print(f"    ERROR: {exc}")
        manifest[key] = entry
        save_manifest(manifest)
        time.sleep(REQUEST_DELAY)

    counts = {}
    for entry in manifest.values():
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
    print(f"\nManifest status counts: {counts}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    if cmd == "list":
        fetch_events()
    elif cmd == "download":
        download_results()
    else:
        print(__doc__)
        sys.exit(1)

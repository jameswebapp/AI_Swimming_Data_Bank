from __future__ import annotations

"""
Hy-Tek Meet Manager results PDF parser.

Parses the printed "Results" PDFs that Maryland Swimming posted on
mdswim.org (recovered from the Wayback Machine) into the same dict
structure as swim_parser.cl2_parser.parse_cl2_file, so the existing
ingest (backend/ingest.py) can consume it unchanged.

Layout handling:
  * Words are extracted with coordinates via `pdftotext -bbox`.
  * Meet Manager prints 1, 2 or 3 columns per page; the column count
    is detected from the x positions of "Event"/"#n" headers and the
    page is read column by column (pdftotext -layout interleaves
    multi-column pages row by row, which scrambles the results).
  * Timed-final events, A/B/C/D-final + Preliminaries sections,
    relays (skipped: the DB stores individual results only), split
    lines, DQ/NS/SCR/DFS rows and ties (*26) are handled.

Prelim/final semantics match the CL2 pipeline: one stored result per
swimmer-event, seed_time = entry seed (from the Preliminaries
section), finals_time = final swim when the swimmer finaled,
otherwise the prelim swim. A DQ/NS/SCR in the swim that counts
(final, or prelim when there is no final) sets dq=True and
finals_time=None, mirroring cl2_parser.

PDFs carry no birth dates or USS IDs; swimmers are keyed by
name+team within the meet and ingest matches them by name.
"""
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import date
from typing import Optional

from swim_parser.time_utils import parse_time_string, normalize_event_name

STROKE_WORDS = {
    "freestyle": "1", "free": "1",
    "backstroke": "2", "back": "2",
    "breaststroke": "3", "breast": "3",
    "butterfly": "4", "fly": "4",
    "im": "5",
    "medley relay": "6",
    "freestyle relay": "7", "free relay": "7",
    "open water": "1",
}

# PDF team strings are either "Club Code-LSC" (NBAC-MD) or
# "Full Club Name-LSC" (North Baltimore Aquatic Club-MD). DB team
# codes are LSC prefix + club code (MDNBAC). A few MD clubs print a
# short code that is not the DB suffix.
MD_CODE_ALIASES = {
    "FOX": "MDFSC", "FSC": "MDFSC", "CGA": "MDCGA",
}

# Full-name aliases that name matching against the DB/CL2 team list
# cannot resolve on its own (normalized: lowercase alnum+space).
TEAM_NAME_ALIASES = {
    "greater baltimore swim assoc": ("MDGBSA", "MD"),
    "greater baltimore swim association": ("MDGBSA", "MD"),
    "loyola blakefield aquatic": ("MDLBA", "MD"),
    "loyola blakefield aquatics": ("MDLBA", "MD"),
    "sprc stingrays": ("MDSPRC", "MD"),
    "jcc swimming": ("MDJCC", "MD"),
    "spy swim team": ("MDSPY", "MD"),
    "mariner swim club inc": ("MDMSC", "MD"),
    "mariner swim club": ("MDMSC", "MD"),
    "cardinal and gold aquatics": ("MDCGA", "MD"),
    "baac": ("MDBAAC", "MD"),
    "un md": ("MDUN", "MD"),
    "md yrac": ("MDYRAC", "MD"),
    "the 4m swim club": ("MDFMSC", "MD"),
    "4m swim club": ("MDFMSC", "MD"),
    "y in central maryland": ("MDYCM", "MD"),
    "the y in catonsville barracudas": ("MDCATY", "MD"),
    "central chesapeake swimming": ("MDPEAK", "MD"),
    "seahawk aquatics": ("MDHAWK", "MD"),
    "gbsa greater baltimore swim": ("MDGBSA", "MD"),
    "richard a henson family ymca": ("MDHFY", "MD"),
    "henson family ymca": ("MDHFY", "MD"),
    "hill family center y carroll": ("MDCCY", "MD"),
    "hagerstown ymca gators": ("MDHAGY", "MD"),
    "ymca of hagerstown gators": ("MDHAGY", "MD"),
    "aqua culture swim school": ("MDACSS", "MD"),
    "aqua culture swim team": ("MDACSS", "MD"),
    "retrievers": ("MDRAC", "MD"),
    "rockville montgomery s c": ("PVRMSC", "PV"),
    "dover ymca": ("MADY", "MA"),
    "south jersey aquatic club": ("MASJAC", "MA"),
    "herndon aquatic club commander": ("PVHACC", "PV"),
    "greater washington jcc": ("PVGWJCC", "PV"),
    "harford sailfish swim t": ("MDHSST", "MD"),
    "hsst harford sailfish swim t": ("MDHSST", "MD"),
    "the y in westminster": ("MDWEST", "MD"),
    "u s navy": ("MDNAVY", "MD"),
    "central nj": ("NJCNJ", "NJ"),
    "su wellness center": ("WVSUWC", "WV"),
    "shepherd wellness center": ("WVSUWC", "WV"),
    "dorchester family y hurricanes": ("MDDFY", "MD"),
    "arch bishop spalding high scho": ("MDASHS", "MD"),
    "team philadelphia": ("MATP", "MA"),
    "tidal force": ("MDFCY", "MD"),
    "katz jcc cherry hill sharks": ("NJKJCC", "NJ"),
    "dc department of parks and recre": ("PVDPR", "PV"),
    "shomen": ("MDSHORE", "MD"),
    "rmsc unaattached": ("PVRMSC", "PV"),
    "ybcc hammerheads": ("MDYBCC", "MD"),
    "gators swim club": ("CAGATOR", "CA"),
    "4msc fmsc": ("MDFMSC", "MD"),
    "unatt sprc stingrays": ("MDUN", "MD"),
    "un sprc": ("MDSPRC", "MD"),
    "unattached fsc": ("MDUN", "MD"),
    "unattached mas": ("MDUN", "MD"),
    "unattached from all teams": ("MDUN", "MD"),
    "unnattached maryland": ("MDUN", "MD"),
}

_WORD_RE = re.compile(
    r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" '
    r'yMax="([\d.]+)">([^<]+)</word>')
_PAGE_RE = re.compile(r'<page width="([\d.]+)" height="([\d.]+)">')

_EVENT_RE = re.compile(r'^\(?Event\s+(\d+)([A-Z])?\s+(.+?)\)?$')
_EVENT_HASH_RE = re.compile(r'^#(\d+)\s+(.+)$')
_EVENT_DESC_RE = re.compile(
    r'^(Girls|Boys|Women|Men|Mixed)\s+(?:(.+?)\s+)?(\d+)(k)?\s+'
    r'(Yard|LC Meter|SC Meter|Meter|Open Water|Mile)\b\s*(.*?)\s*$')
_SECTION_RE = re.compile(
    r'^(A|B|C|D)\s*-\s*Final$|^Preliminaries$|^Finals$|'
    r'^Consolation Final$|^Championship Final$')
_DATE_RANGE_RE = re.compile(
    r'(\d{1,2})/(\d{1,2})/(\d{4})(?:\s+to\s+(\d{1,2})/(\d{1,2})/(\d{4}))?')
_TIME_TOKEN = r'(?:\d{1,2}:\d{2}:\d{2}\.\d{2}|\d{1,3}:\d{2}\.\d{2}|\d{1,3}\.\d{2})'
_RESULT_RE = re.compile(
    r'^(?P<place>\*?\d+|---|--)\s+'
    r'(?P<name>[^,]+,\s*.+?)\s+'
    r'(?P<age>\d{1,2})\s+'
    r'(?P<team>.+?)\s+'
    r'(?P<t1>NT|[XxJ]?DQ|NS|SCR|DFS|DNF|[XxJ]?' + _TIME_TOKEN + r'[YLS]?)'
    r'(?:\s+(?P<tail>.*))?$')
# Narrow (3-column) print truncates long names at the column edge:
# "22 McGillivray-Stubbs, 10 Mare GBSA-MD 3:01.60" — the age column
# sorts before the truncated first-name fragment in bbox order, so
# age lands right after the comma. Same fields, different order.
_RESULT_OVERFLOW_RE = re.compile(
    r'^(?P<place>\*?\d+|---|--)\s+'
    r'(?P<last>[^,]+),\s+'
    r'(?P<age>\d{1,2})\s+'
    r'(?P<first>[A-Za-z][A-Za-z\'’\-]*)\s+'
    r'(?P<team>.+?)\s+'
    r'(?P<t1>NT|[XxJ]?DQ|NS|SCR|DFS|DNF|[XxJ]?' + _TIME_TOKEN + r'[YLS]?)'
    r'(?:\s+(?P<tail>.*))?$')
# Full "Last, First" occurrences anywhere in the PDF (relay member
# lines, high-point lists, wider columns) — used to expand the
# truncated first-name fragment of an overflow line when unique.
_NAME_CANDIDATE_RE = re.compile(
    r"([A-Za-z][A-Za-z'’\-]*),\s+([A-Z][a-z]{2,})\b")
_DQ_WORDS = {"DQ", "NS", "SCR", "DFS", "DNF"}


def _norm_name(s: str) -> str:
    s = s.lower().replace("&", " and ")
    s = re.sub(r'[^a-z0-9 ]', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def _fix_ligatures(s: str) -> str:
    # Some Meet Manager PDFs lose the "fi" ligature in bbox text:
    # "Butter ly", "Blake ield", "Sail ish", "Rock ish".
    for a, b in (("Butter ly", "Butterfly"), ("Blake ield", "Blakefield"),
                 ("Sail ish", "Sailfish"), ("Rock ish", "Rockfish"),
                 ("sail ish", "sailfish")):
        s = s.replace(a, b)
    return s


def _extract_pages(pdf_path: str):
    """Return list of pages; each page is a list of (x, y, x_max, text)."""
    out = subprocess.run(
        ["pdftotext", "-bbox", pdf_path, "-"],
        capture_output=True, text=True, timeout=300)
    if out.returncode != 0 or "<page" not in out.stdout:
        raise ValueError(f"pdftotext failed for {pdf_path}: {out.stderr[:200]}")
    pages = []
    # Split on page tags; words follow their page tag.
    chunks = _PAGE_RE.split(out.stdout)
    # chunks: [pre, w, h, body, w, h, body, ...]
    for i in range(1, len(chunks) - 2, 3):
        body = chunks[i + 2]
        words = []
        for m in _WORD_RE.finditer(body):
            text = m.group(5)
            text = (text.replace("&amp;", "&").replace("&lt;", "<")
                    .replace("&gt;", ">").replace("&quot;", '"')
                    .replace("&apos;", "'"))
            words.append((float(m.group(1)), float(m.group(2)),
                          float(m.group(3)), text))
        pages.append(words)
    return pages


def _column_starts(pages):
    """Detect column x-starts from Event/#n header positions."""
    xs = []
    name_xs = []
    for words in pages:
        for x, y, x_max, text in words:
            if y < 60:
                continue
            if text == "Event" or re.fullmatch(r'#\d+', text):
                xs.append(round(x))
            elif text == "Name":
                # NBAC print format has no Event headers; the Name
                # column header sits ~18pt right of the column edge.
                name_xs.append(round(x) - 18)
    if not xs:
        xs = name_xs
    if not xs:
        return [18]
    # Cluster starts within 12pt.
    clusters = []
    for x in sorted(xs):
        if clusters and x - clusters[-1][-1] <= 12:
            clusters[-1].append(x)
        else:
            clusters.append([x])
    # Keep clusters that recur (a stray header in a scores section
    # should not invent a column).
    biggest = max(len(c) for c in clusters)
    starts = [min(c) for c in clusters
              if len(c) >= 5 and len(c) >= 0.15 * biggest]
    # Plausible column edges only (1-col ~18, 2-col ~310,
    # 3-col ~212/407); centered continuation headers land elsewhere.
    starts = [s for s in starts
              if s < 60 or 180 <= s <= 260 or 280 <= s <= 340
              or 380 <= s <= 450]
    if not starts:
        starts = [min(clusters[0])]
    return sorted(starts)


def _page_lines(words, starts):
    """Reconstruct text lines in reading order (column by column)."""
    bounds = [s - 7 for s in starts[1:]]

    def col_of(x):
        c = 0
        for b in bounds:
            if x >= b:
                c += 1
        return c

    # Header (meet title etc.) spans the page width; keep it first.
    header = [w for w in words if w[1] < 60]
    body = [w for w in words if w[1] >= 60]
    lines = []
    for group in [header] + [[w for w in body if col_of(w[0]) == c]
                             for c in range(len(starts))]:
        group = sorted(group, key=lambda w: (round(w[1] / 3), w[0]))
        cur_y = None
        cur = []
        for w in group:
            if cur_y is None or abs(w[1] - cur_y) <= 3:
                cur.append(w)
                if cur_y is None:
                    cur_y = w[1]
            else:
                lines.append(_fix_ligatures(" ".join(
                    t for _, _, _, t in sorted(cur, key=lambda v: v[0]))))
                cur = [w]
                cur_y = w[1]
        if cur:
            lines.append(_fix_ligatures(" ".join(
                t for _, _, _, t in sorted(cur, key=lambda v: v[0]))))
    return lines


def _parse_event_desc(desc: str):
    """Return (gender, distance, stroke_code, course, is_relay) or None."""
    m = _EVENT_DESC_RE.match(desc.strip())
    if not m:
        return None
    gender_word, _age_group, dist, kilo, unit, stroke_words = m.groups()
    dist = int(dist) * (1000 if kilo else 1)
    gender = {"Girls": "F", "Women": "F", "Boys": "M", "Men": "M"}.get(
        gender_word, "")
    course = {"Yard": "SCY", "LC Meter": "LCM", "SC Meter": "SCM",
              "Meter": "LCM", "Open Water": "SCY", "Mile": "SCY"}[unit]
    sw = stroke_words.strip().lower()
    if unit in ("Open Water", "Mile"):
        sw = "open water"
    stroke_code = STROKE_WORDS.get(sw)
    if stroke_code is None:
        # e.g. "Freestyle Relay" variants / trailing junk
        for key in sorted(STROKE_WORDS, key=len, reverse=True):
            if sw.startswith(key):
                stroke_code = STROKE_WORDS[key]
                break
    if stroke_code is None:
        return None
    return gender, dist, stroke_code, course, stroke_code in ("6", "7")


def resolve_team(team_raw: str, team_map: Optional[dict] = None):
    """
    Map a PDF team string to (code, lsc, display_name, mapped_bool).

    team_map: normalized full name -> (code, lsc), built by the caller
    from the DB teams table + CL2 C1 records.
    """
    raw = team_raw.strip()
    # Name-field overflow can spill single-letter tokens into the
    # team column ("J J EST-MD" for a swimmer named "... or J J").
    raw = re.sub(r'^([A-Z]\s+)+(?=[A-Z]{2,}-)', '', raw)
    raw = re.sub(r'(-[A-Z]{2})\s+[A-Z]$', r'\1', raw)
    m = re.match(r'^(.*?)-([A-Z]{2})$', raw)
    if m:
        name_part, lsc = m.group(1).strip(), m.group(2)
    else:
        name_part, lsc = raw, "MD"
    # Code-like prefix: single token, short.
    if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9\-]{0,5}', name_part) and \
            ' ' not in name_part:
        code_up = name_part.upper()
        if lsc == "MD" and code_up in MD_CODE_ALIASES:
            return MD_CODE_ALIASES[code_up], lsc, name_part, True
        if code_up.startswith(lsc) and len(code_up) > len(lsc):
            return code_up, lsc, name_part, True
        return lsc + code_up, lsc, name_part, True
    norm = _norm_name(name_part)
    if norm.startswith(("unattached", "unatt", "unnattached")):
        return lsc + "UN", lsc, name_part, True
    if norm in TEAM_NAME_ALIASES:
        code, alias_lsc = TEAM_NAME_ALIASES[norm]
        return code, alias_lsc, name_part, True
    if team_map:
        if norm in team_map:
            code, map_lsc = team_map[norm]
            return code, map_lsc, name_part, True
        # DB/CL2 names are truncated at 30 chars; prefix-match.
        for key, (code, map_lsc) in team_map.items():
            if len(key) >= 12 and (norm.startswith(key) or
                                   key.startswith(norm)):
                if map_lsc == lsc:
                    return code, map_lsc, name_part, True
    # Unmapped: deterministic code from initials, flagged for report.
    initials = "".join(w[0] for w in norm.split() if w)[:4].upper()
    return (lsc + initials)[:10], lsc, name_part, False


def parse_pdf_file(pdf_path: str, team_map: Optional[dict] = None,
                   meet_name: Optional[str] = None,
                   start_date: Optional[str] = None,
                   end_date: Optional[str] = None,
                   first_name_candidates: Optional[dict] = None) -> dict:
    pages = _extract_pages(pdf_path)
    starts = _column_starts(pages)
    lines = []
    for words in pages:
        lines.extend(_page_lines(words, starts))

    # Meet header: first line carrying a date range near the top.
    header_name, header_start, header_end = None, None, None
    for line in lines[:40]:
        m = _DATE_RANGE_RE.search(line)
        if m and "MEET MANAGER" not in line:
            header_name = line[:m.start()].strip(" -")
            header_name = re.sub(r',?\s*Sanction.*$', '', header_name)
            header_name = header_name.strip(" ,-")
            header_start = date(int(m.group(3)), int(m.group(1)),
                                int(m.group(2))).isoformat()
            header_end = (date(int(m.group(6)), int(m.group(4)),
                               int(m.group(5))).isoformat()
                          if m.group(4) else header_start)
            break

    entries = []          # raw per-section entries
    # last_name.lower() -> set of full first names seen in this PDF,
    # plus any caller-supplied candidates (e.g. DB swimmer names) so
    # truncated fragments expand even when the PDF never spells the
    # full name.
    first_name_candidates = {
        k.lower(): set(v)
        for k, v in (first_name_candidates or {}).items()}
    for line in lines:
        for last_c, first_c in _NAME_CANDIDATE_RE.findall(line):
            first_name_candidates.setdefault(
                last_c.lower(), set()).add(first_c)
    synthetic_event_no = 0
    cur_desc = None
    unparsed = Counter()
    course_votes = Counter()
    cur_event = None      # dict(no, gender, distance, stroke_code, relay)
    cur_mode = None       # seed_final | prelim_final | seed_prelim | final
    cur_section = None    # final | prelim | timed

    for line in lines:
        s = line.strip()
        if not s:
            continue
        if "MEET MANAGER" in s or s == "Results" or \
                s.startswith("Results -") or s.startswith("Results -"):
            continue
        if header_name and s.startswith(header_name[:20]) and \
                _DATE_RANGE_RE.search(s):
            continue

        # Event header (also "Preliminaries ... (Event 17 ...)")
        ev = None
        m = _EVENT_RE.match(s) or _EVENT_HASH_RE.match(s)
        if m and m.re is _EVENT_RE:
            ev = (int(m.group(1)), m.group(3))
            if m.group(2) or "Swim-off" in m.group(3) or \
                    "Swim-Off" in m.group(3):
                cur_event = {"no": ev[0], "relay": True}
                cur_mode = "relay"
                continue
        elif m:
            ev = (int(m.group(1)), m.group(2))
        elif s.startswith("Preliminaries ... (Event"):
            m2 = re.search(r'\(Event\s+(\d+)\s+(.+?)\)$', s)
            if m2:
                ev = (int(m2.group(1)), m2.group(2))
                cur_section = "prelim"
        if ev:
            parsed = _parse_event_desc(ev[1])
            if parsed:
                gender, dist, stroke_code, course, relay = parsed
                cur_event = {"no": ev[0], "gender": gender,
                             "distance": dist, "stroke_code": stroke_code,
                             "relay": relay}
                course_votes[course] += 1
                if not s.startswith("Preliminaries"):
                    cur_section = "timed"
                    cur_mode = None
            else:
                cur_event = None
                unparsed[f"event_desc:{ev[1][:40]}"] += 1
            continue

        if re.match(r'^(Girls|Boys|Women|Men|Mixed)\s', s) and \
                _parse_event_desc(s):
            if s != cur_desc:
                synthetic_event_no += 1
                cur_desc = s
                gender, dist, stroke_code, course, relay = \
                    _parse_event_desc(s)
                cur_event = {"no": 10000 + synthetic_event_no,
                             "gender": gender, "distance": dist,
                             "stroke_code": stroke_code, "relay": relay}
                course_votes[course] += 1
                cur_section = "timed"
                cur_mode = None
            continue

        if _SECTION_RE.match(s):
            if s == "Preliminaries":
                cur_section = "prelim"
            else:
                cur_section = "final"
            continue

        # Column header sets the time-column mode.
        if s.startswith("Name ") and "Age" in s and ("Team" in s or "School" in s):
            if "Prelim Time" in s and "Finals Time" in s:
                cur_mode = "prelim_final"
                if cur_section == "timed":
                    cur_section = "final"
            elif "Seed Time" in s and "Prelim Time" in s:
                cur_mode = "seed_prelim"
                cur_section = "prelim"
            elif "Prelim Time" in s:
                cur_mode = "prelim_only"
                cur_section = "prelim"
            elif "Seed Time" in s:
                cur_mode = "seed_final"
                if cur_section == "prelim":
                    cur_section = "timed"
            else:
                cur_mode = "final"
                if cur_section == "prelim":
                    cur_section = "timed"
            continue
        if s.startswith("Team ") and "Relay" in s:
            cur_mode = "relay"
            continue
        if cur_event is None or cur_event["relay"] or cur_mode == "relay":
            continue
        # Relay swimmer / split / record / scores lines.
        if re.match(r'^\d\)', s) or re.fullmatch(r'[\d:. ]+', s):
            continue
        if "Record" in s or "Team Rankings" in s or \
                "Individual High" in s or "Scores" in s and "Team" in s:
            continue

        m = _RESULT_RE.match(s) or _RESULT_OVERFLOW_RE.match(s)
        if not m:
            # Only count lines that look like results (place + comma).
            if re.match(r'^(\*?\d+|---)\s+\S+,\s', s):
                unparsed[s[:60]] += 1
            continue

        place_raw = m.group("place")
        place = int(place_raw.lstrip("*")) if place_raw[0].isdigit() \
            or place_raw.startswith("*") else None
        if m.re is _RESULT_OVERFLOW_RE:
            last = m.group("last").strip()
            first = m.group("first")
            # Expand truncated fragment ("Mare") when this PDF
            # spells exactly one longer first name for the surname.
            longer = [f for f in first_name_candidates.get(
                last.lower(), set())
                if len(f) > len(first)
                and f.lower().startswith(first.lower())]
            if len(longer) == 1:
                first = longer[0]
            name_raw = f"{last}, {first}"
        else:
            name_raw = m.group("name").strip()
        if "," in name_raw:
            last, rest = name_raw.split(",", 1)
            first_parts = rest.strip().split()
            first = first_parts[0] if first_parts else ""
            last = last.strip()
        else:
            last, first = name_raw, ""
        age = int(m.group("age"))
        team_raw = m.group("team").strip()
        t1 = re.sub(r'([0-9])[YLS]$', r'\1', m.group("t1").lstrip('XxJ'))
        tail = (m.group("tail") or "").strip()
        # Seed-time course suffix sometimes extracts as its own word.
        tail = re.sub(r'^[YLS]\s+(?=\d|DQ|NS|SCR|DFS)', '', tail)

        # Tail: optional second time/DQ, then points / standard / q.
        t2 = None
        points = None
        if tail:
            tm = re.match(r'^(NT|[XxJ]?DQ|NS|SCR|DFS|DNF|[XxJ]?' + _TIME_TOKEN +
                          r'[YLS]?)(?:\s+(.*))?$', tail)
            if tm:
                t2 = re.sub(r'([0-9])[YLS]$', r'\1', tm.group(1).lstrip('XxJ'))
                tail = (tm.group(2) or "").strip()
            if tail:
                pm = re.match(r'^(\d+(?:\.\d+)?)\b', tail)
                if pm:
                    points = float(pm.group(1))

        seed = prelim = finals = None
        dq = False
        mode = cur_mode or "final"
        if mode == "seed_final":
            seed = parse_time_string(t1)
            if t2 is not None:
                finals = parse_time_string(t2)
                dq = t2 in _DQ_WORDS
            elif t1 in _DQ_WORDS:
                dq = True
        elif mode == "seed_prelim":
            seed = parse_time_string(t1)
            if t2 is not None:
                prelim = parse_time_string(t2)
                dq = t2 in _DQ_WORDS
            elif t1 in _DQ_WORDS:
                dq = True
        elif mode == "prelim_final":
            prelim = parse_time_string(t1)
            if t2 is not None:
                finals = parse_time_string(t2)
                dq = t2 in _DQ_WORDS
            elif t1 in _DQ_WORDS:
                dq = True
        elif mode == "prelim_only":
            prelim = parse_time_string(t1)
            dq = t1 in _DQ_WORDS
        else:  # final only
            finals = parse_time_string(t1)
            dq = t1 in _DQ_WORDS
        if finals is not None and finals < 5:
            finals = None
        seed = round(seed, 2) if seed is not None else None
        prelim = round(prelim, 2) if prelim is not None else None
        finals = round(finals, 2) if finals is not None else None

        entries.append({
            "event_no": cur_event["no"],
            "gender": cur_event["gender"],
            "distance": cur_event["distance"],
            "stroke_code": cur_event["stroke_code"],
            "section": cur_section or "timed",
            "place": place,
            "first_name": first,
            "last_name": last,
            "age": age,
            "team_raw": team_raw,
            "seed_time": seed,
            "prelim_time": prelim,
            "finals_time": finals,
            "points": points,
            "dq": dq,
        })

    # Merge prelim + final entries per swimmer-event.
    merged = {}
    order = []
    for e in entries:
        key = (e["event_no"], e["last_name"].lower(),
               e["first_name"].lower(), e["age"], e["team_raw"].lower())
        if key not in merged:
            merged[key] = {"prelim": None, "final": None, "timed": None}
            order.append(key)
        slot = e["section"] if e["section"] in ("prelim", "final") else "timed"
        # A swimmer can appear twice in Preliminaries only via a
        # swim-off; keep the faster prelim.
        prev = merged[key][slot]
        if prev is None:
            merged[key][slot] = e
        elif slot == "prelim":
            a, b = prev["prelim_time"], e["prelim_time"]
            if b is not None and (a is None or b < a):
                merged[key][slot] = e
        else:
            unparsed[f"dup_{slot}:{e['last_name']}"] += 1

    teams = {}
    unmapped_teams = Counter()
    swimmers = {}
    total = 0
    for key in order:
        parts = merged[key]
        prelim, final, timed = parts["prelim"], parts["final"], parts["timed"]
        base = final or timed or prelim
        if final is not None:
            seed = prelim["seed_time"] if prelim else None
            finals = final["finals_time"]
            dq = final["dq"]
            place, points = final["place"], final["points"]
        elif timed is not None:
            seed = timed["seed_time"]
            finals = timed["finals_time"]
            dq = timed["dq"]
            place, points = timed["place"], timed["points"]
        else:
            seed = prelim["seed_time"]
            finals = prelim["prelim_time"]
            dq = prelim["dq"]
            place, points = prelim["place"], prelim["points"]
        if dq:
            finals = None

        code, lsc, display, mapped = resolve_team(base["team_raw"], team_map)
        if not mapped:
            unmapped_teams[base["team_raw"]] += 1
        if (code, lsc) not in teams:
            teams[(code, lsc)] = {"code": code, "name": display, "lsc": lsc}

        event_name, event_code, stroke = normalize_event_name(
            base["distance"], base["stroke_code"])
        result = {
            "distance": base["distance"],
            "stroke": stroke,
            "stroke_code": base["stroke_code"],
            "event_name": event_name,
            "event_code": event_code,
            "seed_time": seed,
            "finals_time": finals,
            "age": base["age"],
            "heat": None,
            "lane": None,
            "points": points,
            "place": place,
            "dq": dq,
        }
        swimmer_key = (base["last_name"].lower(), base["first_name"].lower(),
                       code)
        if swimmer_key not in swimmers:
            swimmers[swimmer_key] = {
                "uss_id": "",
                "first_name": base["first_name"],
                "last_name": base["last_name"],
                "gender": base["gender"],
                "birth_date": None,
                "age": base["age"],
                "team_code": code,
                "lsc": lsc,
                "results": [],
            }
        swimmers[swimmer_key]["results"].append(result)
        total += 1

    course = course_votes.most_common(1)[0][0] if course_votes else "SCY"
    return {
        "source_file": os.path.basename(pdf_path),
        "file_type": "pdf",
        "meet": {
            "name": meet_name or header_name,
            "facility": None,
            "city": None,
            "state": "MD",
            "zip": None,
            "country": "USA",
            "start_date": start_date or header_start,
            "end_date": end_date or header_end,
            "course": course,
        },
        "teams": list(teams.values()),
        "swimmers": list(swimmers.values()),
        "total_results": total,
        "parse_meta": {
            "columns": len(starts),
            "raw_entries": len(entries),
            "unparsed": dict(unparsed),
            "unmapped_teams": dict(unmapped_teams),
            "course_votes": dict(course_votes),
        },
    }


if __name__ == "__main__":
    import json
    import sys
    if len(sys.argv) < 2:
        print("Usage: python -m swim_parser.pdf_parser <file.pdf>")
        sys.exit(1)
    result = parse_pdf_file(sys.argv[1])
    print(json.dumps({k: result[k] for k in
                      ("source_file", "meet", "total_results", "parse_meta")},
                     indent=2, default=str))
    print("swimmers", len(result["swimmers"]), "teams", len(result["teams"]))

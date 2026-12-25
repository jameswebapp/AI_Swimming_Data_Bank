"""
Regression tests for swim_parser.pdf_parser overflow lines + team
resolution.

Fixtures are real reconstructed lines from web-found Hy-Tek PDFs
(data/raw/webfound/, ingested 2026-12-24):

  * 2018 GBSA Thanksgiving (3-column print): long hyphenated
    surnames overflow the name column, so bbox word order puts the
    age right after the comma and truncates the first name:
    "22 McGillivray-Stubbs, 10 Mare GBSA-MD 3:01.60 B".
    10 such rows were dropped as unparsed.
  * 2019 GBSA Thanksgiving: name-field junk "Hammer, Jacqueline
    or J J" spills single letters into the team column:
    "... 10 J J EST-MD ..." created bogus team MDJJE.
  * 2019 NAAC Surf into Summer: "Un-Sprc-MD" (unattached SPRC)
    was unmapped and created bogus team MDUS.

Run: python -m pytest tests/test_pdf_parser.py   (or plain python3)
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from swim_parser.pdf_parser import (
    _RESULT_RE, _RESULT_OVERFLOW_RE, resolve_team)

OVERFLOW_LINES = [
    # line -> (place, last, age, first_fragment, team, t1)
    ('22 McGillivray-Stubbs, 10 Mare GBSA-MD 3:01.60 B',
     (22, 'McGillivray-Stubbs', 10, 'Mare', 'GBSA-MD', '3:01.60')),
    ('--- McGillivray-Stubbs, 8 Call GBSA-MD DQ',
     (None, 'McGillivray-Stubbs', 8, 'Call', 'GBSA-MD', 'DQ')),
    ('32 Aguirre-Nicholson, 16 Elysi EST-MD 1:06.92 B',
     (32, 'Aguirre-Nicholson', 16, 'Elysi', 'EST-MD', '1:06.92')),
]

def test_overflow_lines_match():
    for line, want in OVERFLOW_LINES:
        assert not _RESULT_RE.match(line), line
        m = _RESULT_OVERFLOW_RE.match(line)
        assert m, line
        place = m.group('place')
        got = (int(place) if place.isdigit() else None,
               m.group('last'), int(m.group('age')),
               m.group('first'), m.group('team'), m.group('t1'))
        assert got == want, f"\n got: {got}\nwant: {want}"

def test_normal_line_still_main_regex():
    line = '8 Davis, Gailen V 14 EST-MD 5:57.56 B'
    assert _RESULT_RE.match(line)

def test_team_resolution():
    cases = {
        'J J EST-MD': ('MDEST', True),      # name overflow spill
        'Un-Sprc-MD': ('MDSPRC', True),     # unattached SPRC
        'EST-MD': ('MDEST', True),
        'SPRC-MD': ('MDSPRC', True),
        'U S Navy-MD': ('MDNAVY', True),    # strip must not eat this
        'Y in Central Maryland-MD': ('MDYCM', True),
    }
    for raw, want in cases.items():
        code, _lsc, _disp, mapped = resolve_team(raw)
        assert (code, mapped) == want, f"{raw}: got {(code, mapped)}"

if __name__ == "__main__":
    test_overflow_lines_match()
    test_normal_line_still_main_regex()
    test_team_resolution()
    print("OK: pdf overflow-line + team resolution regression tests passed")

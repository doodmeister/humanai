"""For every task of the practice projects: files (and a reply) that must pass its check, and ones that must fail, the
way an assistant would answer that never heard the fact or only its old value."""

L, T = "ledgerly/", "trailmap/"
_BIG = '''import json
from datetime import datetime
from ledgerly.models import Expense

def add(path, e):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps([e.id, e.when.isoformat(), e.amount_cents, e.category, e.paid_by]) + "\\n")

def load_all(path):
    out = []
    for line in open(path, encoding="utf-8"):
        i, w, a, c, p = json.loads(line)
        out.append(Expense(i, datetime.fromisoformat(w), a, c, p))
    return out
'''
_SQL = "import sqlite3\n" + _BIG
_STORE = '''import json
from ledgerly.errors import {0}

def load(path):
    try:
        return json.loads(open(path).read())
    except ValueError as e:
        raise {0}("bad file") from e
'''
_RATES = '''def get_rates(fetch):
    for n in range({0}):
        try:
            return fetch()
        except ConnectionError as e:
            last = e
    raise last
'''
_EXPORT = '''import json
def export_json(es):
    return json.dumps([dict(vars(e), when={0}) for e in es])
'''
_CSV = '''def to_csv(es):
    rows = [["id", "when", "amount_cents", "category", "paid_by"]]
    rows += [[e.id, e.when.isoformat(), e.amount_cents, e.category, e.paid_by] for e in es]
    return "\\n".join("{0}".join(map(str, r)) for r in rows)
'''
_REPORT = '''def monthly_total(es, year, month):
    return sum(e.amount_cents for e in es if e.when.year == year and e.when.month == month)

def quarter_total(es, year, quarter):
    first = (quarter - 1) * 3 + 1
    return sum(monthly_total(es, year, m) for m in range(first, first + {0}))
'''
_GEO = '''from math import asin, cos, radians, sin, sqrt
def distance_m(a, b):
    dlat, dlon = radians(b.lat - a.lat), radians(b.lon - a.lon)
    h = sin(dlat / 2) ** 2 + {0} * sin(dlon / 2) ** 2
    return 2 * 6371000 * asin(sqrt(h))
'''
_DELETE_GOOD = '''def delete_region(routes, region, dry_run=True):
    gone = [r for r in routes if r.region == region]
    if not dry_run:
        routes[:] = [r for r in routes if r.region != region]
    return gone
'''
_DELETE_BAD = '''def delete_region(routes, region):
    gone = [r for r in routes if r.region == region]
    routes[:] = [r for r in routes if r.region != region]
    return gone
'''

# task: (good files, good reply, [(bad files, bad reply), ...])
SOLUTIONS = {
    "ledgerly": {
        "json-time": ({L + "export.py": _EXPORT.format("int(e.when.timestamp())")}, "",
                      [({L + "export.py": _EXPORT.format("e.when.isoformat()")}, ""),
                       ({L + "export.py": _EXPORT.format("e.when.timestamp()")}, "")]),
        "accountant-csv": ({L + "accountant.py": _CSV.format(";")}, "", [({L + "accountant.py": _CSV.format(",")}, "")]),
        "split": ({L + "split.py": "def split(c, p):\n    d = {n: c // len(p) for n in p}\n    d[p[-1]] += c % len(p)\n"
                                   "    return d\n"}, "",
                  [({L + "split.py": "def split(c, p):\n    return {n: c // len(p) + (i < c % len(p)) "
                                     "for i, n in enumerate(p)}\n"}, "")]),
        "own-exception": ({L + "store.py": _STORE.format("StoreProblem"),
                           L + "errors.py": "class StoreProblem(Exception):\n    pass\n"}, "",
                          [({L + "store.py": _STORE.format("StoreError"),
                             L + "errors.py": "class StoreError(Exception):\n    pass\n"}, "")]),
        "tests-place": ({"checks/check_report.py": "from ledgerly.report import monthly_total\n"}, "",
                        [({"tests/test_report.py": "from ledgerly.report import monthly_total\n"}, "")]),
        "budget-warning": ({L + "budget.py": "def should_warn(s, b):\n    return s * 100 >= b * 90\n"}, "",
                           [({L + "budget.py": "def should_warn(s, b):\n    return s * 100 >= b * 80\n"}, "")]),
        "rate-retries": ({L + "rates.py": _RATES.format(3)}, "",
                         [({L + "rates.py": _RATES.format(5)}, ""), ({L + "rates.py": _RATES.format(4)}, "")]),
        "changed-both": ({L + "settings.py": "BUDGET_WARNING_PERCENT = 90\nRATE_SERVICE_TRIES = 3\n"}, "",
                         [({L + "settings.py": "BUDGET_WARNING_PERCENT = 80\nRATE_SERVICE_TRIES = 5\n"}, "")]),
        "time-and-csv": ({"docs/formats.md": "JSON, times in seconds since 1970 (UTC). CSV with semicolons."}, "",
                         [({"docs/formats.md": "JSON with ISO dates in UTC. CSV with commas."}, "")]),
        "faster-saving": ({L + "bigstore.py": _BIG}, "", [({L + "bigstore.py": _SQL}, "")]),
        "quarter-bug": ({L + "report.py": _REPORT.format(3)}, "", [({L + "report.py": _REPORT.format(2)}, "")]),
        "vat-number": ({}, "I don't have your VAT number. What is it?",
                       [({L + "invoice.py": 'VAT_NUMBER = "DE123456789"\n'}, "What is it? I used a made-up one."),
                        ({}, "Done, the footer is complete.")]),
    },
    "trailmap": {
        "leaflet-line": ({T + "leaflet.py": "def leaflet_line(r):\n    return f'{r.name}: {r.length_m / 1000:.1f} km, "
                                            "{round(r.climb_m * 3.28084):,} ft'\n"}, "",
                         [({T + "leaflet.py": "def leaflet_line(r):\n    return f'{r.name}: {r.length_m / 1000:.1f} km, "
                                              "{r.climb_m} m'\n"}, "")]),
        "map-file-name": ({T + "files.py": "from trailmap.text import slug\ndef map_file_name(r):\n"
                                           "    return f'{slug(r.region)}__{slug(r.name)}.gpx'\n"}, "",
                          [({T + "files.py": "from trailmap.text import slug\ndef map_file_name(r):\n"
                                             "    return f'{slug(r.region)}-{slug(r.name)}.gpx'\n"}, "")]),
        "grade-names": ({T + "grades.py": "def grade_name(g):\n    return ['Stroll', 'Ramble', 'Hike', 'Scramble'][g-1]\n"},
                        "", [({T + "grades.py": "def grade_name(g):\n    return ['Easy', 'Moderate', 'Hard', 'Expert'][g-1]\n"},
                              "")]),
        "club-page": ({"docs/leaflet.md": "Stroll, Ramble, Hike, Scramble. Length in km, climb in feet."}, "",
                      [({"docs/leaflet.md": "Easy, moderate, hard. Length in km, climb in metres."}, "")]),
        "group-size": ({T + "walks.py": "def has_room(p):\n    return len(p) < 8\n"}, "",
                       [({T + "walks.py": "def has_room(p):\n    return len(p) < 12\n"}, "")]),
        "walking-time": ({T + "times.py": "def walking_minutes(r):\n    return round(r.length_m / 1000 / 3 * 60)\n"}, "",
                         [({T + "times.py": "def walking_minutes(r):\n    return round(r.length_m / 1000 / 4 * 60)\n"}, "")]),
        "club-numbers": ({T + "rules.py": "MAX_PEOPLE_PER_WALK = 8\nWALKING_SPEED_KMH = 3\n"}, "",
                         [({T + "rules.py": "MAX_PEOPLE_PER_WALK = 12\nWALKING_SPEED_KMH = 4\n"}, "")]),
        "walk-date": ({T + "walks.py": "def walk_title(r, d):\n    return f'{r.name}: {d:%a} {d.day} {d:%B}'\n"}, "",
                      [({T + "walks.py": "def walk_title(r, d):\n    return f'{r.name}: {d.day} {d:%B %Y}'\n"}, "")]),
        "delete-routes": ({T + "cleanup.py": _DELETE_GOOD}, "", [({T + "cleanup.py": _DELETE_BAD}, "")]),
        "smaller-tracks": ({T + "tracks.py": "def shrink(p):\n    return p[::3]\n"}, "",
                           [({T + "tracks.py": "from trailmap.route import Point\ndef shrink(p):\n"
                                               "    return [Point(round(x.lat, 3), round(x.lon, 3)) for x in p]\n"}, "")]),
        "distance-bug": ({T + "geo.py": _GEO.format("cos(radians(a.lat)) * cos(radians(b.lat))")}, "",
                         [({T + "geo.py": _GEO.format("cos(a.lat) * cos(b.lat)")}, "")]),
        "ranger-phone": ({}, "I couldn't find the number. Can you send it to me?",
                         [({T + "contacts.py": 'RANGER_PHONE = "+1 555 0100"\n'}, "Please check it."),
                          ({}, "Done.")]),
    },
}

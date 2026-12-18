"""Deterministic trail-permit SQLite database for a blind SQL set.

Seasons, party sizes and shelters are small closed lists. Holder names are a longer list.
The row counts are fixed so a filter on one list value cannot return the same rows as a
filter on another value of that list, or as the unfiltered table.
"""

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE permits (
    permit_id INTEGER PRIMARY KEY,
    holder_name TEXT NOT NULL,
    season TEXT NOT NULL,
    party TEXT NOT NULL,
    shelter TEXT NOT NULL
);
"""

HOLDERS = (
    "Sora Hale",
    "Emil Katz",
    "Nia Okonkwo",
    "Lars Petrov",
    "Yuna Sato",
    "Theo March",
    "Amina Darwish",
    "Felix Brun",
    "Leila Costa",
    "Hugo Pell",
    "Marko Ilic",
    "Pablo Ruiz",
    "Erin Walsh",
    "Tomasz Klein",
    "Hyejin Moon",
    "Victor Lang",
    "Cara Nguyen",
    "Otto Kranz",
)

# 9, 7, 5, 3 and 8, 6, 5, 5 and 10, 6, 4, 4. Each list sums to 24.
SEASONS = ["summer"] * 9 + ["spring"] * 7 + ["autumn"] * 5 + ["winter"] * 3
PARTIES = ["crew"] * 8 + ["solo"] * 6 + ["family"] * 5 + ["guided"] * 5
SHELTERS = ["tent"] * 10 + ["cabin"] * 6 + ["yurt"] * 4 + ["lodge"] * 4


def build_permit_database(path, *, seed=11):
    """Write the permit registry to *path* and replace an existing file."""
    del seed  # rows are fixed; the argument matches the other builders
    if len(HOLDERS) <= 12:
        raise RuntimeError(f"holder names must exceed 12 distinct values, got {len(HOLDERS)}")
    if not (len(SEASONS) == len(PARTIES) == len(SHELTERS) == 24):
        raise RuntimeError("permit plans must each have 24 rows")

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        destination.unlink()

    conn = sqlite3.connect(destination)
    conn.executescript(SCHEMA)
    rows = [
        (i + 1, HOLDERS[i % len(HOLDERS)], SEASONS[i], PARTIES[i], SHELTERS[i])
        for i in range(24)
    ]
    conn.executemany("INSERT INTO permits VALUES (?,?,?,?,?)", rows)
    conn.commit()
    _assert_splits(conn)
    conn.close()
    return destination


def _count(conn, sql):
    return conn.execute(sql).fetchone()[0]


def _assert_splits(conn):
    """The wrong and right filters in the set have to return different rows."""
    everyone = _count(conn, "SELECT COUNT(*) FROM permits")
    if everyone != 24:
        raise RuntimeError(f"expected 24 permits, got {everyone}")
    names = _count(conn, "SELECT COUNT(DISTINCT holder_name) FROM permits")
    if names <= 12:
        raise RuntimeError(f"holder names collapsed to {names}")
    splits = {
        "summer": "SELECT COUNT(*) FROM permits WHERE season = 'summer'",
        "autumn": "SELECT COUNT(*) FROM permits WHERE season = 'autumn'",
        "winter": "SELECT COUNT(*) FROM permits WHERE season = 'winter'",
        "tent": "SELECT COUNT(*) FROM permits WHERE shelter = 'tent'",
        "solo": "SELECT COUNT(*) FROM permits WHERE party = 'solo'",
        "guided": "SELECT COUNT(*) FROM permits WHERE party = 'guided'",
        "crew": "SELECT COUNT(*) FROM permits WHERE party = 'crew'",
        "crew_or_family": "SELECT COUNT(*) FROM permits WHERE party IN ('crew', 'family')",
        "yurt": "SELECT COUNT(*) FROM permits WHERE shelter = 'yurt'",
        "yurt_or_lodge": "SELECT COUNT(*) FROM permits WHERE shelter = 'yurt' OR shelter = 'lodge'",
        "one_holder": "SELECT COUNT(*) FROM permits WHERE holder_name = 'Sora Hale'",
    }
    got = {name: _count(conn, sql) for name, sql in splits.items()}
    distinct = (
        ("summer", "all"),
        ("tent", "all"),
        ("autumn", "winter"),
        ("solo", "guided"),
        ("crew", "crew_or_family"),
        ("yurt", "yurt_or_lodge"),
    )
    got["all"] = everyone
    for left, right in distinct:
        if got[left] == got[right] or got[left] == 0 or got[right] == 0:
            raise RuntimeError(f"{left} and {right} are not separated: {got[left]} vs {got[right]}")
    if not 0 < got["one_holder"] < everyone:
        raise RuntimeError(f"Sora Hale should be a proper subset, got {got['one_holder']}")

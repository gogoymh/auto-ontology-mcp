"""Five general mistakes that run and answer wrongly, on a schema no benchmark set uses.

Each check speaks only when a question is given: a strict word answered with an inclusive operator
(or the reverse), a date the question names filtered on another date column, a count or anti-join on
a table other than the one the question names, a dimension joined through the wrong table, and a
full name matched by one of its words.
"""

from __future__ import annotations

import sqlite3

import pytest

from auto_ontology_mcp.service import OntologyService

SCHEMA = """
CREATE TABLE venues (venue_id INTEGER PRIMARY KEY, name TEXT NOT NULL, city TEXT NOT NULL);
CREATE TABLE staff (
    staff_id INTEGER PRIMARY KEY, full_name TEXT NOT NULL,
    venue_id INTEGER NOT NULL REFERENCES venues(venue_id), hired_on TEXT NOT NULL
);
CREATE TABLE rooms (
    room_id INTEGER PRIMARY KEY, venue_id INTEGER NOT NULL REFERENCES venues(venue_id),
    label TEXT NOT NULL, capacity INTEGER NOT NULL
);
CREATE TABLE bookings (
    booking_id INTEGER PRIMARY KEY, room_id INTEGER NOT NULL REFERENCES rooms(room_id),
    staff_id INTEGER NOT NULL REFERENCES staff(staff_id), requested_on TEXT NOT NULL,
    starts_on TEXT NOT NULL, cancelled_on TEXT, attendees INTEGER NOT NULL
);
CREATE TABLE guests (guest_id INTEGER PRIMARY KEY, first_name TEXT NOT NULL, last_name TEXT NOT NULL);
CREATE TABLE invites (
    invite_id INTEGER PRIMARY KEY, booking_id INTEGER NOT NULL REFERENCES bookings(booking_id),
    guest_id INTEGER NOT NULL REFERENCES guests(guest_id), sent_on TEXT NOT NULL
);
CREATE TABLE inspections (
    inspection_id INTEGER PRIMARY KEY, room_id INTEGER NOT NULL REFERENCES rooms(room_id),
    inspected_on TEXT NOT NULL, score INTEGER NOT NULL
);
"""

STAFF = ["Mia Lopez", "Mia Tanaka", "Noel Grant", "Ruth Lopez", "Ivan Petrov", "Zoe Adams"]
GUESTS = [("Omar", "Diaz"), ("Omar", "Kruger"), ("Lina", "Diaz"), ("Paul", "Weber"), ("Tess", "Moon")]


@pytest.fixture(scope="module")
def venues(tmp_path_factory):
    from dataclasses import replace

    from auto_ontology_mcp.config import Settings

    home = tmp_path_factory.mktemp("venues")
    path = home / "venues.sqlite"
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.executemany("INSERT INTO venues VALUES (?,?,?)", [(1, "Central", "Lyon"), (2, "Quay", "Nantes"), (3, "Park", "Nantes")])
    con.executemany("INSERT INTO staff VALUES (?,?,?,?)", [(i, n, i % 3 + 1, f"2020-0{i}-10") for i, n in enumerate(STAFF, 1)])
    con.executemany("INSERT INTO rooms VALUES (?,?,?,?)", [(i, (i % 3) + 1, f"Room {i}", 20 + 10 * i) for i in range(1, 9)])
    rows = []
    for i in range(1, 41):
        month = i % 6 + 1
        rows.append((i, i % 8 + 1, i % 5 + 1, f"2024-{month:02d}-{i % 27 + 1:02d}", f"2024-{month + 1:02d}-{i % 27 + 1:02d}",
                     f"2024-{month + 2:02d}-01" if i % 4 == 0 else None, 30 + i * 2))
    con.executemany("INSERT INTO bookings VALUES (?,?,?,?,?,?,?)", rows)
    con.executemany("INSERT INTO guests VALUES (?,?,?)", [(i, f, last) for i, (f, last) in enumerate(GUESTS, 1)])
    con.executemany("INSERT INTO invites VALUES (?,?,?,?)", [(i, i % 40 + 1, i % 5 + 1, f"2024-0{i % 9 + 1}-03") for i in range(1, 31)])
    con.executemany("INSERT INTO inspections VALUES (?,?,?,?)", [(i, i % 8 + 1, f"2024-0{i % 9 + 1}-15", i % 5) for i in range(1, 21)])
    con.commit()
    con.close()
    settings = replace(Settings.from_env(), home=home, store_path=home / "ontology.db", token=None, vault=None,
                       semantic_search=False, scan_tables=(), pii_columns=())
    service = OntologyService(settings)
    service.add_datasource("venues", f"sqlite:///{path}")
    return service


def said(svc, sql, question=None):
    result = svc.validate_sql(sql, datasource="venues", question=question)
    return result["errors"] + result["warnings"]


# ------------------------------------------------------------------ boundary operator
@pytest.mark.parametrize(("question", "sql", "fix"), [
    ("How many bookings had more than 50 attendees?", "SELECT COUNT(*) FROM bookings WHERE attendees >= 50", "attendees > 50"),
    ("How many bookings had fewer than 60 attendees?", "SELECT COUNT(*) FROM bookings WHERE attendees <= 60", "attendees < 60"),
    ("참석자가 50명 이상인 예약은 몇 건인가?", "SELECT COUNT(*) FROM bookings WHERE attendees > 50", "attendees >= 50"),
    ("참석자가 70명 미만인 예약은 몇 건인가?", "SELECT COUNT(*) FROM bookings WHERE attendees <= 70", "attendees < 70"),
    ("How many bookings start after their requested date?", "SELECT COUNT(*) FROM bookings WHERE starts_on >= requested_on", ">"),
    ("How many bookings had 50 or more attendees?", "SELECT COUNT(*) FROM bookings WHERE 50 < attendees", ">="),
])
def test_a_strict_or_inclusive_word_answered_with_the_other_operator_is_flagged(venues, question, sql, fix):
    found = said(venues, sql, question)
    assert any("operator" in m and fix in m for m in found), found


@pytest.mark.parametrize(("question", "sql"), [
    ("How many bookings had at least 50 attendees?", "SELECT COUNT(*) FROM bookings WHERE attendees >= 50"),
    ("How many bookings had more than 50 attendees?", "SELECT COUNT(*) FROM bookings WHERE attendees > 50"),
    ("참석자가 50명을 초과한 예약은 몇 건인가?", "SELECT COUNT(*) FROM bookings WHERE attendees > 50"),
    ("참석자가 60명 이하인 예약은 몇 건인가?", "SELECT COUNT(*) FROM bookings WHERE attendees <= 60"),
    # '이후' reads both ways in Korean, so either operator is left alone.
    ("2024-03-01 이후에 요청된 예약은 몇 건인가?", "SELECT COUNT(*) FROM bookings WHERE requested_on >= '2024-03-01'"),
    ("How many bookings were requested on or after 2024-03-01?", "SELECT COUNT(*) FROM bookings WHERE requested_on >= '2024-03-01'"),
    # The comparison is about another number than the one the question bounds.
    ("How many bookings had more than 50 attendees?", "SELECT COUNT(*) FROM bookings WHERE attendees >= 51"),
])
def test_a_matching_operator_or_an_ambiguous_word_is_left_alone(venues, question, sql):
    assert said(venues, sql, question) == []


# ------------------------------------------------------------------ date column
@pytest.mark.parametrize(("question", "sql", "fix"), [
    ("How many bookings start in May 2024?",
     "SELECT COUNT(*) FROM bookings WHERE requested_on >= '2024-05-01' AND requested_on < '2024-06-01'", "starts_on"),
    ("취소일이 2024년 5월인 예약은 몇 건인가?",
     "SELECT COUNT(*) FROM bookings WHERE strftime('%Y-%m', starts_on) = '2024-05'", "cancelled_on"),
])
def test_a_date_the_question_names_filtered_on_another_date_column_is_flagged(venues, question, sql, fix):
    found = said(venues, sql, question)
    assert any("date" in m and fix in m for m in found), found


@pytest.mark.parametrize(("question", "sql"), [
    # One date column: nothing to choose between.
    ("How many inspections were done in May 2024?",
     "SELECT COUNT(*) FROM inspections WHERE inspected_on >= '2024-05-01' AND inspected_on < '2024-06-01'"),
    # No word that names one of the dates.
    ("How many bookings are there in May 2024?",
     "SELECT COUNT(*) FROM bookings WHERE requested_on >= '2024-05-01' AND requested_on < '2024-06-01'"),
    ("How many bookings start in May 2024?",
     "SELECT COUNT(*) FROM bookings WHERE starts_on >= '2024-05-01' AND starts_on < '2024-06-01'"),
])
def test_the_named_or_only_date_column_is_left_alone(venues, question, sql):
    assert said(venues, sql, question) == []


# ------------------------------------------------------------------ target table
@pytest.mark.parametrize(("question", "sql", "fix"), [
    ("How many rooms are in venues in Nantes?", "SELECT COUNT(*) FROM venues WHERE city = 'Nantes'", "rooms"),
    ("예약 기록이 한 건도 없는 직원의 이름을 구하라.",
     "SELECT s.full_name FROM staff s WHERE NOT EXISTS (SELECT 1 FROM invites i WHERE i.invite_id = s.staff_id)", "bookings"),
    ("Which staff have no bookings?",
     "SELECT s.full_name FROM staff s LEFT JOIN rooms r ON r.room_id = s.staff_id WHERE r.room_id IS NULL", "bookings"),
])
def test_a_count_or_anti_join_on_another_table_than_the_question_names_is_flagged(venues, question, sql, fix):
    found = said(venues, sql, question)
    assert any("table" in m and fix in m for m in found), found


@pytest.mark.parametrize(("question", "sql"), [
    ("How many venues are in Nantes?", "SELECT COUNT(*) FROM venues WHERE city = 'Nantes'"),
    ("How many rooms are in venues in Nantes?",
     "SELECT COUNT(*) FROM rooms r JOIN venues v ON v.venue_id = r.venue_id WHERE v.city = 'Nantes'"),
    ("예약 기록이 한 건도 없는 직원의 이름을 구하라.",
     "SELECT s.full_name FROM staff s WHERE NOT EXISTS (SELECT 1 FROM bookings b WHERE b.staff_id = s.staff_id)"),
])
def test_the_table_the_question_names_is_left_alone(venues, question, sql):
    assert said(venues, sql, question) == []


# ------------------------------------------------------------------ join path
def test_a_dimension_joined_through_another_table_than_the_question_names_is_flagged(venues):
    found = said(
        venues,
        "SELECT COUNT(*) FROM bookings b JOIN staff s ON s.staff_id = b.staff_id "
        "JOIN venues v ON v.venue_id = s.venue_id WHERE v.name = 'Central'",
        "How many bookings used a room at the Central venue?",
    )
    assert any("rooms.venue_id" in m and "staff.venue_id" in m for m in found), found


@pytest.mark.parametrize("question", [
    "How many bookings were made by staff whose venue is Central?",
    "직원의 소속 장소가 Central인 예약은 몇 건인가?",
])
def test_the_path_the_question_names_is_left_alone(venues, question):
    sql = ("SELECT COUNT(*) FROM bookings b JOIN staff s ON s.staff_id = b.staff_id "
           "JOIN venues v ON v.venue_id = s.venue_id WHERE v.name = 'Central'")
    assert said(venues, sql, question) == []


# ------------------------------------------------------------------ name prefix
def test_a_full_name_matched_by_its_first_word_is_flagged_with_evidence(venues):
    found = said(
        venues,
        "SELECT COUNT(*) FROM bookings b JOIN staff s ON s.staff_id = b.staff_id WHERE s.full_name LIKE 'Mia%'",
        "How many bookings did Mia Lopez make?",
    )
    assert any("= 'Mia Lopez'" in m and "2 different" in m for m in found), found


def test_a_full_name_matched_by_its_last_word_is_flagged_in_korean(venues):
    found = said(
        venues,
        "SELECT COUNT(*) FROM bookings b JOIN staff s ON s.staff_id = b.staff_id WHERE s.full_name LIKE '%Lopez'",
        "직원 Mia Lopez가 만든 예약은 몇 건인가?",
    )
    assert any("= 'Mia Lopez'" in m for m in found), found


def test_a_split_name_gets_both_columns_suggested(venues):
    found = said(
        venues,
        "SELECT COUNT(*) FROM invites i JOIN guests g ON g.guest_id = i.guest_id WHERE g.first_name LIKE 'Omar%'",
        "How many invites went to the guest Omar Diaz?",
    )
    assert any("first_name = 'Omar'" in m and "last_name = 'Diaz'" in m for m in found), found


@pytest.mark.parametrize(("question", "sql"), [
    ("How many staff have a name that starts with Mia?", "SELECT COUNT(*) FROM staff WHERE full_name LIKE 'Mia%'"),
    ("이름이 Mia로 시작하는 직원은 몇 명인가?", "SELECT COUNT(*) FROM staff WHERE full_name LIKE 'Mia%'"),
    ("How many bookings did Mia Lopez make?",
     "SELECT COUNT(*) FROM bookings b JOIN staff s ON s.staff_id = b.staff_id WHERE s.full_name = 'Mia Lopez'"),
    # Only one value starts with Noel, so the data shows the pattern answers right.
    ("How many bookings did Noel Grant make?",
     "SELECT COUNT(*) FROM bookings b JOIN staff s ON s.staff_id = b.staff_id WHERE s.full_name LIKE 'Noel%'"),
])
def test_a_prefix_the_question_asks_for_or_the_whole_name_is_left_alone(venues, question, sql):
    assert said(venues, sql, question) == []


# ------------------------------------------------------------------ no question, no guess
@pytest.mark.parametrize("sql", [
    "SELECT COUNT(*) FROM bookings WHERE attendees >= 50",
    "SELECT COUNT(*) FROM bookings WHERE requested_on >= '2024-05-01' AND requested_on < '2024-06-01'",
    "SELECT COUNT(*) FROM venues WHERE city = 'Nantes'",
    "SELECT COUNT(*) FROM bookings b JOIN staff s ON s.staff_id = b.staff_id JOIN venues v ON v.venue_id = s.venue_id",
    "SELECT COUNT(*) FROM staff WHERE full_name LIKE 'Mia%'",
])
def test_without_a_question_every_check_stays_silent(venues, sql):
    assert said(venues, sql) == []

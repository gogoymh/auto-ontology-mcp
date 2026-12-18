"""Deterministic public-library SQLite database for the blind SQL set."""

import sqlite3
from datetime import date, timedelta
from pathlib import Path
from random import Random

SCHEMA = """
CREATE TABLE branches (
    branch_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    city TEXT NOT NULL,
    opened_on TEXT NOT NULL
);

CREATE TABLE members (
    member_id INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL,
    email TEXT NOT NULL,
    joined_on TEXT NOT NULL,
    home_branch_id INTEGER NOT NULL REFERENCES branches(branch_id),
    status TEXT NOT NULL,
    birth_year INTEGER NOT NULL
);

CREATE TABLE authors (
    author_id INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL,
    nationality TEXT NOT NULL
);

CREATE TABLE books (
    book_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    author_id INTEGER NOT NULL REFERENCES authors(author_id),
    isbn TEXT NOT NULL,
    publication_year INTEGER NOT NULL,
    category TEXT NOT NULL,
    page_count INTEGER NOT NULL
);

CREATE TABLE copies (
    copy_id INTEGER PRIMARY KEY,
    book_id INTEGER NOT NULL REFERENCES books(book_id),
    branch_id INTEGER NOT NULL REFERENCES branches(branch_id),
    acquired_on TEXT NOT NULL,
    item_condition TEXT NOT NULL,
    barcode TEXT NOT NULL UNIQUE
);

CREATE TABLE loans (
    loan_id INTEGER PRIMARY KEY,
    copy_id INTEGER NOT NULL REFERENCES copies(copy_id),
    member_id INTEGER NOT NULL REFERENCES members(member_id),
    borrowed_on TEXT NOT NULL,
    due_on TEXT NOT NULL,
    returned_on TEXT,
    renewal_count INTEGER NOT NULL
);

CREATE TABLE holds (
    hold_id INTEGER PRIMARY KEY,
    book_id INTEGER NOT NULL REFERENCES books(book_id),
    member_id INTEGER NOT NULL REFERENCES members(member_id),
    branch_id INTEGER NOT NULL REFERENCES branches(branch_id),
    placed_on TEXT NOT NULL,
    status TEXT NOT NULL,
    ready_on TEXT
);

CREATE TABLE fines (
    fine_id INTEGER PRIMARY KEY,
    loan_id INTEGER NOT NULL REFERENCES loans(loan_id),
    member_id INTEGER NOT NULL REFERENCES members(member_id),
    amount_cents INTEGER NOT NULL,
    reason TEXT NOT NULL,
    assessed_on TEXT NOT NULL,
    waived INTEGER NOT NULL
);

CREATE TABLE payments (
    payment_id INTEGER PRIMARY KEY,
    member_id INTEGER NOT NULL REFERENCES members(member_id),
    fine_id INTEGER REFERENCES fines(fine_id),
    amount_cents INTEGER NOT NULL,
    paid_on TEXT NOT NULL,
    method TEXT NOT NULL
);
"""


def _iso(value):
    if isinstance(value, date):
        return value.isoformat()
    return value


def build_library_database(path, *, seed=11):
    rng = Random(seed)
    serial = rng.randrange(100000)
    # Seed 11 keeps the unallocated credit at 500 cents; other seeds shift it.
    unallocated_cents = 500 + (seed - 11) * 7

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        destination.unlink()

    branches = [
        (1, "Central", "Springfield", date(1998, 3, 15)),
        (2, "Riverside", "Springfield", date(2005, 7, 22)),
        (3, "Hilltop", "Oakridge", date(2012, 11, 8)),
    ]
    members = [
        (1, "Alice Nguyen", "alice.nguyen@example.com", date(2019, 4, 18), 1, "active", 1990),
        (2, "Ben Carter", "ben.carter@example.com", date(2016, 9, 27), 2, "suspended", 1982),
        (3, "Chloe Kim", "chloe.kim@example.com", date(2021, 1, 15), 1, "active", 2001),
        (4, "Diego Morales", "diego.morales@example.com", date(2012, 6, 8), 3, "expired", 1975),
        (5, "Alice Park", "alice.park@example.com", date(2020, 11, 23), 2, "active", 1995),
        (6, "Farah Osman", "farah.osman@example.com", date(2018, 2, 17), 2, "active", 1988),
        (7, "Grace Ibarra", "grace.ibarra@example.com", date(2022, 8, 4), 3, "active", 1999),
        (8, "Henry Cho", "henry.cho@example.com", date(2015, 3, 29), 1, "active", 1968),
        (9, "Irene Walsh", "irene.walsh@example.com", date(2014, 12, 11), 1, "suspended", 1958),
        (10, "Samir Patel", "samir.patel@example.com", date(2017, 7, 6), 3, "active", 1984),
        (11, "Nora Bennett", "nora.bennett@example.com", date(2023, 10, 9), 2, "active", 2004),
        (12, "Owen Blake", "owen.blake@example.com", date(2011, 5, 20), 1, "expired", 1962),
    ]
    authors = [
        (1, "Elena Voss", "Canada"),
        (2, "Marcus Hale", "USA"),
        (3, "Priya Shah", "India"),
        (4, "Jonah Adler", "Germany"),
        (5, "Elena Cho", "Korea"),
        (6, "Samuel Ortiz", "Mexico"),
        (7, "Hana Ito", "Japan"),
        (8, "Jordan Lee", "Korea"),
        (9, "Mina Park", "USA"),
    ]
    books = [
        (1, "The River Archive", 1, "9780000000011", 2016, "fiction", 320),
        (2, "The River Archive", 2, "9780000000028", 2021, "nonfiction", 280),
        (3, "Glass Orchards", 3, "9780000000035", 2018, "children", 96),
        (4, "Paper Satellites", 4, "9780000000042", 2009, "fiction", 410),
        (5, "North of Winter", 6, "9780000000059", 2014, "nonfiction", 250),
        (6, "Lantern Debt", 7, "9780000000066", 2022, "fiction", 360),
        (7, "Municipal Minutes", 5, "9780000000073", 2011, "reference", 500),
        (8, "Field Notes from Oakridge", 8, "9780000000080", 2019, "nonfiction", 210),
        (9, "The Quiet Stack", 9, "9780000000097", 2017, "fiction", 288),
        (10, "Salt Grammar", 4, "9780000000103", 2015, "children", 64),
        (11, "Copper Index", 2, "9780000000110", 2004, "reference", 620),
        (12, "Evening Routes", 3, "9780000000127", 2023, "fiction", 340),
        (13, "Harbor Ledgers", 5, "9780000000134", 2013, "reference", 180),
    ]
    copies = [
        (1, 1, 1, date(2016, 6, 14), "good", "C0001"),
        (2, 1, 1, date(2017, 2, 19), "fair", "C0002"),
        (3, 1, 2, date(2018, 8, 23), "good", "C0003"),
        (4, 1, 3, date(2019, 1, 17), "worn", "C0004"),
        (5, 2, 1, date(2021, 9, 12), "good", "C0005"),
        (6, 2, 2, date(2022, 3, 28), "good", "C0006"),
        (7, 3, 1, date(2018, 11, 5), "good", "C0007"),
        (8, 3, 3, date(2019, 5, 21), "damaged", "C0008"),
        (9, 4, 2, date(2010, 4, 18), "fair", "C0009"),
        (10, 5, 2, date(2014, 8, 9), "good", "C0010"),
        (11, 5, 3, date(2015, 12, 14), "lost", "C0011"),
        (12, 6, 1, date(2022, 7, 26), "good", "C0012"),
        (13, 7, 1, date(2011, 10, 3), "good", "C0013"),
        (14, 8, 3, date(2019, 9, 16), "good", "C0014"),
        (15, 8, 3, date(2020, 2, 11), "fair", "C0015"),
        (16, 9, 2, date(2017, 6, 30), "good", "C0016"),
        (17, 10, 1, date(2015, 4, 25), "worn", "C0017"),
        (18, 11, 2, date(2005, 1, 19), "fair", "C0018"),
        (19, 12, 1, date(2023, 5, 13), "good", "C0019"),
        (20, 12, 2, date(2023, 8, 7), "good", "C0020"),
        (21, 13, 1, date(2013, 4, 16), "good", f"C21-{serial:05d}"),
    ]
    # borrowed_on, returned_on, renewal_count; due_on is borrowed_on plus 21 days.
    loan_specs = [
        (1, 1, 1, date(2023, 1, 15), date(2023, 2, 3), 0),
        (2, 5, 1, date(2023, 3, 12), date(2023, 4, 9), 1),
        (3, 9, 1, date(2023, 6, 20), date(2023, 7, 11), 0),
        (4, 12, 1, date(2023, 9, 8), date(2023, 9, 20), 0),
        (5, 16, 1, date(2024, 1, 18), date(2024, 2, 15), 0),
        (6, 19, 1, date(2024, 5, 14), date(2024, 6, 1), 1),
        (7, 3, 2, date(2024, 10, 2), None, 0),
        (8, 6, 2, date(2024, 3, 19), date(2024, 4, 20), 0),
        (9, 10, 4, date(2019, 7, 14), date(2019, 8, 4), 0),
        (10, 14, 4, date(2020, 2, 11), date(2020, 3, 18), 1),
        (11, 7, 5, date(2024, 4, 16), date(2024, 5, 6), 0),
        (12, 17, 5, date(2024, 8, 21), None, 0),
        (13, 2, 6, date(2022, 11, 9), date(2022, 12, 6), 0),
        (14, 20, 6, date(2024, 6, 18), date(2024, 7, 9), 0),
        (15, 4, 7, date(2024, 9, 3), None, 2),
        (16, 15, 7, date(2024, 2, 13), date(2024, 3, 5), 0),
        (17, 18, 8, date(2023, 5, 22), date(2023, 6, 10), 0),
        (18, 1, 8, date(2023, 11, 7), date(2023, 11, 28), 0),
        (19, 8, 9, date(2021, 6, 15), date(2021, 7, 22), 0),
        (20, 11, 10, date(2022, 4, 19), date(2022, 5, 10), 0),
        (21, 10, 10, date(2024, 7, 25), date(2024, 8, 28), 0),
        (22, 9, 12, date(2018, 3, 14), date(2018, 4, 11), 0),
        (23, 5, 6, date(2024, 12, 2), None, 0),
    ]
    loans = [
        (
            loan_id,
            copy_id,
            member_id,
            borrowed,
            borrowed + timedelta(days=21),
            returned,
            renewals,
        )
        for loan_id, copy_id, member_id, borrowed, returned, renewals in loan_specs
    ]
    holds = [
        (1, 6, 3, 1, date(2024, 11, 2), "waiting", None),
        (2, 3, 3, 1, date(2024, 10, 14), "ready", date(2024, 10, 20)),
        (3, 9, 11, 2, date(2024, 9, 9), "cancelled", None),
        (4, 12, 1, 1, date(2024, 4, 30), "fulfilled", date(2024, 5, 10)),
        (5, 5, 7, 3, date(2024, 12, 5), "waiting", None),
        (6, 10, 6, 2, date(2024, 8, 19), "ready", date(2024, 8, 26)),
        (7, 4, 2, 2, date(2024, 1, 22), "cancelled", None),
        (8, 1, 10, 3, date(2024, 11, 11), "waiting", None),
        (9, 11, 8, 1, date(2023, 5, 2), "fulfilled", date(2023, 5, 18)),
        (10, 8, 9, 1, date(2024, 6, 27), "waiting", None),
        (11, 2, 4, 3, date(2020, 1, 16), "fulfilled", date(2020, 2, 2)),
        (12, 6, 5, 2, date(2024, 12, 8), "ready", date(2024, 12, 12)),
    ]
    fines = [
        (1, 2, 1, 150, "overdue", date(2023, 4, 10), 0),
        (2, 5, 1, 200, "overdue", date(2024, 2, 16), 0),
        (3, 8, 2, 300, "overdue", date(2024, 4, 21), 0),
        (4, 7, 2, 500, "overdue", date(2024, 11, 6), 0),
        (5, 10, 4, 250, "overdue", date(2020, 3, 19), 0),
        (6, 13, 6, 175, "overdue", date(2022, 12, 7), 0),
        (7, 19, 9, 400, "overdue", date(2021, 7, 23), 1),
        (8, 19, 9, 800, "damaged", date(2021, 7, 23), 0),
        (9, 21, 10, 350, "overdue", date(2024, 8, 29), 0),
        (10, 22, 12, 125, "overdue", date(2018, 4, 12), 0),
    ]
    payments = [
        (1, 1, 1, 100, date(2023, 4, 18), "card"),
        (2, 1, 1, 50, date(2023, 4, 25), "card"),
        (3, 1, 2, 200, date(2024, 2, 20), "online"),
        (4, 2, 3, 100, date(2024, 5, 3), "cash"),
        (5, 4, 5, 250, date(2020, 3, 28), "cash"),
        (6, 6, 6, 175, date(2022, 12, 15), "card"),
        (7, 9, 8, 300, date(2021, 8, 9), "cash"),
        (8, 10, 9, 200, date(2024, 9, 12), "online"),
        (9, 12, 10, 125, date(2018, 4, 19), "cash"),
        (10, 8, None, unallocated_cents, date(2023, 12, 2), "card"),
        (11, 2, 4, 200, date(2024, 11, 19), "online"),
    ]

    connection = sqlite3.connect(destination)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(SCHEMA)
        _insert(connection, "branches", 4, branches)
        _insert(connection, "members", 7, members)
        _insert(connection, "authors", 3, authors)
        _insert(connection, "books", 7, books)
        _insert(connection, "copies", 6, copies)
        _insert(connection, "loans", 7, loans)
        _insert(connection, "holds", 7, holds)
        _insert(connection, "fines", 7, fines)
        _insert(connection, "payments", 6, payments)
        connection.commit()
    finally:
        connection.close()


def _insert(connection, table, width, rows):
    placeholders = ", ".join(["?"] * width)
    sql = f"INSERT INTO {table} VALUES ({placeholders})"
    connection.executemany(sql, [tuple(_iso(value) for value in row) for row in rows])

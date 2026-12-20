#!/usr/bin/env python3
"""How much SQL that runs but answers wrongly does ``validate_sql`` catch?

``sql_pitfalls.json`` pairs a wrong query with the right one for the same question. Both are run
first: a pair whose two results are equal proves nothing, so it fails the run as a broken item. Then
``validate_sql`` judges both. A wrong query counts as caught when it gets an error or a warning; a
right query (and every query of the ``clean`` list) that gets one counts as a false alarm.

``dev`` runs on the retail demo database. ``holdout`` runs on a second schema, built here, whose
items were committed before the checks were written: it tells whether the checks know the mistake or
only the test item. The two scores are always reported apart.

    uv run python benchmarks/sql_pitfalls.py --set all
    uv run python benchmarks/sql_pitfalls.py --set dev --min-recall 0.9 --max-false-positives 0
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import random
import sqlite3
import sys
import tempfile
import time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from auto_ontology_mcp.config import Settings
from auto_ontology_mcp.demo import build_demo_database
from auto_ontology_mcp.service import OntologyService

ITEMS_PATH = Path(__file__).resolve().parent / "sql_pitfalls.json"
SETS = ("dev", "holdout", "blind", "blind2", "blind3", "blind4", "blind5", "blind6", "negative_state", "blind7")

# Joins a person reviews once per database, as the benchmark of the demo does (tasks.json "setup").
DEMO_REVIEW: tuple[dict[str, Any], ...] = (
    {"action": "accept", "source": "employees.manager_id", "target": "employees.employee_id"},
    {"action": "add", "source": "orders.sales_rep_id", "target": "employees.employee_id", "role": "sales rep"},
    {"action": "update", "source": "customers.delivery_city_id", "target": "cities.city_id", "is_default": True},
)

SUBSCRIPTIONS_SCHEMA = """
CREATE TABLE plans (plan_id INTEGER PRIMARY KEY, plan_name TEXT NOT NULL, tier TEXT NOT NULL, monthly_fee REAL NOT NULL);
CREATE TABLE accounts (
    account_id INTEGER PRIMARY KEY, company_name TEXT NOT NULL, country TEXT NOT NULL, created_on TEXT NOT NULL,
    referred_by INTEGER REFERENCES accounts(account_id)
);
CREATE TABLE agents (
    agent_id INTEGER PRIMARY KEY, agent_name TEXT NOT NULL, team TEXT NOT NULL,
    lead_id INTEGER REFERENCES agents(agent_id)
);
CREATE TABLE subscriptions (
    subscription_id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES accounts(account_id),
    plan_id INTEGER NOT NULL REFERENCES plans(plan_id), started_on TEXT NOT NULL, cancelled_on TEXT,
    state TEXT NOT NULL, seats INTEGER NOT NULL
);
CREATE TABLE invoices (
    invoice_id INTEGER PRIMARY KEY, subscription_id INTEGER NOT NULL REFERENCES subscriptions(subscription_id),
    issued_on TEXT NOT NULL, amount REAL NOT NULL, tax_rate REAL NOT NULL
);
CREATE TABLE payments (
    payment_id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL REFERENCES invoices(invoice_id),
    method TEXT NOT NULL, paid_amount REAL NOT NULL
);
CREATE TABLE support_tickets (
    ticket_id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES accounts(account_id),
    agent_id INTEGER REFERENCES agents(agent_id), opened_at TEXT NOT NULL, priority TEXT NOT NULL, satisfaction INTEGER
);
CREATE TABLE usage_daily (
    usage_id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES accounts(account_id),
    usage_day TEXT NOT NULL, api_calls INTEGER NOT NULL
);
"""


def build_subscriptions_database(path: Path, *, seed: int = 11) -> Path:
    """A small subscription service: plans, accounts, invoices, payments, support and usage."""
    rng = random.Random(seed)
    path.unlink(missing_ok=True)
    con = sqlite3.connect(path)
    con.executescript(SUBSCRIPTIONS_SCHEMA)
    plans = [(1, "Starter", "basic", 19.0), (2, "Team", "pro", 49.0), (3, "Business", "pro", 99.0), (4, "Enterprise", "enterprise", 249.0)]
    con.executemany("INSERT INTO plans VALUES (?,?,?,?)", plans)
    words = ["Acme", "Globex", "Initech", "Umbrella", "Hooli", "Stark", "Wayne", "Cyberdyne"]
    start = date(2022, 6, 1)
    accounts = []
    for i in range(1, 121):
        referrer = rng.randint(1, i - 1) if i > 1 and rng.random() < 0.4 else None
        created = (start + timedelta(days=rng.randint(0, 900))).isoformat()
        accounts.append((i, f"{rng.choice(words)} {rng.choice(['Labs', 'Group', 'Works'])}", rng.choice(["KR", "JP", "US", "DE"]), created, referrer))
    con.executemany("INSERT INTO accounts VALUES (?,?,?,?,?)", accounts)
    # Two agents share a name, as people do.
    names = ["Mina Cho", "Leo Brandt", "Ivy Tran", "Omar Haddad", "Mina Cho", "Nora Lindt", "Sven Auer", "Ada Moreau", "Kai Mori"]
    agents = [(i + 1, n, "billing" if i % 3 == 0 else "technical", None if i == 0 else (1 if i < 3 else rng.randint(2, 3))) for i, n in enumerate(names)]
    con.executemany("INSERT INTO agents VALUES (?,?,?,?)", agents)
    subscriptions, invoices, payments = [], [], []
    for account_id in range(1, 111):  # the last accounts never subscribed
        for _ in range(rng.randint(1, 3)):
            sid = len(subscriptions) + 1
            plan = rng.choice(plans)
            begun = date(2023, 1, 1) + timedelta(days=rng.randint(0, 780))
            state = rng.choices(["active", "cancelled", "trial", "past_due"], [6, 3, 1, 1])[0]
            ended = (begun + timedelta(days=rng.randint(30, 400))).isoformat() if state == "cancelled" else None
            subscriptions.append((sid, account_id, plan[0], begun.isoformat(), ended, state, rng.randint(1, 80)))
            for month in range(0 if state == "trial" else rng.randint(1, 8)):
                iid = len(invoices) + 1
                amount = round(plan[3] * rng.choice([1, 1, 1, 2, 3]), 2)
                invoices.append((iid, sid, (begun + timedelta(days=30 * month)).isoformat(), amount, rng.choice([0.0, 0.1, 0.19, 0.2])))
                if rng.random() < 0.85:
                    payments.append((len(payments) + 1, iid, rng.choice(["card", "card", "transfer"]), amount))
    con.executemany("INSERT INTO subscriptions VALUES (?,?,?,?,?,?,?)", subscriptions)
    con.executemany("INSERT INTO invoices VALUES (?,?,?,?,?)", invoices)
    con.executemany("INSERT INTO payments VALUES (?,?,?,?)", payments)
    tickets = []
    for i in range(1, 601):
        opened = datetime(2023, 9, 1) + timedelta(minutes=rng.randint(0, 60 * 24 * 420))
        # Agent 9 is new and has handled nothing yet.
        agent = rng.randint(1, 8) if rng.random() < 0.9 else None
        tickets.append((i, rng.randint(1, 120), agent, opened.strftime("%Y-%m-%d %H:%M:%S"),
                        rng.choices(["low", "normal", "high", "urgent"], [3, 5, 2, 1])[0], rng.randint(1, 5) if rng.random() < 0.6 else None))
    tickets.append((601, 4, 2, "2024-03-31 15:20:00", "high", 4))
    con.executemany("INSERT INTO support_tickets VALUES (?,?,?,?,?,?)", tickets)
    usage = []
    for i in range(1, 801):
        day = date(2023, 10, 1) + timedelta(days=rng.randint(0, 400))
        usage.append((i, rng.randint(1, 110), day.strftime("%m/%d/%Y"), rng.randint(10, 5000)))
    usage.append((801, 5, "03/01/2024", 120))
    con.executemany("INSERT INTO usage_daily VALUES (?,?,?,?)", usage)
    con.commit()
    con.close()
    return path


CLINIC_SCHEMA = """
CREATE TABLE departments (dept_id INTEGER PRIMARY KEY, dept_name TEXT NOT NULL, floor INTEGER, annual_budget REAL NOT NULL);
CREATE TABLE doctors (
    doctor_id INTEGER PRIMARY KEY, full_name TEXT NOT NULL, dept_id INTEGER NOT NULL REFERENCES departments(dept_id),
    hired_on TEXT NOT NULL, left_on TEXT
);
CREATE TABLE patients (
    patient_id INTEGER PRIMARY KEY, full_name TEXT NOT NULL, sex TEXT NOT NULL, birth_date TEXT NOT NULL, region TEXT,
    height_cm REAL, weight_kg REAL
);
CREATE TABLE visits (
    visit_id INTEGER PRIMARY KEY, patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
    doctor_id INTEGER NOT NULL REFERENCES doctors(doctor_id), checked_in TEXT NOT NULL, checked_out TEXT,
    visit_type TEXT NOT NULL, outcome TEXT NOT NULL
);
CREATE TABLE diagnoses (
    diagnosis_id INTEGER PRIMARY KEY, visit_id INTEGER NOT NULL REFERENCES visits(visit_id), code TEXT NOT NULL,
    is_primary INTEGER NOT NULL
);
CREATE TABLE drugs (drug_id INTEGER PRIMARY KEY, drug_name TEXT NOT NULL, list_price REAL NOT NULL);
CREATE TABLE prescriptions (
    prescription_id INTEGER PRIMARY KEY, visit_id INTEGER NOT NULL REFERENCES visits(visit_id),
    drug_id INTEGER NOT NULL REFERENCES drugs(drug_id), qty INTEGER NOT NULL, charged REAL NOT NULL
);
CREATE TABLE bills (
    bill_id INTEGER PRIMARY KEY, visit_id INTEGER NOT NULL REFERENCES visits(visit_id), currency TEXT NOT NULL,
    total REAL NOT NULL, status TEXT NOT NULL, billed_on TEXT NOT NULL
);
CREATE TABLE receipts (
    receipt_id INTEGER PRIMARY KEY, bill_id INTEGER NOT NULL REFERENCES bills(bill_id), kind TEXT NOT NULL,
    amount REAL NOT NULL, received_on TEXT NOT NULL
);
CREATE TABLE lab_results (
    result_id INTEGER PRIMARY KEY, visit_id INTEGER NOT NULL REFERENCES visits(visit_id), test_name TEXT NOT NULL,
    value REAL, unit TEXT NOT NULL, taken_at TEXT NOT NULL
);
CREATE TABLE staffing (
    dept_id INTEGER NOT NULL REFERENCES departments(dept_id), month TEXT NOT NULL, headcount INTEGER NOT NULL,
    PRIMARY KEY (dept_id, month)
);
"""


def build_clinic_database(path: Path, *, seed: int = 5) -> Path:
    """A clinic: departments, doctors, patients, visits, diagnoses, prescriptions, bills in two currencies, lab results."""
    rng = random.Random(seed)
    path.unlink(missing_ok=True)
    con = sqlite3.connect(path)
    con.executescript(CLINIC_SCHEMA)
    stamp = "%Y-%m-%d %H:%M:%S"
    for i, name in enumerate(["Cardiology", "Oncology", "Pediatrics", "Orthopedics", "Emergency"], 1):
        con.execute("INSERT INTO departments VALUES (?,?,?,?)", (i, name, rng.choice([1, 2, 3]), rng.choice([1.2, 2.5, 3.1]) * 1e6))
    con.execute("INSERT INTO departments VALUES (6, 'Dermatology', NULL, 800000)")
    # Two doctors share a name, as people do.
    names = ["Kim Jisoo", "Lee Minho", "Park Sora", "Choi Dana", "Jung Haneul", "Kim Jisoo", "Han Yuri", "Oh Taemin", "Seo Jin",
             "Yoon Ara", "Bae Noah", "Lim Eun"]
    for i, name in enumerate(names, 1):
        dept, hired = rng.randint(1, 5), (date(2015, 1, 1) + timedelta(days=rng.randint(0, 3000))).isoformat()
        con.execute("INSERT INTO doctors VALUES (?,?,?,?,?)", (i, name, dept, hired, "2024-05-31" if i in (3, 8) else None))
    for i in range(1, 401):
        con.execute("INSERT INTO patients VALUES (?,?,?,?,?,?,?)", (
            i, f"Patient {rng.randint(1, 330)}", rng.choice("FM"),
            (date(1940, 1, 1) + timedelta(days=rng.randint(0, 30000))).isoformat(), rng.choice(["Seoul", "Busan", "Daegu", None]),
            rng.choice([None] + [round(rng.uniform(140, 190), 1)] * 5), round(rng.uniform(40, 110), 1)))
    diagnosis = 0
    for i in range(1, 1501):
        begun, ended = datetime(2023, 1, 1) + timedelta(minutes=rng.randint(0, 60 * 24 * 725)), None
        if rng.random() >= 0.05:
            ended = (begun + timedelta(minutes=rng.randint(15, 3000))).strftime(stamp)
        con.execute("INSERT INTO visits VALUES (?,?,?,?,?,?,?)", (
            i, rng.randint(1, 360), rng.randint(1, 12), begun.strftime(stamp), ended,
            rng.choice(["outpatient", "inpatient", "emergency"]),
            rng.choices(["treated", "referred", "no_show", "cancelled"], [7, 1, 1, 1])[0]))
        for k in range(rng.randint(0, 3)):
            diagnosis += 1
            code = rng.choice(["I10", "I20", "I21", "E11", "J45", "M54", "C50"])
            con.execute("INSERT INTO diagnoses VALUES (?,?,?,?)", (diagnosis, i, code, int(k == 0)))
    for i in range(1, 16):
        con.execute("INSERT INTO drugs VALUES (?,?,?)", (i, f"Drug {chr(64 + i)}", round(rng.uniform(2, 80), 2)))
    prices = dict(con.execute("SELECT drug_id, list_price FROM drugs"))
    for i in range(1, 2601):
        drug, qty = rng.randint(1, 15), rng.randint(1, 10)
        con.execute("INSERT INTO prescriptions VALUES (?,?,?,?,?)", (
            i, rng.randint(1, 1500), drug, qty, round(prices[drug] * qty * rng.choice([1, 1, 0.9, 0.8]), 2)))
    receipt = 0
    for i in range(1, 1401):
        currency = rng.choices(["KRW", "USD"], [8, 2])[0]
        total = round(rng.uniform(20, 900) * (1300 if currency == "KRW" else 1), 2)
        billed = date(2023, 1, 5) + timedelta(days=rng.randint(0, 720))
        status = rng.choices(["paid", "open", "void"], [7, 2, 1])[0]
        con.execute("INSERT INTO bills VALUES (?,?,?,?,?,?)", (i, i, currency, total, status, billed.isoformat()))
        if status != "paid":
            continue
        for part in [1] if rng.random() < 0.7 else [0.5, 0.5]:
            receipt += 1
            con.execute("INSERT INTO receipts VALUES (?,?,?,?,?)", (
                receipt, i, "payment", round(total * part, 2), (billed + timedelta(days=rng.randint(0, 40))).isoformat()))
        if rng.random() < 0.1:
            receipt += 1
            con.execute("INSERT INTO receipts VALUES (?,?,?,?,?)", (
                receipt, i, "refund", round(total * 0.3, 2), (billed + timedelta(days=50)).isoformat()))
    ranges = {"mg/dL": (70, 200), "mmol/L": (3.5, 11), "%": (4, 12)}
    for i in range(1, 2001):
        test = rng.choice(["glucose", "hba1c", "ldl"])
        unit = rng.choice(["mg/dL", "mmol/L"]) if test != "hba1c" else "%"
        # The generator the items were written against drew a value in every unit before picking one.
        value = None if rng.random() < 0.05 else round({u: rng.uniform(*r) for u, r in ranges.items()}[unit], 1)
        con.execute("INSERT INTO lab_results VALUES (?,?,?,?,?,?)", (
            i, rng.randint(1, 1500), test, value, unit,
            (datetime(2023, 1, 1) + timedelta(minutes=rng.randint(0, 60 * 24 * 725))).strftime(stamp)))
    for dept in range(1, 6):
        for year in (2023, 2024):
            for month in range(1, 13):
                if not (dept == 5 and year == 2023 and month < 4):
                    con.execute("INSERT INTO staffing VALUES (?,?,?)", (dept, f"{year}-{month:02d}", rng.randint(8, 40)))
    con.commit()
    con.close()
    return path


SCHOOL_SCHEMA = """
CREATE TABLE campuses (
    campus_id INTEGER PRIMARY KEY,
    campus_name TEXT,
    city TEXT
);
CREATE TABLE departments (
    dept_id INTEGER PRIMARY KEY,
    dept_name TEXT,
    campus_id INTEGER,
    opened_on TEXT
);
CREATE TABLE teachers (
    teacher_id INTEGER PRIMARY KEY,
    full_name TEXT,
    dept_id INTEGER,
    hired_on TEXT,
    left_on TEXT
);
CREATE TABLE students (
    student_id INTEGER PRIMARY KEY,
    full_name TEXT,
    birth_date TEXT,
    home_city TEXT
);
CREATE TABLE courses (
    course_id INTEGER PRIMARY KEY,
    dept_id INTEGER,
    course_name TEXT,
    credits INTEGER,
    list_fee REAL
);
CREATE TABLE enrollments (
    enrollment_id INTEGER PRIMARY KEY,
    student_id INTEGER,
    course_id INTEGER,
    term TEXT,
    status TEXT,
    grade_points INTEGER,
    tuition REAL,
    is_for_credit INTEGER,
    enrolled_on TEXT
);
CREATE TABLE payments (
    payment_id INTEGER PRIMARY KEY,
    enrollment_id INTEGER,
    kind TEXT,
    amount REAL,
    currency TEXT,
    paid_on TEXT
);
CREATE TABLE attendance (
    attendance_id INTEGER PRIMARY KEY,
    enrollment_id INTEGER,
    met_on TEXT,
    hours REAL
);
CREATE TABLE sections (
    section_id INTEGER PRIMARY KEY,
    course_id INTEGER,
    teacher_id INTEGER,
    term TEXT,
    seats INTEGER
);
CREATE TABLE supplies (
    supply_id INTEGER PRIMARY KEY,
    course_id INTEGER,
    item TEXT,
    qty INTEGER,
    unit_price REAL,
    charged REAL
);
"""

TERMS = (
    ("2022-1", "2022-03-02"),
    ("2022-2", "2022-09-01"),
    ("2023-1", "2023-03-02"),
    ("2023-2", "2023-09-01"),
    ("2024-1", "2024-03-04"),
    ("2024-2", "2024-09-02"),
)

FAMILIES = (
    "김", "이", "박", "최", "정", "강", "조", "윤", "장", "임", "한", "오", "서", "신", "권",
)
GIVENS = (
    "서연", "하은", "도윤", "지우", "서준", "하윤", "예준", "수아", "시우", "지호",
    "수빈", "현우", "채원", "은우", "다은",
)
CITIES = ("Seoul", "Busan", "Incheon", "Daegu", "Daejeon", "Gwangju", "Suwon", "Ulsan")


def build_school_database(path: Path, *, seed: int = 7) -> Path:
    """A school: campuses, teachers, students, enrollments, payments, attendance and section seats."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    rng = random.Random(seed)
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(SCHOOL_SCHEMA)
        _populate(conn, rng)
        _separate_march_and_growth(conn)
        _require_anchors(conn)
        conn.commit()
    finally:
        conn.close()
    return path


def _term_indexes(sid: int) -> list[int]:
    if sid == 9 or sid >= 90:
        return []
    if sid <= 40:
        return [0, 1, 2, 3, 4, 5]
    if sid <= 55:
        return [2, 3, 4, 5]
    if sid <= 70:
        return [4, 5]
    if sid <= 89:
        return [0, 1]
    return []


def _blocked_courses(sid: int) -> set[int]:
    blocked: set[int] = set()
    if sid in (4, 5):
        blocked.add(2)
    if sid in (6, 7):
        blocked.add(1)
    return blocked


def _choose_status(term: str, rng: random.Random) -> str:
    if term == "2024-2":
        weights = (("enrolled", 70), ("dropped", 18), ("completed", 12))
    elif term.startswith("2024"):
        weights = (("enrolled", 40), ("dropped", 15), ("completed", 45))
    else:
        weights = (("completed", 72), ("dropped", 18), ("enrolled", 10))
    roll = rng.randrange(100)
    upto = 0
    for name, weight in weights:
        upto += weight
        if roll < upto:
            return name
    return weights[-1][0]


def _populate(conn: sqlite3.Connection, rng: random.Random) -> None:
    conn.executemany(
        "INSERT INTO campuses (campus_id, campus_name, city) VALUES (?, ?, ?)",
        (
            (1, "Central", "Seoul"),
            (2, "Harbor", "Busan"),
            (3, "Bay", "Incheon"),
            (4, "Hill", "Daegu"),
        ),
    )
    conn.executemany(
        "INSERT INTO departments (dept_id, dept_name, campus_id, opened_on) VALUES (?, ?, ?, ?)",
        (
            (1, "Computer Science", 1, "1998-03-02"),
            (2, "Mathematics", 1, "1985-09-01"),
            (3, "Physics", 2, "1992-03-01"),
            (4, "History", 2, "1978-03-01"),
            (5, "Music", 3, "2004-09-01"),
            (6, "Biology", 3, "2001-03-01"),
            (7, "Economics", 4, "1999-03-01"),
            (8, "Literature", 4, "1988-09-01"),
        ),
    )
    teachers = (
        (1, "김민준", 1, "2014-03-01", None),
        (2, "김민준", 2, "2016-09-01", None),
        (3, "박소연", 1, "2011-03-01", "2023-08-31"),
        (4, "이하늘", 1, "2019-03-01", None),
        (5, "최유나", 3, "2012-09-01", None),
        (6, "정대호", 3, "2010-03-01", "2022-12-31"),
        (7, "한지수", 4, "2015-03-01", None),
        (8, "오서준", 6, "2018-03-01", None),
        (9, "강미라", 6, "2020-09-01", "2024-01-15"),
        (10, "윤태양", 7, "2013-03-01", None),
        (11, "서하늘", 7, "2017-09-01", None),
        (12, "배준호", 8, "2016-03-01", None),
        (13, "노은채", 2, "2009-03-01", "2021-02-28"),
        (14, "신도윤", 4, "2021-03-01", None),
        (15, "문가은", 8, "2018-09-01", None),
    )
    conn.executemany(
        "INSERT INTO teachers (teacher_id, full_name, dept_id, hired_on, left_on) VALUES (?, ?, ?, ?, ?)",
        teachers,
    )
    teachers_by_dept: dict[int, list[int]] = {}
    for teacher_id, _name, dept_id, _hired, _left in teachers:
        teachers_by_dept.setdefault(dept_id, []).append(teacher_id)

    students = []
    for sid in range(1, 91):
        full_name = FAMILIES[(sid - 1) % 15] + GIVENS[(sid - 1) // 15]
        year = 1998 + (sid % 14)
        month = (sid % 12) + 1
        day = (sid % 27) + 1
        birth = f"{year:04d}-{month:02d}-{day:02d}"
        if sid == 1:
            birth = "2006-11-20"
        elif sid == 2:
            birth = "2006-09-02"
        elif sid == 3:
            birth = "2006-09-01"
        elif sid == 21:
            birth = "2006-03-15"
        home_city = None if sid % 9 == 0 else CITIES[sid % 8]
        students.append((sid, full_name, birth, home_city))
    conn.executemany(
        "INSERT INTO students (student_id, full_name, birth_date, home_city) VALUES (?, ?, ?, ?)",
        students,
    )

    courses = (
        (1, 1, "Algorithms", 3, 450000.0),
        (2, 1, "Databases", 3, 480000.0),
        (3, 1, "Operating Systems", 4, 520000.0),
        (4, 2, "Calculus I", 3, 400000.0),
        (5, 2, "Linear Algebra", 3, 420000.0),
        (6, 2, "Statistics", 3, 390000.0),
        (7, 3, "Mechanics", 4, 500000.0),
        (8, 3, "Electromagnetism", 4, 510000.0),
        (9, 3, "Quantum Basics", 3, 470000.0),
        (10, 4, "Ethics", 2, 250000.0),
        (11, 4, "Korean History", 3, 300000.0),
        (12, 4, "World History", 3, 310000.0),
        (13, 5, "Choir", 2, 270000.0),
        (14, 5, "Music Theory", 3, 330000.0),
        (15, 5, "Piano Studio", 2, 360000.0),
        (16, 6, "Genetics", 3, 530000.0),
        (17, 6, "Ecology", 3, 360000.0),
        (18, 6, "Cell Biology", 4, 540000.0),
        (19, 7, "Microeconomics", 3, 410000.0),
        (20, 7, "Macroeconomics", 3, 410000.0),
        (21, 7, "Econometrics", 3, 460000.0),
        (22, 8, "Modern Poetry", 2, 280000.0),
        (23, 8, "Novel Workshop", 3, 320000.0),
        (24, 8, "Comparative Literature", 3, 340000.0),
    )
    conn.executemany(
        "INSERT INTO courses (course_id, dept_id, course_name, credits, list_fee) VALUES (?, ?, ?, ?, ?)",
        courses,
    )
    fees = {course_id: list_fee for course_id, _dept, _name, _credits, list_fee in courses}
    course_ids = [course_id for course_id, *_rest in courses]

    explicit = (
        (1, 1, "2023-1", "2023-03-02", "completed", 95, 410000.0, 1),
        (1, 2, "2023-1", "2023-03-02", "completed", 90, 430000.0, 1),
        (1, 3, "2023-2", "2023-09-01", "completed", 88, 400000.0, 1),
        (2, 1, "2022-2", "2022-09-01", "completed", 80, 390000.0, 1),
        (2, 2, "2024-1", "2024-03-04", "completed", 85, 420000.0, 1),
        (3, 1, "2024-1", "2024-03-04", "enrolled", None, 450000.0, 1),
        (3, 2, "2024-2", "2024-09-02", "enrolled", None, 460000.0, 1),
        (4, 1, "2023-2", "2023-09-01", "completed", 70, 250000.0, 0),
        (5, 1, "2022-1", "2022-03-02", "completed", 75, 300000.0, 1),
        (6, 2, "2023-1", "2023-03-02", "completed", 82, 310000.0, 1),
        (7, 2, "2022-1", "2022-03-02", "dropped", None, 280000.0, 1),
        (8, 10, "2023-1", "2023-03-02", "completed", 91, 200000.0, 1),
        (8, 1, "2023-2", "2023-09-01", "completed", 77, 360000.0, 1),
        (9, 10, "2023-2", "2023-09-01", "completed", 66, 180000.0, 1),
        (10, 4, "2022-1", "2022-03-02", "completed", 84, 270000.0, 1),
    )
    seen: set[tuple[int, int, str]] = set()
    enroll_rows = []

    def add_enrollment(student_id, course_id, term, enrolled_on, status, grade_points, tuition, is_for_credit):
        key = (student_id, course_id, term)
        if key in seen:
            return
        seen.add(key)
        enroll_rows.append(
            (student_id, course_id, term, status, grade_points, tuition, is_for_credit, enrolled_on)
        )

    for row in explicit:
        add_enrollment(*row)

    for sid in range(1, 91):
        blocked = _blocked_courses(sid)
        pool = [course_id for course_id in course_ids if course_id not in blocked]
        for index in _term_indexes(sid):
            term, enrolled_on = TERMS[index]
            status_roll = _choose_status(term, rng)
            for course_id in rng.sample(pool, 2):
                status = status_roll if course_id == pool[0] else _choose_status(term, rng)
                if status == "completed":
                    grade = rng.randint(55, 100)
                else:
                    grade = None
                tuition = round(fees[course_id] * (0.62 + rng.random() * 0.38), 2)
                credit = 0 if rng.random() < 0.15 else 1
                add_enrollment(sid, course_id, term, enrolled_on, status, grade, tuition, credit)

    conn.executemany(
        """
        INSERT INTO enrollments (
            student_id, course_id, term, status, grade_points, tuition, is_for_credit, enrolled_on
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        enroll_rows,
    )

    payments = []
    enrollment_rows = conn.execute(
        "SELECT enrollment_id, enrolled_on FROM enrollments ORDER BY enrollment_id"
    ).fetchall()
    for enrollment_id, enrolled_on in enrollment_rows:
        if enrollment_id % 11 == 0:
            continue
        currency = "USD" if enrollment_id % 7 == 0 else "KRW"
        if currency == "KRW":
            amount = float(rng.randint(100, 1800) * 1000)
        else:
            amount = round(rng.uniform(25, 750), 2)
        base = date.fromisoformat(enrolled_on)
        paid_on = (base + timedelta(days=rng.randint(0, 40))).isoformat()
        payments.append((enrollment_id, "payment", amount, currency, paid_on))
        if enrollment_id % 5 == 0:
            if currency == "KRW":
                refund = float(rng.randint(30, 200) * 1000)
            else:
                refund = round(rng.uniform(10, 200), 2)
            refund_on = (base + timedelta(days=rng.randint(41, 80))).isoformat()
            payments.append((enrollment_id, "refund", refund, currency, refund_on))
    payments.append((4, "payment", 654321.0, "KRW", "2024-03-18"))
    payments.append((6, "payment", 111111.0, "KRW", "2024-07-01"))
    conn.executemany(
        "INSERT INTO payments (enrollment_id, kind, amount, currency, paid_on) VALUES (?, ?, ?, ?, ?)",
        payments,
    )

    meetings = []
    hours_cycle = (1.0, 1.5, 2.0)
    clock = ("09:15:00", "13:40:00", "16:05:00")
    for enrollment_id, term, enrolled_on in conn.execute(
        "SELECT enrollment_id, term, enrolled_on FROM enrollments ORDER BY enrollment_id"
    ):
        base = date.fromisoformat(enrolled_on)
        for k in range(3):
            met_day = base + timedelta(days=7 * k)
            meetings.append(
                (enrollment_id, f"{met_day.isoformat()} {clock[k]}", hours_cycle[(enrollment_id + k) % 3])
            )
        if term == "2024-1":
            meetings.append((enrollment_id, "2024-03-31 15:45:00", 2.25))
        elif term == "2023-1":
            meetings.append((enrollment_id, "2023-03-31 11:20:00", 1.75))
        elif term == "2024-2":
            meetings.append((enrollment_id, "2024-09-30 18:10:00", 1.25))
        elif term == "2022-1":
            meetings.append((enrollment_id, "2022-02-28 19:05:00", 1.0))
    meetings.append((1, "2024-01-31 18:30:00", 2.0))
    meetings.append((1, "2024-02-29 16:45:00", 1.5))
    conn.executemany(
        "INSERT INTO attendance (enrollment_id, met_on, hours) VALUES (?, ?, ?)",
        meetings,
    )

    sections = []
    for course_id, dept_id, _name, _credits, _fee in courses:
        staff = teachers_by_dept.get(dept_id) or [12]
        for term_index, (term, _enrolled_on) in enumerate(TERMS):
            teacher_id = staff[(course_id + term_index) % len(staff)]
            seats = 20 + (course_id % 5) * 2 + term_index * 4
            sections.append((course_id, teacher_id, term, seats))
    conn.executemany(
        "INSERT INTO sections (course_id, teacher_id, term, seats) VALUES (?, ?, ?, ?)",
        sections,
    )

    discounts = ((4, 5), (9, 10), (19, 20), (1, 1))
    items = ("notebook", "lab manual", "marker set", "sensor kit", "workbook", "safety goggles")
    supplies = []
    for course_id, _dept, _name, _credits, _fee in courses:
        for j in range(3):
            qty = 2 + (course_id * 2 + j) % 7
            unit_price = 20 * ((course_id + j) % 5 + 1)
            num, den = discounts[(course_id + j) % 4]
            charged = (qty * unit_price * num) // den
            supplies.append(
                (course_id, items[(course_id + j) % len(items)], qty, float(unit_price), float(charged))
            )
    conn.executemany(
        "INSERT INTO supplies (course_id, item, qty, unit_price, charged) VALUES (?, ?, ?, ?, ?)",
        supplies,
    )


def _separate_march_and_growth(conn: sqlite3.Connection) -> None:
    paid, enrolled = _march_totals(conn)
    if paid == enrolled:
        enrollment_id = conn.execute(
            """
            SELECT enrollment_id FROM enrollments
            WHERE enrolled_on < '2024-03-01' OR enrolled_on >= '2024-04-01'
            ORDER BY enrollment_id
            LIMIT 1
            """
        ).fetchone()[0]
        conn.execute(
            """
            INSERT INTO payments (enrollment_id, kind, amount, currency, paid_on)
            VALUES (?, 'payment', 987654.32, 'KRW', '2024-03-20')
            """,
            (enrollment_id,),
        )
    growth_2024, growth_2023 = _growth_totals(conn)
    if growth_2024 == growth_2023:
        conn.execute(
            """
            UPDATE enrollments
            SET tuition = tuition + 1234.5
            WHERE enrollment_id = (
                SELECT MIN(enrollment_id) FROM enrollments
                WHERE term LIKE '2024%' AND status <> 'dropped'
            )
            """
        )


def _march_totals(conn: sqlite3.Connection):
    paid = conn.execute(
        """
        SELECT SUM(amount) FROM payments
        WHERE kind = 'payment' AND currency = 'KRW'
          AND paid_on >= '2024-03-01' AND paid_on < '2024-04-01'
        """
    ).fetchone()[0]
    enrolled = conn.execute(
        """
        SELECT SUM(p.amount)
        FROM payments p
        JOIN enrollments e ON e.enrollment_id = p.enrollment_id
        WHERE p.kind = 'payment' AND p.currency = 'KRW'
          AND e.enrolled_on >= '2024-03-01' AND e.enrolled_on < '2024-04-01'
        """
    ).fetchone()[0]
    return paid, enrolled


def _growth_totals(conn: sqlite3.Connection):
    return conn.execute(
        """
        SELECT
            SUM(CASE WHEN term LIKE '2024%' THEN tuition ELSE 0 END),
            SUM(CASE WHEN term LIKE '2023%' THEN tuition ELSE 0 END)
        FROM enrollments
        WHERE status <> 'dropped'
        """
    ).fetchone()


def _require_anchors(conn: sqlite3.Connection) -> None:
    checks = {
        "enrollments": "SELECT COUNT(*) FROM enrollments",
        "shared_name": "SELECT COUNT(*) FROM (SELECT full_name FROM teachers GROUP BY full_name HAVING COUNT(*) >= 2)",
        "empty_dept": """
            SELECT COUNT(*) FROM departments d
            LEFT JOIN teachers t ON t.dept_id = d.dept_id
            WHERE t.teacher_id IS NULL
        """,
        "refunds": "SELECT COUNT(*) FROM payments WHERE kind = 'refund' AND amount > 0",
        "currencies": "SELECT COUNT(DISTINCT currency) FROM payments WHERE kind = 'payment'",
        "fanout": """
            SELECT COUNT(*) FROM (
                SELECT enrollment_id FROM payments GROUP BY enrollment_id HAVING COUNT(*) >= 2
            )
        """,
        "late_2006": """
            SELECT COUNT(*) FROM students
            WHERE birth_date > '2006-09-01'
              AND CAST(substr(birth_date, 1, 4) AS INTEGER) = 2006
        """,
        "null_city": "SELECT COUNT(*) FROM students WHERE home_city IS NULL",
        "left_teachers": "SELECT COUNT(*) FROM teachers WHERE left_on IS NOT NULL",
        "active_teachers": "SELECT COUNT(*) FROM teachers WHERE left_on IS NULL",
        "march_afternoon": """
            SELECT COUNT(*) FROM attendance
            WHERE met_on >= '2024-03-31' AND met_on < '2024-04-01' AND met_on > '2024-03-31'
        """,
        "qty": "SELECT COUNT(*) FROM supplies WHERE qty > 1",
        "discounted": "SELECT COUNT(*) FROM supplies WHERE charged < qty * unit_price",
        "dropped_tuition": "SELECT COUNT(*) FROM enrollments WHERE status = 'dropped' AND tuition > 0",
        "audit_completed": """
            SELECT COUNT(*) FROM enrollments
            WHERE status = 'completed' AND is_for_credit = 0 AND tuition > 0
        """,
        "returners": """
            SELECT COUNT(*) FROM (
                SELECT student_id FROM enrollments
                GROUP BY student_id
                HAVING MIN(enrolled_on) < '2024-01-01'
                   AND MAX(enrolled_on) >= '2024-01-01'
            )
        """,
        "new_students": """
            SELECT COUNT(*) FROM (
                SELECT student_id FROM enrollments
                GROUP BY student_id
                HAVING MIN(enrolled_on) >= '2024-01-01'
            )
        """,
        "only_one_of_pair": """
            SELECT COUNT(*) FROM (
                SELECT e.student_id
                FROM enrollments e
                JOIN courses c ON c.course_id = e.course_id
                WHERE c.course_name IN ('Algorithms', 'Databases')
                GROUP BY e.student_id
                HAVING COUNT(DISTINCT c.course_name) = 1
            )
        """,
        "both_courses": """
            SELECT COUNT(*) FROM (
                SELECT e.student_id
                FROM enrollments e
                JOIN courses c ON c.course_id = e.course_id
                WHERE c.course_name IN ('Algorithms', 'Databases')
                GROUP BY e.student_id
                HAVING COUNT(DISTINCT c.course_name) = 2
            )
        """,
        "ethics_and_other": """
            SELECT COUNT(*) FROM students s
            WHERE EXISTS (
                SELECT 1 FROM enrollments e
                JOIN courses c ON c.course_id = e.course_id
                WHERE e.student_id = s.student_id AND c.course_name = 'Ethics'
            )
            AND EXISTS (
                SELECT 1 FROM enrollments e
                JOIN courses c ON c.course_id = e.course_id
                WHERE e.student_id = s.student_id AND c.course_name <> 'Ethics'
            )
        """,
        "no_enrollment": """
            SELECT COUNT(*) FROM students s
            WHERE NOT EXISTS (SELECT 1 FROM enrollments e WHERE e.student_id = s.student_id)
        """,
        "same_dept_repeat": """
            SELECT COUNT(*) FROM (
                SELECT e.student_id, c.dept_id
                FROM enrollments e
                JOIN courses c ON c.course_id = e.course_id
                GROUP BY e.student_id, c.dept_id
                HAVING COUNT(*) > 1
            )
        """,
        "multi_term_sections": """
            SELECT COUNT(*) FROM (
                SELECT course_id FROM sections GROUP BY course_id HAVING COUNT(DISTINCT term) >= 2
            )
        """,
        "named_pair_sections": """
            SELECT COUNT(DISTINCT t.teacher_id)
            FROM sections s
            JOIN teachers t ON t.teacher_id = s.teacher_id
            WHERE t.full_name = '김민준'
        """,
    }
    minimums = {
        "enrollments": 300,
        "shared_name": 1,
        "empty_dept": 1,
        "refunds": 1,
        "currencies": 2,
        "fanout": 1,
        "late_2006": 1,
        "null_city": 1,
        "left_teachers": 1,
        "active_teachers": 1,
        "march_afternoon": 1,
        "qty": 1,
        "discounted": 1,
        "dropped_tuition": 1,
        "audit_completed": 1,
        "returners": 1,
        "new_students": 1,
        "only_one_of_pair": 1,
        "both_courses": 1,
        "ethics_and_other": 1,
        "no_enrollment": 1,
        "same_dept_repeat": 1,
        "multi_term_sections": 1,
        "named_pair_sections": 2,
    }
    for name, sql in checks.items():
        got = conn.execute(sql).fetchone()[0]
        if got < minimums[name]:
            raise RuntimeError(f"{name} expected at least {minimums[name]}, got {got}")
    paid, enrolled = _march_totals(conn)
    if paid == enrolled:
        raise RuntimeError(f"march totals still match: {paid}")
    growth_2024, growth_2023 = _growth_totals(conn)
    if growth_2024 == growth_2023 or not growth_2024 or not growth_2023:
        raise RuntimeError(f"growth totals not separated: {growth_2024} vs {growth_2023}")
    completed = conn.execute("SELECT SUM(status = 'completed') FROM enrollments").fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM enrollments").fetchone()[0]
    if not completed or completed >= total:
        raise RuntimeError("completed share is not a partial fraction")


def _load_sibling(module_name: str, filename: str):
    """Load a builder next to this file. The script and the test import both need it."""
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


_library = _load_sibling("aom_library_builder", "library_builder.py")
_permits = _load_sibling("aom_permit_builder", "permit_builder.py")
_fleet = _load_sibling("aom_fleet_builder", "fleet_builder.py")

def build_repair_database(path: Path) -> Path:
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE repairs(id INTEGER PRIMARY KEY, completed_at DATE, approved BOOLEAN, hours INTEGER);
            INSERT INTO repairs VALUES (1,NULL,0,5),(2,'2024-01-05',1,2),(3,NULL,1,4),(4,NULL,1,8);
        """)
    return path


BUILDERS = {
    "repairs": build_repair_database,
    "demo": build_demo_database,
    "subscriptions": build_subscriptions_database,
    "clinic": build_clinic_database,
    "school": build_school_database,
    "library": _library.build_library_database,
    "permits": _permits.build_permit_database,
    "fleet": _fleet.build_fleet_database,
}


@dataclass
class Report:
    name: str
    pairs: int = 0
    caught: int = 0
    missed: list[str] = field(default_factory=list)
    false_alarms: list[tuple[str, str]] = field(default_factory=list)
    broken: list[str] = field(default_factory=list)
    correct_queries: int = 0
    validations: int = 0
    seconds: float = 0.0

    @property
    def recall(self) -> float:
        return self.caught / self.pairs if self.pairs else 0.0

    @property
    def mean_ms(self) -> float:
        return self.seconds * 1000 / self.validations if self.validations else 0.0


def open_service(home: Path, database: str) -> tuple[OntologyService, Path]:
    """A store of its own in *home*, with the set's database scanned and its joins reviewed."""
    settings = replace(Settings.from_env(), home=home, store_path=home / "ontology.db", token=None, vault=None,
                       semantic_search=False, scan_tables=(), pii_columns=())
    path = home / f"{database}.sqlite"
    BUILDERS[database](path)
    svc = OntologyService(settings)
    svc.add_datasource(database, f"sqlite:///{path}")
    for review in DEMO_REVIEW if database == "demo" else ():
        svc.set_relationship(datasource=database, **review)
    return svc, path


def findings(result: dict[str, Any]) -> list[str]:
    return [*result["errors"], *result["warnings"]]


def run_set(name: str, items: dict[str, Any], *, verbose: bool = False) -> Report:
    report = Report(name)
    with tempfile.TemporaryDirectory(prefix="aom-pitfalls-") as tmp:
        svc, path = open_service(Path(tmp), items["database"])
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)

        def judge(sql: str, question: str) -> list[str]:
            begun = time.perf_counter()
            result = svc.validate_sql(sql, datasource=items["database"], question=question or None)
            report.seconds += time.perf_counter() - begun
            report.validations += 1
            return findings(result)

        svc.validate_sql("SELECT 1", datasource=items["database"])  # imports and caches are not the query's cost
        for pair in items["pairs"]:
            try:
                if con.execute(pair["wrong"]).fetchall() == con.execute(pair["right"]).fetchall():
                    report.broken.append(f"{pair['id']}: both queries return the same result")
                    continue
            except sqlite3.Error as exc:
                report.broken.append(f"{pair['id']}: {exc}")
                continue
            report.pairs += 1
            found = judge(pair["wrong"], pair["question"])
            if found:
                report.caught += 1
            else:
                report.missed.append(pair["id"])
            if verbose:
                print(f"  {'caught' if found else 'MISSED'} {pair['id']} ({pair['kind']})")
                for message in found:
                    print(f"      {message}")
            report.correct_queries += 1
            for message in judge(pair["right"], pair["question"]):
                report.false_alarms.append((f"{pair['id']} (right)", message))
        for query in items["clean"]:
            try:
                con.execute(query["sql"]).fetchall()
            except sqlite3.Error as exc:
                report.broken.append(f"{query['id']}: {exc}")
                continue
            report.correct_queries += 1
            for message in judge(query["sql"], query["question"]):
                report.false_alarms.append((query["id"], message))
        con.close()
    return report


def render(report: Report) -> str:
    lines = [
        f"[{report.name}] caught {report.caught}/{report.pairs} wrong queries ({report.recall:.0%}), "
        f"{len({i for i, _ in report.false_alarms})} false alarm(s) on {report.correct_queries} correct queries, "
        f"mean {report.mean_ms:.1f} ms per validation",
        f"  missed: {', '.join(report.missed) or 'none'}",
    ]
    lines += [f"  false alarm: {item}: {message}" for item, message in report.false_alarms]
    lines += [f"  broken item: {item}" for item in report.broken]
    return "\n".join(lines)


def failures(report: Report, min_recall: float | None, max_false: int | None, max_ms: float | None) -> list[str]:
    out = [f"{report.name}: {len(report.broken)} broken item(s)"] if report.broken else []
    alarms = len({i for i, _ in report.false_alarms})
    if min_recall is not None and report.recall < min_recall:
        out.append(f"{report.name}: recall {report.recall:.1%} is below {min_recall:.1%}")
    if max_false is not None and alarms > max_false:
        out.append(f"{report.name}: {alarms} false alarm(s), at most {max_false} allowed")
    if max_ms is not None and report.mean_ms > max_ms:
        out.append(f"{report.name}: mean {report.mean_ms:.1f} ms per validation is above {max_ms:g} ms")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--set", choices=[*SETS, "all"], default="all", dest="which")
    parser.add_argument("--min-recall", type=float, help="fail below this share of wrong queries caught (0-1), per set")
    parser.add_argument("--max-false-positives", type=int, help="fail above this number of correct queries flagged, per set")
    parser.add_argument("--max-mean-ms", type=float, help="fail above this mean time per validation, per set")
    parser.add_argument("--items", type=Path, default=ITEMS_PATH)
    parser.add_argument("--verbose", action="store_true", help="print what validate_sql said about each wrong query")
    args = parser.parse_args(argv)
    sets = json.loads(args.items.read_text(encoding="utf-8"))["sets"]
    problems: list[str] = []
    for name in SETS if args.which == "all" else (args.which,):
        report = run_set(name, sets[name], verbose=args.verbose)
        print(render(report))
        problems += failures(report, args.min_recall, args.max_false_positives, args.max_mean_ms)
    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

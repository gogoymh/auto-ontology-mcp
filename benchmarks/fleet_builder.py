"""Deterministic vehicle-fleet SQLite database for the blind7 SQL set.

Depots hold vehicles, and drivers have a home depot of their own, so a depot is reached by two
paths. Trips and maintenance jobs carry several dates each; fuel logs carry one. Some drivers
share a first or a last name, and mechanics keep first and last names in two columns.
"""

import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from random import Random

SCHEMA = """
CREATE TABLE depots (
    depot_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    city TEXT NOT NULL,
    opened_on TEXT NOT NULL
);

CREATE TABLE drivers (
    driver_id INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL,
    home_depot_id INTEGER NOT NULL REFERENCES depots(depot_id),
    hired_on TEXT NOT NULL,
    licence_class TEXT NOT NULL,
    status TEXT NOT NULL
);

CREATE TABLE vehicles (
    vehicle_id INTEGER PRIMARY KEY,
    plate TEXT NOT NULL UNIQUE,
    model TEXT NOT NULL,
    depot_id INTEGER NOT NULL REFERENCES depots(depot_id),
    purchased_on TEXT NOT NULL,
    odometer_km INTEGER NOT NULL
);

CREATE TABLE trips (
    trip_id INTEGER PRIMARY KEY,
    vehicle_id INTEGER NOT NULL REFERENCES vehicles(vehicle_id),
    driver_id INTEGER NOT NULL REFERENCES drivers(driver_id),
    depart_at TEXT NOT NULL,
    scheduled_arrival TEXT NOT NULL,
    arrive_at TEXT,
    distance_km INTEGER NOT NULL,
    status TEXT NOT NULL
);

CREATE TABLE mechanics (
    mechanic_id INTEGER PRIMARY KEY,
    first_name TEXT NOT NULL,
    last_name TEXT NOT NULL
);

CREATE TABLE maintenance_jobs (
    job_id INTEGER PRIMARY KEY,
    vehicle_id INTEGER NOT NULL REFERENCES vehicles(vehicle_id),
    mechanic_id INTEGER NOT NULL REFERENCES mechanics(mechanic_id),
    opened_on TEXT NOT NULL,
    due_on TEXT NOT NULL,
    closed_on TEXT,
    cost_cents INTEGER NOT NULL,
    kind TEXT NOT NULL
);

CREATE TABLE fuel_logs (
    log_id INTEGER PRIMARY KEY,
    vehicle_id INTEGER NOT NULL REFERENCES vehicles(vehicle_id),
    driver_id INTEGER NOT NULL REFERENCES drivers(driver_id),
    filled_on TEXT NOT NULL,
    litres REAL NOT NULL,
    price_cents INTEGER NOT NULL
);
"""

DEPOTS = [
    (1, "North", "Seoul", date(2015, 4, 1)),
    (2, "Harbor", "Busan", date(2017, 9, 12)),
    (3, "East", "Daegu", date(2019, 2, 20)),
    (4, "Ridge", "Busan", date(2023, 6, 5)),  # no vehicle is based here yet
]

# Two drivers named Mina, two named Park; drivers 8 and 9 have never driven a trip.
DRIVERS = [
    (1, "Mina Seo", 1, date(2016, 3, 2), "C", "active"),
    (2, "Mina Kang", 2, date(2018, 7, 19), "B", "active"),
    (3, "Jun Park", 1, date(2017, 1, 9), "C", "active"),
    (4, "Sora Park", 3, date(2020, 5, 30), "B", "active"),
    (5, "Jisoo Lee", 2, date(2019, 11, 4), "C", "on_leave"),
    (6, "Tom Becker", 3, date(2021, 8, 23), "B", "active"),
    (7, "Ana Silva", 4, date(2023, 7, 1), "C", "active"),
    (8, "Ravi Menon", 1, date(2024, 2, 12), "B", "active"),
    (9, "Jae Kim", 2, date(2024, 3, 18), "C", "active"),
]

VEHICLES = [
    (1, "11A-1001", "Cargo Van", 1, date(2019, 5, 10), 182000),
    (2, "11A-1002", "Box Truck", 1, date(2021, 3, 3), 96000),
    (3, "22B-2001", "Cargo Van", 2, date(2020, 8, 14), 143000),
    (4, "22B-2002", "Reefer", 2, date(2022, 1, 1), 61000),
    (5, "33C-3001", "Box Truck", 3, date(2022, 6, 21), 54000),
    (6, "33C-3002", "Cargo Van", 3, date(2023, 4, 9), 31000),
    (7, "11A-1003", "Reefer", 1, date(2023, 11, 30), 12000),
    (8, "22B-2003", "Box Truck", 2, date(2024, 9, 2), 4000),  # too new for a maintenance job
]

MECHANICS = [
    (1, "Daniel", "Ruiz"),
    (2, "Daniel", "Ortega"),
    (3, "Lena", "Ruiz"),
    (4, "Omar", "Haddad"),
]


def _trips(rng):
    """Trips whose driver often comes from another depot than the vehicle."""
    rows = []
    pairs = [(1, 1), (1, 3), (2, 2), (2, 5), (3, 2), (3, 1), (4, 5), (4, 7), (5, 4), (5, 6),
             (6, 6), (6, 1), (7, 3), (7, 7), (1, 4), (3, 3), (5, 2), (2, 1), (4, 6), (6, 4),
             (3, 5), (5, 5), (7, 1), (2, 3)]
    distances = [200, 120, 340, 95, 200, 410, 60, 300, 100, 260, 180, 75, 220, 310, 150, 99,
                 205, 380, 140, 88, 230, 300, 101, 199]
    for i, ((vehicle, driver), km) in enumerate(zip(pairs, distances), 1):
        depart = datetime(2024, 1, 3, 6, 0) + timedelta(days=rng.randint(0, 340), hours=rng.randint(0, 10))
        scheduled = depart + timedelta(hours=max(1, km // 60))
        late = [0, 0, 45, -20, 0, 90, -10, 30, 0, 15][i % 10]
        arrive = None if i in (8, 19) else scheduled + timedelta(minutes=late)
        status = "in_progress" if arrive is None else "completed"
        rows.append((i, vehicle, driver, depart, scheduled, arrive, km, status))
    # An overnight run: departs in April, scheduled to arrive in May.
    rows.append((25, 3, 2, datetime(2024, 4, 30, 21, 0), datetime(2024, 5, 1, 3, 0), datetime(2024, 5, 1, 3, 0), 360, "completed"))
    return rows


def _jobs(rng):
    rows = []
    kinds = ["inspection", "brakes", "tyres", "engine", "inspection", "electrical"]
    costs = [50000, 18000, 20000, 72000, 50000, 9500, 31000, 20000, 64000, 12000, 50000, 27500,
             49999, 88000, 15000, 20001]
    for i, cost in enumerate(costs, 1):
        opened = date(2024, 1, 8) + timedelta(days=rng.randint(0, 300))
        due = opened + timedelta(days=rng.choice([10, 21, 30, 45]))
        closed = None if i in (4, 13) else opened + timedelta(days=rng.randint(2, 50))
        mechanic = [1, 2, 3, 1, 4, 1, 3, 2, 1, 4, 3, 1, 2, 4, 1, 3][i - 1]
        rows.append((i, rng.randint(1, 7), mechanic, opened, due, closed, cost, kinds[i % len(kinds)]))
    # Opened in February, due in March: the opened and due months disagree.
    rows.append((17, 2, 1, date(2024, 2, 20), date(2024, 3, 12), date(2024, 3, 9), 41000, "brakes"))
    rows.append((18, 5, 3, date(2024, 2, 26), date(2024, 3, 20), None, 23000, "tyres"))
    rows.append((19, 3, 1, date(2024, 3, 4), date(2024, 4, 8), date(2024, 3, 28), 30000, "engine"))
    rows.append((20, 6, 4, date(2024, 2, 28), date(2024, 3, 15), date(2024, 3, 30), 26000, "inspection"))
    return rows


def _fuel(rng):
    rows = []
    # Driver 7 drives but never fills up; driver 9 never drives but fills up.
    drivers = [1, 2, 3, 4, 5, 9, 1, 3, 2, 4, 9, 5, 1, 2, 3, 4, 5, 1, 2, 3]
    for i, driver in enumerate(drivers, 1):
        filled = date(2024, 1, 5) + timedelta(days=rng.randint(0, 330))
        litres = round(rng.uniform(30, 120), 1)
        rows.append((i, rng.randint(1, 7), driver, filled, litres, int(litres * 165)))
    rows.append((21, 1, 1, date(2024, 3, 14), 64.5, 10642))
    rows.append((22, 4, 2, date(2024, 6, 30), 80.0, 13200))
    rows.append((23, 8, 5, date(2024, 9, 20), 55.0, 9075))
    return rows


def _iso(value):
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    return value


def build_fleet_database(path, *, seed=7):
    """Write the fleet database to *path*, replacing an existing file."""
    rng = Random(seed)
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        destination.unlink()
    tables = [
        ("depots", DEPOTS), ("drivers", DRIVERS), ("vehicles", VEHICLES), ("trips", _trips(rng)),
        ("mechanics", MECHANICS), ("maintenance_jobs", _jobs(rng)), ("fuel_logs", _fuel(rng)),
    ]
    connection = sqlite3.connect(destination)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(SCHEMA)
        for table, rows in tables:
            marks = ", ".join(["?"] * len(rows[0]))
            connection.executemany(f"INSERT INTO {table} VALUES ({marks})", [tuple(_iso(v) for v in row) for row in rows])
        connection.commit()
    finally:
        connection.close()
    return destination

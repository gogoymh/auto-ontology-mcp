#!/usr/bin/env python3
"""How much cross-source SQL that runs but answers wrongly does ``validate_sql`` catch?

``cross_source_pitfalls.json`` pairs a wrong cross-source query with the right one for the same
question across SQLite, CSV files and the knowledge store. Both queries are executed first against
read-only attached databases: a pair whose two results are equal fails the run as a broken item.
Then ``validate_sql`` judges both. A wrong query counts as caught when it gets an error or a
warning; a right query (and every query of the ``clean`` list) that gets one counts as a false alarm.

``dev`` runs on a commerce SQLite database + CSV targets + knowledge store.
``unseen`` runs on a separate logistics SQLite database + CSV carrier rates + knowledge store that
is not used to tune checks, so its first score before and after unification is reported honestly.

    uv run python benchmarks/cross_source_pitfalls.py --set all
    uv run python benchmarks/cross_source_pitfalls.py --set dev --min-recall 0.9 --max-false-positives 0
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
import time
import urllib.parse
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from auto_ontology_mcp.config import Settings
from auto_ontology_mcp.service import OntologyService

ITEMS_PATH = Path(__file__).resolve().parent / "cross_source_pitfalls.json"
SETS = ("dev", "unseen")


COMMERCE_SCHEMA = """
CREATE TABLE regions (
    region_id INTEGER PRIMARY KEY,
    region_code TEXT NOT NULL UNIQUE,
    region_name TEXT NOT NULL,
    parent_region_id INTEGER REFERENCES regions(region_id)
);
CREATE TABLE customers (
    customer_id INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL,
    region_id INTEGER NOT NULL REFERENCES regions(region_id),
    referrer_id INTEGER REFERENCES customers(customer_id),
    joined_on TEXT NOT NULL,
    tier TEXT,
    discount_rate REAL NOT NULL
);
CREATE TABLE orders (
    order_id INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL REFERENCES customers(customer_id),
    ordered_at TEXT NOT NULL,
    shipped_at TEXT,
    status TEXT NOT NULL,
    currency TEXT NOT NULL,
    order_total REAL NOT NULL,
    approved INTEGER NOT NULL
);
CREATE TABLE order_items (
    item_id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES orders(order_id),
    sku_code INTEGER NOT NULL,
    qty INTEGER NOT NULL,
    unit_price REAL NOT NULL,
    line_total REAL NOT NULL
);
"""


def build_commerce_suite(home: Path) -> tuple[OntologyService, str, dict[str, Path]]:
    """Build the dev multi-source workspace: commerce (SQLite) + targets (CSV folder) + knowledge."""
    db_path = home / "commerce.sqlite"
    con = sqlite3.connect(db_path)
    con.executescript(COMMERCE_SCHEMA)
    regions = [
        (1, "NA", "North America", None),
        (2, "APAC", "Asia Pacific", None),
        (3, "US-W", "US West", 1),
        (4, "US-E", "US East", 1),
        (5, "KR", "Korea", 2),
        (6, "JP", "Japan", 2),
    ]
    con.executemany("INSERT INTO regions VALUES (?,?,?,?)", regions)
    customers = [
        (1, "Ava Chen", 3, None, "2023-01-15", "Gold", 0.20),
        (2, "Liam Patel", 3, 1, "2023-03-20", "Silver", 0.10),
        (3, "Noah Kim", 5, None, "2023-04-11", None, 0.05),
        (4, "Emma Sato", 6, 3, "2023-06-02", "Gold", 0.18),
        (5, "Olivia Park", 5, 3, "2023-08-19", "Standard", 0.00),
        (6, "Lucas Wright", 4, 1, "2023-10-05", None, 0.12),
        (7, "Mia Tanaka", 6, None, "2024-01-09", "Silver", 0.08),
        (8, "Ethan Brooks", 4, 6, "2024-02-14", "Standard", 0.04),
    ]
    con.executemany("INSERT INTO customers VALUES (?,?,?,?,?,?,?)", customers)
    orders = [
        (1, 1, "2024-03-10 09:15:00", "2024-03-12 14:00:00", "completed", "USD", 500.0, 1),
        (2, 2, "2024-03-31 16:45:00", "2024-04-02 10:30:00", "completed", "USD", 300.0, 1),
        (3, 3, "2024-03-18 11:00:00", "2024-03-20 08:20:00", "completed", "KRW", 420000.0, 1),
        (4, 4, "2024-04-05 13:10:00", None, "cancelled", "USD", 250.0, 0),
        (5, 5, "2024-04-12 17:30:00", None, "pending", "USD", 180.0, 0),
        (6, 6, "2024-05-01 08:00:00", "2024-05-03 12:00:00", "completed", "USD", 620.0, 1),
        (7, 7, "2024-05-19 19:20:00", None, "refunded", "USD", 140.0, 1),
        (8, 1, "2024-06-02 10:05:00", "2024-06-04 15:40:00", "completed", "USD", 410.0, 1),
        (9, 3, "2024-06-10 11:15:00", None, "pending", "KRW", 290000.0, 0),
    ]
    con.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?)", orders)
    items = [
        (1, 1, 101, 2, 150.0, 300.0),
        (2, 1, 102, 1, 200.0, 200.0),
        (3, 2, 101, 2, 150.0, 300.0),
        (4, 3, 103, 3, 140000.0, 420000.0),
        (5, 4, 104, 1, 250.0, 250.0),
        (6, 5, 102, 1, 180.0, 180.0),
        (7, 6, 103, 2, 210.0, 420.0),
        (8, 6, 104, 1, 200.0, 200.0),
        (9, 7, 101, 1, 140.0, 140.0),
        (10, 8, 102, 2, 205.0, 410.0),
    ]
    con.executemany("INSERT INTO order_items VALUES (?,?,?,?,?,?)", items)
    con.commit()
    con.close()

    csv_dir = home / "targets_csv"
    csv_dir.mkdir(parents=True, exist_ok=True)
    # Note: order rows so natural insertion order differs from quota_usd DESC.
    (csv_dir / "regional_quotas.csv").write_text(
        "region_code,quota_usd\n"
        "JP,80000\n"
        "KR,95000\n"
        "US-E,140000\n"
        "US-W,120000\n",
        encoding="utf-8",
    )
    (csv_dir / "campaigns.csv").write_text(
        "campaign_id,region_code,channel,spend_usd\n"
        "1,US-W,search,12000\n"
        "2,US-W,events,18000\n"
        "3,US-E,search,15000\n"
        "4,KR,social,9000\n"
        "5,KR,events,11000\n"
        "6,JP,search,7000\n",
        encoding="utf-8",
    )
    (csv_dir / "product_catalog.csv").write_text(
        "sku_code,product_name,category\n"
        "SKU-101,Cloud Gateway,Hardware\n"
        "SKU-102,Edge Sensor,Hardware\n"
        "SKU-103,Sync License,Software\n"
        "SKU-104,Audit Pack,Software\n",
        encoding="utf-8",
    )

    settings = replace(
        Settings.from_env(),
        home=home,
        store_path=home / "ontology.db",
        token=None,
        vault=None,
        semantic_search=False,
        scan_tables=(),
        pii_columns=(),
    )
    svc = OntologyService(settings)
    svc.add_datasource("commerce", f"sqlite:///{db_path}")
    svc.add_datasource("targets", str(csv_dir))

    # Ensure single-column natural key uniqueness on regional_quotas.region_code is recorded.
    t_cols = svc.store.columns_for_datasource(svc.ds("targets")["id"])
    rq_col = next(c for c in t_cols if c["table_name"] == "regional_quotas" and c["name"] == "region_code")
    svc.store.update("catalog_column", rq_col["id"], {"is_unique": 1})
    svc.store.update("catalog_table", rq_col["table_id"], {"pk": ["region_code"]})
    cp_col = next(c for c in t_cols if c["table_name"] == "campaigns" and c["name"] == "region_code")
    svc.store.update("catalog_column", cp_col["id"], {"is_unique": 0})

    svc.knowledge.define_entity(
        "Region Budget",
        [
            {"name": "region_code", "type": "text", "required": True},
            {"name": "budget_usd", "type": "number", "required": True},
            {"name": "lead_owner", "type": "text"},
        ],
        table="region_budgets",
        keys=["region_code"],
    )
    added = svc.knowledge.add_records(
        "Region Budget",
        [
            {"region_code": "US-W", "budget_usd": 50000, "lead_owner": "K. Rivera"},
            {"region_code": "US-E", "budget_usd": 60000, "lead_owner": "M. Grant"},
            {"region_code": "KR", "budget_usd": 45000, "lead_owner": "S. Cho"},
            {"region_code": "JP", "budget_usd": 30000, "lead_owner": "H. Ito"},
        ],
        source={"title": "FY24 Initial Plan"},
    )
    usw_id = added["inserted"][0]
    jp_id = added["inserted"][3]
    svc.knowledge.edit_records(
        "Region Budget",
        "supersede",
        [usw_id],
        values={"budget_usd": 75000},
        source={"title": "FY24 Q2 Revision"},
    )
    svc.knowledge.edit_records(
        "Region Budget",
        "retract",
        [jp_id],
        values={"retracted_reason": "JP office merged into regional partner budget"},
    )

    svc.knowledge.define_entity(
        "Customer Waiver",
        [
            {"name": "customer_id", "type": "integer", "required": True},
            {"name": "waiver_usd", "type": "number", "required": True},
            {"name": "reason", "type": "text"},
        ],
        table="customer_waivers",
        keys=["customer_id"],
    )
    svc.knowledge.add_records(
        "Customer Waiver",
        [
            {"customer_id": 1, "waiver_usd": 50.0, "reason": "promo"},
            {"customer_id": 3, "waiver_usd": 35.0, "reason": "sla"},
            {"customer_id": 6, "waiver_usd": 40.0, "reason": "promo"},
        ],
        source={"title": "Support Ledger"},
    )
    svc.knowledge.index.sync()

    attached = {
        "commerce": db_path,
        "targets": svc.connections.copies.path(svc.ds("targets")["id"]),
        "knowledge": svc.knowledge.path,
    }
    return svc, "commerce", attached


LOGISTICS_SCHEMA = """
CREATE TABLE hubs (
    hub_id INTEGER PRIMARY KEY,
    hub_code TEXT NOT NULL UNIQUE,
    city TEXT NOT NULL,
    capacity_tons INTEGER NOT NULL
);
CREATE TABLE drivers (
    driver_id INTEGER PRIMARY KEY,
    driver_name TEXT NOT NULL,
    hub_id INTEGER NOT NULL REFERENCES hubs(hub_id),
    supervisor_id INTEGER REFERENCES drivers(driver_id),
    cert_note TEXT
);
CREATE TABLE shipments (
    shipment_id INTEGER PRIMARY KEY,
    hub_id INTEGER NOT NULL REFERENCES hubs(hub_id),
    driver_id INTEGER NOT NULL REFERENCES drivers(driver_id),
    dispatched_at TEXT NOT NULL,
    delivered_at TEXT,
    status TEXT NOT NULL,
    currency TEXT NOT NULL,
    freight_cost REAL NOT NULL,
    damage_rate REAL NOT NULL,
    inspected INTEGER NOT NULL
);
CREATE TABLE parcels (
    parcel_id INTEGER PRIMARY KEY,
    shipment_id INTEGER NOT NULL REFERENCES shipments(shipment_id),
    customs_id INTEGER NOT NULL,
    weight_kg REAL NOT NULL,
    declared_usd REAL NOT NULL
);
"""


def build_logistics_suite(home: Path) -> tuple[OntologyService, str, dict[str, Path]]:
    """Build the unseen multi-source workspace: logistics (SQLite) + rates (CSV folder) + knowledge."""
    db_path = home / "logistics.sqlite"
    con = sqlite3.connect(db_path)
    con.executescript(LOGISTICS_SCHEMA)
    # Natural PK order differs from capacity_tons DESC.
    hubs = [
        (1, "ICN", "Incheon", 420),
        (2, "LAX", "Los Angeles", 910),
        (3, "FRA", "Frankfurt", 680),
        (4, "SIN", "Singapore", 770),
    ]
    con.executemany("INSERT INTO hubs VALUES (?,?,?,?)", hubs)
    drivers = [
        (1, "J. Seo", 1, None, "hazmat"),
        (2, "M. Bauer", 3, 1, None),
        (3, "R. Gomez", 2, None, "cold-chain"),
        (4, "T. Lim", 4, 3, None),
        (5, "K. Park", 1, 1, "oversize"),
        (6, "D. Stone", 2, 3, None),
    ]
    con.executemany("INSERT INTO drivers VALUES (?,?,?,?,?)", drivers)
    shipments = [
        (1, 1, 1, "2024-04-05 08:10:00", "2024-04-07 14:00:00", "delivered", "USD", 1200.0, 0.02, 1),
        (2, 2, 3, "2024-04-30 18:45:00", "2024-05-02 11:20:00", "delivered", "USD", 1850.0, 0.08, 1),
        (3, 3, 2, "2024-04-14 10:30:00", "2024-04-16 09:00:00", "delivered", "EUR", 1500.0, 0.01, 1),
        (4, 4, 4, "2024-05-08 12:00:00", None, "in_transit", "USD", 960.0, 0.00, 1),
        (5, 1, 5, "2024-05-12 15:40:00", None, "cancelled", "USD", 700.0, 0.00, 0),
        (6, 2, 6, "2024-06-01 07:25:00", None, "lost", "USD", 2100.0, 0.12, 0),
    ]
    con.executemany("INSERT INTO shipments VALUES (?,?,?,?,?,?,?,?,?,?)", shipments)
    parcels = [
        (1, 1, 1, 45.0, 3200.0),
        (2, 1, 2, 30.0, 1800.0),
        (3, 2, 1, 80.0, 5400.0),
        (4, 3, 3, 60.0, 4100.0),
        (5, 4, 2, 25.0, 1500.0),
        (6, 6, 4, 90.0, 7000.0),
        (7, 2, 3, 40.0, 2600.0),
    ]
    con.executemany("INSERT INTO parcels VALUES (?,?,?,?,?)", parcels)
    con.commit()
    con.close()

    csv_dir = home / "rates_csv"
    csv_dir.mkdir(parents=True, exist_ok=True)
    (csv_dir / "hub_tariffs.csv").write_text(
        "hub_code,handling_fee_usd\n"
        "ICN,320\n"
        "LAX,450\n"
        "FRA,390\n"
        "SIN,350\n",
        encoding="utf-8",
    )
    (csv_dir / "carrier_lanes.csv").write_text(
        "lane_id,hub_code,service_level,lane_rate_usd\n"
        "1,ICN,air,880\n"
        "2,ICN,sea,340\n"
        "3,LAX,air,920\n"
        "4,LAX,ground,410\n"
        "5,FRA,air,860\n"
        "6,SIN,sea,310\n",
        encoding="utf-8",
    )
    (csv_dir / "customs_codes.csv").write_text(
        "customs_code,duty_category\n"
        "HS-1,Electronics\n"
        "HS-2,Medical\n"
        "HS-3,Industrial\n"
        "HS-4,Apparel\n",
        encoding="utf-8",
    )

    settings = replace(
        Settings.from_env(),
        home=home,
        store_path=home / "ontology.db",
        token=None,
        vault=None,
        semantic_search=False,
        scan_tables=(),
        pii_columns=(),
    )
    svc = OntologyService(settings)
    svc.add_datasource("logistics", f"sqlite:///{db_path}")
    svc.add_datasource("rates", str(csv_dir))

    r_cols = svc.store.columns_for_datasource(svc.ds("rates")["id"])
    ht_col = next(c for c in r_cols if c["table_name"] == "hub_tariffs" and c["name"] == "hub_code")
    svc.store.update("catalog_column", ht_col["id"], {"is_unique": 1})
    svc.store.update("catalog_table", ht_col["table_id"], {"pk": ["hub_code"]})
    cl_col = next(c for c in r_cols if c["table_name"] == "carrier_lanes" and c["name"] == "hub_code")
    svc.store.update("catalog_column", cl_col["id"], {"is_unique": 0})

    svc.knowledge.define_entity(
        "Hub Safety Cap",
        [
            {"name": "hub_code", "type": "text", "required": True},
            {"name": "cap_usd", "type": "number", "required": True},
            {"name": "inspector", "type": "text"},
        ],
        table="hub_safety_caps",
        keys=["hub_code"],
    )
    added = svc.knowledge.add_records(
        "Hub Safety Cap",
        [
            {"hub_code": "ICN", "cap_usd": 40000, "inspector": "Y. Han"},
            {"hub_code": "LAX", "cap_usd": 85000, "inspector": "C. Miller"},
            {"hub_code": "FRA", "cap_usd": 60000, "inspector": "L. Weber"},
            {"hub_code": "SIN", "cap_usd": 50000, "inspector": "A. Tan"},
        ],
        source={"title": "2024 Q1 Safety Memo"},
    )
    icn_id = added["inserted"][0]
    sin_id = added["inserted"][3]
    svc.knowledge.edit_records(
        "Hub Safety Cap",
        "supersede",
        [icn_id],
        values={"cap_usd": 55000},
        source={"title": "2024 Q3 Safety Memo"},
    )
    svc.knowledge.edit_records(
        "Hub Safety Cap",
        "retract",
        [sin_id],
        values={"retracted_reason": "Transferred to regional port authority"},
    )
    svc.knowledge.index.sync()

    attached = {
        "logistics": db_path,
        "rates": svc.connections.copies.path(svc.ds("rates")["id"]),
        "knowledge": svc.knowledge.path,
    }
    return svc, "logistics", attached


SUITES = {
    "commerce_suite": build_commerce_suite,
    "logistics_suite": build_logistics_suite,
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


def _open_attached_connection(scratch: Path, attached: dict[str, Path]) -> sqlite3.Connection:
    uri = "file:" + urllib.parse.quote(str(scratch), safe="/:")
    con = sqlite3.connect(uri, uri=True)
    for name, path in attached.items():
        ro_uri = "file:" + urllib.parse.quote(str(path), safe="/:") + "?mode=ro"
        quoted = '"' + name.replace('"', '""') + '"'
        con.execute(f"ATTACH DATABASE ? AS {quoted}", (ro_uri,))
    return con


def findings(result: dict[str, Any]) -> list[str]:
    return [*result["errors"], *result["warnings"]]


def run_set(name: str, items: dict[str, Any], *, verbose: bool = False) -> Report:
    report = Report(name)
    with tempfile.TemporaryDirectory(prefix="aom-xs-pitfalls-") as tmp:
        home = Path(tmp)
        svc, anchor, attached = SUITES[items["suite"]](home)
        con = _open_attached_connection(home / "verify.sqlite", attached)

        def judge(sql: str, question: str) -> list[str]:
            begun = time.perf_counter()
            result = svc.validate_sql(sql, datasource=anchor, question=question or None)
            report.seconds += time.perf_counter() - begun
            report.validations += 1
            return findings(result)

        svc.validate_sql("SELECT 1", datasource=anchor)
        for pair in items["pairs"]:
            try:
                wrong_rows = con.execute(pair["wrong"]).fetchall()
                right_rows = con.execute(pair["right"]).fetchall()
                if wrong_rows == right_rows:
                    report.broken.append(f"{pair['id']}: both queries return the same result ({wrong_rows!r})")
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
        f"[{report.name}] caught {report.caught}/{report.pairs} wrong queries ({report.recall:.1%}), "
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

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
SETS = ("dev", "holdout", "blind", "blind2")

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
    (build_demo_database if database == "demo" else build_subscriptions_database)(path)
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

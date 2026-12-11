"""The range of a date column runs from its earliest to its latest date, not in text order.

The dates cross a year: from January to December of the same years, text order and date order
can share both ends and hide the difference.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime

import pytest

from auto_ontology_mcp.profiling import profile_rows
from auto_ontology_mcp.service import OntologyService, _column_line

DAYS = [date(2023, 12, 17), date(2023, 7, 5), date(2024, 1, 24), date(2024, 6, 13), date(2023, 10, 26)]
US = [f"{d:%m/%d/%Y}" for d in DAYS]
ISO = [f"{d:%Y-%m-%d}" for d in DAYS]
PAST_THE_FORMAT_SAMPLE = 50  # repeats of DAYS: 250 values, the format is read from the first 200


def _range(values, data_type="TEXT"):
    profile = profile_rows([{"name": "d", "data_type": data_type}], ["d"], [[v] for v in values])["d"]
    return profile["format"], profile["min_value"], profile["max_value"]


@pytest.mark.parametrize("data_type", ["TEXT", "DATE"])
def test_a_scan_shows_the_earliest_and_latest_date_as_stored(settings, tmp_path, data_type):
    db = tmp_path / "shop.sqlite"
    with sqlite3.connect(db) as con:
        con.execute(f"CREATE TABLE orders (id INTEGER PRIMARY KEY, ordered {data_type})")
        con.executemany("INSERT INTO orders (ordered) VALUES (?)", [(v,) for v in [*US, None]])
    con.close()
    svc = OntologyService(settings)
    svc.add_datasource("shop", f"sqlite:///{db}")
    column = next(c for c in svc.describe_table("orders")["columns"] if c["column"] == "ordered")
    assert column["format"] == "MM/DD/YYYY"
    assert column["range_in_sample"] == ["07/05/2023", "06/13/2024"]
    assert "Range 07/05/2023 to 06/13/2024." in _column_line(column)


@pytest.mark.parametrize("data_type", ["TEXT", "DATE"])
@pytest.mark.parametrize(
    "pattern, notation",
    [
        ("%d/%m/%Y", "DD/MM/YYYY"),
        ("%m-%d-%Y", "MM-DD-YYYY"),
        ("%d-%m-%Y", "DD-MM-YYYY"),
        ("%d.%m.%Y", "DD.MM.YYYY"),
        ("%Y-%m-%d", "YYYY-MM-DD"),
        ("%Y/%m/%d", "YYYY/MM/DD"),
        ("%Y%m%d", "YYYYMMDD"),
        ("%Y-%m-%d %H:%M:%S", "YYYY-MM-DD HH:MM:SS"),
    ],
)
def test_every_notation_is_ordered_by_date(pattern, notation, data_type):
    values = [d.strftime(pattern) for d in DAYS]
    assert _range(values, data_type) == (notation, min(DAYS).strftime(pattern), max(DAYS).strftime(pattern))


def test_unpadded_values_are_ordered_by_date():
    assert _range(["2023-10-26", "2023-7-5", "2024-1-24"]) == ("YYYY-MM-DD", "2023-7-5", "2024-1-24")
    assert _range(["10:00:00", "9:30:00", "23:10:00"]) == ("HH:MM:SS", "9:30:00", "23:10:00")


@pytest.mark.parametrize("data_type", ["TEXT", "DATE"])
@pytest.mark.parametrize("late", ["", "N/A", "25/12/2025"])
def test_no_range_when_a_later_value_does_not_parse(late, data_type):
    assert _range(US * PAST_THE_FORMAT_SAMPLE + [late], data_type) == ("MM/DD/YYYY", None, None)


@pytest.mark.parametrize(
    "values",
    [
        ["12/06/2023", "07/01/2023", "01/07/2024"],  # day or month first: both read every value
        ["12/17/2023", "01/24/2024"],  # too few values to tell the format
        ["", *US],
        [f"{v} 09:30" for v in US],  # not a notation the profiler knows
    ],
)
def test_no_range_for_a_date_column_whose_day_and_month_order_is_unknown(values):
    assert _range(values, "DATE") == (None, None, None)


@pytest.mark.parametrize(
    "values, expected",
    [
        # Text order is date order when the year leads, also for values the format does not read.
        ([datetime(2023, 7, 5)] * 200 + [datetime(2024, 1, 24, 9, 30, 0, 500)],
         ("YYYY-MM-DDTHH:MM:SS", "2023-07-05T00:00:00", "2024-01-24T09:30:00.000500")),
        (ISO * PAST_THE_FORMAT_SAMPLE + ["0000-00-00"], ("YYYY-MM-DD", "0000-00-00", "2024-06-13")),
        ([f"{v}T00:00:00+09:00" for v in ISO], (None, "2023-07-05T00:00:00+09:00", "2024-06-13T00:00:00+09:00")),
        ([v[:7] for v in ISO], (None, "2023-07", "2024-06")),
    ],
)
def test_values_that_lead_with_the_year_keep_their_range(values, expected):
    assert _range(values, "TIMESTAMP") == expected

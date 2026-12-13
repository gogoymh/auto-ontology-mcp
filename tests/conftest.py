from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

# A bare `python3 -m pytest` can pick an interpreter older than the project's (macOS ships 3.9), which
# cannot import the package. Hand the run to the project's virtualenv instead of failing on import.
_VENV = Path(__file__).resolve().parent.parent / ".venv"
_VENV_PYTHON = _VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
if sys.version_info < (3, 12) and _VENV_PYTHON.exists() and not os.environ.get("AOM_PYTEST_HANDOFF"):
    os.environ["AOM_PYTEST_HANDOFF"] = "1"
    import gc

    from _pytest.capture import CaptureManager

    for _obj in gc.get_objects():  # give the new process the terminal, not pytest's capture files
        if isinstance(_obj, CaptureManager):
            _obj.stop_global_capturing()
    os.write(2, f"conftest: Python {sys.version.split()[0]} is too old, re-running pytest with {_VENV_PYTHON}\n".encode())
    os.execv(str(_VENV_PYTHON), [str(_VENV_PYTHON), "-m", "pytest", *sys.argv[1:]])

from auto_ontology_mcp import semantic  # noqa: E402
from auto_ontology_mcp.config import Settings  # noqa: E402
from auto_ontology_mcp.demo import build_demo_database  # noqa: E402
from auto_ontology_mcp.semantic import FastEmbedder, resolve_model_name  # noqa: E402
from auto_ontology_mcp.service import OntologyService  # noqa: E402

TESTS_DIR = str(Path(__file__).resolve().parent)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from strict_skip import REQUIRE_SEMANTIC_ENV, skip_unless_required  # noqa: E402

# What a host model would propose for the demo tables (one Term per table).
DEMO_TERMS: dict[str, list[dict]] = {
    "regions": [{"name": "Region", "description": "A sales region grouping US states.", "columns": [
        {"column": "region_id", "display_name": "Region ID"}, {"column": "region_name", "display_name": "Region Name"}]}],
    "states": [{"name": "State", "description": "A US state where customers live.", "synonyms": ["State Province"], "columns": [
        {"column": "state_id", "display_name": "State ID"}, {"column": "state_name", "display_name": "State Name"},
        {"column": "state_code", "display_name": "State Code"}]}],
    "cities": [{"name": "City", "description": "A city used for customer delivery and billing addresses.", "columns": [
        {"column": "city_id", "display_name": "City ID"}, {"column": "city_name", "display_name": "City Name"},
        {"column": "population", "display_name": "Population"}]}],
    "employees": [{"name": "Employee", "description": "A member of the sales organization.", "synonyms": ["Sales Rep"], "columns": [
        {"column": "employee_id", "display_name": "Employee ID"}, {"column": "full_name", "display_name": "Full Name"},
        {"column": "job_title", "display_name": "Job Title"}, {"column": "manager_id", "display_name": "Manager ID"},
        {"column": "hire_date", "display_name": "Hire Date"}]}],
    "customers": [{"name": "Customer", "description": "A customer account; one row per customer.", "synonyms": ["고객"], "columns": [
        {"column": "customer_id", "display_name": "Customer ID"}, {"column": "customer_name", "display_name": "Customer Name"},
        {"column": "email", "display_name": "Email"}, {"column": "segment", "display_name": "Segment"},
        {"column": "signup_date", "display_name": "Signup Date"}, {"column": "is_active", "display_name": "Is Active"}]}],
    "product_categories": [{"name": "Product Category", "description": "A two-level product category tree.", "columns": [
        {"column": "category_id", "display_name": "Category ID"}, {"column": "category_name", "display_name": "Category Name"}]}],
    "products": [{"name": "Product", "description": "A product in the catalog.", "columns": [
        {"column": "product_id", "display_name": "Product ID"}, {"column": "product_name", "display_name": "Product Name"},
        {"column": "unit_price", "display_name": "List Price"}, {"column": "unit_cost", "display_name": "Unit Cost"},
        {"column": "is_discontinued", "display_name": "Is Discontinued"}]}],
    "tags": [{"name": "Tag", "description": "A merchandising tag.", "columns": [
        {"column": "tag_id", "display_name": "Tag ID"}, {"column": "tag_name", "display_name": "Tag Name"}]}],
    "orders": [{"name": "Order", "description": "A customer order; one row per order.", "columns": [
        {"column": "order_id", "display_name": "Order ID"}, {"column": "order_date", "display_name": "Order Date"},
        {"column": "status", "display_name": "Order Status"}, {"column": "channel", "display_name": "Sales Channel"}]}],
    "order_lines": [{"name": "Order Line", "description": "One product line of an order; revenue lives here.", "synonyms": ["Invoice Line"], "columns": [
        {"column": "order_line_id", "display_name": "Order Line ID"}, {"column": "quantity", "display_name": "Quantity"},
        {"column": "unit_price", "display_name": "Unit Price"}, {"column": "discount_pct", "display_name": "Discount Fraction"},
        {"column": "line_total", "display_name": "Revenue"}]}],
}


log = logging.getLogger("tests.conftest")


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    base = Settings.from_env()
    return replace(base, home=tmp_path, store_path=tmp_path / "ontology.db", token=None, vault=None)


def _model_demo(svc: OntologyService) -> None:
    """What a host model does to the demo: review the joins and model every table."""
    svc.set_relationship("accept", source="employees.manager_id", target="employees.employee_id")
    svc.set_relationship("add", source="orders.sales_rep_id", target="employees.employee_id", role="sales rep")
    svc.set_relationship("update", source="customers.delivery_city_id", target="cities.city_id", is_default=True)
    for table, terms in DEMO_TERMS.items():
        svc.save_table_terms(table, terms)


class DemoTemplates:
    """Session-wide demo database and stores, built on first use and copied into each test.

    Building the demo database, scanning it and saving the Terms of every table cost 0.3-0.5s per
    test (AOM-125); a file copy costs a few milliseconds and gives every test its own private state.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self._built: dict[str, Path] = {}
        self.builds = {"demo": 0, "svc": 0, "modeled": 0}

    def _settings(self, home: Path) -> Settings:
        return replace(Settings.from_env(), home=home, store_path=home / "ontology.db", token=None, vault=None)

    def demo(self) -> Path:
        if "demo" not in self._built:
            self.builds["demo"] += 1
            self._built["demo"] = build_demo_database(self.root / "demo.sqlite")
            log.info("built the session demo database at %s", self._built["demo"])
        return self._built["demo"]

    def store(self, kind: str) -> Path:
        """The template store of `kind` ("svc": demo added and scanned, "modeled": Terms saved too)."""
        if kind not in self._built:
            self.builds[kind] += 1
            home = self.root / kind
            home.mkdir()
            svc = OntologyService(self._settings(home))
            svc.add_datasource("demo", f"sqlite:///{self.demo()}", description="demo")
            if kind == "modeled":
                _model_demo(svc)
            with sqlite3.connect(svc.settings.store_path) as con:  # fold the WAL into the main file
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._built[kind] = svc.settings.store_path
            log.info("built the session %s store at %s", kind, self._built[kind])
        return self._built[kind]

    def copy_demo(self, dest: Path) -> Path:
        shutil.copyfile(self.demo(), dest)
        return dest

    def open_store(self, kind: str, settings: Settings, demo_path: Path) -> OntologyService:
        """A service over a private copy of the template store, pointed at the test's demo copy."""
        src = self.store(kind)
        dest = settings.store_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        with sqlite3.connect(dest) as con:
            con.execute("UPDATE datasource SET url = ? WHERE name = 'demo'", (f"sqlite:///{demo_path}",))
        con.close()
        return OntologyService(settings)


@pytest.fixture(scope="session")
def demo_templates(tmp_path_factory) -> DemoTemplates:
    return DemoTemplates(tmp_path_factory.mktemp("demo-templates"))


@pytest.fixture()
def demo_path(tmp_path: Path, demo_templates: DemoTemplates) -> Path:
    return demo_templates.copy_demo(tmp_path / "demo.sqlite")


@pytest.fixture()
def svc(settings: Settings, demo_path: Path, demo_templates: DemoTemplates, request) -> OntologyService:
    # A test that asks for modeled gets the modeled template directly instead of modeling svc again.
    kind = "modeled" if "modeled" in request.fixturenames else "svc"
    return demo_templates.open_store(kind, settings, demo_path)


@pytest.fixture()
def modeled(svc: OntologyService) -> OntologyService:
    """The demo after a host model has reviewed joins and modeled every table."""
    return svc


def _session_embedder() -> FastEmbedder:
    cfg = Settings.from_env()
    return FastEmbedder(resolve_model_name(cfg.embedding_model), cache_dir=cfg.embedding_cache_dir)


MODEL_FIXTURE_USER = re.compile(r"def \w+\([^)]*\bsemantic_model\b")


def _model_test_file(config) -> str | None:
    """The first command-line argument naming a test file that takes the semantic_model fixture."""
    for arg in config.args:
        path = config.invocation_params.dir / arg.split("::", 1)[0]
        if path.suffix == ".py" and path.is_file() and MODEL_FIXTURE_USER.search(path.read_text(encoding="utf-8")):
            return arg
    return None


def _prefetch_semantic_model(why: str) -> None:
    # CI downloads the model on every run (a cache step cost more than it saved, AOM-65); the
    # background download overlaps the tests that run before the first semantic_model user.
    if semantic.semantic_dependencies_available():
        log.info("prefetching the semantic model: %s", why)
        _session_embedder().prefetch()


class SemanticTiming(logging.Handler):
    """Collects the semantic module's timing records by the test phase they happened in (AOM-127).

    The summary splits the model preparation into download wait, model files, tokenizer and ONNX
    session, and sums the embedding time, so a CI log shows which test phase pays for what.
    """

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.where = ("session", "-")
        self.events: list[tuple[str, str, str, dict]] = []

    def emit(self, record: logging.LogRecord) -> None:
        timing = getattr(record, "semantic_timing", None)
        if timing:
            self.events.append((timing[0], *self.where, dict(timing[1])))

    def lines(self) -> list[str]:
        out: list[str] = []
        embeds: dict[tuple[str, str], list[float]] = {}
        for kind, phase, test, data in self.events:
            if kind == "embed":
                agg = embeds.setdefault((phase, test), [0, 0, 0.0, data["seconds"]])
                agg[0] += 1
                agg[1] += data["texts"]
                agg[2] += data["seconds"]
                continue
            out.append(f"semantic-timing {kind} {phase} {test} " + " ".join(
                f"{k}={v:.2f}" if isinstance(v, float) else f"{k}={v}" for k, v in data.items()))
        # Embedding per test only for the model tests (those with a "call" event); a folder run
        # embeds in hundreds of tests, so the rest add up to one line.
        model_tests = {test for kind, _, test, _ in self.events if kind == "call"}
        rest = [0, 0, 0.0]
        for (phase, test), (calls, texts, sec, first) in embeds.items():
            if test in model_tests:
                out.append(f"semantic-timing embed {phase} {test} calls={calls} texts={texts} seconds={sec:.2f} first={first:.2f}")
            else:
                rest = [rest[0] + calls, rest[1] + texts, rest[2] + sec]
        if rest[0]:
            out.append(f"semantic-timing embed other - calls={rest[0]} texts={rest[1]} seconds={rest[2]:.2f}")
        return out


SEMANTIC_TIMING = SemanticTiming()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item):
    SEMANTIC_TIMING.where = ("setup", item.nodeid)
    try:
        return (yield)
    finally:
        SEMANTIC_TIMING.where = ("session", "-")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    # A fixture that saves kept vectors on teardown reports them under its test (AOM-130).
    SEMANTIC_TIMING.where = ("teardown", item.nodeid)
    try:
        return (yield)
    finally:
        SEMANTIC_TIMING.where = ("session", "-")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    SEMANTIC_TIMING.where = ("call", item.nodeid)
    # For a call that loads the model or embeds for half a second or more, process CPU time (every
    # thread) against wall time and the threads alive at the start tell a call that computes from
    # one that waits or competes with a thread.
    threads = sorted(t.name for t in threading.enumerate() if t is not threading.current_thread())
    first_event = len(SEMANTIC_TIMING.events)
    wall, cpu = time.perf_counter(), time.process_time()
    try:
        return (yield)
    finally:
        mine = SEMANTIC_TIMING.events[first_event:]
        loaded = any(kind == "model_wait" or (kind.startswith("model_") and "onnx_session" in data)
                     for kind, _, _, data in mine)
        if loaded or sum(data["seconds"] for kind, _, _, data in mine if kind == "embed") >= 0.5:
            log.info("call of %s: wall %.2fs cpu %.2fs threads %s", item.nodeid, time.perf_counter() - wall,
                     time.process_time() - cpu, threads)
            SEMANTIC_TIMING.events.append(("call", "call", item.nodeid, {
                "wall": time.perf_counter() - wall, "cpu": time.process_time() - cpu, "threads": len(threads)}))
        SEMANTIC_TIMING.where = ("session", "-")


def pytest_terminal_summary(terminalreporter) -> None:
    lines = SEMANTIC_TIMING.lines()
    if lines:
        terminalreporter.section("semantic model timing")
        for line in lines:
            terminalreporter.write_line(line)


def pytest_sessionstart(session) -> None:
    semantic_log = logging.getLogger(semantic.__name__)
    semantic_log.addHandler(SEMANTIC_TIMING)
    semantic_log.setLevel(logging.DEBUG)
    # Nothing is collected yet, so go by the arguments: a named model test file (the CI semantic
    # step) starts the download before collection (AOM-126).
    named = _model_test_file(session.config)
    if named:
        _prefetch_semantic_model(f"{named} is on the command line")


def pytest_collection_finish(session) -> None:
    # A folder run only knows it needs the model once the items are collected. CI downloads the
    # model on every run (a cache step cost more than it saved, AOM-65); prefetch() returns the
    # running download when session start already began it.
    if any("semantic_model" in getattr(item, "fixturenames", ()) for item in session.items):
        _prefetch_semantic_model("a collected test uses semantic_model")


@pytest.fixture(scope="session")
def semantic_model():
    """Load the configured fastembed model once per session and share it via _MODEL_CACHE."""
    if not semantic.semantic_dependencies_available():
        skip_unless_required("semantic extra not installed", REQUIRE_SEMANTIC_ENV)
    return _session_embedder()._model()

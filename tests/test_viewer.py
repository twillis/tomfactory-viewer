"""Tests for the hello-world observability page (``viewer.py`` at the repository root)."""

import ast
import contextlib
import html
import importlib
import json
import re
import sqlite3
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

import pytest

# ---------------------------------------------------------- helpers: database builders

# The ``runs`` table and its index, exactly as docs/run-store.md gives them. The index
# allows at most one run that has not ended, so tests insert at most one such run.
RUNS_DDL = """
CREATE TABLE runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    request         TEXT    NOT NULL,
    target          TEXT    NOT NULL,
    base_commit     TEXT    NOT NULL,
    branch          TEXT,
    workspace       TEXT,
    state           TEXT    NOT NULL CHECK (state IN ('planning','awaiting_approval','working','ended')),
    current_step    TEXT,
    outcome         TEXT    CHECK (outcome IN ('accepted','rejected','needs-me')),
    reason          TEXT,
    ideals          TEXT    NOT NULL DEFAULT '',
    attempt_limit   INTEGER NOT NULL DEFAULT 3,
    driver_pid      INTEGER,
    driver_started  TEXT,
    child_pgid      INTEGER,
    created_at      TEXT    NOT NULL,
    ended_at        TEXT,
    run_kind        TEXT    NOT NULL DEFAULT 'change',
    CHECK ((state = 'ended') = (outcome IS NOT NULL))
);
CREATE UNIQUE INDEX one_open_run ON runs ((state != 'ended')) WHERE state != 'ended';
"""

# The ``runs`` table as the factory's FR-161 leaves it, as far as the viewer depends on
# it: 'queued' is a state, and the one_open_run index is gone, so runs wait in line
# behind the open one. Assumed: docs/run-store.md predates FR-161.
QUEUEING_RUNS_DDL = """
CREATE TABLE runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    request         TEXT    NOT NULL,
    target          TEXT    NOT NULL,
    base_commit     TEXT    NOT NULL,
    branch          TEXT,
    workspace       TEXT,
    state           TEXT    NOT NULL CHECK (state IN ('queued','planning','awaiting_approval','working','ended')),
    current_step    TEXT,
    outcome         TEXT    CHECK (outcome IN ('accepted','rejected','needs-me')),
    reason          TEXT,
    ideals          TEXT    NOT NULL DEFAULT '',
    attempt_limit   INTEGER NOT NULL DEFAULT 3,
    driver_pid      INTEGER,
    driver_started  TEXT,
    child_pgid      INTEGER,
    created_at      TEXT    NOT NULL,
    ended_at        TEXT,
    run_kind        TEXT    NOT NULL DEFAULT 'change',
    CHECK ((state = 'ended') = (outcome IS NOT NULL))
);
"""

# The ``questions`` table, exactly as docs/run-store.md gives it.
QUESTIONS_DDL = """
CREATE TABLE questions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    step         TEXT    NOT NULL,
    asked_by     TEXT,
    question     TEXT    NOT NULL,
    answer       TEXT,
    answered_by  TEXT    CHECK (answered_by IN ('lead','operator')),
    asked_at     TEXT    NOT NULL,
    answered_at  TEXT
);
"""

# The ``steps`` table and its index, exactly as docs/run-store.md gives them.
STEPS_DDL = """
CREATE TABLE steps (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id         INTEGER NOT NULL REFERENCES runs(id),
    name           TEXT    NOT NULL,
    kind           TEXT    NOT NULL CHECK (kind IN ('agent','code')),
    persona        TEXT,
    attempt        INTEGER NOT NULL,
    asked          TEXT    NOT NULL,
    produced       JSON TEXT,
    checks         JSON TEXT,
    passed         BOOLEAN,
    failure        TEXT    CHECK (failure IN ('timeout','error','guard','malformed','check')),
    started_at     TEXT    NOT NULL,
    ended_at       TEXT,
    tokens         JSON TEXT,
    cost_estimate  REAL
);
CREATE INDEX steps_by_run  ON steps  (run_id, id);
"""

# The ``events`` table, exactly as docs/run-store.md gives it.
EVENTS_DDL = """
CREATE TABLE events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id    INTEGER NOT NULL REFERENCES runs(id),
    step_id   INTEGER REFERENCES steps(id),
    at        TEXT    NOT NULL,
    kind      TEXT    NOT NULL,
    summary   TEXT    NOT NULL,
    payload   JSON TEXT NOT NULL
);
"""

CREATED ="2026-11-18T21:04:05Z"
ENDED = "2026-11-18T21:07:12Z"  # 3m 7s after CREATED
CREATED_DT = datetime(2026, 11, 18, 21, 4, 5, tzinfo=timezone.utc)
ENDED_DT = CREATED_DT + timedelta(seconds=187)
CREATED_TEXT = "2026-11-18 21:04:05 UTC"
ENDED_TEXT = "2026-11-18 21:07:12 UTC"  # ENDED_DT as the page writes it

RUN_REQUEST = "Add a page for one run"
RUN_TARGET = "/path/to/target"
RUN_BRANCH = "factory/7-add-a-page"
RUN_REASON = "all checks passed"
TEN_WORDS = "one two three four five six seven eight nine ten"
LONG_REQUEST = TEN_WORDS + " eleven twelve thirteen"
NASTY_NAME = "<u>&\"'"

# Keyword arguments that make a run one that has not ended: for ``insert_detail_run``
# (the stored NULL outcome) and for ``run_summary`` and ``run_detail`` (read as "").
RUNNING = {"state": "working", "outcome": None, "ended_at": None}
NOT_ENDED = {**RUNNING, "outcome": ""}
# A run waiting its turn behind the open one (FR-161): for ``insert_detail_run``.
QUEUED_RUN = {"state": "queued", "outcome": None, "ended_at": None}

# Keyword arguments for ``insert_step`` and ``step_summary``: a step not yet finished.
UNFINISHED = {"passed": None, "ended_at": None}


def at(seconds):
    """The time ``seconds`` after ``CREATED_DT``; ``None`` stays ``None``."""
    return None if seconds is None else CREATED_DT + timedelta(seconds=seconds)


def execute_sql(path, sql, params=()):
    """Run one statement with ``params`` or, given none, a whole script; then commit."""
    conn = sqlite3.connect(path)
    try:
        if params:
            conn.execute(sql, params)
        else:
            conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()


def make_db(home, rows=0, with_runs_table=True, columns=""):
    """Create ``home/factory.db``; optionally with a ``runs`` table holding ``rows`` rows.

    The ``runs`` table made here has an ``id`` plus the raw column SQL in ``columns``.
    """
    home.mkdir(parents=True, exist_ok=True)
    table = f"runs (id INTEGER PRIMARY KEY{columns})" if with_runs_table else "other (x)"
    script = f"CREATE TABLE {table};" + "INSERT INTO runs DEFAULT VALUES;" * rows
    execute_sql(home / "factory.db", script)
    return home / "factory.db"


def checks_json(*checks):
    """The JSON the factory stores for checks given as ``(name, passed)`` pairs."""
    return json.dumps(
        [{"name": n, "passed": p, "note": "", "timed_out": False} for n, p in checks]
    )


def insert_detail_run(
    path, run_id=7, request=RUN_REQUEST, target=RUN_TARGET, branch=RUN_BRANCH,
    state="ended", outcome="accepted", reason=RUN_REASON, attempt_limit=3,
    created_at=CREATED, ended_at=ENDED, run_kind="change",
):  # fmt: skip
    """Insert one run, every column the run page reads given; ended by default."""
    execute_sql(
        path,
        "INSERT INTO runs (id, request, target, base_commit, branch, state, outcome, "
        "reason, attempt_limit, created_at, ended_at, run_kind) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, request, target, "abc123", branch, state, outcome, reason)
        + (attempt_limit, created_at, ended_at, run_kind),
    )


def insert_step(
    path, run_id=7, step_id=None, name="test", kind="agent", persona="tester",
    attempt=1, checks=None, passed=1, started_at=CREATED, ended_at=ENDED,
    asked="do the work", produced=None, cost_estimate=None,
):  # fmt: skip
    """Insert one row into a ``steps`` table; finished and passed by default."""
    execute_sql(
        path,
        "INSERT INTO steps (id, run_id, name, kind, persona, attempt, asked, produced, "
        "checks, passed, started_at, ended_at, cost_estimate) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (step_id, run_id, name, kind, persona, attempt, asked, produced, checks)
        + (passed, started_at, ended_at, cost_estimate),
    )


def insert_event(
    path, run_id=7, step_id=1, event_id=None, at=CREATED, kind="check", summary="ran",
    payload="{}",
):  # fmt: skip
    """Insert one row into the ``events`` table; of step 1 of run 7 by default."""
    execute_sql(
        path,
        "INSERT INTO events (id, run_id, step_id, at, kind, summary, payload) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (event_id, run_id, step_id, at, kind, summary, payload),
    )


def insert_question(path, run_id=7, answered_by="operator", answer="yes"):
    """Insert one row into the ``questions`` table; answered by the operator by default."""
    execute_sql(
        path,
        "INSERT INTO questions (run_id, step, question, answer, answered_by, asked_at) "
        "VALUES (?, 'plan', 'which?', ?, ?, ?)",
        (run_id, answer, answered_by, CREATED),
    )


def make_run_db(
    home, runs=(), steps=(), steps_table=True, events=(), runs_ddl=RUNS_DDL,
    questions=(),
):  # fmt: skip
    """Create ``home/factory.db`` with the documented ``runs`` and ``steps`` tables.

    ``runs`` and ``steps`` are sequences of keyword-argument mappings for
    ``insert_detail_run`` and ``insert_step``, inserted in order. With
    ``steps_table=False`` the ``steps`` table is left out. The ``events`` table is
    always made; ``events`` are mappings for ``insert_event``. ``runs_ddl`` makes
    the ``runs`` table (``QUEUEING_RUNS_DDL`` for runs queued behind the open one).
    The ``questions`` table is always made; ``questions`` are mappings for
    ``insert_question``.
    """
    home.mkdir(parents=True, exist_ok=True)
    path = home / "factory.db"
    execute_sql(
        path, runs_ddl + (STEPS_DDL if steps_table else "") + EVENTS_DDL + QUESTIONS_DDL
    )
    for run in runs:
        insert_detail_run(path, **run)
    for step in steps:
        insert_step(path, **step)
    for event in events:
        insert_event(path, **event)
    for question in questions:
        insert_question(path, **question)
    return path


# Ways for the whole database to be unreadable. Each takes the home directory.
BREAKS = {
    "database_file_is_missing": lambda home: None,
    "home_directory_is_missing": lambda home: home.rmdir(),
    "database_file_is_empty": lambda home: (home / "factory.db").write_bytes(b""),
    "file_is_not_a_sqlite_database": lambda home: (home / "factory.db").write_bytes(
        b"this is definitely not a sqlite database\n" * 50
    ),
    "factory_db_is_a_directory": lambda home: (home / "factory.db").mkdir(),
    "runs_table_is_missing": lambda home: make_db(home, with_runs_table=False),
}
UNREADABLE_DATABASES = [pytest.param(make, id=name) for name, make in BREAKS.items()]

# Ways for the rows of ``runs`` to be unreadable: the readers that need its columns.
UNREADABLE_ROWS_DATABASES = UNREADABLE_DATABASES + [
    pytest.param(lambda home: make_db(home, rows=3), id="runs_has_only_an_id_column"),
]

# Database states every reader must cope with: how to build each, and how many
# connections to it can be opened at all.
OPENED = {
    "runs_table_is_missing": 1,
    "file_is_not_a_sqlite_database": 1,
    "database_file_is_missing": 0,
    "home_directory_is_missing": 0,
}
DATABASE_STATES = [
    pytest.param(lambda home: make_run_db(home, runs=[{}], steps=[{}]), 1, id="readable"),
    pytest.param(lambda home: make_run_db(home), 1, id="empty_tables"),
] + [pytest.param(BREAKS[name], opened, id=name) for name, opened in OPENED.items()]

# --------------------------------------------------------- helpers: connection watching


class ConnectionProxy:
    """Stands in for the connection the viewer opens.

    It offers only ``execute`` and ``close``, which is all the data layer is meant to
    use on its connection. ``after_execute(sql)`` runs right after each statement.
    """

    def __init__(self, real, after_execute=None):
        self._real = real
        self._after_execute = after_execute
        self.statements = []
        self.close_calls = 0

    def execute(self, sql, *args, **kwargs):
        cursor = self._real.execute(sql, *args, **kwargs)
        self.statements.append(sql)
        if self._after_execute is not None:
            self._after_execute(sql)
        return cursor

    def close(self):
        self.close_calls += 1
        self._real.close()


def wrap_connections(viewer, monkeypatch, after_execute=None):
    """Make ``viewer.sqlite3.connect`` record its calls and return proxies.

    Returns ``(calls, proxies)``: the ``(args, kwargs)`` of every call, recorded even
    when the connect fails, and the proxy made for every connection that opened.
    ``viewer.sqlite3`` is the ``sqlite3`` module itself, so build the database before
    calling this: every later ``sqlite3.connect`` call is recorded and wrapped.
    """
    calls, proxies = [], []
    real_connect = sqlite3.connect

    def wrapping_connect(*args, **kwargs):
        calls.append((args, kwargs))
        proxies.append(ConnectionProxy(real_connect(*args, **kwargs), after_execute))
        return proxies[-1]

    monkeypatch.setattr(viewer.sqlite3, "connect", wrapping_connect)
    return calls, proxies


def assert_one_read_only_connect(calls):
    assert len(calls) == 1
    args, kwargs = calls[0]
    database = args[0] if args else kwargs["database"]
    assert "mode=ro" in str(database)
    assert kwargs.get("uri") is True


def fail_statements_naming(words):
    """An ``after_execute`` hook: a statement containing ``words`` fails."""

    def hook(sql):
        if words in sql.lower():
            raise sqlite3.OperationalError("database is locked")

    return hook


@contextlib.contextmanager
def write_mid_read(
    viewer, monkeypatch, path, schema, follows, insert, seed=lambda path: None
):
    """Commit ``insert`` right after the viewer's first statement that ``follows`` accepts.

    The database is made from ``schema`` in WAL mode, by a connection kept open so it
    stays in that mode with its -wal and -shm files, and then ``seed(path)`` fills it.
    ``follows`` is given each statement in lower case. Yields ``(inserted, proxies)``;
    ``inserted`` ends as ``["attempted", "committed"]`` when the write went through.
    """
    real_connect = sqlite3.connect
    inserted = []

    def insert_after_the_first_match(sql):
        if inserted or not follows(sql.lower()):
            return
        inserted.append("attempted")
        writer = real_connect(path, timeout=2)
        try:
            writer.execute(insert)
            writer.commit()
            inserted.append("committed")
        except sqlite3.Error as error:  # reported by the caller's assertion
            inserted.append(error)
        finally:
            writer.close()

    holder = real_connect(path)
    try:
        mode = holder.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        assert mode.lower() == "wal"
        holder.executescript(schema)
        holder.commit()
        seed(path)
        _, proxies = wrap_connections(viewer, monkeypatch, insert_after_the_first_match)
        yield inserted, proxies
    finally:
        holder.close()


# ------------------------------------------------------- helpers: hand-built hand-offs


def facts(data):
    """What a hand-off says was read: every field but the ids asked for and ``read_at``."""
    asked_or_clock = ("run_id", "step_id", "read_at")
    return [v for k, v in data._asdict().items() if k not in asked_or_clock]


def run_summary(
    viewer, run_id=7, state="ended", outcome="accepted", request=RUN_REQUEST,
    created_at=CREATED_DT, ended_at=ENDED_DT,
):  # fmt: skip
    """A hand-built ``RunSummary``; ended and accepted by default (see ``NOT_ENDED``)."""
    return viewer.RunSummary(run_id, state, outcome, request, created_at, ended_at)


def run_detail(
    viewer, target=RUN_TARGET, branch=RUN_BRANCH, reason=RUN_REASON, attempt_limit=3,
    **summary,
):  # fmt: skip
    """A hand-built ``RunDetail`` around ``run_summary(viewer, **summary)``."""
    return viewer.RunDetail(
        run_summary(viewer, **summary), target, branch, reason, attempt_limit
    )


def step_summary(
    viewer, step_id=12, name="test", persona="tester", attempt=1,
    started_at=CREATED_DT, ended_at=ENDED_DT, passed=True, checks=(),
):  # fmt: skip
    """A hand-built ``StepSummary``; finished and passed by default (see ``UNFINISHED``)."""
    return viewer.StepSummary(
        step_id, name, persona, attempt, started_at, ended_at, passed, checks
    )


def passed_step(viewer):
    """Step 11: passed, with one passed check. Rendered as ``PASSED_STEP_ROW``."""
    guard = viewer.Check("guard", True)
    return step_summary(viewer, 11, "red", "test-writer", checks=(guard,))


def failed_step(viewer):
    """Step 12: failed on attempt 2, one check of two failed (``FAILED_STEP_ROW``)."""
    checks = (viewer.Check("guard", True), viewer.Check("tests", False))
    return step_summary(viewer, attempt=2, passed=False, checks=checks)


def render_runs(viewer, runs, read_at=ENDED_DT):
    """Render the /runs page for hand-built runs and a fixed read time."""
    if runs is not viewer.UNREADABLE:
        runs = tuple(runs)
    return viewer.render_runs_page(viewer.RunsPageData(runs, read_at))


def render_run(viewer, run, steps=(), read_at=ENDED_DT, run_id=7, events=()):
    """Render the run page for a hand-built run, steps, events and a fixed read time."""
    if steps is not viewer.UNREADABLE:
        steps = tuple(steps)
    data = viewer.RunPageData(run_id, run, steps, events, read_at)
    return viewer.render_run_page(data)


def step_detail(viewer, asked="do the work", produced=None, **summary):
    """A hand-built ``StepDetail`` around ``step_summary``; nothing produced by default."""
    produced = {} if produced is None else produced
    return viewer.StepDetail(step_summary(viewer, **summary), asked, produced)


def full_step(viewer):
    """Step 12, failed on attempt 2, and its two events: rendered as ``FULL_BLOCKS``."""
    checks = (viewer.Check("guard", True), viewer.Check("tests", False, "1 failed"))
    produced = {"summary": "added greet", "files": ["café.py"]}
    began = viewer.Event(4, CREATED_DT, "step_start", "began")
    step = step_detail(viewer, "write it", produced, attempt=2, passed=False, checks=checks)
    return step, (began, viewer.Event(3, None, "check", "red"))


def render_step(viewer, step, events=(), read_at=ENDED_DT, run_id=7, step_id=12):
    """Render the step page for a hand-built step, events and a fixed read time."""
    data = viewer.StepPageData(run_id, step_id, step, events, read_at)
    return viewer.render_step_page(data)


# ---------------------------------------------------------------- helpers: expected HTML

RUNS_LINK_LINE = (
    '<p><a id="runs-link" href="/runs">All runs</a></p>\n'
    '<p><a id="costs-link" href="/costs">Costs</a></p>\n'
)
COUNT_LINE = '<p>Runs recorded: <strong id="run-count">{}</strong></p>\n'
COUNT_3 = COUNT_LINE.format(3)
# ``{db}`` is the escaped path of the database the count could not be read from.
COUNT_UNAVAILABLE_LINE = (
    '<p id="run-count-unavailable">Run count unavailable: '
    "no readable runs table in {db}</p>\n"
)
# Formatted with the escaped outcome twice: the styling hook, then the word shown.
OUTCOME_LINE = (
    '<p>Latest run outcome: <strong id="latest-run-outcome" data-status="{0}">{0}</strong></p>\n'
)
REASON_LINE = '<p>Latest run reason: <span id="latest-run-reason">{}</span></p>\n'
NOT_ENDED_LINE = '<p id="latest-run-not-ended">Latest run has not ended yet</p>\n'
LATEST_UNAVAILABLE_LINE = (
    '<p id="latest-run-unavailable">Latest run unavailable: '
    "could not read outcome and reason from the runs table</p>\n"
)
OPEN_RUN_UNAVAILABLE_LINE = (
    '<p id="open-run-unavailable">Open run unavailable: '
    "could not read the runs table</p>\n"
)
STEP_12_LINK = 'Current step: <a href="/runs/7/steps/12">test</a>'


def open_run_line(request=RUN_REQUEST, step=STEP_12_LINK):
    """The home page's line for run 7, which has not ended; the texts already escaped."""
    return (
        f'<p id="open-run">Run <a href="/runs/7">7</a> has not ended: {request}. '
        f"{step}</p>\n"
    )


NO_RUNS_LINE = '<p id="no-runs">No runs recorded yet</p>\n'
RUNS_UNAVAILABLE_LINE = (
    '<p id="runs-unavailable">Runs unavailable: could not read the runs table</p>\n'
)
RUNS_TABLE_OPEN = (
    '<table id="runs">\n'
    "<thead>\n"
    "<tr><th>Id</th><th>Status</th><th>Request</th><th>Created</th>"
    "<th>Duration</th></tr>\n"
    "</thead>\n"
    "<tbody>\n"
)
TABLE_CLOSE = "</tbody>\n</table>\n"

RUN_UNAVAILABLE_LINE = (
    '<p id="run-unavailable">Run unavailable: could not read the runs table</p>\n'
)
STEPS_UNAVAILABLE_LINE = (
    '<p id="steps-unavailable">Steps unavailable: could not read the steps table</p>\n'
)
NO_STEPS_LINE = '<p id="no-steps">No steps recorded yet</p>\n'
STEPS_TABLE_OPEN = (
    '<table id="steps">\n'
    "<thead>\n"
    "<tr><th>Name</th><th>Persona</th><th>Attempt</th><th>Started</th><th>Ended</th>"
    "<th>Duration</th>"
    "<th>Result</th><th>Checks</th></tr>\n"
    "</thead>\n"
    "<tbody>\n"
)


REFRESH_LINE = '<meta http-equiv="refresh" content="5">\n'
NO_CURRENT_STEP_LINE = '<p id="no-current-step">No step is running now</p>\n'
# The start of the line naming the current step, step 12 of run 7: formatted with its
# escaped name, and followed by how long it has been running.
CURRENT_STEP_START = (
    '<p id="current-step">Current step: <a href="/runs/7/steps/12">{}</a>, '
)


def current_step_line(name="test", duration="3m 7s so far"):
    return CURRENT_STEP_START.format(name) + f"{duration}</p>\n"


def document(title, heading, body, refresh=None):
    """The whole page expected: ``body`` is lines each ending in a newline.

    With ``refresh``, the page asks to be reloaded after that many seconds.
    """
    refresh_line = (
        "" if refresh is None else f'<meta http-equiv="refresh" content="{refresh}">\n'
    )
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        f"{refresh_line}"
        f"<title>{title}</title>\n"
        f"<style>\n{importlib.import_module('viewer').STYLESHEET}</style>\n"
        "</head>\n"
        "<body>\n"
        f"<h1>{heading}</h1>\n"
        f"{body}"
        "</body>\n"
        "</html>\n"
    )


def _unmarked(status):
    """The status word inside the ``<mark>`` the runs page puts on a run not ended."""
    return status.removeprefix("<mark>").removesuffix("</mark>")


def run_row(run_id, status, request, created=CREATED_TEXT, duration="3m 7s"):
    """The table line the /runs page shows for one run; the texts are already escaped."""
    return (
        f'<tr id="run-{run_id}">'
        f'<td class="run-id"><a href="/runs/{run_id}">{run_id}</a></td>'
        f'<td class="run-status" data-status="{_unmarked(status)}">{status}</td>'
        f'<td class="run-request">{request}</td>'
        f'<td class="run-created">{created}</td>'
        f'<td class="run-duration">{duration}</td>'
        "</tr>\n"
    )


def run_not_found_line(run_id):
    return f'<p id="run-not-found">No run with id {run_id}</p>\n'


def run_facts(
    request=RUN_REQUEST, target=RUN_TARGET, branch=RUN_BRANCH, label="Outcome",
    status="accepted", reason=RUN_REASON, attempt_limit=3,
):  # fmt: skip
    """The lines describing the run; texts already escaped. ``reason=None``: no line."""
    reason_line = (
        "" if reason is None else f'<dt>Reason</dt><dd id="run-reason">{reason}</dd>\n'
    )
    return (
        '<dl id="run">\n'
        f'<dt>Request</dt><dd id="run-request" class="markdown"><p>{request}</p>\n</dd>\n'
        f'<dt>Target</dt><dd id="run-target">{target}</dd>\n'
        f'<dt>Branch</dt><dd id="run-branch">{branch}</dd>\n'
        f'<dt>{label}</dt><dd id="run-status" data-status="{status}">{status}</dd>\n'
        + reason_line
        + f'<dt>Attempt limit</dt><dd id="run-attempt-limit">{attempt_limit}</dd>\n'
        "</dl>\n"
    )


def step_row(
    step_id, name="test", persona="tester", attempt=1, duration="3m 7s",
    result="passed", checks="", run_id=7, started=CREATED_TEXT, ended=ENDED_TEXT,
):  # fmt: skip
    """The table line the run page shows for one step; the texts are already escaped."""
    return (
        f'<tr id="step-{step_id}">'
        f'<td class="step-name"><a href="/runs/{run_id}/steps/{step_id}">{name}</a></td>'
        f'<td class="step-persona">{persona}</td>'
        f'<td class="step-attempt">{attempt}</td>'
        f'<td class="step-started">{started}</td>'
        f'<td class="step-ended">{ended}</td>'
        f'<td class="step-duration">{duration}</td>'
        f'<td class="step-result" data-result="{result}">{result}</td>'
        f'<td class="step-checks">{checks}</td>'
        "</tr>\n"
    )


# The exact rows of ``passed_step`` and ``failed_step``.
PASSED_STEP_ROW = step_row(
    11, "red", "test-writer", 1, "3m 7s", "passed", '<span class="check">guard</span>'
)
FAILED_STEP_ROW = step_row(
    12, "test", "tester", 2, "3m 7s", "failed",
    '<span class="check">guard</span>, '
    '<span class="check check-failed">tests (failed)</span>',
)  # fmt: skip

NO_PRODUCED_LINE = '<p id="no-produced">Nothing produced</p>\n'
NO_CHECKS_LINE = '<p id="no-checks">No checks recorded</p>\n'
NO_EVENTS_LINE = '<p id="no-events">No events recorded</p>\n'
# The three blocks of the step page for ``full_step``: produced keys in stored order,
# text as Markdown and a list of texts as a list, checks and events in the order given.
FULL_BLOCKS = {
    "produced": '<dl id="step-produced">\n'
    '<dt>summary</dt><dd class="markdown"><p>added greet</p>\n</dd>\n'
    '<dt>files</dt><dd class="markdown"><ul>\n<li>café.py</li>\n</ul>\n</dd>\n'
    "</dl>\n",
    "checks": '<table id="checks">\n<thead>\n'
    "<tr><th>Name</th><th>Result</th><th>Note</th></tr>\n</thead>\n<tbody>\n"
    '<tr><td class="check-name">guard</td><td class="check-result" data-result="passed">passed</td>'
    '<td class="check-note"><pre></pre></td></tr>\n'
    '<tr><td class="check-name">tests</td><td class="check-result" data-result="failed">failed</td>'
    '<td class="check-note"><pre>1 failed</pre></td></tr>\n' + TABLE_CLOSE,
    "events": '<table id="events">\n<thead>\n'
    "<tr><th>Time</th><th>Kind</th><th>Summary</th></tr>\n</thead>\n<tbody>\n"
    f'<tr id="event-4"><td class="event-time">{CREATED_TEXT}</td>'
    '<td class="event-kind">step_start</td><td class="event-summary">began</td></tr>\n'
    '<tr id="event-3"><td class="event-time">unknown</td>'
    '<td class="event-kind">check</td><td class="event-summary">red</td></tr>\n'
    + TABLE_CLOSE,
}  # fmt: skip
# Formatted with an id prefix, what could not be read and from where; step and run id.
UNAVAILABLE_LINE = '<p id="{}-unavailable">{} unavailable: could not read {}</p>\n'
EVENTS_UNAVAILABLE_LINE = UNAVAILABLE_LINE.format("events", "Events", "the events table")
# The heading of the last section of the page of a readable run, and the whole section
# when the run has no events.
ACTIVITY_HEADING = "<h2>Latest activity</h2>\n"
NO_ACTIVITY = ACTIVITY_HEADING + NO_EVENTS_LINE
STEP_NOT_FOUND_LINE = '<p id="step-not-found">No step with id {} in run {}</p>\n'


def step_body(
    name="test", persona="tester", attempt=1, result="passed", duration="3m 7s",
    asked="do the work", produced=NO_PRODUCED_LINE, checks=NO_CHECKS_LINE,
    events=NO_EVENTS_LINE,
):  # fmt: skip
    """The lines the step page shows for a readable step; the texts are already escaped."""
    return (
        '<dl id="step">\n'
        f'<dt>Name</dt><dd id="step-name">{name}</dd>\n'
        f'<dt>Persona</dt><dd id="step-persona">{persona}</dd>\n'
        f'<dt>Attempt</dt><dd id="step-attempt">{attempt}</dd>\n'
        f'<dt>Result</dt><dd id="step-result" data-result="{result}">{result}</dd>\n'
        f'<dt>Duration</dt><dd id="step-duration">{duration}</dd>\n'
        f'</dl>\n<h2>Asked</h2>\n<div id="step-asked" class="markdown"><p>{asked}</p>\n</div>\n'
        f"<h2>Produced</h2>\n{produced}<h2>Checks</h2>\n{checks}<h2>Events</h2>\n{events}"
    )


# --------------------------------------------------- helpers: fixtures and the server


@pytest.fixture
def viewer():
    """The module under test, imported per test so each test fails on its own."""
    return importlib.import_module("viewer")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Point ``TOMFACTORY_HOME`` at an empty temporary directory."""
    monkeypatch.setenv("TOMFACTORY_HOME", str(tmp_path))
    return tmp_path


class FakeFactory:
    """Stands in for the factory's command line, which the viewer runs for stages.

    ``replies`` maps the arguments after ``-m factory`` to ``(exit code, printed)``, or
    to an exception to raise. A command with no reply is not found, as when the
    factory is not installed. ``calls`` holds each command and its keyword arguments.
    """

    def __init__(self):
        self.replies = {}
        self.calls = []

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        reply = self.replies.get(tuple(command[command.index("factory") + 1 :]))
        if reply is None:
            raise FileNotFoundError(command[0])
        if isinstance(reply, BaseException):
            raise reply
        code, printed = reply
        return subprocess.CompletedProcess(command, code, printed, "")


@pytest.fixture(autouse=True)
def factory(monkeypatch):
    """No test runs the real factory: its command is a ``FakeFactory``, not found by default."""
    fake = FakeFactory()
    monkeypatch.setattr(subprocess, "run", fake)
    return fake


@pytest.fixture
def port(viewer, home):
    """Serve the viewer on a free port in a daemon thread; yield the port."""
    server = viewer.make_server(port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def fetch(port, path="/", method="GET"):
    """Return ``(status, headers, body_bytes)`` for a request to the test server."""
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as error:
        try:
            return error.code, error.headers, error.read()
        finally:
            error.close()


class FakeServer:
    def __init__(self):
        self.served = False
        self.closed = False

    def serve_forever(self, *args, **kwargs):
        self.served = True
        raise KeyboardInterrupt

    def shutdown(self):
        pass

    def server_close(self):
        self.closed = True


def run_main_with_fake_server(viewer, monkeypatch, argv):
    """Run ``main(argv)`` against a fake server that is interrupted at once.

    Returns the fake server and the port ``make_server`` was asked for, once.
    """
    fake = FakeServer()
    calls = []
    monkeypatch.setattr(
        viewer, "make_server", lambda *a, **k: calls.append((a, k)) or fake
    )
    try:
        viewer.main(argv)
    except SystemExit as exit_:
        assert exit_.code in (None, 0)
    assert len(calls) == 1
    args, kwargs = calls[0]
    return fake, kwargs["port"] if "port" in kwargs else args[1]


# Each reader of the data layer, as a function of the module under test.
READERS = [
    pytest.param(lambda viewer: viewer.read_page_data(), id="read_page_data"),
    pytest.param(lambda viewer: viewer.read_runs_page_data(), id="read_runs_page_data"),
    pytest.param(lambda viewer: viewer.read_run_page_data(7), id="read_run_page_data"),
    pytest.param(lambda v: v.read_step_page_data(7, 1), id="read_step_page_data"),
]
COSTS_READER = pytest.param(lambda v: v.read_costs_page_data(), id="read_costs_page_data")

# ---------------------------------------- db_path, UNREADABLE and the hand-off types


def test_db_path_is_factory_db_inside_tomfactory_home(viewer, home):
    assert viewer.db_path() == home / "factory.db"


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_db_path_defaults_to_dot_tomfactory_in_home_when_the_variable_is(
    viewer, tmp_path, monkeypatch, value
):
    if value is None:
        monkeypatch.delenv("TOMFACTORY_HOME", raising=False)
    else:
        monkeypatch.setenv("TOMFACTORY_HOME", value)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert viewer.db_path() == tmp_path / ".tomfactory" / "factory.db"


def test_db_path_reads_the_environment_on_every_call(viewer, tmp_path, monkeypatch):
    first = tmp_path / "first"
    second = tmp_path / "second"
    monkeypatch.setenv("TOMFACTORY_HOME", str(first))
    assert viewer.db_path() == first / "factory.db"
    monkeypatch.setenv("TOMFACTORY_HOME", str(second))
    assert viewer.db_path() == second / "factory.db"


def test_unreadable_is_the_single_member_of_the_unreadable_enum(viewer):
    assert viewer.UNREADABLE is viewer.Unreadable.UNREADABLE
    assert list(viewer.Unreadable) == [viewer.UNREADABLE]
    assert isinstance(viewer.UNREADABLE, viewer.Unreadable)


def test_unreadable_is_not_none_and_not_equal_to_a_count_or_a_run(viewer):
    assert viewer.UNREADABLE is not None
    assert viewer.UNREADABLE != 0
    assert viewer.UNREADABLE != ""
    assert viewer.UNREADABLE != viewer.LatestRun("", "")


@pytest.mark.parametrize(
    "name, fields",
    [
        ("PageData", "count latest open_run"),
        ("OpenRun", "id request step"),
        ("LatestRun", "outcome reason"),
        ("RunSummary", "id state outcome request created_at ended_at"),
        ("RunsPageData", "runs read_at"),
        ("Check", "name passed note"),
        ("Event", "id at kind summary"),
        ("StepDetail", "summary asked produced"),
        ("StepPageData", "run_id step_id step events read_at"),
        ("StepSummary", "id name persona attempt started_at ended_at passed checks"),
        ("RunDetail", "summary target branch reason attempt_limit"),
        ("RunPageData", "run_id run steps events read_at"),
        ("Stage", "name by group state tries"),
        ("Card", "id state outcome request stages"),
        ("ChangeSize", "code tests docs"),
        ("RunCost", "id target kind state outcome created_at design build review size questions"),
        ("Trend", "recent recent_runs recent_measured before before_runs before_measured"),
        ("Codebase", "target runs"),
        ("CostsPageData", "codebases"),
    ],
)
def test_hand_off_type_has_its_fields_in_order(viewer, name, fields):
    assert getattr(viewer, name)._fields == tuple(fields.split())


# ---------------------------------------------------------------------- read_page_data


def test_read_page_data_counts_the_rows_and_takes_the_latest_by_highest_id(viewer, home):
    make_run_db(home, runs=[{"run_id": 50, "reason": "newest by id"}, {"run_id": 7}])
    assert viewer.read_page_data() == viewer.PageData(
        2, viewer.LatestRun("accepted", "newest by id")
    )


def test_read_page_data_latest_is_the_not_ended_row_when_older_rows_have_ended(
    viewer, home
):
    make_run_db(home, runs=[{"run_id": 1}, {"run_id": 2, "reason": None, **RUNNING}])
    assert viewer.read_page_data() == viewer.PageData(
        2, viewer.LatestRun("", ""), viewer.OpenRun(2, RUN_REQUEST, None)
    )


def loose_open_run(home):
    """A looser ``runs`` table than the documented one: outcome "" and a NULL request."""
    path = make_db(home, with_runs_table=False)
    execute_sql(
        path,
        "CREATE TABLE runs (id INTEGER PRIMARY KEY, state TEXT, outcome TEXT, request TEXT);"
        "INSERT INTO runs (outcome) VALUES ('');",
    )


def no_step(viewer):
    return viewer.OpenRun(7, RUN_REQUEST, None)


# Keyword arguments for ``make_run_db`` (or a function that builds the database), and
# the open run then read. Run 7 is the one that has not ended.
STEP_11, STEP_12 = {"step_id": 11}, {"step_id": 12}
OPEN_RUNS = [
    pytest.param({}, lambda v: None, id="none_when_there_are_no_runs"),
    pytest.param(
        {"runs": [{"run_id": 6}, {}]}, lambda v: None, id="none_when_every_run_has_ended"
    ),
    pytest.param({"runs": [RUNNING]}, no_step, id="the_run_with_no_step_when_it_has_none"),
    pytest.param(
        {"runs": [RUNNING], "steps": [STEP_11, STEP_12 | UNFINISHED]},
        lambda v: v.OpenRun(7, RUN_REQUEST, step_summary(v, **UNFINISHED)),
        id="the_run_with_its_newest_step_when_that_is_unfinished",
    ),
    pytest.param(
        {"runs": [RUNNING], "steps": [STEP_11 | UNFINISHED, STEP_12]}, no_step,
        id="the_run_with_no_step_when_only_an_older_step_is_unfinished",
    ),
    pytest.param(
        {"runs": [{"run_id": 6}, RUNNING], "steps": [{"run_id": 6, **UNFINISHED}]},
        no_step, id="the_run_without_the_unfinished_step_of_an_ended_run",
    ),
    pytest.param(
        {"runs": [RUNNING, {"run_id": 8}]}, no_step,
        id="the_run_without_an_outcome_not_a_newer_ended_run",
    ),
    pytest.param(
        {"runs": [RUNNING], "steps_table": False}, no_step,
        id="the_run_with_no_step_when_there_is_no_steps_table",
    ),
    pytest.param(
        loose_open_run, lambda v: v.OpenRun(1, "", None),
        id="the_run_with_an_empty_request_for_an_empty_outcome_and_a_null_request",
    ),
    pytest.param(
        {"runs_ddl": QUEUEING_RUNS_DDL,
         "runs": [RUNNING, {"run_id": 8, **QUEUED_RUN}, {"run_id": 9, **QUEUED_RUN}]},
        no_step, id="the_run_holding_the_line_not_a_newer_queued_run",
    ),
    pytest.param(
        {"runs_ddl": QUEUEING_RUNS_DDL, "runs": [{"run_id": 8, **QUEUED_RUN}]},
        lambda v: None, id="none_when_the_only_run_not_ended_is_queued",
    ),
    pytest.param(
        {"runs_ddl": QUEUEING_RUNS_DDL,
         "runs": [RUNNING, {"run_id": 8, **QUEUED_RUN}, {"run_id": 9, "outcome": "needs-me"}]},
        no_step, id="the_run_holding_the_line_not_a_queued_or_an_abandoned_one",
    ),
]  # fmt: skip


@pytest.mark.parametrize("db, expected", OPEN_RUNS)
def test_read_page_data_open_run_is(viewer, home, db, expected):
    if callable(db):
        db(home)
    else:
        make_run_db(home, **db)
    assert viewer.read_page_data().open_run == expected(viewer)


@pytest.mark.parametrize(
    "outcome, reason, latest",
    [
        pytest.param(None, None, ("", ""), id="both_null"),
        pytest.param("", "", ("", ""), id="both_empty_strings"),
        pytest.param("passed", None, ("passed", ""), id="null_reason"),
        pytest.param(None, "still going", ("", "still going"), id="null_outcome"),
        pytest.param("<b>&", "café ✓ 'q'", ("<b>&", "café ✓ 'q'"), id="text_unchanged"),
    ],
)
def test_read_page_data_latest_holds_the_stored_text_with_empty_strings_for_null(
    viewer, home, outcome, reason, latest
):
    path = make_db(home, columns=", outcome TEXT, reason TEXT")
    execute_sql(path, "INSERT INTO runs (outcome, reason) VALUES (?, ?)", (outcome, reason))
    assert viewer.read_page_data()[:2] == (1, viewer.LatestRun(*latest))


def test_read_page_data_returns_zero_and_none_for_an_empty_runs_table(viewer, home):
    make_run_db(home)
    assert viewer.read_page_data() == viewer.PageData(0, None)
    assert type(viewer.read_page_data().count) is int


def test_read_page_data_keeps_the_count_when_runs_has_no_outcome_or_reason_columns(
    viewer, home
):
    # Without the columns the open run cannot be read either: unreadable, not "none".
    make_db(home, rows=3)
    data = viewer.read_page_data()
    assert data[:2] == (3, viewer.UNREADABLE)
    assert data.open_run is viewer.UNREADABLE


def test_read_page_data_open_run_is_unreadable_and_the_count_kept_when_runs_has_no_state_column(
    viewer, home
):
    # Without ``state`` a queued run cannot be told from the run holding the line.
    make_db(home, rows=2, columns=", outcome TEXT, reason TEXT, request TEXT")
    data = viewer.read_page_data()
    assert data[:2] == (2, viewer.LatestRun("", ""))
    assert data.open_run is viewer.UNREADABLE


def test_read_page_data_latest_is_unreadable_for_an_empty_table_without_the_columns(
    viewer, home
):
    # No rows and no columns: "could not read" wins over "no runs" for the latest run,
    # while the count is still a readable zero.
    make_db(home, rows=0)
    data = viewer.read_page_data()
    assert data[:2] == (0, viewer.UNREADABLE)
    assert data.latest is not None


def test_read_page_data_count_and_latest_run_come_from_the_same_moment(
    viewer, home, monkeypatch
):
    schema = (
        "CREATE TABLE runs (id INTEGER PRIMARY KEY, outcome TEXT, reason TEXT);"
        "INSERT INTO runs (outcome, reason) VALUES ('passed', 'first run');"
    )
    insert = "INSERT INTO runs (outcome, reason) VALUES ('failed', 'second run')"
    with write_mid_read(
        viewer, monkeypatch, home / "factory.db", schema, lambda sql: "count" in sql, insert
    ) as (inserted, proxies):
        data = viewer.read_page_data()

        assert inserted == ["attempted", "committed"], (
            "the second run must be written between the count and the latest-run read"
        )
        assert len(proxies) == 1
        assert data[:2] == (1, viewer.LatestRun("passed", "first run"))

        # The second run really was committed: the next read shows it.
        latest = viewer.LatestRun("failed", "second run")
        assert viewer.read_page_data()[:2] == (2, latest)


# ----- every reader: unreadable databases, one read-only connection, no writes, read_at


@pytest.mark.parametrize("read", READERS + [COSTS_READER])
@pytest.mark.parametrize("break_database", UNREADABLE_DATABASES)
def test_every_reader_marks_every_fact_unreadable_when(
    viewer, home, read, break_database
):
    break_database(home)
    assert all(fact is viewer.UNREADABLE for fact in facts(read(viewer)))


@pytest.mark.parametrize("read", READERS + [COSTS_READER])
def test_every_reader_marks_every_fact_unreadable_when_connect_raises(
    viewer, home, monkeypatch, read
):
    make_run_db(home, runs=[{}])

    def failing_connect(*args, **kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(viewer.sqlite3, "connect", failing_connect)
    assert all(fact is viewer.UNREADABLE for fact in facts(read(viewer)))


@pytest.mark.parametrize("read", READERS + [COSTS_READER])
@pytest.mark.parametrize("build, opened", DATABASE_STATES)
def test_every_reader_opens_one_read_only_connection_and_closes_it_once(
    viewer, home, monkeypatch, read, build, opened
):
    build(home)
    calls, proxies = wrap_connections(viewer, monkeypatch)

    read(viewer)

    assert_one_read_only_connect(calls)
    assert [proxy.close_calls for proxy in proxies] == [1] * opened


@pytest.mark.parametrize("read", READERS + [COSTS_READER])
@pytest.mark.parametrize("build, opened", DATABASE_STATES)
def test_every_reader_leaves_every_file_as_it_was(viewer, home, read, build, opened):
    def files():
        if not home.exists():
            return None
        return {p.name: p.read_bytes() for p in home.iterdir()}

    build(home)
    before = files()
    read(viewer)
    read(viewer)
    assert files() == before


@pytest.mark.parametrize("read", READERS + [COSTS_READER])
def test_every_reader_sees_rows_inserted_since_its_last_call(viewer, home, read):
    path = make_run_db(home, runs=[{}])
    before = facts(read(viewer))
    insert_detail_run(path, run_id=8)
    insert_step(path, cost_estimate=1.0)
    assert facts(read(viewer)) != before


# A statement that fails part-way through a read: the reader, the words naming the
# statements that fail, and the facts the reader must then give.
FAILING_STATEMENTS = [
    pytest.param(
        READERS[1].values[0], "from runs", lambda v: [v.UNREADABLE], id="every_run"
    ),
    pytest.param(
        READERS[2].values[0], "from runs", lambda v: [v.UNREADABLE] * 3, id="the_run"
    ),
    pytest.param(
        READERS[2].values[0], "steps", lambda v: [run_detail(v), v.UNREADABLE, ()],
        id="the_steps_keeping_the_run",
    ),
    pytest.param(
        READERS[2].values[0], "events",
        lambda v: [run_detail(v), (step_summary(v, step_id=1),), v.UNREADABLE],
        id="the_events_keeping_the_run_and_its_steps",
    ),
    pytest.param(READERS[3].values[0], "steps", lambda v: [v.UNREADABLE] * 2, id="the_step"),
    pytest.param(
        READERS[3].values[0], "events", lambda v: [step_detail(v, step_id=1), v.UNREADABLE],
        id="the_events_keeping_the_step",
    ),
    pytest.param(
        COSTS_READER.values[0], "questions", lambda v: [v.UNREADABLE], id="every_cost_on_questions"
    ),
    pytest.param(
        COSTS_READER.values[0], "change_size", lambda v: [v.UNREADABLE],
        id="every_cost_on_change_sizes",
    ),
]  # fmt: skip


@pytest.mark.parametrize("read, failing, expected", FAILING_STATEMENTS)
def test_a_reader_marks_what_it_could_not_read_unreadable_when_a_statement_fails_on(
    viewer, home, monkeypatch, read, failing, expected
):
    make_run_db(home, runs=[{}], steps=[{}])
    _, proxies = wrap_connections(viewer, monkeypatch, fail_statements_naming(failing))

    assert facts(read(viewer)) == expected(viewer)
    assert [proxy.close_calls for proxy in proxies] == [1]


@pytest.mark.parametrize("read", READERS[1:])
@pytest.mark.parametrize("build, opened", DATABASE_STATES)
def test_read_at_is_the_utc_time_of_the_call_whatever_was_read(
    viewer, home, read, build, opened
):
    build(home)
    before = datetime.now(timezone.utc)
    data = read(viewer)
    after = datetime.now(timezone.utc)
    assert data.read_at.utcoffset() == timedelta(0)
    assert before <= data.read_at <= after


# ------------------------------------- render_page, and rendering without the database

QUOTED = ('say "hi"', "it's \"bad\"")

# What the home page is given, and the lines that follow the link to /runs.
PAGE_BODIES = [
    pytest.param(lambda v: v.PageData(0, None), COUNT_LINE.format(0), id="no_runs"),
    pytest.param(lambda v: v.PageData(3, None), COUNT_3, id="a_count_alone"),
    pytest.param(
        lambda v: v.PageData(3, v.UNREADABLE), COUNT_3 + LATEST_UNAVAILABLE_LINE,
        id="latest_run_unreadable",
    ),
    pytest.param(
        lambda v: v.PageData(v.UNREADABLE, None), COUNT_UNAVAILABLE_LINE,
        id="count_unreadable",
    ),
    pytest.param(
        lambda v: v.PageData(v.UNREADABLE, v.UNREADABLE),
        COUNT_UNAVAILABLE_LINE + LATEST_UNAVAILABLE_LINE,
        id="count_and_latest_run_unreadable",
    ),
    pytest.param(
        lambda v: v.PageData(3, v.LatestRun("failed", "tests red")),
        COUNT_3 + OUTCOME_LINE.format("failed") + REASON_LINE.format("tests red"),
        id="an_ended_run_with_a_reason",
    ),
    pytest.param(
        lambda v: v.PageData(3, v.LatestRun("passed", "")),
        COUNT_3 + OUTCOME_LINE.format("passed"),
        id="an_ended_run_with_an_empty_reason",
    ),
    pytest.param(
        lambda v: v.PageData(3, v.LatestRun("", "still going")),
        COUNT_3 + NOT_ENDED_LINE,
        id="a_run_that_has_not_ended_hides_its_reason",
    ),
    pytest.param(
        lambda v: v.PageData(3, v.LatestRun(*QUOTED)),
        COUNT_3
        + OUTCOME_LINE.format(html.escape(QUOTED[0]))
        + REASON_LINE.format(html.escape(QUOTED[1])),
        id="quotes_in_outcome_and_reason_are_escaped",
    ),
]  # fmt: skip


@pytest.mark.parametrize("data, lines", PAGE_BODIES)
def test_render_page_is_exactly_the_document_with_these_lines_for(
    viewer, home, data, lines
):
    db = html.escape(str(home / "factory.db"))
    assert viewer.render_page(data(viewer)) == document(
        "tomfactory viewer", "Hello from the factory", RUNS_LINK_LINE + lines.format(db=db)
    )


def open_run(viewer, request=RUN_REQUEST, **step):
    """A hand-built ``OpenRun``: run 7, on unfinished step 12 unless ``step`` says otherwise."""
    return viewer.OpenRun(7, request, step_summary(viewer, **{**UNFINISHED, **step}))


# The open run the home page is given, and the line it shows first for it.
OPEN_RUN_LINES = [
    pytest.param(open_run, open_run_line(), id="the_run_its_request_and_its_step"),
    pytest.param(
        lambda v: v.OpenRun(7, RUN_REQUEST, None),
        open_run_line(step="No step is running now"),
        id="that_no_step_is_running_when_the_run_has_no_current_step",
    ),
    pytest.param(
        lambda v: v.UNREADABLE, OPEN_RUN_UNAVAILABLE_LINE, id="that_it_is_unavailable"
    ),
    pytest.param(
        lambda v: open_run(v, LONG_REQUEST), open_run_line(TEN_WORDS + "…"),
        id="only_the_first_ten_words_of_a_long_request",
    ),
    pytest.param(
        lambda v: open_run(v, NASTY_NAME, name=NASTY_NAME),
        open_run_line(
            html.escape(NASTY_NAME), STEP_12_LINK.replace("test", html.escape(NASTY_NAME))
        ),
        id="markup_in_the_request_and_the_step_name_escaped",
    ),
]  # fmt: skip


@pytest.mark.parametrize("given, line", OPEN_RUN_LINES)
def test_render_page_shows_first_under_the_heading_for_an_open_run(viewer, given, line):
    page = viewer.render_page(viewer.PageData(3, None, given(viewer)))
    assert page == document(
        "tomfactory viewer", "Hello from the factory", line + RUNS_LINK_LINE + COUNT_3
    )


def test_render_page_escapes_html_in_the_database_path(viewer, tmp_path, monkeypatch):
    nasty = tmp_path / "a&b<i>c"
    monkeypatch.setenv("TOMFACTORY_HOME", str(nasty))
    page = viewer.render_page(viewer.PageData(viewer.UNREADABLE, None))
    assert html.escape(str(nasty / "factory.db")) in page
    assert "<i>" not in page
    assert "a&b" not in page


# Each page rendered from hand-built data: whether it may look up the database path
# (only the home page with an unreadable count names the path), and what it shows.
RENDERS_WITHOUT_THE_DATABASE = [
    pytest.param(
        lambda v: v.render_page(v.PageData(v.UNREADABLE, v.UNREADABLE)), False,
        COUNT_UNAVAILABLE_LINE + LATEST_UNAVAILABLE_LINE,
        id="home_with_nothing_readable",
    ),
    pytest.param(
        lambda v: v.render_page(v.PageData(3, v.LatestRun("failed", "tests red"))), True,
        COUNT_3 + OUTCOME_LINE.format("failed"),
        id="home",
    ),
    pytest.param(
        lambda v: v.render_page(v.PageData(3, None, open_run(v))), True, open_run_line(),
        id="home_with_an_open_run",
    ),
    pytest.param(
        lambda v: render_runs(v, [run_summary(v, request="given by the caller")]), True,
        run_row(7, "accepted", "given by the caller"),
        id="runs",
    ),
    pytest.param(lambda v: render_runs(v, []), True, NO_RUNS_LINE, id="no_runs"),
    pytest.param(
        lambda v: render_runs(v, v.UNREADABLE), True, RUNS_UNAVAILABLE_LINE,
        id="unreadable_runs",
    ),
    pytest.param(
        lambda v: render_run(
            v, run_detail(v, request="given by the caller"),
            [step_summary(v, name="given-step")],
        ),
        True,
        run_facts(request="given by the caller")
        + STEPS_TABLE_OPEN
        + step_row(12, name="given-step"),
        id="run",
    ),
    pytest.param(
        lambda v: render_run(v, run_detail(v), v.UNREADABLE), True,
        STEPS_UNAVAILABLE_LINE,
        id="unreadable_steps",
    ),
    pytest.param(
        lambda v: render_run(v, v.UNREADABLE, v.UNREADABLE), True, RUN_UNAVAILABLE_LINE,
        id="unreadable_run",
    ),
    pytest.param(
        lambda v: render_run(v, None), True, run_not_found_line(7), id="run_not_found"
    ),
    pytest.param(
        lambda v: render_step(v, step_detail(v, asked="given by the caller")), True,
        '<div id="step-asked" class="markdown"><p>given by the caller</p>\n</div>\n',
        id="step",
    ),
]  # fmt: skip


@pytest.mark.parametrize("render, forbid_db_path, shown", RENDERS_WITHOUT_THE_DATABASE)
def test_rendering_does_not_open_the_database_or_look_up_its_path(
    viewer, home, monkeypatch, render, forbid_db_path, shown
):
    def forbidden(*args, **kwargs):
        raise AssertionError("rendering must not open the database or look up its path")

    db = html.escape(str(home / "factory.db"))
    monkeypatch.setattr(viewer.sqlite3, "connect", forbidden)
    if forbid_db_path:
        monkeypatch.setattr(viewer, "db_path", forbidden)

    assert shown.format(db=db) in render(viewer)


# ------------------ RunSummary and StepSummary: the rules that follow from what was read

# state, outcome, then what follows: ended, status, and the label the run page gives.
RUN_STATUSES = [
    ("ended", "accepted", True, "accepted", "Outcome"),
    ("ended", "rejected", True, "rejected", "Outcome"),
    ("ended", "needs-me", True, "needs-me", "Outcome"),
    ("planning", "", False, "planning", "State"),
    ("awaiting_approval", "", False, "awaiting_approval", "State"),
    ("working", "", False, "working", "State"),
    pytest.param("working", "rejected", True, "rejected", "Outcome", id="stale_state"),
    pytest.param("ended", "", False, "ended", "State", id="ended_state_and_no_outcome"),
]


@pytest.mark.parametrize("state, outcome, ended, status, label", RUN_STATUSES)
def test_run_summary_ended_and_status_are_decided_by_the_outcome_not_the_state(
    viewer, state, outcome, ended, status, label
):
    run = run_summary(viewer, state=state, outcome=outcome)
    assert run.ended is ended
    assert run.status == status


@pytest.mark.parametrize(
    "state, outcome, expected",
    [
        ("working", "", True),
        ("planning", "", True),
        ("", "", True),
        ("queued", "", False),
        ("queued", "needs-me", False),
        ("ended", "accepted", False),
    ],
    ids=["working", "planning", "no_state_read", "queued", "queued_then_abandoned",
         "ended"],
)  # fmt: skip
def test_run_summary_holds_the_line_when(viewer, state, outcome, expected):
    assert run_summary(viewer, state=state, outcome=outcome).holds_line is expected


def test_step_summary_finished_is_decided_by_passed_not_by_ended_at(viewer):
    result_without_end = step_summary(viewer, passed=False, ended_at=None)
    assert result_without_end.finished is True

    end_without_result = step_summary(viewer, passed=None, ended_at=ENDED_DT)
    assert end_without_result.finished is False


# A run (keyword arguments for ``run_detail``, None for not found) and its steps, oldest
# first, as (id, passed); "unreadable" stands for UNREADABLE. Then whether the run is
# live, and the id of the step it is on now.
STALE = {"state": "working", "outcome": "rejected"}
LIVE_CASES = [
    pytest.param(NOT_ENDED, [(12, None)], True, 12, id="newest_step_unfinished"),
    pytest.param(NOT_ENDED, [(11, None), (12, None)], True, 12, id="two_unfinished"),
    pytest.param(
        NOT_ENDED, [(11, None), (12, False)], True, None,
        id="older_unfinished_newest_failed",
    ),
    pytest.param(NOT_ENDED, [(11, True), (12, True)], True, None, id="all_finished"),
    pytest.param(NOT_ENDED, [], True, None, id="no_steps"),
    pytest.param(NOT_ENDED, "unreadable", True, None, id="unreadable_steps"),
    pytest.param({}, [(12, None)], False, None, id="ended_run_with_unfinished_step"),
    pytest.param(STALE, [(12, None)], False, None, id="working_state_with_an_outcome"),
    pytest.param("unreadable", "unreadable", False, None, id="unreadable_run"),
    pytest.param(None, [], False, None, id="run_not_found"),
]  # fmt: skip


@pytest.mark.parametrize("run, steps, live, current", LIVE_CASES)
def test_run_page_data_is_live_until_the_run_ends_and_its_current_step_is_the_newest_if_unfinished(
    viewer, run, steps, live, current
):
    if isinstance(run, dict):
        run = run_detail(viewer, **run)
    elif run == "unreadable":
        run = viewer.UNREADABLE
    if steps == "unreadable":
        steps = viewer.UNREADABLE
    else:
        steps = tuple(step_summary(viewer, n, passed=passed) for n, passed in steps)
    data = viewer.RunPageData(7, run, steps, (), ENDED_DT)
    assert data.live is live
    step = data.current_step
    assert (None if step is None else step.id) == current
    assert step is None or step is steps[-1]


# The two types with a duration. Each builder takes whether the thing is done (the
# run has an outcome, the step has a result) and its start and end times.
DURATION_OWNERS = [
    pytest.param(
        lambda viewer, done, start, end: run_summary(
            viewer, outcome="accepted" if done else "", created_at=start, ended_at=end
        ),
        id="RunSummary",
    ),
    pytest.param(
        lambda viewer, done, start, end: step_summary(
            viewer, passed=True if done else None, started_at=start, ended_at=end
        ),
        id="StepSummary",
    ),
]

# done, start, end, now, expected: all in seconds after CREATED_DT, None for absent.
DURATION_CASES = [
    pytest.param(True, 0, 187, 187 + 400 * 86400, 187, id="done_ignores_a_later_now"),
    pytest.param(True, 0, 187, -86400, 187, id="done_ignores_an_earlier_now"),
    pytest.param(False, 0, None, 7207, 7207, id="not_done_is_from_start_to_now"),
    pytest.param(False, 0, 187, 5, 5, id="not_done_ignores_a_stray_end"),
    pytest.param(True, 0.123, 187.623, 187, 187.5, id="keeps_fractions_of_a_second"),
    pytest.param(True, None, 187, 187, None, id="done_without_a_start_is_none"),
    pytest.param(True, 0, None, 187 + 86400, None, id="done_without_an_end_is_none"),
    pytest.param(True, 0, -30, 187, 0, id="done_ending_before_the_start_is_zero"),
    pytest.param(False, 0, None, -30, 0, id="not_done_with_now_before_start_is_zero"),
    pytest.param(False, None, None, 187, None, id="not_done_without_a_start_is_none"),
]


@pytest.mark.parametrize("build", DURATION_OWNERS)
@pytest.mark.parametrize("done, start, end, now, expected", DURATION_CASES)
def test_duration_when(viewer, build, done, start, end, now, expected):
    duration = build(viewer, done, at(start), at(end)).duration(at(now))
    assert duration == (None if expected is None else timedelta(seconds=expected))


# ----------------------------------------------------------------- read_runs_page_data


def test_read_runs_page_data_maps_every_field_of_an_ended_run(viewer, home):
    make_run_db(home, runs=[{"request": "Add a page at /runs", "outcome": "rejected"}])
    assert viewer.read_runs_page_data().runs == (
        viewer.RunSummary(
            7, "ended", "rejected", "Add a page at /runs", CREATED_DT, ENDED_DT
        ),
    )


def test_read_runs_page_data_gives_a_running_run_empty_outcome_and_no_ended_at(
    viewer, home
):
    make_run_db(home, runs=[{"run_id": 4, "request": "Still going", **RUNNING}])
    (run,) = viewer.read_runs_page_data().runs
    assert run == viewer.RunSummary(4, "working", "", "Still going", CREATED_DT, None)
    assert run.outcome == ""
    assert run.ended_at is None


def test_read_runs_page_data_orders_by_id_not_by_created_at(viewer, home):
    make_run_db(
        home,
        runs=[
            {"run_id": 1, "created_at": "2030-01-01T00:00:00Z", "ended_at": None},
            {"run_id": 2, "created_at": "2020-01-01T00:00:00Z", "ended_at": None},
        ],
    )
    assert [run.id for run in viewer.read_runs_page_data().runs] == [2, 1]


def test_read_runs_page_data_gives_empty_strings_and_none_for_null_columns(
    viewer, home
):
    # A looser table than the documented one: every column the page reads is NULL.
    path = make_db(home, with_runs_table=False)
    execute_sql(
        path,
        "CREATE TABLE runs (id INTEGER PRIMARY KEY, state TEXT, outcome TEXT, "
        "request TEXT, created_at TEXT, ended_at TEXT)",
    )
    execute_sql(path, "INSERT INTO runs DEFAULT VALUES")
    assert viewer.read_runs_page_data().runs == (
        viewer.RunSummary(1, "", "", "", None, None),
    )


# Stored values that are not one of the two forms the factory writes.
MALFORMED_TIMES = [
    "yesterday", "", "2026-11-18 21:04:05", "2026-11-18T21:04:05",
    "2026-11-18T21:04:05+00:00", "2026-13-45T99:99:99Z", "2026-11-18", "1763500000",
    b"\x00\x01binary", "2026-11-18T21:04:05.Z", "2026-11-18T21:04:05.1234567Z",
    "2026-11-18T21:04:05.123", "2026-11-18T21:04:05,123Z",
]  # fmt: skip


@pytest.mark.parametrize("stored", MALFORMED_TIMES)
def test_read_runs_page_data_created_at_is_none_when_stored_as(viewer, home, stored):
    make_run_db(home, runs=[{"request": "Odd time", "created_at": stored}])
    data = viewer.read_runs_page_data()
    assert data.runs == (
        viewer.RunSummary(7, "ended", "accepted", "Odd time", None, ENDED_DT),
    )


def test_read_runs_page_data_keeps_other_runs_when_one_has_a_malformed_time(
    viewer, home
):
    make_run_db(home, runs=[{"run_id": 1}, {"run_id": 2, "created_at": "garbage"}])
    runs = viewer.read_runs_page_data().runs
    assert [run.id for run in runs] == [2, 1]
    assert [run.created_at for run in runs] == [None, CREATED_DT]


# The second form the factory stores: the same time with a fraction of a second.
@pytest.mark.parametrize(
    "stored, microsecond",
    [
        ("2026-11-18T21:04:05.250Z", 250000),
        ("2026-11-18T21:04:05.123Z", 123000),
        ("2026-11-18T21:04:05.000Z", 0),
    ],
)
def test_read_runs_page_data_parses_created_at_keeping_the_fraction_of(
    viewer, home, stored, microsecond
):
    make_run_db(home, runs=[{"request": "Fraction", "created_at": stored}])
    (run,) = viewer.read_runs_page_data().runs
    assert run.created_at == CREATED_DT.replace(microsecond=microsecond)
    assert run.created_at.utcoffset() == timedelta(0)
    assert run.ended_at == ENDED_DT


def test_read_runs_page_data_gives_an_empty_tuple_for_an_empty_runs_table(viewer, home):
    make_run_db(home)
    runs = viewer.read_runs_page_data().runs
    assert runs == ()
    assert type(runs) is tuple
    assert runs is not viewer.UNREADABLE


@pytest.mark.parametrize("break_database", UNREADABLE_ROWS_DATABASES)
def test_read_runs_page_data_runs_is_unreadable_when(viewer, home, break_database):
    break_database(home)
    data = viewer.read_runs_page_data()
    assert isinstance(data, viewer.RunsPageData)
    assert data.runs is viewer.UNREADABLE
    assert data.runs != ()


# -------------------------------------------------------------------- render_runs_page


@pytest.mark.parametrize(
    "runs, body",
    [
        pytest.param(
            lambda viewer: [run_summary(viewer)],
            RUNS_TABLE_OPEN + run_row(7, "accepted", RUN_REQUEST) + TABLE_CLOSE,
            id="one_run",
        ),
        pytest.param(lambda viewer: [], NO_RUNS_LINE, id="no_runs"),
        pytest.param(lambda v: v.UNREADABLE, RUNS_UNAVAILABLE_LINE, id="unreadable_runs"),
    ],
)
def test_render_runs_page_is_exactly_the_planned_document_for(viewer, runs, body):
    page = render_runs(viewer, runs(viewer))
    assert page == document("Runs - tomfactory viewer", "Runs", body)


NASTY_STATE = '<i>"working"</i>'

# Keyword arguments for ``run_summary``, and the arguments of the ``run_row`` shown
# when the page is read 3m 7s after the run was created. The status of a run that has
# not ended is marked, so it stands out.
RUN_ROWS = [
    pytest.param({}, (7, "accepted", RUN_REQUEST), id="an_ended_run"),
    pytest.param(
        NOT_ENDED, (7, "<mark>working</mark>", RUN_REQUEST, CREATED_TEXT, "3m 7s so far"),
        id="a_running_run_says_so_far",
    ),
    pytest.param(
        {"created_at": None}, (7, "accepted", RUN_REQUEST, "unknown", "unknown"),
        id="no_created_at_gives_unknown_created_and_duration",
    ),
    pytest.param(
        {"ended_at": None}, (7, "accepted", RUN_REQUEST, CREATED_TEXT, "unknown"),
        id="an_ended_run_without_ended_at_has_unknown_duration",
    ),
    pytest.param(
        {**NOT_ENDED, "created_at": None},
        (7, "<mark>working</mark>", RUN_REQUEST, "unknown", "unknown"),
        id="an_unknown_running_duration_does_not_say_so_far",
    ),
    pytest.param(
        {**NOT_ENDED, "state": NASTY_STATE},
        (7, f"<mark>{html.escape(NASTY_STATE)}</mark>", RUN_REQUEST, CREATED_TEXT)
        + ("3m 7s so far",),
        id="markup_in_the_state_is_escaped",
    ),
    pytest.param(
        {**NOT_ENDED, "state": "queued"},
        (7, "queued", RUN_REQUEST, CREATED_TEXT, "3m 7s so far"),
        id="a_queued_run_is_not_marked",
    ),
]  # fmt: skip


@pytest.mark.parametrize("run, row", RUN_ROWS)
def test_render_runs_page_shows_the_exact_row_of(viewer, run, row):
    assert run_row(*row) in render_runs(viewer, [run_summary(viewer, **run)])


def test_render_runs_page_marks_only_the_run_that_holds_the_line(viewer):
    queued = run_summary(viewer, 9, **{**NOT_ENDED, "state": "queued"})
    runs = [queued, run_summary(viewer, 8, **NOT_ENDED), run_summary(viewer, 6)]
    page = render_runs(viewer, runs)
    assert page.count("<mark>") == 1
    assert run_row(8, "<mark>working</mark>", RUN_REQUEST, duration="3m 7s so far") in page
    assert run_row(9, "queued", RUN_REQUEST, duration="3m 7s so far") in page
    assert run_row(6, "accepted", RUN_REQUEST) in page


def test_render_runs_page_keeps_rows_in_the_order_given(viewer):
    page = render_runs(viewer, [run_summary(viewer, run_id=n) for n in (3, 9, 1)])
    assert re.findall(r'<tr id="run-(\d+)">', page) == ["3", "9", "1"]


PUNCTUATED = "Fix it, now: one-two (three) four. five! six? seven; eight"

# A stored request, and the request cell shown for it: the first ten words, escaped.
REQUESTS = [
    pytest.param(TEN_WORDS, TEN_WORDS, id="ten_words_in_full"),
    pytest.param(TEN_WORDS + " eleven", TEN_WORDS + "…", id="eleven_words_cut_to_ten"),
    pytest.param(TEN_WORDS[:-4], TEN_WORDS[:-4], id="nine_words_in_full"),
    pytest.param("Fix", "Fix", id="one_word_in_full"),
    pytest.param(" \n\t  \n", "", id="whitespace_only_gives_an_empty_cell"),
    pytest.param(
        "Add a page\n\nat /runs\tlisting\r\nevery   run",
        "Add a page at /runs listing every run",
        id="newlines_and_tabs_collapse_to_spaces",
    ),
    pytest.param(TEN_WORDS + "   \n\n", TEN_WORDS, id="trailing_whitespace_no_ellipsis"),
    pytest.param(
        "<b>one</b> two three four five six seven eight nine & eleven",
        "&lt;b&gt;one&lt;/b&gt; two three four five six seven eight nine &amp;…",
        id="markup_is_cut_then_escaped",
    ),
    pytest.param(PUNCTUATED, PUNCTUATED, id="ten_words_with_punctuation_in_full"),
    pytest.param("a - b c d e f g h i j", "a - b c d e f g h i…", id="a_lone_dash_is_a_word"),
    pytest.param("café ✓ naïve 日本語 über", "café ✓ naïve 日本語 über", id="non_ascii_in_full"),
    pytest.param("α β γ δ ε ζ η θ ι κ λ", "α β γ δ ε ζ η θ ι κ…", id="non_ascii_cut_to_ten"),
]


@pytest.mark.parametrize("request_text, shown", REQUESTS)
def test_render_runs_page_shows_the_first_ten_words_of_a_request(
    viewer, request_text, shown
):
    page = render_runs(viewer, [run_summary(viewer, request=request_text)])
    assert run_row(7, "accepted", shown) in page


# How long an ended run lasted, in seconds, and the duration shown: whole seconds,
# with no unit above the largest that is not zero.
DURATIONS = [
    (0, "0s"), (1, "1s"), (42, "42s"), (59, "59s"), (60, "1m 0s"), (187, "3m 7s"),
    (187.4, "3m 7s"), (3599, "59m 59s"), (3600, "1h 0m 0s"), (7207, "2h 0m 7s"),
    (86399, "23h 59m 59s"), (86400, "1d 0h 0m 0s"), (86400 + 187, "1d 0h 3m 7s"),
    (40 * 86400 + 3661, "40d 1h 1m 1s"),
]  # fmt: skip


@pytest.mark.parametrize("seconds, text", DURATIONS)
def test_render_runs_page_formats_the_duration_of_an_ended_run_lasting(
    viewer, seconds, text
):
    page = render_runs(viewer, [run_summary(viewer, ended_at=at(seconds))])
    assert run_row(7, "accepted", RUN_REQUEST, duration=text) in page


# ------------------------------------------------------------------ read_run_page_data


def test_read_run_page_data_maps_every_field_of_a_run_and_its_steps(viewer, home):
    both = checks_json(("guard", True), ("tests", False))
    make_run_db(
        home,
        runs=[{}],
        steps=[
            {"step_id": 11, "name": "red", "persona": "test-writer", "attempt": 1}
            | {"passed": 1, "checks": checks_json(("guard", True))},
            {"step_id": 12, "name": "test", "persona": "tester", "attempt": 2}
            | {"passed": 0, "checks": both},
        ],
    )
    data = viewer.read_run_page_data(7)
    assert data.run_id == 7
    assert data.run == viewer.RunDetail(
        viewer.RunSummary(7, "ended", "accepted", RUN_REQUEST, CREATED_DT, ENDED_DT),
        RUN_TARGET,
        RUN_BRANCH,
        RUN_REASON,
        3,
    )
    assert data.steps == (passed_step(viewer), failed_step(viewer))


def test_read_run_page_data_returns_the_run_with_the_id_asked_for(viewer, home):
    make_run_db(
        home,
        runs=[
            {"run_id": 6, "request": "the one before"},
            {"run_id": 7, "request": "the one asked for"},
            {"run_id": 8, "request": "the one after"},
        ],
    )
    data = viewer.read_run_page_data(7)
    assert data.run.summary.id == 7
    assert data.run.summary.request == "the one asked for"
    assert viewer.read_run_page_data(8).run.summary.request == "the one after"
    assert viewer.read_run_page_data(6).run.summary.request == "the one before"


def test_read_run_page_data_gives_empty_strings_for_null_branch_reason_and_persona(
    viewer, home
):
    run = {"branch": None, "reason": None}
    make_run_db(home, runs=[run], steps=[{"step_id": 12, "persona": None}])
    data = viewer.read_run_page_data(7)
    assert data.run == run_detail(viewer, branch="", reason="")
    assert data.steps == (step_summary(viewer, persona=""),)


def test_read_run_page_data_works_when_home_path_contains_a_space(
    viewer, tmp_path, monkeypatch
):
    spaced = tmp_path / "factory home"
    make_run_db(spaced, runs=[{}], steps=[{}])
    monkeypatch.setenv("TOMFACTORY_HOME", str(spaced))
    data = viewer.read_run_page_data(7)
    assert data.run == run_detail(viewer)
    assert len(data.steps) == 1


def test_read_run_page_data_orders_steps_by_id_not_by_insertion_order(viewer, home):
    make_run_db(home, runs=[{}], steps=[{"step_id": n} for n in (30, 4, 200, 12)])
    steps = viewer.read_run_page_data(7).steps
    assert [step.id for step in steps] == [4, 12, 30, 200]


def test_read_run_page_data_returns_only_the_steps_of_the_run_asked_for(viewer, home):
    make_run_db(
        home,
        runs=[{"run_id": 6}, {"run_id": 7}, {"run_id": 8}],
        steps=[
            {"run_id": 6, "name": "of six"},
            {"run_id": 7, "name": "first of seven"},
            {"run_id": 8, "name": "of eight"},
            {"run_id": 7, "name": "second of seven"},
            {"run_id": 6, "name": "also of six"},
        ],
    )
    steps = viewer.read_run_page_data(7).steps
    assert [step.name for step in steps] == ["first of seven", "second of seven"]
    assert [step.id for step in steps] == [2, 4]
    assert [step.name for step in viewer.read_run_page_data(8).steps] == ["of eight"]


def test_read_run_page_data_gives_a_step_not_yet_finished_no_ended_at_and_no_checks(
    viewer, home
):
    make_run_db(home, runs=[{}], steps=[{"step_id": 12, **UNFINISHED}])
    (step,) = viewer.read_run_page_data(7).steps
    assert step == viewer.StepSummary(
        12, "test", "tester", 1, CREATED_DT, None, None, ()
    )
    assert step.ended_at is None
    assert step.checks == ()
    assert step.checks is not viewer.UNREADABLE


@pytest.mark.parametrize("stored, passed", [(1, True), (0, False), (None, None)])
def test_read_run_page_data_passed_is_true_false_or_none_for_a_stored(
    viewer, home, stored, passed
):
    make_run_db(home, runs=[{}], steps=[{"passed": stored}])
    (step,) = viewer.read_run_page_data(7).steps
    assert step.passed is passed


ORDERED_CHECKS = [("zeta", True), ("alpha", False), ("mid", True), ("alpha", True)]


@pytest.mark.parametrize(
    "stored, pairs",
    [
        pytest.param("[]", [], id="an_empty_json_list_gives_an_empty_tuple"),
        pytest.param(checks_json(*ORDERED_CHECKS), ORDERED_CHECKS, id="the_stored_order"),
    ],
)
def test_read_run_page_data_checks_are_read_as(viewer, home, stored, pairs):
    make_run_db(home, runs=[{}], steps=[{"checks": stored}])
    (step,) = viewer.read_run_page_data(7).steps
    assert step.checks == tuple(viewer.Check(*pair) for pair in pairs)
    assert step.checks is not viewer.UNREADABLE


# Stored values that are not a JSON list of objects, each with a text name and a true
# or false passed.
BAD_CHECKS = [
    "not json at all", "", '[{"name": "guard", "passed": true}',
    '{"name": "guard", "passed": true}', '"guard"', "42", "null", "true", '["guard"]',
    "[[]]", "[null]", '[{"passed": true}]', '[{"name": "guard"}]', "[{}]",
    '[{"name": 5, "passed": true}]', '[{"name": null, "passed": true}]',
    '[{"name": "guard", "passed": 1}]', '[{"name": "guard", "passed": "true"}]',
    '[{"name": "guard", "passed": null}]',
    '[{"name": "guard", "passed": true}, {"name": "tests"}]', b"\x00\x01binary",
]  # fmt: skip


@pytest.mark.parametrize("stored", BAD_CHECKS)
def test_read_run_page_data_checks_are_unreadable_when_stored_as(viewer, home, stored):
    make_run_db(home, runs=[{}], steps=[{"step_id": 12, "checks": stored}])
    data = viewer.read_run_page_data(7)
    (step,) = data.steps
    assert step.checks is viewer.UNREADABLE
    assert step == step_summary(viewer, checks=viewer.UNREADABLE)
    assert data.run == run_detail(viewer)


def test_read_run_page_data_keeps_the_other_steps_when_one_has_unreadable_checks(
    viewer, home
):
    make_run_db(
        home,
        runs=[{}],
        steps=[
            {"step_id": 1, "checks": checks_json(("guard", True))},
            {"step_id": 2, "checks": "not json", "passed": 0},
            {"step_id": 3, "checks": checks_json(("tests", False)), "passed": 0},
            {"step_id": 4, **UNFINISHED},
        ],
    )
    data = viewer.read_run_page_data(7)
    assert data.steps is not viewer.UNREADABLE
    assert [step.id for step in data.steps] == [1, 2, 3, 4]
    assert [step.checks for step in data.steps] == [
        (viewer.Check("guard", True),),
        viewer.UNREADABLE,
        (viewer.Check("tests", False),),
        (),
    ]
    assert data.steps[1].passed is False


def test_read_run_page_data_runs_no_statement_on_steps_for_an_unknown_id(
    viewer, home, monkeypatch
):
    steps = [{"run_id": 7}, {"run_id": 99}]
    make_run_db(home, runs=[{"run_id": 7}], steps=steps, events=[{"run_id": 99}])
    _, proxies = wrap_connections(viewer, monkeypatch)

    data = viewer.read_run_page_data(99)

    assert data.run is None
    assert data.steps == ()
    assert data.events == ()
    assert len(proxies) == 1
    assert any("runs" in sql.lower() for sql in proxies[0].statements)
    assert not any("steps" in sql.lower() for sql in proxies[0].statements)
    assert not any("events" in sql.lower() for sql in proxies[0].statements)
    assert proxies[0].close_calls == 1


def test_read_run_page_data_steps_are_empty_not_unreadable_for_an_unknown_id_without_a_steps_table(
    viewer, home
):
    make_run_db(home, runs=[{}], steps_table=False)
    data = viewer.read_run_page_data(99)
    assert data.run is None
    assert data.steps == ()
    assert data.steps is not viewer.UNREADABLE


@pytest.mark.parametrize("break_database", UNREADABLE_ROWS_DATABASES)
def test_read_run_page_data_run_and_steps_are_unreadable_when(
    viewer, home, break_database
):
    break_database(home)
    data = viewer.read_run_page_data(7)
    assert isinstance(data, viewer.RunPageData)
    assert data.run is viewer.UNREADABLE
    assert data.steps is viewer.UNREADABLE
    assert data.run_id == 7


def test_read_run_page_data_keeps_the_run_and_marks_steps_unreadable_without_a_steps_table(
    viewer, home
):
    make_run_db(home, runs=[{}], steps_table=False)
    data = viewer.read_run_page_data(7)
    assert data.run == run_detail(viewer)
    assert data.steps is viewer.UNREADABLE
    assert data.steps != ()


# The events inserted (run 7 has step 1, run 8 has step 2), and the ids of the events
# read for run 7, in the order read.
RUN_EVENTS = [
    pytest.param([], [], id="none_when_the_run_has_none"),
    pytest.param(
        [{"event_id": 5, "at": ENDED}, {"event_id": 9}, {"event_id": 2, "at": "2030-01-01T00:00:00.000Z"}],
        [9, 5, 2],
        id="the_highest_id_first_whatever_at_says",
    ),
    pytest.param(
        [{"event_id": 1}, {"event_id": 2, "run_id": 8, "step_id": 2}, {"event_id": 3}],
        [3, 1],
        id="not_those_of_another_run",
    ),
    pytest.param(
        [{"event_id": 1}, {"event_id": 2, "step_id": None, "kind": "run_state"}],
        [2, 1],
        id="those_with_no_step",
    ),
    pytest.param(
        [{"event_id": n} for n in range(1, 21)], list(range(20, 0, -1)), id="all_of_20"
    ),
    pytest.param(
        [{"event_id": n} for n in range(1, 26)], list(range(25, 5, -1)),
        id="only_the_20_highest_of_25",
    ),
]  # fmt: skip


@pytest.mark.parametrize("inserted, ids", RUN_EVENTS)
def test_read_run_page_data_events_are(viewer, home, inserted, ids):
    both = [{}, {"run_id": 8}]
    make_run_db(home, runs=both, steps=both, events=inserted)
    events = viewer.read_run_page_data(7).events
    assert type(events) is tuple
    assert [event.id for event in events] == ids


def test_read_run_page_data_maps_every_field_of_an_event_of_a_kind_it_does_not_know(
    viewer, home
):
    event = {"event_id": 4, "at": "2026-11-18T21:04:05.250Z", "kind": "brand_new"}
    make_run_db(home, runs=[{}], steps=[{}], events=[event | {"summary": "<b>café</b>"}])
    stored_at = CREATED_DT.replace(microsecond=250000)
    assert viewer.read_run_page_data(7).events == (
        viewer.Event(4, stored_at, "brand_new", "<b>café</b>"),
    )


@pytest.mark.parametrize("missing", ["events", "steps"])
def test_read_run_page_data_keeps_the_run_and_the_other_rows_without_the_table(
    viewer, home, missing
):
    path = make_run_db(home, runs=[{}], steps=[{}], events=[{}])
    execute_sql(path, f"DROP TABLE {missing};")
    read = {
        "steps": (step_summary(viewer, step_id=1),),
        "events": (viewer.Event(1, CREATED_DT, "check", "ran"),),
    }
    read[missing] = viewer.UNREADABLE
    data = viewer.read_run_page_data(7)
    assert facts(data) == [run_detail(viewer), read["steps"], read["events"]]


def test_read_run_page_data_run_and_steps_come_from_the_same_moment(
    viewer, home, monkeypatch
):
    path = home / "factory.db"
    insert = (
        "INSERT INTO steps (run_id, name, kind, attempt, asked, started_at) "
        f"VALUES (7, 'build', 'agent', 1, 'do the work', '{CREATED}')"
    )

    def seed(path):
        insert_detail_run(path)
        insert_step(path, name="plan")

    def reads_the_run(sql):
        return "runs" in sql and "steps" not in sql

    with write_mid_read(
        viewer, monkeypatch, path, RUNS_DDL + STEPS_DDL, reads_the_run, insert, seed
    ) as (inserted, proxies):
        data = viewer.read_run_page_data(7)

        assert inserted == ["attempted", "committed"], (
            "the second step must be written between the run read and the steps read"
        )
        assert len(proxies) == 1
        assert data.run == run_detail(viewer)
        assert [step.name for step in data.steps] == ["plan"]

        # The second step really was committed: the next read shows it.
        steps = viewer.read_run_page_data(7).steps
        assert [step.name for step in steps] == ["plan", "build"]


# --------------------------------------------------------------------- render_run_page

# How the page is rendered, its heading (which also starts its title), and its body.
RUN_DOCUMENTS = [
    pytest.param(
        lambda v: render_run(v, run_detail(v), [passed_step(v), failed_step(v)]), "Run 7",
        run_facts() + STEPS_TABLE_OPEN + PASSED_STEP_ROW + FAILED_STEP_ROW + TABLE_CLOSE
        + NO_ACTIVITY,
        id="a_run_with_steps",
    ),
    pytest.param(
        lambda v: render_run(v, run_detail(v), []), "Run 7",
        run_facts() + NO_STEPS_LINE + NO_ACTIVITY,
        id="a_run_with_no_steps",
    ),
    pytest.param(
        lambda v: render_run(v, run_detail(v), v.UNREADABLE), "Run 7",
        run_facts() + STEPS_UNAVAILABLE_LINE + NO_ACTIVITY,
        id="unreadable_steps",
    ),
    pytest.param(
        lambda v: render_run(v, run_detail(v), [passed_step(v)], events=full_step(v)[1]),
        "Run 7",
        run_facts() + STEPS_TABLE_OPEN + PASSED_STEP_ROW + TABLE_CLOSE
        + ACTIVITY_HEADING + FULL_BLOCKS["events"],
        id="a_run_with_events_after_its_steps",
    ),
    pytest.param(
        lambda v: render_run(v, run_detail(v), [], events=v.UNREADABLE), "Run 7",
        run_facts() + NO_STEPS_LINE + ACTIVITY_HEADING + EVENTS_UNAVAILABLE_LINE,
        id="unreadable_events",
    ),
    pytest.param(
        lambda v: render_run(v, v.UNREADABLE, v.UNREADABLE, events=v.UNREADABLE), "Run 7",
        RUN_UNAVAILABLE_LINE,
        id="an_unreadable_run",
    ),
    pytest.param(
        lambda v: render_run(v, None, (), run_id=99), "Run not found",
        run_not_found_line(99),
        id="a_run_not_found",
    ),
]  # fmt: skip


@pytest.mark.parametrize("render, heading, body", RUN_DOCUMENTS)
def test_render_run_page_is_exactly_the_planned_document_for(
    viewer, render, heading, body
):
    assert render(viewer) == document(f"{heading} - tomfactory viewer", heading, body)


@pytest.mark.parametrize("state, outcome, ended, status, label", RUN_STATUSES)
def test_render_run_page_labels_the_status_and_gives_the_reason_by_the_outcome(
    viewer, state, outcome, ended, status, label
):
    page = render_run(viewer, run_detail(viewer, state=state, outcome=outcome))
    reason = RUN_REASON if ended else None
    # Only a run without an outcome refreshes and says which step it is on.
    assert page == document(
        "Run 7 - tomfactory viewer",
        "Run 7",
        run_facts(label=label, status=status, reason=reason)
        + ("" if ended else NO_CURRENT_STEP_LINE)
        + NO_STEPS_LINE
        + NO_ACTIVITY,
        refresh=None if ended else 5,
    )


LIVE_FACTS = run_facts(label="State", status="working", reason=None)
SO_FAR = {"duration": "3m 7s so far", "result": "not finished", "ended": ""}

# The steps of a run that has not ended, read 3m 7s after each step started, and the
# lines that follow the facts of the run.
LIVE_RUN_DOCUMENTS = [
    pytest.param(
        lambda v: [passed_step(v), step_summary(v, **UNFINISHED)],
        current_step_line()
        + STEPS_TABLE_OPEN + PASSED_STEP_ROW + step_row(12, **SO_FAR) + TABLE_CLOSE,
        id="an_unfinished_newest_step_linked_with_its_time_so_far",
    ),
    pytest.param(
        lambda v: [step_summary(v, **UNFINISHED, started_at=None)],
        current_step_line(duration="unknown")
        + STEPS_TABLE_OPEN
        + step_row(
            12, duration="unknown", result="not finished", started="unknown", ended=""
        )
        + TABLE_CLOSE,
        id="an_unfinished_step_with_no_start_time_running_for_unknown",
    ),
    pytest.param(
        lambda v: [step_summary(v, name=NASTY_NAME, **UNFINISHED)],
        current_step_line(html.escape(NASTY_NAME))
        + STEPS_TABLE_OPEN + step_row(12, name=html.escape(NASTY_NAME), **SO_FAR)
        + TABLE_CLOSE,
        id="markup_in_the_step_name_escaped",
    ),
    pytest.param(
        lambda v: [step_summary(v, 11, **UNFINISHED), failed_step(v)],
        NO_CURRENT_STEP_LINE
        + STEPS_TABLE_OPEN + step_row(11, **SO_FAR) + FAILED_STEP_ROW + TABLE_CLOSE,
        id="a_finished_newest_step_so_no_step_is_running",
    ),
    pytest.param(
        lambda v: v.UNREADABLE, NO_CURRENT_STEP_LINE + STEPS_UNAVAILABLE_LINE,
        id="unreadable_steps_so_no_step_is_named",
    ),
]  # fmt: skip


@pytest.mark.parametrize("steps, lines", LIVE_RUN_DOCUMENTS)
def test_render_run_page_of_a_run_not_ended_refreshes_every_5_seconds_and_shows(
    viewer, steps, lines
):
    page = render_run(viewer, run_detail(viewer, **NOT_ENDED), steps(viewer))
    assert page == document(
        "Run 7 - tomfactory viewer", "Run 7", LIVE_FACTS + lines + NO_ACTIVITY, refresh=5
    )


def test_render_run_page_of_a_run_not_ended_refreshes_and_shows_its_events(viewer):
    page = render_run(viewer, run_detail(viewer, **NOT_ENDED), events=full_step(viewer)[1])
    body = LIVE_FACTS + NO_CURRENT_STEP_LINE + NO_STEPS_LINE + ACTIVITY_HEADING
    assert page == document(
        "Run 7 - tomfactory viewer", "Run 7", body + FULL_BLOCKS["events"], refresh=5
    )


@pytest.mark.parametrize(
    "run, shown",
    [
        pytest.param({"reason": ""}, {"reason": None}, id="no_line_for_an_empty_reason"),
        pytest.param({"branch": ""}, {"branch": "none"}, id="none_for_an_empty_branch"),
        pytest.param(
            {"request": LONG_REQUEST}, {"request": LONG_REQUEST},
            id="a_long_request_in_full_without_an_ellipsis",
        ),
    ],
)  # fmt: skip
def test_render_run_page_shows_the_facts_of_a_run_with(viewer, run, shown):
    assert run_facts(**shown) in render_run(viewer, run_detail(viewer, **run))


# A step, and its exact row when the page is read 3m 7s after the step started.
STEP_ROWS = [
    pytest.param(passed_step, PASSED_STEP_ROW, id="a_passed_step"),
    pytest.param(failed_step, FAILED_STEP_ROW, id="a_failed_step"),
    pytest.param(
        lambda viewer: step_summary(viewer, **UNFINISHED),
        step_row(12, **SO_FAR),
        id="a_step_not_yet_finished_shows_its_start_no_end_and_says_so_far",
    ),
    pytest.param(
        lambda viewer: step_summary(viewer, passed=False, ended_at=None),
        step_row(12, duration="unknown", result="failed", ended="unknown"),
        id="a_finished_step_without_ended_at_has_unknown_end_and_duration",
    ),
    pytest.param(
        lambda viewer: step_summary(viewer, **UNFINISHED, started_at=None),
        step_row(
            12, duration="unknown", result="not finished", started="unknown", ended=""
        ),
        id="an_unfinished_step_without_started_at_has_unknown_start_and_no_end",
    ),
    pytest.param(
        lambda viewer: step_summary(viewer, started_at=None),
        step_row(12, duration="unknown", started="unknown"),
        id="a_finished_step_without_started_at_still_shows_its_end",
    ),
    pytest.param(
        lambda viewer: step_summary(viewer, checks=viewer.UNREADABLE),
        step_row(12, checks="unreadable"),
        id="unreadable_checks",
    ),
]


@pytest.mark.parametrize("step, row", STEP_ROWS)
def test_render_run_page_shows_the_exact_row_of(viewer, step, row):
    assert row in render_run(viewer, run_detail(viewer), [step(viewer)])


def test_render_run_page_shows_other_steps_checks_beside_unreadable_ones(viewer):
    steps = [
        step_summary(viewer, step_id=1, checks=(viewer.Check("guard", True),)),
        step_summary(viewer, step_id=2, checks=viewer.UNREADABLE),
        step_summary(viewer, step_id=3, checks=()),
    ]
    page = render_run(viewer, run_detail(viewer), steps)
    assert step_row(1, checks='<span class="check">guard</span>') in page
    assert step_row(2, checks="unreadable") in page
    assert step_row(3, checks="") in page
    assert "steps-unavailable" not in page


def test_render_run_page_keeps_step_rows_in_the_order_given(viewer):
    steps = [step_summary(viewer, step_id=n) for n in (30, 4, 12)]
    page = render_run(viewer, run_detail(viewer), steps)
    assert re.findall(r'<tr id="step-(\d+)">', page) == ["30", "4", "12"]


def test_render_run_page_shows_every_event_given_in_the_order_given(viewer):
    # The reader orders and limits the events; the page neither sorts nor cuts them.
    ids = [3, 30, 1] + list(range(40, 62))
    events = tuple(viewer.Event(n, CREATED_DT, "check", "ran") for n in ids)
    page = render_run(viewer, run_detail(viewer), events=events)
    assert [int(n) for n in re.findall(r'<tr id="event-(\d+)">', page)] == ids


def test_render_run_page_escapes_every_stored_text_at_once(viewer):
    nasty = "<u>&\"'"
    run = run_detail(
        viewer, request=nasty, target=nasty, branch=nasty, outcome=nasty, reason=nasty
    )
    checks = (viewer.Check(nasty, True), viewer.Check(nasty, False))
    step = step_summary(viewer, name=nasty, persona=nasty, passed=False, checks=checks)
    events = (viewer.Event(1, CREATED_DT, nasty, nasty),)
    page = render_run(viewer, run, [step], events=events)
    assert "<u>" not in page
    assert nasty not in page
    assert page.count(html.escape(nasty)) == 12  # the outcome twice: hook and word


# ----------------------------------------------------------------- read_step_page_data


def test_read_step_page_data_maps_every_field_of_a_step_and_its_events_in_id_order(
    viewer, home
):
    failed = {"name": "tests", "passed": False, "note": "1 failed", "timed_out": False}
    produced = {"summary": "done", "files": ["a.py"]}
    step = {"step_id": 12, "attempt": 2, "passed": 0, "checks": json.dumps([failed])}
    step |= {"asked": "write the tests", "produced": json.dumps(produced)}
    events = [
        {"event_id": 30, "step_id": 12, "kind": "step_end", "summary": "finished"},
        {"event_id": 4, "step_id": 12, "at": ENDED, "kind": "step_start"},
        {"event_id": 5, "step_id": 13, "summary": "of another step"},
        {"event_id": 6, "step_id": None, "summary": "of the run alone"},
    ]
    make_run_db(home, runs=[{}], steps=[step, {"step_id": 13}], events=events)
    data = viewer.read_step_page_data(7, 12)
    checks = (viewer.Check("tests", False, "1 failed"),)
    detail = step_detail(
        viewer, "write the tests", produced, attempt=2, passed=False, checks=checks
    )
    began = viewer.Event(4, ENDED_DT, "step_start", "ran")
    ended = viewer.Event(30, CREATED_DT, "step_end", "finished")
    assert data == viewer.StepPageData(7, 12, detail, (began, ended), data.read_at)


# Keyword arguments for ``make_run_db``: step 1 is of run 7 and step 2 of run 8, each
# with an event. Then the steps that are not there, as (run id, step id).
BOTH = [{}, {"run_id": 8}]
TWO_RUNS = {"runs": BOTH, "steps": BOTH, "events": [{}, {"run_id": 8, "step_id": 2}]}
MISSING_STEPS = [(7, 99), (7, 2), (99, 1)]
MISSING_STEP_IDS = ["an_unknown_step", "a_step_of_another_run", "an_unknown_run"]


@pytest.mark.parametrize("run_id, step_id", MISSING_STEPS, ids=MISSING_STEP_IDS)
def test_read_step_page_data_gives_no_step_and_runs_no_statement_on_events_for(
    viewer, home, monkeypatch, run_id, step_id
):
    make_run_db(home, **TWO_RUNS)
    _, proxies = wrap_connections(viewer, monkeypatch)

    data = viewer.read_step_page_data(run_id, step_id)

    assert data[:4] == (run_id, step_id, None, ())
    assert any("steps" in sql.lower() for sql in proxies[0].statements)
    assert not any("events" in sql.lower() for sql in proxies[0].statements)


# A stored ``steps.produced``, and what is read from it: ``None`` stands for UNREADABLE.
PRODUCED = [
    pytest.param(None, {}, id="null_gives_an_empty_object"),
    pytest.param('{"b": 1, "a": "x"}', {"b": 1, "a": "x"}, id="an_object_in_key_order"),
    pytest.param("not json", None, id="not_json"),
    pytest.param('["a"]', None, id="a_list"),
    pytest.param("42", None, id="a_number"),
    pytest.param(b"\x00\x01binary", None, id="a_blob"),
]


@pytest.mark.parametrize("stored, expected", PRODUCED)
def test_read_step_page_data_produced_is_read_from(viewer, home, stored, expected):
    make_run_db(home, runs=[{}], steps=[{"produced": stored}])
    step = viewer.read_step_page_data(7, 1).step
    expected = viewer.UNREADABLE if expected is None else expected
    assert step.produced == expected
    assert expected is viewer.UNREADABLE or list(step.produced) == list(expected)
    assert step.summary == step_summary(viewer, step_id=1)


@pytest.mark.parametrize(
    "check, note",
    [({"note": "1 failed\n<b>"}, "1 failed\n<b>"), ({}, ""), ({"note": None}, "")]
    + [({"note": 5}, "")],
    ids=["text_is_kept", "missing_is_empty", "null_is_empty", "a_number_is_empty"],
)
def test_read_step_page_data_note_of_a_check_when(viewer, home, check, note):
    stored = json.dumps([{"name": "guard", "passed": False, **check}])
    make_run_db(home, runs=[{}], steps=[{"checks": stored}])
    checks = viewer.read_step_page_data(7, 1).step.summary.checks
    assert checks == (viewer.Check("guard", False, note),)


# -------------------------------------------------------------------- render_step_page

# How the page is rendered, its heading (which also starts its title), and its body.
STEP_DOCUMENTS = [
    pytest.param(
        lambda v: render_step(v, *full_step(v)), "Step 12 of run 7",
        step_body(attempt=2, result="failed", asked="write it", **FULL_BLOCKS),
        id="a_full_step",
    ),
    pytest.param(
        lambda v: render_step(v, step_detail(v, persona="", **UNFINISHED)),
        "Step 12 of run 7",
        step_body(persona="none", result="not finished", duration="3m 7s so far"),
        id="an_unfinished_step_with_no_persona_and_every_block_empty",
    ),
    pytest.param(
        lambda v: render_step(
            v, step_detail(v, produced=v.UNREADABLE, checks=v.UNREADABLE), v.UNREADABLE
        ),
        "Step 12 of run 7",
        step_body(
            produced=UNAVAILABLE_LINE.format("produced", "Produced", "what the step produced"),
            checks=UNAVAILABLE_LINE.format("checks", "Checks", "the checks of this step"),
            events=UNAVAILABLE_LINE.format("events", "Events", "the events table"),
        ),
        id="every_block_unreadable",
    ),
    pytest.param(
        lambda v: render_step(v, v.UNREADABLE, v.UNREADABLE), "Step 12 of run 7",
        UNAVAILABLE_LINE.format("step", "Step", "the steps table"),
        id="an_unreadable_step",
    ),
    pytest.param(
        lambda v: render_step(v, None, step_id=99), "Step not found",
        STEP_NOT_FOUND_LINE.format(99, 7), id="a_step_not_found",
    ),
]  # fmt: skip


@pytest.mark.parametrize("render, heading, body", STEP_DOCUMENTS)
def test_render_step_page_is_exactly_the_planned_document_for(
    viewer, render, heading, body
):
    assert render(viewer) == document(f"{heading} - tomfactory viewer", heading, body)


def test_render_step_page_escapes_every_stored_text_at_once(viewer):
    nasty = "<u>&\"'"
    checks = (viewer.Check(nasty, False, nasty),)
    step = step_detail(
        viewer, nasty, {nasty: nasty}, name=nasty, persona=nasty, checks=checks
    )
    page = render_step(viewer, step, (viewer.Event(1, CREATED_DT, nasty, nasty),))
    assert nasty not in page
    assert page.count(html.escape(nasty)) == 9


# ------------------------------------------------------------------------ the Costs page

ERP = "/work/bttr_erp"


def size_payload(code=(150, 50), tests=(30, 10), docs=(5, 5)):
    """A ``change_size`` event's payload, from (added, removed) for each part."""
    parts = {"code": code, "tests": tests, "docs": docs, "other": (1, 1)}
    return json.dumps(
        {part: {"added": a, "removed": r, "files": 1} for part, (a, r) in parts.items()}
    )


def run_cost(
    viewer, run_id=7, outcome="accepted", design=0.0, build=0.0, review=0.0, size=None,
    target=ERP, kind="change", created_at=CREATED_DT, questions=0,
):  # fmt: skip
    """A hand-built ``RunCost``; with outcome "" it is a run still working."""
    return viewer.RunCost(
        id=run_id, target=target, kind=kind, state="ended" if outcome else "working",
        outcome=outcome, created_at=created_at, design=design, build=build,
        review=review, size=size, questions=questions,
    )  # fmt: skip


@pytest.mark.parametrize(
    "name, phase",
    [("plan", "design"), ("check_plan", "design"), ("dialogue_critic", "design"),
     ("answer_question", "design"), ("write_tests", "build"), ("build", "build"),
     ("probe", "build"), ("tidy_code", "build"), ("review", "review"),
     ("document", "review"), ("test", "review"), ("dialogue", "review"), ("", "review")],
)  # fmt: skip
def test_step_phase_of(viewer, name, phase):
    assert viewer.step_phase(name) == phase


def test_read_costs_page_data_gives_each_codebase_its_costed_runs_sizes_and_questions(
    viewer, home
):
    # Run 6, the newest, has no recorded cost, so it has no row and RUN_TARGET comes first.
    make_run_db(
        home,
        runs=[{"run_id": 2, "target": ERP, "outcome": "rejected"}, {"run_id": 3, "target": ERP},
              {"run_id": 5, "run_kind": "tidy-code", **RUNNING}, {"run_id": 6, "target": ERP}],
        steps=[{"run_id": 2, "name": "document", "cost_estimate": 0.25},
               {"run_id": 3, "name": "plan", "cost_estimate": 0.5},
               {"run_id": 3, "name": "build", "cost_estimate": 1.0},
               {"run_id": 3, "name": "build", "attempt": 2, "cost_estimate": 0.25},
               {"run_id": 3, "name": "review", "cost_estimate": 0.75},
               {"run_id": 3, "name": "test", "kind": "code"},
               {"run_id": 5, "name": "write_tests", "cost_estimate": 2.0},
               {"run_id": 6, "name": "test", "kind": "code"}],
        events=[{"run_id": 3, "kind": "change_size", "payload": size_payload(code=(10, 0))},
                {"run_id": 3, "kind": "change_size", "payload": size_payload()},
                {"run_id": 3, "kind": "check"},
                {"run_id": 6, "kind": "change_size", "payload": size_payload()}],
        questions=[{"run_id": 3}, {"run_id": 3, "answered_by": "lead"},
                   {"run_id": 3, "answered_by": None, "answer": None}, {"run_id": 5}],
    )  # fmt: skip
    erp = viewer.Codebase(ERP, (
        run_cost(viewer, 3, design=0.5, build=1.25, review=0.75,
                 size=viewer.ChangeSize(200, 40, 10), questions=1),
        run_cost(viewer, 2, "rejected", review=0.25),
    ))  # fmt: skip
    other = viewer.Codebase(RUN_TARGET, (
        run_cost(viewer, 5, "", build=2.0, target=RUN_TARGET, kind="tidy-code", questions=1),
    ))  # fmt: skip
    assert viewer.read_costs_page_data() == viewer.CostsPageData((other, erp))


def test_read_costs_page_data_is_unreadable_without_a_questions_table(viewer, home):
    path = make_run_db(home, runs=[{}], steps=[{"cost_estimate": 1.0}])
    execute_sql(path, "DROP TABLE questions")
    assert viewer.read_costs_page_data().codebases is viewer.UNREADABLE


NO_CODE_PART = json.dumps({k: v for k, v in json.loads(size_payload()).items() if k != "code"})


@pytest.mark.parametrize(
    "payload, size",
    [pytest.param(size_payload(), (200, 40, 10), id="added_plus_removed_for_each_part"),
     pytest.param("not json", None, id="none_for_text_that_is_not_json"),
     pytest.param("[1, 2]", None, id="none_for_a_json_list"),
     pytest.param(NO_CODE_PART, None, id="none_when_code_is_missing"),
     pytest.param(size_payload(code=("150", 50)), None, id="none_when_added_is_a_string"),
     pytest.param(size_payload(code=(True, 50)), None, id="none_when_added_is_true")],
)  # fmt: skip
def test_read_costs_page_data_change_size_is(viewer, home, payload, size):
    event = {"kind": "change_size", "payload": payload}
    make_run_db(home, runs=[{}], steps=[{"cost_estimate": 1.0}], events=[event])
    (codebase,) = viewer.read_costs_page_data().codebases
    assert codebase.runs[0].size == (None if size is None else viewer.ChangeSize(*size))


@pytest.mark.parametrize(
    "size, per_100",
    [pytest.param(None, None, id="none_without_a_size"),
     pytest.param((0, 40, 10), None, id="none_when_no_code_changed"),
     pytest.param((200, 0, 0), 1.25, id="the_cost_of_each_100_code_lines")],
)  # fmt: skip
def test_run_cost_per_100_lines_is(viewer, size, per_100):
    size = None if size is None else viewer.ChangeSize(*size)
    run = run_cost(viewer, design=1.0, build=1.0, review=0.5, size=size)
    assert run.total == 2.5
    assert run.per_100_lines == per_100


def runs_of(viewer, runs):
    """Hand-built runs, newest first, from (outcome, cost, code lines or None)."""
    return tuple(
        run_cost(viewer, n, outcome, review=cost,
                 size=None if code is None else viewer.ChangeSize(code, 0, 0))
        for n, (outcome, cost, code) in zip(range(len(runs), 0, -1), runs)
    )  # fmt: skip


CODE_LINES_WITH_GAPS = {10: None, 11: 0, 12: None}  # the costs whose runs have no per-100 value

# The runs, newest first; then the cost trend and the per-100 trend, each as
# (recent, recent_runs, recent_measured, before, before_runs, before_measured):
# a window counts all its accepted runs, its median only those with a value.
TREND_CASES = [
    pytest.param([("rejected", 1.0, 100)], (None, 0, 0, None, 0, 0),
                 (None, 0, 0, None, 0, 0), id="no_accepted_runs"),
    pytest.param([("accepted", c, None) for c in (3.0, 1.0, 2.0)], (2.0, 3, 3, None, 0, 0),
                 (None, 3, 0, None, 0, 0), id="three_accepted_runs_and_nothing_before"),
    pytest.param([("accepted", float(c), 100) for c in range(1, 26)],
                 (5.5, 10, 10, 15.5, 10, 10), (5.5, 10, 10, 15.5, 10, 10),
                 id="windows_of_ten_and_ten_the_oldest_five_ignored"),
    pytest.param([("accepted", 1.0, None), ("rejected", 100.0, None), ("", 100.0, None),
                  ("accepted", 3.0, None), ("accepted", 2.0, None)], (2.0, 3, 3, None, 0, 0),
                 (None, 3, 0, None, 0, 0), id="rejected_and_open_runs_skipped"),
    pytest.param([("accepted", 1.0, None), ("accepted", 4.0, None)], (2.5, 2, 2, None, 0, 0),
                 (None, 2, 0, None, 0, 0), id="an_even_count_takes_the_mean_of_the_middle_two"),
    pytest.param([("accepted", 2.0, 200), ("accepted", 9.0, None), ("accepted", 3.0, 0),
                  ("accepted", 4.0, 100)], (3.5, 4, 4, None, 0, 0), (2.5, 4, 2, None, 0, 0),
                 id="per_100_leaves_out_runs_without_a_value"),
    pytest.param([("accepted", float(c), CODE_LINES_WITH_GAPS.get(c, 100)) for c in range(1, 21)],
                 (5.5, 10, 10, 15.5, 10, 10), (5.0, 10, 9, 16.5, 10, 8),
                 id="per_100_counts_every_accepted_run_in_each_window"),
]  # fmt: skip


@pytest.mark.parametrize("runs, cost_trend, per_100", TREND_CASES)
def test_codebase_trend_with(viewer, runs, cost_trend, per_100):
    codebase = viewer.Codebase(ERP, runs_of(viewer, runs))
    assert codebase.cost_trend == viewer.Trend(*cost_trend)
    assert codebase.per_100_trend == viewer.Trend(*per_100)


@pytest.mark.parametrize(
    "trend, words",
    [pytest.param((7.0, 10, 10, 10.0, 10, 10), "$7.00 over the last 10 accepted runs, against "
                  "$10.00 over the 10 before them: down 30%.", id="down"),
     pytest.param((11.2, 10, 10, 10.0, 4, 4), "$11.20 over the last 10 accepted runs, against "
                  "$10.00 over the 4 before them: up 12%.", id="up"),
     pytest.param((10.04, 10, 10, 10.0, 10, 10), "$10.04 over the last 10 accepted runs, against "
                  "$10.00 over the 10 before them: unchanged.", id="a_change_rounding_to_0"),
     pytest.param((0.0, 2, 2, 0.0, 3, 3), "$0.00 over the last 2 accepted runs, against "
                  "$0.00 over the 3 before them: unchanged.", id="nothing_against_nothing"),
     pytest.param((1234.5, 2, 2, 0.0, 3, 3), "$1,234.50 over the last 2 accepted runs, against "
                  "$0.00 over the 3 before them: up from nothing.", id="some_against_nothing"),
     pytest.param((2.5, 3, 3, None, 0, 0), "$2.50 over the last 3 accepted runs; "
                  "nothing earlier to compare with.", id="nothing_before"),
     pytest.param((None, 0, 0, None, 0, 0), "nothing to measure yet.", id="nothing_at_all"),
     pytest.param((2.5, 1, 1, 1.0, 1, 1), "$2.50 over the last 1 accepted run, against "
                  "$1.00 over the 1 before them: up 150%.", id="one_run_each"),
     pytest.param((4.64, 10, 9, None, 0, 0), "$4.64 over the last 10 accepted runs "
                  "(9 with lines of code changed); nothing earlier to compare with.",
                  id="some_recent_runs_without_a_value"),
     pytest.param((5.0, 10, 9, 16.5, 10, 8), "$5.00 over the last 10 accepted runs "
                  "(9 with lines of code changed), against $16.50 over the 10 before them "
                  "(8 with lines of code changed): down 70%.",
                  id="some_runs_without_a_value_in_both_windows"),
     pytest.param((7.0, 10, 10, 10.0, 10, 1), "$7.00 over the last 10 accepted runs, against "
                  "$10.00 over the 10 before them (1 with lines of code changed): down 30%.",
                  id="some_earlier_runs_without_a_value"),
     pytest.param((None, 10, 0, None, 0, 0), "nothing to measure yet.",
                  id="recent_runs_but_none_measured"),
     pytest.param((2.5, 3, 3, None, 2, 0), "$2.50 over the last 3 accepted runs; "
                  "nothing earlier to compare with.", id="earlier_runs_but_none_measured")],
)  # fmt: skip
def test_trend_sentence_says(viewer, trend, words):
    label = "Median cost per 100 lines of code"
    sentence = viewer._trend_sentence(label, viewer.Trend(*trend), "with lines of code changed")
    assert sentence == f"{label}: {words}"


COSTS_NOTE_LINE = (
    '<p id="costs-note">Costs are the agent program\'s estimates at API prices, in US '
    "dollars. A run still open shows what it has spent so far.</p>\n"
)
NUM_HEADINGS = ("Cost", "Design", "Tests and build", "Review and docs", "Code lines",
                "Test lines", "Doc lines", "Per 100 lines", "Questions")  # fmt: skip
COSTS_TABLE_OPEN = (
    '<table class="costs">\n<thead>\n<tr>'
    + "".join(f"<th>{h}</th>" for h in ("Run", "Date", "Kind", "Outcome"))
    + "".join(f'<th class="num">{h}</th>' for h in NUM_HEADINGS)
    + "</tr>\n</thead>\n<tbody>\n"
)
NOTHING_EARLIER = " over the last 1 accepted run; nothing earlier to compare with."


def cost_row(run_id, status, cells, date="2026-11-18", kind="change"):
    """The Costs page's line for one run; ``cells`` are its numeric cells, escaped."""
    return (
        f'<tr id="cost-run-{run_id}"><td><a href="/runs/{run_id}">{run_id}</a></td>'
        f'<td>{date}</td><td>{kind}</td><td data-status="{status}">{status}</td>'
        + "".join(f'<td class="num">{cell}</td>' for cell in cells) + "</tr>\n"
    )


def codebase_section(target, trends, rows):
    """The Costs page's section for one codebase; the texts already escaped."""
    return (
        f'<section class="codebase">\n<h2>{target}</h2>\n'
        + "".join(f'<p class="trend">{trend}</p>\n' for trend in trends)
        + COSTS_TABLE_OPEN + "".join(rows) + TABLE_CLOSE + "</section>\n"
    )


RENDERED_COSTS = [
    pytest.param(
        lambda v: (v.Codebase(ERP, (
            run_cost(v, 10, "", build=2.0),
            run_cost(v, 9, design=0.5, build=1.25, review=0.75,
                     size=v.ChangeSize(200, 40, 10), questions=1),
            run_cost(v, 8, "rejected", review=0.25, created_at=None),
        )),),
        codebase_section(ERP, [
            "Median cost per run: $2.50" + NOTHING_EARLIER,
            "Median cost per 100 lines of code: $1.25" + NOTHING_EARLIER,
        ], [
            cost_row(10, "working", ["$2.00 so far", "$0.00", "$2.00", "$0.00", "", "", "", "", "0"]),
            cost_row(9, "accepted", ["$2.50", "$0.50", "$1.25", "$0.75", "200", "40", "10", "$1.25", "1"]),
            cost_row(8, "rejected", ["$0.25", "$0.00", "$0.00", "$0.25", "", "", "", "", "0"],
                     date="unknown"),
        ]),
        id="an_open_an_ended_and_an_unsized_run",
    ),
    pytest.param(
        lambda v: (v.Codebase(NASTY_NAME, (
            run_cost(v, review=1.0, target=NASTY_NAME, kind=NASTY_NAME),
        )),),
        codebase_section(html.escape(NASTY_NAME), [
            "Median cost per run: $1.00" + NOTHING_EARLIER,
            "Median cost per 100 lines of code: nothing to measure yet.",
        ], [cost_row(7, "accepted", ["$1.00", "$0.00", "$0.00", "$1.00", "", "", "", "", "0"],
                     kind=html.escape(NASTY_NAME))]),
        id="markup_in_the_target_and_kind_escaped",
    ),
    pytest.param(
        lambda v: (v.Codebase(ERP, (
            run_cost(v, 3, review=1.0, size=v.ChangeSize(200, 0, 0)),
            run_cost(v, 2, review=1.0),
            run_cost(v, 1, review=1.0, size=v.ChangeSize(100, 0, 0)),
        )),),
        codebase_section(ERP, [
            "Median cost per run: $1.00 over the last 3 accepted runs; "
            "nothing earlier to compare with.",
            "Median cost per 100 lines of code: $0.75 over the last 3 accepted runs "
            "(2 with lines of code changed); nothing earlier to compare with.",
        ], [
            cost_row(3, "accepted", ["$1.00", "$0.00", "$0.00", "$1.00", "200", "0", "0", "$0.50", "0"]),
            cost_row(2, "accepted", ["$1.00", "$0.00", "$0.00", "$1.00", "", "", "", "", "0"]),
            cost_row(1, "accepted", ["$1.00", "$0.00", "$0.00", "$1.00", "100", "0", "0", "$1.00", "0"]),
        ]),
        id="a_per_100_line_with_an_unsized_accepted_run",
    ),
    pytest.param(lambda v: (), '<p id="no-costs">No run has a recorded cost yet</p>\n',
                 id="no_costs"),
    pytest.param(lambda v: v.UNREADABLE, '<p id="costs-unavailable">Costs unavailable: could '
                 "not read the runs, steps, events and questions tables</p>\n", id="unreadable"),
]  # fmt: skip


@pytest.mark.parametrize("codebases, body", RENDERED_COSTS)
def test_render_costs_page_is_exactly_the_planned_document_for(viewer, codebases, body):
    page = viewer.render_costs_page(viewer.CostsPageData(codebases(viewer)))
    assert page == document("Costs - tomfactory viewer", "Costs", COSTS_NOTE_LINE + body)


# --------------------------------------------------------------------- the HTTP server

# Each page: its path, and the page the two lower layers give for it.
PAGES = [
    pytest.param(
        "/", lambda v: v.render_page(v.read_page_data(), v.read_board()), id="home"
    ),
    pytest.param(
        "/runs", lambda v: v.render_runs_page(v.read_runs_page_data()), id="runs"
    ),
    pytest.param(
        "/runs/7",
        lambda v: v.render_run_page(v.read_run_page_data(7), v.read_stages(7)),
        id="run",
    ),
    pytest.param(
        "/runs/7/steps/1", lambda v: v.render_step_page(v.read_step_page_data(7, 1)),
        id="step",
    ),
    pytest.param(
        "/costs", lambda v: v.render_costs_page(v.read_costs_page_data()), id="costs"
    ),
]  # fmt: skip


@pytest.mark.parametrize("query", ["", "?x=1"], ids=["no_query", "query_string"])
@pytest.mark.parametrize("path, page", PAGES)
def test_get_answers_200_with_the_page_rendered_from_what_was_read(
    viewer, home, port, path, page, query
):
    # Every run and step here has ended, so no page depends on when it was read.
    run = {"request": "café ✓", "reason": "terminé ✓", "target": "/work/café"}
    step = {"asked": "écris ✓", "cost_estimate": 1.0}
    make_run_db(home, runs=[run], steps=[step], events=[{}])
    status, headers, body = fetch(port, path + query)
    assert status == 200
    assert headers["Content-Type"].replace(" ", "").lower() == "text/html;charset=utf-8"
    assert int(headers["Content-Length"]) == len(body)
    assert headers.get_all("Cache-Control") == ["no-store"]
    assert len(body) > len(body.decode("utf-8"))
    assert body.decode("utf-8") == page(viewer)


@pytest.mark.parametrize("path, page", PAGES)
def test_get_answers_200_with_the_unavailable_page_when_there_is_no_database(
    viewer, home, port, path, page
):
    status, headers, body = fetch(port, path)
    assert status == 200
    assert headers.get_all("Cache-Control") == ["no-store"]
    assert "unavailable" in body.decode("utf-8")
    assert body.decode("utf-8") == page(viewer)


def test_get_run_page_for_an_unknown_id_returns_404_with_the_run_not_found_page(
    viewer, home, port
):
    make_run_db(home, runs=[{}], steps=[{}])
    status, headers, body = fetch(port, "/runs/99")
    text = body.decode("utf-8")
    assert status == 404
    assert headers["Content-Type"].replace(" ", "").lower() == "text/html;charset=utf-8"
    assert int(headers["Content-Length"]) == len(body)
    assert 'id="run-not-found"' in text
    assert text == document(
        "Run not found - tomfactory viewer", "Run not found", run_not_found_line(99)
    )
    assert text == viewer.render_run_page(viewer.RunPageData(99, None, (), (), ENDED_DT))


def test_get_run_page_refreshes_and_names_the_current_step_for_a_running_run_only(
    home, port
):
    # Run 6 has ended and run 7 has not; each has one unfinished step. The time a step
    # has been running depends on the clock, so it is not compared.
    unfinished = [{"run_id": 6, "step_id": 11, **UNFINISHED}, {"step_id": 12, **UNFINISHED}]
    make_run_db(home, runs=[{"run_id": 6}, RUNNING], steps=unfinished)
    (ended_status, _, ended), (status, _, running) = (
        fetch(port, f"/runs/{run_id}") for run_id in (6, 7)
    )
    running = running.decode("utf-8")
    assert (ended_status, status) == (200, 200)
    assert running.count(REFRESH_LINE) == 1
    assert running.count("http-equiv") == 1
    assert running.count(CURRENT_STEP_START.format("test")) == 1
    assert b"http-equiv" not in ended
    assert b'current-step"' not in ended  # neither id; the stylesheet names both


def test_get_home_shows_the_open_run_first_and_get_runs_marks_it(viewer, home, port):
    # Run 6 has ended and run 7 has not; each has one unfinished step.
    unfinished = [{"run_id": 6, "step_id": 11, **UNFINISHED}, {"step_id": 12, **UNFINISHED}]
    make_run_db(home, runs=[{"run_id": 6}, RUNNING], steps=unfinished)

    home_page = fetch(port)[2].decode("utf-8")
    assert home_page.count(open_run_line()) == 1
    assert home_page.index(open_run_line()) < home_page.index(RUNS_LINK_LINE)
    assert NOT_ENDED_LINE in home_page
    assert home_page == viewer.render_page(viewer.read_page_data(), viewer.read_board())

    assert fetch(port, "/runs")[2].decode("utf-8").count("<mark>working</mark>") == 1

    link = re.search(r'<p id="open-run">Run <a href="([^"]+)">7</a>', home_page)
    status, _, run_page = fetch(port, link.group(1))
    assert status == 200
    assert "<h1>Run 7</h1>" in run_page.decode("utf-8")


def test_get_home_and_get_runs_name_the_run_holding_the_line_not_the_one_queued_behind_it(
    home, port
):
    make_run_db(
        home, runs_ddl=QUEUEING_RUNS_DDL, runs=[RUNNING, {"run_id": 8, **QUEUED_RUN}],
        steps=[{"step_id": 12, **UNFINISHED}],
    )  # fmt: skip
    home_page = fetch(port)[2].decode("utf-8")
    assert home_page.count(open_run_line()) == 1
    assert not re.search(r'<p id="open-run">[^\n]*href="/runs/8">8</a>', home_page)

    runs_page = fetch(port, "/runs")[2].decode("utf-8")
    assert runs_page.count("<mark>") == 1
    assert runs_page.count("<mark>working</mark>") == 1


@pytest.mark.parametrize("run_id, step_id", MISSING_STEPS, ids=MISSING_STEP_IDS)
def test_get_step_page_answers_404_with_the_step_not_found_page_for(
    home, port, run_id, step_id
):
    make_run_db(home, **TWO_RUNS)
    status, _, body = fetch(port, f"/runs/{run_id}/steps/{step_id}")
    line = STEP_NOT_FOUND_LINE.format(step_id, run_id)
    page = document("Step not found - tomfactory viewer", "Step not found", line)
    assert (status, body.decode("utf-8")) == (404, page)


# Paths that are not served: not a page, or not the page of a run with a plain id of
# at most eighteen digits.
NOT_RUN_PAGE_PATHS = (
    "/nope /index.html /runs.html /runs/ /runs/abc /runs/0 /runs/07 /runs/007 /runs/7/ "
    "/runs/1234567890123456789 /runs/-7 /runs/+7 /runs/7.0 /runs/7abc /runs/abc7 "
    "/runs/0x7 /runs/7/steps /runs//7 /runs/7/?x=1 /Runs/7 /run/7 /7 "
    "/runs/7/steps/ /runs/7/steps/0 /runs/7/steps/abc /runs/7/steps/1/ /costs/"
).split()


@pytest.mark.parametrize("path", NOT_RUN_PAGE_PATHS)
def test_get_run_page_is_not_served_and_the_database_is_not_opened_at(
    viewer, home, port, monkeypatch, path
):
    make_run_db(home, runs=[{"run_id": 7}], steps=[{}])
    assert fetch(port, "/runs/7")[0] == 200
    calls, _ = wrap_connections(viewer, monkeypatch)

    status, _, body = fetch(port, path)

    assert status == 404
    assert calls == []
    assert b"run-not-found" not in body
    assert b'id="run"' not in body
    assert b"<h1>Run 7</h1>" not in body


def test_get_run_page_accepts_an_id_of_eighteen_digits_but_not_of_nineteen(
    viewer, home, port, monkeypatch
):
    make_run_db(home, runs=[{}])
    calls, _ = wrap_connections(viewer, monkeypatch)

    status, _, body = fetch(port, "/runs/100000000000000000")
    assert status == 404
    assert run_not_found_line(100000000000000000) in body.decode("utf-8")
    assert_one_read_only_connect(calls)

    status, _, body = fetch(port, "/runs/1000000000000000000")
    assert status == 404
    assert b"run-not-found" not in body
    assert len(calls) == 1


def test_the_runs_link_on_the_home_page_leads_on_to_the_page_of_a_run(home, port):
    make_run_db(home, runs=[{"request": "reached from the home page"}], steps=[{}])
    _, _, home_body = fetch(port)
    runs_link = re.search(
        r'<a id="runs-link" href="([^"]+)">', home_body.decode("utf-8")
    )
    assert runs_link is not None
    _, _, runs_body = fetch(port, runs_link.group(1))
    run_link = re.search(
        r'<td class="run-id"><a href="([^"]+)">7</a></td>', runs_body.decode("utf-8")
    )
    assert run_link is not None
    status, _, run_body = fetch(port, run_link.group(1))
    assert status == 200
    assert (
        '<dd id="run-request" class="markdown"><p>reached from the home page</p>\n</dd>'
        in run_body.decode("utf-8")
    )
    step_link = re.search(
        r'<td class="step-name"><a href="([^"]+)">test</a></td>', run_body.decode("utf-8")
    )
    assert step_link is not None
    status, _, step_body_bytes = fetch(port, step_link.group(1))
    assert status == 200
    assert "<h1>Step 1 of run 7</h1>" in step_body_bytes.decode("utf-8")


def test_post_to_root_is_not_implemented(home, port):
    make_db(home, rows=3)
    status, _, _ = fetch(port, "/", method="POST")
    assert status == 501


@pytest.mark.parametrize(
    "method, path, status",
    [
        pytest.param("GET", "/runs/99", 404, id="a_run_not_found"),
        pytest.param("GET", "/runs/7/steps/99", 404, id="a_step_not_found"),
        pytest.param("GET", "/runs/8/steps/1", 404, id="a_step_under_another_run"),
        pytest.param("GET", "/nope", 404, id="an_unserved_path"),
        pytest.param("POST", "/", 501, id="a_post"),
        pytest.param("HEAD", "/", 501, id="a_head"),
    ],
)  # fmt: skip
def test_every_refusal_is_marked_no_store(home, port, method, path, status):
    make_run_db(home, **TWO_RUNS)  # runs 7 and 8; step 1 is of run 7, step 2 of run 8
    answered, headers, _ = fetch(port, path, method=method)
    assert answered == status
    assert headers.get_all("Cache-Control") == ["no-store"]


def test_server_still_serves_root_after_a_404(home, port):
    make_db(home, rows=3)
    assert fetch(port, "/nope")[0] == 404
    assert fetch(port, "/")[0] == 200


def test_make_server_binds_to_localhost(viewer, home):
    server = viewer.make_server(port=0)
    try:
        assert server.server_address[0] == "127.0.0.1"
        assert server.server_address[1] != 0
    finally:
        server.server_close()


# ----------------------------------------------------- main, and the standard library


@pytest.mark.parametrize(
    "argv, asked",
    [([], 8000), (["--port", "9000"], 9000)],
    ids=["port_8000_by_default", "the_port_given_by_the_port_option"],
)
def test_main_serves_until_interrupted_then_closes_the_server_on(
    viewer, home, monkeypatch, capsys, argv, asked
):
    fake, requested = run_main_with_fake_server(viewer, monkeypatch, argv)
    assert requested == asked
    assert fake.served
    assert fake.closed
    assert f"Serving on http://127.0.0.1:{asked}/" in capsys.readouterr().out


def test_main_rejects_a_port_that_is_not_a_number(viewer, home, monkeypatch):
    calls = []
    monkeypatch.setattr(
        viewer, "make_server", lambda *a, **k: calls.append((a, k)) or FakeServer()
    )
    with pytest.raises(SystemExit) as excinfo:
        viewer.main(["--port", "not-a-port"])
    assert excinfo.value.code == 2
    assert calls == []


def test_viewer_imports_only_the_standard_library(viewer):
    tree = ast.parse(Path(viewer.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative imports are not expected in viewer.py"
            imported.add(node.module.split(".")[0])

    assert "sqlite3" in imported
    assert imported <= set(sys.stdlib_module_names), (
        f"non-stdlib imports: {sorted(imported - set(sys.stdlib_module_names))}"
    )


# ------------------------- stages: the factory's published pipeline, the strip and the board

# A stage as the factory publishes it (``factory show --json``, FR-145).
def published(name, by="code", group="building", state="done", tries=1):
    return {"name": name, "by": by, "group": group, "state": state, "tries": tries}


WAITING_FOR_APPROVAL = [
    published("plan", "planner", "planning"),
    published("approval", "operator", "waiting", "current", 0),
    published("baseline", state="to-come", tries=0),
]


def shown(factory, run_id=7, stages=WAITING_FOR_APPROVAL, code=0):
    """Have the fake factory's ``show <run_id> --json --read-only`` print a run with these stages."""
    view = {"run": {"id": run_id}, "plans": [], "steps": [], "stages": stages}
    factory.replies[("show", str(run_id), "--json", "--read-only")] = (code, json.dumps(view))


# What the viewer asks of the factory: one run's stages, and the board's runs, read-only.
SHOW_7 = ("show", "7", "--json", "--read-only")
BRIEF = ("status", "--brief", "--read-only")


def status_view(run_id, state="working", outcome=None, request=RUN_REQUEST, stages=()):
    """One run as the factory's ``status --brief`` prints it."""
    return {"id": run_id, "state": state, "outcome": outcome, "request_words": request,
            "current_step": "plan", "stages": list(stages)}  # fmt: skip


def statuses(factory, *views):
    factory.replies[BRIEF] = (0, json.dumps(list(views)))


def stages_of(viewer, stages):
    """Hand-built ``Stage`` tuples from stages as the factory publishes them."""
    return tuple(viewer.Stage(**stage) for stage in stages)


def at_stage(name, group, by="code"):
    """A run's stages with ``name`` current, as the board reads them."""
    return [published("plan", "planner", "planning"), published(name, by, group, "current")]


# A queued run's stages: none has begun, so none is current (FR-161).
TO_COME = [
    published("plan", "planner", "planning", "to-come", 0),
    published("build", group="building", state="to-come", tries=0),
]


def test_factory_path_is_tomfactory_path_read_from_the_environment_now(
    viewer, tmp_path, monkeypatch
):
    monkeypatch.setenv("TOMFACTORY_PATH", str(tmp_path / "first"))
    assert viewer.factory_path() == tmp_path / "first"
    monkeypatch.setenv("TOMFACTORY_PATH", str(tmp_path / "second"))
    assert viewer.factory_path() == tmp_path / "second"


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_factory_path_defaults_to_the_tomfactory_folder_beside_the_viewer_when_it_is(
    viewer, monkeypatch, value
):
    if value is None:
        monkeypatch.delenv("TOMFACTORY_PATH", raising=False)
    else:
        monkeypatch.setenv("TOMFACTORY_PATH", value)
    beside = Path(viewer.__file__).resolve().parent.parent / "tomfactory"
    assert viewer.factory_path() == beside


def test_read_stages_runs_the_factorys_show_command_and_reads_the_stages_it_publishes(
    viewer, home, factory, tmp_path, monkeypatch
):
    monkeypatch.setenv("TOMFACTORY_PATH", str(tmp_path / "factory"))
    shown(factory, stages=[*WAITING_FOR_APPROVAL[:2], published("build", tries=2)])

    stages = viewer.read_stages(7)

    assert stages == (
        viewer.Stage("plan", "planner", "planning", "done", 1),
        viewer.Stage("approval", "operator", "waiting", "current", 0),
        viewer.Stage("build", "code", "building", "done", 2),
    )
    [(command, kwargs)] = factory.calls
    assert command == [
        "uv", "run", "--project", str(tmp_path / "factory"),
        "python", "-m", "factory", "show", "7", "--json", "--read-only",
    ]  # fmt: skip
    assert kwargs["timeout"] == viewer.FACTORY_TIMEOUT
    assert kwargs["capture_output"] and kwargs["text"]
    assert "env" not in kwargs  # TOMFACTORY_HOME is passed on as it is


# Ways for what the factory's show command gives to be unreadable.
UNREADABLE_SHOWS = {
    "command_not_found": None,
    "command_timed_out": subprocess.TimeoutExpired(["uv"], 30),
    "command_failed": (1, json.dumps({"stages": WAITING_FOR_APPROVAL})),
    "printed_not_json": (0, "there is no run 7"),
    "printed_a_list": (0, json.dumps([WAITING_FOR_APPROVAL])),
    "stages_missing": (0, json.dumps({"run": {"id": 7}})),
    "stages_not_a_list": (0, json.dumps({"stages": "plan"})),
    "a_stage_not_an_object": (0, json.dumps({"stages": ["plan"]})),
    "a_stage_without_its_state": (
        0, json.dumps({"stages": [{**published("plan"), "state": None}]})
    ),
    "tries_as_text": (0, json.dumps({"stages": [published("plan", tries="1")]})),
    "tries_as_true": (0, json.dumps({"stages": [published("plan", tries=True)]})),
}  # fmt: skip


@pytest.mark.parametrize(
    "reply", list(UNREADABLE_SHOWS.values()), ids=list(UNREADABLE_SHOWS)
)
def test_read_stages_is_unreadable_when(viewer, home, factory, reply):
    if reply is not None:
        factory.replies[SHOW_7] = reply
    assert viewer.read_stages(7) is viewer.UNREADABLE


def test_read_stages_gives_an_empty_tuple_for_a_run_the_factory_publishes_no_stages_for(
    viewer, home, factory
):
    shown(factory, stages=[])
    assert viewer.read_stages(7) == ()


def test_read_board_reads_every_run_the_factorys_status_command_gives_in_its_order(
    viewer, home, factory
):
    statuses(
        factory,
        status_view(9, "awaiting_approval", stages=WAITING_FOR_APPROVAL),
        status_view(8, "ended", "accepted", "done ✓"),
    )
    board = viewer.read_board()
    assert board == (
        viewer.Card(
            9, "awaiting_approval", "", RUN_REQUEST, stages_of(viewer, WAITING_FOR_APPROVAL)
        ),
        viewer.Card(8, "ended", "accepted", "done ✓", ()),
    )
    assert [command[-3:] for command, _ in factory.calls] == [list(BRIEF)]


@pytest.mark.parametrize(
    "views",
    [
        None,
        {"id": 9},
        [{**status_view(9), "id": "9"}],
        [{**status_view(9), "stages": "plan"}],
        [{k: v for k, v in status_view(9).items() if k != "request_words"}],
        [{**status_view(9), "outcome": 3}],
        ["9"],
    ],
    ids=["command_not_found", "printed_an_object", "id_as_text", "stages_not_a_list",
         "request_missing", "outcome_not_text", "a_run_not_an_object"],
)  # fmt: skip
def test_read_board_is_unreadable_when(viewer, home, factory, views):
    if views is not None:
        factory.replies[BRIEF] = (0, json.dumps(views))
    assert viewer.read_board() is viewer.UNREADABLE


@pytest.mark.parametrize(
    "state, outcome, stages, column",
    [
        ("planning", "", at_stage("dialogue_planner", "planning", "planner"), "planning"),
        ("awaiting_approval", "", WAITING_FOR_APPROVAL, "waiting"),
        ("awaiting_approval", "", at_stage("build", "building", "code_writer"), "waiting"),
        ("working", "", at_stage("build", "building", "code_writer"), "building"),
        ("working", "", at_stage("document", "reviewing", "documenter"), "reviewing"),
        ("ended", "rejected", at_stage("review", "reviewing", "reviewer"), "done"),
        ("planning", "", [], "planning"),
        ("working", "", [], "building"),
        ("queued", "", TO_COME, "queued"),
        ("queued", "", [], "queued"),
        ("queued", "", at_stage("build", "building"), "queued"),
        ("ended", "needs-me", TO_COME, "done"),
        ("queued", "rejected", [], "done"),
    ],
    ids=["planning", "waiting_for_approval", "a_question_for_you", "building",
         "reviewing", "ended", "planning_with_no_stages", "working_with_no_stages",
         "queued", "queued_with_no_stages", "queued_whatever_stage_is_current",
         "queued_then_abandoned", "queued_state_with_an_outcome"],
)  # fmt: skip
def test_a_card_is_in_the_column_of(viewer, state, outcome, stages, column):
    # And it is in line exactly when it is in the Queued column: in no other column.
    card = viewer.Card(9, state, outcome, RUN_REQUEST, stages_of(viewer, stages))
    assert card.column == column
    assert viewer.in_line((card,)) == ((card,) if column == "queued" else ())


# Cards as (id, state, outcome), newest first as the factory gives them, and the ids
# of the queued runs in line, first in line first.
IN_LINE = [
    pytest.param([], (), id="nothing_for_no_cards"),
    pytest.param([(11, "working", ""), (10, "ended", "accepted")], (), id="nothing_when_none_is_queued"),
    pytest.param([(5, "queued", "")], (5,), id="the_one_queued_run"),
    pytest.param(
        [(14, "queued", ""), (13, "queued", ""), (12, "queued", ""), (11, "working", ""),
         (10, "ended", "accepted")],
        (12, 13, 14), id="the_lowest_id_first_among_open_and_ended_runs",
    ),
    pytest.param(
        [(9, "queued", "rejected"), (8, "queued", "")], (8,),
        id="not_a_queued_run_that_has_ended",
    ),
]  # fmt: skip


@pytest.mark.parametrize("cards, ids", IN_LINE)
def test_in_line_gives(viewer, cards, ids):
    given = tuple(card(viewer, *spec) for spec in cards)
    queue = viewer.in_line(given)
    assert type(queue) is tuple
    assert queue == tuple(next(c for c in given if c.id == n) for n in ids)


# ---------------------------------------------------------- the strip, on a run's page


def stage_item(name, by, stage, words):
    return (
        f'<li class="stage" data-stage="{stage}"><span class="stage-name">{name}</span> '
        f'<span class="stage-by">{by}</span> <span class="stage-state">{words}</span></li>\n'
    )


def group_item(group, label, *items):
    return (
        f'<li class="stage-group" data-group="{group}">'
        f'<span class="stage-group-name">{label}</span><ol>\n' + "".join(items) + "</ol></li>\n"
    )


PIPELINE_HEADING = "<h2>Pipeline</h2>\n"
WAITING_FOR_APPROVAL_STRIP = (
    PIPELINE_HEADING
    + '<ol id="pipeline">\n'
    + group_item("planning", "Planning", stage_item("plan", "planner", "done", "done"))
    + group_item(
        "waiting", "Waiting on you",
        stage_item("your approval", "you", "current", "current"),
    )
    + group_item(
        "building", "Building", stage_item("baseline", "code", "to-come", "to come")
    )
    + "</ol>\n"
)  # fmt: skip


@pytest.mark.parametrize(
    "stages, strip",
    [
        pytest.param(WAITING_FOR_APPROVAL, WAITING_FOR_APPROVAL_STRIP, id="a_run_waiting_for_you"),
        pytest.param(
            [published("test", tries=2), published("review", "reviewer", "reviewing", "failed"),
             published("finish", group="reviewing", state="skipped", tries=0)],
            PIPELINE_HEADING + '<ol id="pipeline">\n'
            + group_item("building", "Building", stage_item("test", "code", "done", "done, 2 tries"))
            + group_item(
                "reviewing", "Reviewing", stage_item("review", "reviewer", "failed", "failed"),
                stage_item("finish", "code", "skipped", "skipped"),
            )
            + "</ol>\n",
            id="sent_back_failed_and_skipped",
        ),
        pytest.param(
            [published(NASTY_NAME, NASTY_NAME, NASTY_NAME, NASTY_NAME)],
            PIPELINE_HEADING + '<ol id="pipeline">\n'
            + group_item(
                html.escape(NASTY_NAME), html.escape(NASTY_NAME),
                stage_item(*[html.escape(NASTY_NAME)] * 4),
            )
            + "</ol>\n",
            id="markup_in_what_the_factory_published_escaped",
        ),
        pytest.param(
            [], PIPELINE_HEADING + '<p id="no-pipeline">No stages published for this run</p>\n',
            id="no_stages",
        ),
    ],
)  # fmt: skip
def test_render_run_page_draws_the_pipeline_under_the_run_facts_for(
    viewer, stages, strip
):
    data = viewer.RunPageData(7, run_detail(viewer), (), (), ENDED_DT)
    page = viewer.render_run_page(data, stages_of(viewer, stages))
    body = run_facts() + strip + NO_STEPS_LINE + NO_ACTIVITY
    assert page == document("Run 7 - tomfactory viewer", "Run 7", body)


def test_render_run_page_says_when_the_pipeline_could_not_be_read(viewer):
    data = viewer.RunPageData(7, run_detail(viewer), (), (), ENDED_DT)
    page = viewer.render_run_page(data, viewer.UNREADABLE)
    assert (
        run_facts() + PIPELINE_HEADING
        + '<p id="pipeline-unavailable">Pipeline unavailable: '
        "could not run the factory's show command</p>\n"
    ) in page  # fmt: skip


def test_render_run_page_puts_the_pipeline_before_the_current_step_of_a_live_run(viewer):
    run = run_detail(viewer, **NOT_ENDED)
    data = viewer.RunPageData(7, run, (), (), ENDED_DT)
    page = viewer.render_run_page(data, stages_of(viewer, WAITING_FOR_APPROVAL))
    assert page.index(WAITING_FOR_APPROVAL_STRIP) < page.index(NO_CURRENT_STEP_LINE)
    assert page.count(REFRESH_LINE) == 1


# ----------------------------------------------------------- the board, on the home page


def card_item(run_id, status, stage="", request=RUN_REQUEST, place=None):
    stage_line = f' <span class="card-stage">{stage}</span>' if stage else ""
    place_line = "" if place is None else f'<span class="card-place">Place {place}</span> '
    return (
        f'<li class="card" id="card-{run_id}">{place_line}'
        f'<a href="/runs/{run_id}">Run {run_id}</a> '
        f'<span class="card-status" data-status="{status}">{status}</span>{stage_line} '
        f'<span class="card-request">{request}</span></li>\n'
    )


def column(key, label, *cards, more=""):
    listing = (
        '<ol class="cards">\n' + "".join(cards) + "</ol>\n"
        if cards
        else '<p class="no-cards">Nothing here</p>\n'
    )
    return (
        f'<section class="board-column" id="column-{key}">\n'
        f'<h3>{label} <span class="column-count">{len(cards)}</span></h3>\n'
        f"{listing}{more}</section>\n"
    )


def board(queued=(), planning="", waiting=(), building=(), reviewing=(), done=(), more=""):
    return (
        "<h2>Board</h2>\n"
        '<div id="board">\n'
        + column("queued", "Queued", *queued)
        + column("planning", "Planning", *planning)
        + column("waiting", "Waiting on you", *waiting)
        + column("building", "Building", *building)
        + column("reviewing", "Reviewing", *reviewing)
        + column("done", "Done", *done, more=more)
        + "</div>\n"
    )


def card(viewer, run_id, state="working", outcome="", request=RUN_REQUEST, stages=()):
    return viewer.Card(run_id, state, outcome, request, stages_of(viewer, stages))


def test_render_page_draws_the_board_under_the_open_run_one_card_per_run_in_its_column(
    viewer,
):
    cards = (
        card(viewer, 12, "awaiting_approval", stages=WAITING_FOR_APPROVAL),
        card(viewer, 11, "ended", "accepted"),
        card(viewer, 10, "ended", "needs-me", LONG_REQUEST,
             at_stage("test", "building")),
    )  # fmt: skip
    page = viewer.render_page(viewer.PageData(3, None, None), cards)
    expected = board(
        waiting=[card_item(12, "awaiting_approval", "waits for your approval")],
        done=[card_item(11, "accepted"), card_item(10, "needs-me", "", TEN_WORDS + "…")],
    )
    assert page == document(
        "tomfactory viewer", "Hello from the factory", expected + RUNS_LINK_LINE + COUNT_3
    )


@pytest.mark.parametrize(
    "stages, phrase",
    [
        (at_stage("build", "building", "code_writer"), "at build"),
        (at_stage(NASTY_NAME, "building"), f"at {html.escape(NASTY_NAME)}"),
        ([], ""),
    ],
    ids=["the_step_it_is_at", "markup_in_the_step_name_escaped", "nothing_with_no_stages"],
)
def test_a_working_card_says(viewer, stages, phrase):
    page = viewer.render_page(viewer.PageData(3, None, None), (card(viewer, 9, stages=stages),))
    assert board(building=[card_item(9, "working", phrase)]) in page


def test_render_page_draws_queued_runs_in_line_with_their_places(viewer):
    cards = (
        *(card(viewer, n, "queued", stages=TO_COME) for n in (14, 13, 12)),
        card(viewer, 11, stages=at_stage("build", "building")),
        card(viewer, 10, "ended", "accepted"),
    )
    page = viewer.render_page(viewer.PageData(3, None, None), cards)
    expected = board(
        queued=[card_item(n, "queued", place=p) for p, n in ((1, 12), (2, 13), (3, 14))],
        building=[card_item(11, "working", "at build")],
        done=[card_item(10, "accepted")],
    )
    assert page == document(
        "tomfactory viewer", "Hello from the factory", expected + RUNS_LINK_LINE + COUNT_3
    )


@pytest.mark.parametrize(
    "request_text, shown",
    [(NASTY_NAME, html.escape(NASTY_NAME)), (LONG_REQUEST, TEN_WORDS + "…")],
    ids=["markup_escaped", "only_the_first_ten_words"],
)
def test_a_queued_card_shows_of_its_request(viewer, request_text, shown):
    queued = card(viewer, 9, "queued", request=request_text, stages=TO_COME)
    page = viewer.render_page(viewer.PageData(3, None, None), (queued,))
    assert board(queued=[card_item(9, "queued", request=shown, place=1)]) in page


def test_the_done_column_shows_only_the_newest_runs_and_links_to_all_runs(viewer):
    ended = [card(viewer, n, "ended", "accepted") for n in range(20, 10, -1)]
    page = viewer.render_page(viewer.PageData(3, None, None), tuple(ended))
    newest = [card_item(n, "accepted") for n in range(20, 20 - viewer.DONE_SHOWN, -1)]
    more = '<p class="more-cards"><a href="/runs">All runs</a></p>\n'
    assert board(done=newest, more=more) in page


def test_render_page_says_when_the_board_could_not_be_read(viewer):
    page = viewer.render_page(viewer.PageData(3, None, None), viewer.UNREADABLE)
    assert (
        "<h2>Board</h2>\n"
        '<p id="board-unavailable">Board unavailable: '
        "could not run the factory's status command</p>\n" + RUNS_LINK_LINE
    ) in page


# ------------------------------------------------------ the strip and the board, served


def test_get_home_draws_the_board_and_a_runs_page_its_pipeline_from_the_factory(
    viewer, home, port, factory
):
    make_run_db(home, runs=[{"run_id": 7}], steps=[{}])
    statuses(factory, status_view(7, "awaiting_approval", stages=WAITING_FOR_APPROVAL))
    shown(factory)

    home_page = fetch(port)[2].decode("utf-8")
    run_page = fetch(port, "/runs/7")[2].decode("utf-8")

    assert card_item(7, "awaiting_approval", "waits for your approval") in home_page
    assert WAITING_FOR_APPROVAL_STRIP in run_page
    assert "<script" not in home_page + run_page


def board_column(page, key):
    """The inside of one column of the board on ``page``."""
    found = re.search(
        rf'<section class="board-column" id="column-{key}">\n(.*?)</section>\n', page, re.S
    )
    assert found, f"no {key} column on the page"
    return found.group(1)


def test_get_home_draws_the_runs_queued_behind_the_open_one_in_line_from_the_factory(
    home, port, factory
):
    statuses(
        factory,
        status_view(9, "queued", stages=TO_COME),
        status_view(8, "queued", stages=TO_COME),
        status_view(7, "awaiting_approval", stages=WAITING_FOR_APPROVAL),
    )
    home_page = fetch(port)[2].decode("utf-8")

    assert (
        card_item(8, "queued", place=1) + card_item(9, "queued", place=2)
    ) in board_column(home_page, "queued")
    waiting = board_column(home_page, "waiting")
    assert card_item(7, "awaiting_approval", "waits for your approval") in waiting
    assert [command[-3:] for command, _ in factory.calls] == [list(BRIEF)]


def test_get_run_page_does_not_run_the_factory_for_a_run_that_is_not_there(
    viewer, home, port, factory
):
    make_run_db(home, runs=[{"run_id": 7}])
    assert fetch(port, "/runs/99")[0] == 404
    assert factory.calls == []


# ------------------------------------------------------- long texts: Markdown, folds, logs

# Markdown as the factory's prompts, plans and replies use it, and the HTML each gives.
MARKDOWN = [
    pytest.param("one line", "<p>one line</p>\n", id="paragraph"),
    pytest.param(
        "wrapped\nlines\n\nnext", "<p>wrapped\nlines</p>\n<p>next</p>\n",
        id="paragraphs_split_by_a_blank_line",
    ),
    pytest.param("# Top", "<h3>Top</h3>\n", id="heading_one_below_the_page_h2"),
    pytest.param("### Deep ###", "<h5>Deep</h5>\n", id="heading_closing_marks_dropped"),
    pytest.param("####### seven", "<p>####### seven</p>\n", id="seven_marks_no_heading"),
    pytest.param(
        "**bold**, *em*, _em_", "<p><strong>bold</strong>, <em>em</em>, <em>em</em></p>\n",
        id="emphasis",
    ),
    pytest.param(
        "snake_case_name and a * b * c",
        "<p>snake_case_name and a * b * c</p>\n", id="no_emphasis_inside_words_or_spaced",
    ),
    pytest.param(
        "**`table.py`.** then", "<p><strong><code>table.py</code>.</strong> then</p>\n",
        id="emphasis_around_code",
    ),
    pytest.param(
        "a `<b>*x*</b>` b", "<p>a <code>&lt;b&gt;*x*&lt;/b&gt;</code> b</p>\n",
        id="code_span_escaped_and_not_emphasised",
    ),
    pytest.param("``a ` b``", "<p><code>a ` b</code></p>\n", id="code_span_double_ticks"),
    pytest.param(
        "see [the docs](https://example.org/a?b=1&c=2)",
        '<p>see <a href="https://example.org/a?b=1&amp;c=2">the docs</a></p>\n',
        id="https_link",
    ),
    pytest.param(
        "[run 7](/runs/7) [up](../x) [here](#a)",
        '<p><a href="/runs/7">run 7</a> <a href="../x">up</a> <a href="#a">here</a></p>\n',
        id="relative_links",
    ),
    pytest.param(
        "- one\n- **two**\n  wrapped\n- three",
        "<ul>\n<li>one</li>\n<li><strong>two</strong>\nwrapped</li>\n<li>three</li>\n</ul>\n",
        id="bullet_list",
    ),
    pytest.param(
        "- outer\n  - inner\n- next",
        "<ul>\n<li><p>outer</p>\n<ul>\n<li>inner</li>\n</ul>\n</li>\n<li>next</li>\n</ul>\n",
        id="nested_list",
    ),
    pytest.param(
        "3. three\n4. four", '<ol start="3">\n<li>three</li>\n<li>four</li>\n</ol>\n',
        id="ordered_list_keeps_its_start",
    ),
    pytest.param(
        "Lead:\n- item", "<p>Lead:</p>\n<ul>\n<li>item</li>\n</ul>\n",
        id="a_list_ends_a_paragraph",
    ),
    pytest.param(
        "- a\n\n  ```py\n  x = 1\n  ```",
        '<ul>\n<li><p>a</p>\n<pre class="code"><code>x = 1\n</code></pre>\n</li>\n</ul>\n',
        id="fence_inside_a_list_item",
    ),
    pytest.param(
        "```text\n# not a heading\n<b>&\n```",
        '<pre class="code"><code># not a heading\n&lt;b&gt;&amp;\n</code></pre>\n',
        id="fence_kept_verbatim_and_escaped",
    ),
    pytest.param(
        "~~~\nopen to the end", '<pre class="code"><code>open to the end\n</code></pre>\n',
        id="unclosed_fence_runs_to_the_end",
    ),
    pytest.param(
        "| A | `b|c` |\n|---|:-:|\n| 1 | **2** |\n| 3 |",
        '<table class="md-table">\n<thead>\n<tr><th>A</th><th><code>b|c</code></th></tr>\n'
        "</thead>\n<tbody>\n<tr><td>1</td><td><strong>2</strong></td></tr>\n"
        "<tr><td>3</td><td></td></tr>\n</tbody>\n</table>\n",
        id="table",
    ),
    pytest.param(
        "> quoted\n> *more*", "<blockquote>\n<p>quoted\n<em>more</em></p>\n</blockquote>\n",
        id="blockquote",
    ),
    pytest.param("above\n\n---\n\nbelow", "<p>above</p>\n<hr>\n<p>below</p>\n", id="rule"),
    pytest.param("", "", id="nothing"),
]  # fmt: skip


@pytest.mark.parametrize("text, expected", MARKDOWN)
def test_render_markdown_gives(viewer, text, expected):
    assert viewer.render_markdown(text) == expected


# Untrusted text that tries to put its own markup, script or link target on the page.
INJECTIONS = [
    pytest.param("<script>alert(1)</script>", id="script_tag"),
    pytest.param('<img src=x onerror="alert(1)">', id="img_onerror"),
    pytest.param("<div>\n\n**a**\n\n</div>", id="html_block_around_markdown"),
    pytest.param("[x](javascript:alert(1))", id="javascript_link"),
    pytest.param("[x](JaVaScRiPt:alert(1))", id="javascript_link_mixed_case"),
    pytest.param("[x](java\tscript:alert(1))", id="javascript_link_with_a_tab"),
    pytest.param("[x](data:text/html;base64,PHNjcmlwdD4=)", id="data_link"),
    pytest.param("[x](vbscript:msgbox)", id="vbscript_link"),
    pytest.param("[x](//evil.example)", id="protocol_relative_link"),
    pytest.param("[x](/\\evil.example)", id="backslash_link"),
    pytest.param('[x](https://a.example/"onmouseover="alert(1))', id="quote_in_href"),
    pytest.param("[<b>x</b>](https://a.example)", id="markup_in_link_text"),
    pytest.param("`</code><script>x</script>`", id="markup_in_code_span"),
    pytest.param('```"><script>x</script>\ny\n```', id="markup_in_fence_info"),
    pytest.param("# <script>x</script>", id="markup_in_heading"),
    pytest.param("| <i>a</i> |\n|---|\n| <img src=x> |", id="markup_in_table"),
    pytest.param("- <iframe src=x>\n  > <svg onload=x>", id="markup_in_list_and_quote"),
    pytest.param("a\x00b <u>c</u>", id="nul_byte"),
]

ALLOWED_TAGS = {
    "p", "h3", "h4", "h5", "h6", "strong", "em", "code", "pre", "a", "ul", "ol", "li",
    "table", "thead", "tbody", "tr", "th", "td", "blockquote", "hr", "details",
    "summary", "span", "div",
}  # fmt: skip
ALLOWED_ATTRIBUTES = {"href", "start", "class", "id", "data-level"}


class _Markup(HTMLParser):
    """Collects the tags and attributes of an HTML fragment."""

    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


def markup_of(fragment):
    """The tags of ``fragment``, each with its attributes as a dict."""
    parser = _Markup()
    parser.feed(fragment)
    parser.close()
    return parser.tags


@pytest.mark.parametrize("render", ["render_markdown", "render_folded_markdown"])
@pytest.mark.parametrize("text", INJECTIONS)
def test_markdown_lets_no_markup_or_link_target_of_the_text_through(viewer, render, text):
    fragment = getattr(viewer, render)(text * 40)  # long enough to fold, when it can
    for tag, attrs in markup_of(fragment):
        assert tag in ALLOWED_TAGS
        assert set(attrs) <= ALLOWED_ATTRIBUTES
        href = attrs.get("href")
        assert href is None or re.match(r"(https?://|/[^/\\]|\.\.?/|#)", href), href
    assert "<script" not in fragment
    assert "\x00" not in fragment


def test_markdown_shows_an_unsafe_link_as_the_text_it_was(viewer):
    assert viewer.render_markdown("[x](javascript:alert(1))") == (
        "<p>[x](javascript:alert(1))</p>\n"
    )


def test_markdown_escapes_quotes_and_ampersands_as_the_other_texts_are(viewer):
    nasty = "<u>&\"'"
    assert viewer.render_markdown(nasty) == f"<p>{html.escape(nasty)}</p>\n"


@pytest.mark.parametrize(
    "size, words",
    [(0, "0 B"), (1023, "1023 B"), (1024, "1.0 KB"), (12_700, "12 KB"), (2_200_000, "2148 KB")],
)
def test_text_size_in_words(viewer, size, words):
    assert viewer._size_words(size) == words


def section(title, size, body, level=2):
    """A folded section as the page gives it: closed, its heading and size as summary."""
    return (
        f'<details class="fold" data-level="{level}"><summary>'
        f'<span class="fold-title">{title}</span> <span class="fold-size">· {size}</span>'
        f"</summary>\n{body}</details>\n"
    )


FILLER = "word " * 500  # 2.5 KB of prose: makes a text long enough to fold


def test_a_long_text_folds_into_its_sections_with_the_lead_open(viewer):
    text = (
        f"Lead line.\n\n## The ask\n\nShort.\n\n## The plan\n\n{FILLER}\n\n"
        "### Part one\n\nOne.\n\n# Embedded document\n\nTwo.\n"
    )
    plan_size = viewer._size_words(len(f"## The plan\n\n{FILLER}\n\n### Part one\n\nOne.\n\n"))
    assert viewer.render_folded_markdown(text) == (
        "<p>Lead line.</p>\n"
        + section("The ask", "20 B", "<p>Short.</p>\n")
        + section(
            "The plan", plan_size,
            f"<p>{FILLER.strip()}</p>\n" + section("Part one", "20 B", "<p>One.</p>\n", 3),
        )
        + section("Embedded document", "26 B", "<p>Two.</p>\n", 1)
    )  # fmt: skip


def test_a_folded_section_size_counts_bytes_not_characters(viewer):
    text = f"## é\n\n{'é' * 1500}\n"
    assert '<span class="fold-size">· 2.9 KB</span>' in viewer.render_folded_markdown(text)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("## The ask\n\nShort.\n\n## The plan\n\nShort too.", id="short"),
        pytest.param(FILLER * 2, id="long_without_headings"),
        pytest.param(f"```\n## not a heading\n{FILLER}\n```", id="headings_only_in_a_fence"),
    ],
)
def test_a_text_that_is_short_or_has_no_headings_does_not_fold(viewer, text):
    assert viewer.render_folded_markdown(text) == viewer.render_markdown(text)
    assert "<details" not in viewer.render_folded_markdown(text)


def test_a_text_whose_headings_are_all_deep_folds_at_its_shallowest(viewer):
    folded = viewer.render_folded_markdown(f"### A\n\n{FILLER}\n\n#### B\n\nb\n")
    assert folded.startswith('<details class="fold" data-level="3">')
    assert '<details class="fold" data-level="4">' in folded


def test_a_short_log_is_one_preformatted_block(viewer):
    assert viewer.render_log("a <b>\nc") == "<pre>a &lt;b&gt;\nc</pre>\n"


def test_a_long_log_folds_behind_its_last_line_and_size(viewer):
    """The last non-blank line is where a test runner prints its summary ("1 failed, 2608 passed")."""
    log = "x\n" * viewer.LONG_LOG_LINES + "last <line>\n\n"
    assert viewer.render_log(log) == (
        '<details class="fold log"><summary><code class="fold-title">last &lt;line&gt;</code>'
        f' <span class="fold-size">· 53 B, {viewer.LONG_LOG_LINES + 2} lines</span></summary>\n'
        f"<pre>{html.escape(log)}</pre>\n</details>\n"
    )


def test_a_log_long_in_bytes_but_not_lines_folds_too(viewer):
    assert viewer.render_log("x" * viewer.LONG_TEXT_BYTES).startswith("<details")


# ----------------------------------------------------- long texts on the pages: reading mode

LONG_PROMPT = f"# Task\n\nDo it.\n\n## The ask\n\n{FILLER}\n\n## How to end\n\nEnd.\n"


def reading_ids(page):
    """Every id on the page, and every in-page link target, in page order."""
    tags = markup_of(page)
    ids = [attrs["id"] for _, attrs in tags if "id" in attrs]
    targets = [attrs["href"][1:] for tag, attrs in tags if attrs.get("href", "").startswith("#")]
    return ids, targets


def long_step(viewer):
    """A step whose prompt, plan, output and check note are all long."""
    produced = {
        "plan": LONG_PROMPT,
        "output": "....F [ 2%]\n" * 40,
        "notes": ["a *note*", "`code`"],
        "aligned": "yes",
    }
    checks = (viewer.Check("tests", False, "the tests fail:\n" + "E   bad\n" * 40),)
    return step_detail(viewer, LONG_PROMPT, produced, checks=checks)


def test_a_long_prompt_is_a_readable_block_with_a_read_and_a_close_link(viewer):
    page = render_step(viewer, long_step(viewer))
    assert (
        "<h2>Asked</h2>\n"
        '<p class="read-link" id="step-asked-place"><a href="#step-asked">⤢ read</a></p>\n'
        '<div id="step-asked" class="markdown readable">\n'
        '<p class="reading-close"><a href="#step-asked-place">✕ close</a></p>\n'
        + viewer.render_folded_markdown(LONG_PROMPT)
        + "</div>\n"
    ) in page


def test_the_step_page_gives_each_long_text_its_own_reading_mode(viewer):
    page = render_step(viewer, long_step(viewer))
    ids, targets = reading_ids(page)
    assert len(ids) == len(set(ids))
    assert set(targets) <= set(ids)
    readable = [attrs["id"] for _, attrs in markup_of(page)
                if "readable" in attrs.get("class", "").split()]  # fmt: skip
    assert readable == ["step-asked", "produced-plan", "produced-output", "check-1-note"]
    for block in readable:
        assert f'<a href="#{block}">⤢ read</a>' in page
        assert f'<a href="#{block}-place">✕ close</a>' in page


def test_the_step_page_renders_produced_text_as_markdown_and_output_as_a_log(viewer):
    page = render_step(viewer, long_step(viewer))
    assert '<dt>aligned</dt><dd class="markdown"><p>yes</p>\n</dd>\n' in page
    assert (
        '<dt>notes</dt><dd class="markdown"><ul>\n<li>a <em>note</em></li>\n'
        "<li><code>code</code></li>\n</ul>\n</dd>\n"
    ) in page
    output = page[page.index('id="produced-output"') :]
    assert output.index('<details class="fold log">') < output.index("<pre>....F [ 2%]\n")


def test_produced_keys_that_slug_alike_get_ids_of_their_own(viewer):
    produced = {"a b": LONG_PROMPT, "a-b": LONG_PROMPT, "<>": LONG_PROMPT}
    page = render_step(viewer, step_detail(viewer, produced=produced))
    ids, targets = reading_ids(page)
    assert [i for i in ids if i.startswith("produced-") and not i.endswith("-place")] == [
        "produced-a-b", "produced-a-b-2", "produced-field",
    ]  # fmt: skip
    assert len(ids) == len(set(ids)) and set(targets) <= set(ids)


def test_a_short_text_has_no_reading_link(viewer):
    page = render_step(viewer, step_detail(viewer, "short", {"plan": "short"}))
    body = page.split("</style>")[1]
    assert "read-link" not in body and "readable" not in body


def test_a_long_request_on_the_run_page_has_a_reading_mode(viewer):
    page = render_run(viewer, run_detail(viewer, request=LONG_PROMPT))
    assert (
        '<dt>Request</dt><dd><p class="read-link" id="run-request-place">'
        '<a href="#run-request">⤢ read</a></p>\n'
        '<div id="run-request" class="markdown readable">\n'
        '<p class="reading-close"><a href="#run-request-place">✕ close</a></p>\n'
    ) in page
    ids, targets = reading_ids(page)
    assert len(ids) == len(set(ids)) and set(targets) <= set(ids)


def test_the_stylesheet_opens_every_fold_of_a_text_in_reading_mode(viewer):
    css = re.sub(r"\s+", " ", viewer.STYLESHEET)
    assert ".readable:target {" in css
    assert ".readable:target details::details-content {" in css
    assert ".readable:target .reading-close { display: block;" in css


def test_get_step_page_shows_a_long_prompt_folded_with_its_reading_mode(home, port):
    make_run_db(home, runs=[{}], steps=[{"asked": LONG_PROMPT}])
    status, _, body = fetch(port, "/runs/7/steps/1")
    page = body.decode("utf-8")
    assert status == 200
    assert '<span class="fold-title">The ask</span>' in page
    assert '<a href="#step-asked">⤢ read</a>' in page
    assert "<script" not in page

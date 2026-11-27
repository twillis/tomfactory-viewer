"""Hello-world observability pages for the factory.

Serves five pages. The home page, at ``/``, says hello and shows how many runs
the factory has recorded, plus the outcome and reason of the most recent run;
it shows first the run that holds the line, not ended and not queued: its id, the
first words of its request and the step it is on now. The runs page, at ``/runs``,
lists every run, newest first, and marks the run that holds the line. The run page, at
``/runs/<id>``, shows one run, its steps and its latest activity, the 20 newest
events of the run; until the run has ended it also says which step the run is on
now and reloads itself every 5 seconds. The step page, at
``/runs/<id>/steps/<step id>``, shows one step in full: what it was asked, what
it produced, its checks and its events. The Costs page, at ``/costs``, shows per
codebase what each run cost, by phase and per 100 lines of code changed, and the
trend over the latest accepted runs. Uses only the Python standard library.

The home page also draws a board, one card per recent run in a column by stage
group, queued runs in line, first in line first, and the run page a pipeline strip, the run's stages left to right. Both come
from the stages the factory publishes, through its own command line (``factory
status --brief --read-only`` and ``factory show <id> --json --read-only``), not
from the database: the viewer keeps no copy of the factory's step tables, and the
factory, read-only, changes nothing in its home.

There are three layers: data (``read_*``), presentation (``render_*``) and HTTP
(``_Handler``). The data layer hands the presentation layer one ``PageData``,
``RunsPageData``, ``RunPageData``, ``StepPageData`` or ``CostsPageData``, and for the board and the
strip the ``Card``s or ``Stage``s the factory published; the presentation layer
never reads the database, runs the factory or reads the clock.
"""

import argparse
import html
import json
import os
import re
import sqlite3
import statistics
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from enum import Enum
from itertools import groupby
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple


def db_path() -> Path:
    """Return the path of the factory database, read from the environment now."""
    home = os.environ.get("TOMFACTORY_HOME")
    if not home:
        return Path("~/.tomfactory").expanduser() / "factory.db"
    return Path(home) / "factory.db"


# The one rule for whether a run has ended: it has an outcome. Stored, no outcome is
# NULL or ''; the data layer reads both as "". Change the rule here, in both forms.
_NOT_ENDED_SQL = "outcome IS NULL OR outcome = ''"  # a WHERE condition on ``runs``


def _ended(outcome: str) -> bool:
    """Whether a run with this outcome, as read, has ended."""
    return outcome != ""


# The run that holds the line: not ended, and not queued behind it (the factory's
# FR-161). Change the rule here, in both forms.
QUEUED = "queued"  # the state of a run waiting its turn
_HOLDS_LINE_SQL = f"({_NOT_ENDED_SQL}) AND state IS NOT 'queued'"  # a WHERE condition on ``runs``


def _holds_line(state: str, outcome: str) -> bool:
    """Whether a run with this state and outcome, as read, holds the line."""
    return not _ended(outcome) and state != QUEUED


class LatestRun(NamedTuple):
    """What the page knows about the most recent run."""

    outcome: str  # "" until the run has ended
    reason: str  # "" until the run has ended

    @property
    def ended(self) -> bool:
        """Whether the run has ended: it has an outcome."""
        return _ended(self.outcome)


class Unreadable(Enum):
    """Marks a fact that could not be read from the database."""

    UNREADABLE = "unreadable"


UNREADABLE = Unreadable.UNREADABLE


class RunSummary(NamedTuple):
    """What the runs page knows about one run, and the rules that follow from it."""

    id: int
    state: str
    outcome: str  # "" until the run has ended
    request: str  # the full text
    created_at: datetime | None  # UTC-aware; None if it could not be parsed
    ended_at: datetime | None  # UTC-aware; None if absent or not parseable

    @property
    def ended(self) -> bool:
        """Whether the run has ended: it has an outcome."""
        return _ended(self.outcome)

    @property
    def holds_line(self) -> bool:
        """Whether this run holds the line: not ended and not queued."""
        return _holds_line(self.state, self.outcome)

    @property
    def status(self) -> str:
        """The outcome once the run has ended, its state until then."""
        return self.outcome if self.ended else self.state

    def duration(self, now: datetime) -> timedelta | None:
        """How long the run took, or has been running as of ``now``; None if unknown."""
        if self.created_at is None:
            return None
        if self.ended:
            if self.ended_at is None:
                return None
            span = self.ended_at - self.created_at
        else:
            span = now - self.created_at
        return max(span, timedelta(0))


class RunsPageData(NamedTuple):
    """Everything the runs page shows: the data layer's hand-off to presentation."""

    runs: tuple[RunSummary, ...] | Unreadable  # in the order to show them
    read_at: datetime  # UTC-aware; when the read was made


class Check(NamedTuple):
    """One check the factory ran on a step."""

    name: str
    passed: bool
    note: str = ""  # why it failed, or its output; often "" when it passed


class StepSummary(NamedTuple):
    """What the run page knows about one step, and the rules that follow from it."""

    id: int
    name: str
    persona: str  # "" when the step has none
    attempt: int
    started_at: datetime | None  # UTC-aware; None if it could not be parsed
    ended_at: datetime | None  # UTC-aware; None if absent or not parseable
    passed: bool | None  # None until the step finishes
    checks: tuple[Check, ...] | Unreadable  # in the order they ran; () if none stored

    @property
    def finished(self) -> bool:
        """Whether the step has finished: it has a result."""
        return self.passed is not None

    def duration(self, now: datetime) -> timedelta | None:
        """How long the step took, or has been running as of ``now``; None if unknown."""
        if self.started_at is None:
            return None
        if self.finished:
            if self.ended_at is None:
                return None
            span = self.ended_at - self.started_at
        else:
            span = now - self.started_at
        return max(span, timedelta(0))


def _step_now(newest: StepSummary | None) -> StepSummary | None:
    """The step a run that has not ended is on now: its newest step, if unfinished."""
    return None if newest is None or newest.finished else newest


class OpenRun(NamedTuple):
    """What the home page knows about the run that holds the line."""

    id: int
    request: str  # the full text
    step: StepSummary | None  # the step it is on now; None if none, or steps unreadable


class PageData(NamedTuple):
    """Everything the page shows: what the data layer hands to the presentation layer."""

    count: int | Unreadable  # number of rows in ``runs``
    latest: LatestRun | None | Unreadable  # None only when ``runs`` has no rows
    open_run: OpenRun | None | Unreadable = None  # None only when no run holds the line


class RunDetail(NamedTuple):
    """What the run page knows about its run: the summary plus the rest."""

    summary: RunSummary
    target: str
    branch: str  # "" when the run has none
    reason: str  # "" when the run has none
    attempt_limit: int


class Event(NamedTuple):
    """One thing the factory recorded happening during a run."""

    id: int
    at: datetime | None  # UTC-aware; None if it could not be parsed
    kind: str
    summary: str


LATEST_EVENTS = 20  # how many of a run's newest events the run page shows


class RunPageData(NamedTuple):
    """Everything the run page shows: the data layer's hand-off to presentation."""

    run_id: int  # the id asked for
    run: RunDetail | None | Unreadable  # None only when ``runs`` has no such row
    steps: tuple[StepSummary, ...] | Unreadable  # in the order to show them
    events: tuple[Event, ...] | Unreadable  # the newest LATEST_EVENTS of the run, newest first
    read_at: datetime  # UTC-aware; when the read was made

    @property
    def live(self) -> bool:
        """Whether the run was read and has not ended."""
        return isinstance(self.run, RunDetail) and not self.run.summary.ended

    @property
    def current_step(self) -> StepSummary | None:
        """The step a live run is on now: its newest step, if that has not finished."""
        if not self.live or self.steps is UNREADABLE or not self.steps:
            return None
        return _step_now(self.steps[-1])


class StepDetail(NamedTuple):
    """What the step page knows about its step: the summary plus the rest."""

    summary: StepSummary
    asked: str
    produced: dict | Unreadable  # keys in stored order; {} if nothing is stored


class StepPageData(NamedTuple):
    """Everything the step page shows: the data layer's hand-off to presentation."""

    run_id: int  # the run id asked for
    step_id: int  # the step id asked for
    step: StepDetail | None | Unreadable  # None only when that run has no such step
    events: tuple[Event, ...] | Unreadable  # in the order to show them
    read_at: datetime  # UTC-aware; when the read was made


TREND_RUNS = 10  # accepted runs in each window of a codebase's trend

# Which phase a step's cost counts towards, by the step's name; every other step is "review".
DESIGN_STEPS = frozenset({
    "plan", "check_plan", "amend_plan", "specify", "clarify", "tasks", "analyze",
    "recheck_plan", "merge_questions", "spike_plan", "answer_question",
})
DESIGN_STEP_PREFIX = "dialogue_"  # the dialogue's speakers
BUILD_STEPS = frozenset({"write_tests", "mend_tests", "tidy_tests", "build", "tidy_code", "probe"})


def step_phase(name: str) -> str:
    """Return "design", "build" (tests and build) or "review" (review and docs)."""
    if name in DESIGN_STEPS or name.startswith(DESIGN_STEP_PREFIX):
        return "design"
    if name in BUILD_STEPS:
        return "build"
    return "review"


class ChangeSize(NamedTuple):
    """How many lines a run changed, from its ``change_size`` event: added plus removed."""

    code: int
    tests: int
    docs: int


class RunCost(NamedTuple):
    """What the Costs page knows about one run, and the rules that follow from it."""

    id: int
    target: str
    kind: str  # runs.run_kind; "" if NULL
    state: str
    outcome: str  # "" until the run has ended
    created_at: datetime | None  # UTC-aware; None if it could not be parsed
    design: float
    build: float  # tests and build
    review: float  # review and docs
    size: ChangeSize | None  # None: no change_size event, or a malformed one
    questions: int  # questions the operator answered

    @property
    def ended(self) -> bool:
        """Whether the run has ended: it has an outcome."""
        return _ended(self.outcome)

    @property
    def status(self) -> str:
        """The outcome once the run has ended, its state until then."""
        return self.outcome if self.ended else self.state

    @property
    def total(self) -> float:
        """What the run cost, every phase together."""
        return self.design + self.build + self.review

    @property
    def per_100_lines(self) -> float | None:
        """What each 100 lines of code changed cost; None if no code change is known."""
        if self.size is None or self.size.code == 0:
            return None
        return self.total * 100 / self.size.code


class Trend(NamedTuple):
    """A median over a codebase's recent accepted runs, and over the ones before them."""

    recent: float | None  # median over the recent window's measured runs; None if none
    recent_runs: int  # accepted runs in the recent window
    recent_measured: int  # of those, the runs with a value: what the median is over
    before: float | None
    before_runs: int
    before_measured: int


def _median(values: list[float]) -> float | None:
    """The median of ``values``; None if there are none."""
    return statistics.median(values) if values else None


def _measured_values(
    window: list[RunCost], value: Callable[[RunCost], float | None]
) -> list[float]:
    """The values of the runs in ``window`` that have one."""
    values = [value(run) for run in window]
    return [measured for measured in values if measured is not None]


def _trend(runs: tuple[RunCost, ...], value: Callable[[RunCost], float | None]) -> Trend:
    """The trend of ``value`` over the accepted ``runs`` (newest first): the newest
    ``TREND_RUNS`` against the ``TREND_RUNS`` before them. Each window counts all its
    accepted runs. Its median is over the runs whose value is not None."""
    accepted = [run for run in runs if run.outcome == "accepted"]
    recent_window = accepted[:TREND_RUNS]
    before_window = accepted[TREND_RUNS : 2 * TREND_RUNS]
    recent = _measured_values(recent_window, value)
    before = _measured_values(before_window, value)
    return Trend(
        _median(recent), len(recent_window), len(recent),
        _median(before), len(before_window), len(before),
    )


class Codebase(NamedTuple):
    """One codebase's costed runs, and the trends that follow from them."""

    target: str
    runs: tuple[RunCost, ...]  # newest first

    @property
    def cost_trend(self) -> Trend:
        """The median cost per run."""
        return _trend(self.runs, lambda run: run.total)

    @property
    def per_100_trend(self) -> Trend:
        """The median cost per 100 lines of code changed."""
        return _trend(self.runs, lambda run: run.per_100_lines)


class CostsPageData(NamedTuple):
    """Everything the Costs page shows: the data layer's hand-off to presentation."""

    codebases: tuple[Codebase, ...] | Unreadable  # in the order to show them


def _connect() -> sqlite3.Connection:
    """Open the factory database read-only, so it is never created or changed."""
    return sqlite3.connect(db_path().resolve().as_uri() + "?mode=ro", uri=True)


# The forms a stored timestamp takes: whole seconds, or with a fraction of a second.
_TIME_FORMATS = ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_time(value) -> datetime | None:
    """Return the UTC-aware time a stored timestamp names, or None if it names none."""
    if not isinstance(value, str):
        return None
    for time_format in _TIME_FORMATS:
        try:
            parsed = datetime.strptime(value, time_format)
        except ValueError:
            continue
        return parsed.replace(tzinfo=timezone.utc)
    return None


def _parse_json(value, kind: type):
    """Return the ``kind`` a stored JSON column holds: ``kind()`` for NULL.

    ``UNREADABLE`` if the value is not text, not JSON, or JSON of another kind.
    """
    if value is None:
        return kind()
    if not isinstance(value, str):
        return UNREADABLE
    try:
        parsed = json.loads(value)
    except (ValueError, RecursionError):
        return UNREADABLE
    return parsed if isinstance(parsed, kind) else UNREADABLE


def _parse_checks(value) -> tuple[Check, ...] | Unreadable:
    """Return the checks a stored ``steps.checks`` value names; ``()`` for NULL."""
    items = _parse_json(value, list)
    if items is UNREADABLE:
        return UNREADABLE
    checks = []
    for item in items:
        if not isinstance(item, dict):
            return UNREADABLE
        name = item.get("name")
        passed = item.get("passed")
        note = item.get("note")
        if not isinstance(name, str) or not isinstance(passed, bool):
            return UNREADABLE
        checks.append(Check(name, passed, note if isinstance(note, str) else ""))
    return tuple(checks)


# The columns of ``steps`` that make a ``StepSummary``, in the order it takes them.
_STEP_COLUMNS = "id, name, persona, attempt, started_at, ended_at, passed, checks"


def _step_summary(row) -> StepSummary:
    """Return the summary of a ``steps`` row that starts with ``_STEP_COLUMNS``."""
    return StepSummary(
        row[0],
        row[1] or "",
        row[2] or "",
        row[3],
        _parse_time(row[4]),
        _parse_time(row[5]),
        None if row[6] is None else bool(row[6]),
        _parse_checks(row[7]),
    )


# The columns of ``events`` that make an ``Event``, in the order it takes them.
_EVENT_COLUMNS = "id, at, kind, summary"


def _event(row) -> Event:
    """Return the event of an ``events`` row that starts with ``_EVENT_COLUMNS``."""
    return Event(row[0], _parse_time(row[1]), row[2] or "", row[3] or "")


def _read_one_and_its_rows(one_sql: str, params: tuple, *rows_sql: str) -> tuple:
    """Read one row, then each set of rows under it, over one read-only connection.

    Every statement takes ``params`` and runs inside one read transaction, so they
    describe the same moment. Returns ``(row, rows, ...)``, one ``rows`` for each
    of ``rows_sql``, in order: all ``UNREADABLE`` if the one row could not be read;
    ``(None, (), ...)`` if there is no such row, no rows statement then being run.
    Otherwise each rows statement is tried on its own: one that could not be read
    is ``UNREADABLE`` for itself only.
    """
    unreadable = (UNREADABLE,) * (1 + len(rows_sql))
    try:
        conn = _connect()
    except sqlite3.Error:
        return unreadable
    try:
        try:
            conn.execute("BEGIN")
            row = conn.execute(one_sql, params).fetchone()
        except sqlite3.Error:
            return unreadable
        if row is None:
            return (None,) + ((),) * len(rows_sql)
        result = [row]
        for sql in rows_sql:
            try:
                result.append(conn.execute(sql, params).fetchall())
            except sqlite3.Error:
                result.append(UNREADABLE)
        return tuple(result)
    finally:
        conn.close()


def _read_step_now(conn: sqlite3.Connection, run_id: int) -> StepSummary | None:
    """Read the step a run is on now; None if there is none or the steps are unreadable."""
    try:
        row = conn.execute(
            f"SELECT {_STEP_COLUMNS} FROM steps WHERE run_id = ? ORDER BY id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    return _step_now(None if row is None else _step_summary(row))


def read_page_data() -> PageData:
    """Read everything the page shows, over one read-only connection.

    The database is opened read-only, so it is never created or changed. All three
    facts are read inside one read transaction, so they describe the same moment. A
    fact that could not be read is ``UNREADABLE``; ``latest`` is None only when the
    ``runs`` table was read and has no rows, ``open_run`` only when it was read and
    no run holds the line. The open run's step is None if its steps could not
    be read, as on the run page.
    """
    try:
        conn = _connect()
    except sqlite3.Error:
        return PageData(UNREADABLE, UNREADABLE, UNREADABLE)
    try:
        try:
            conn.execute("BEGIN")
        except sqlite3.Error:
            return PageData(UNREADABLE, UNREADABLE, UNREADABLE)

        count: int | Unreadable
        try:
            count = int(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
        except sqlite3.Error:
            count = UNREADABLE

        latest: LatestRun | None | Unreadable
        try:
            row = conn.execute(
                "SELECT outcome, reason FROM runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            latest = None if row is None else LatestRun(row[0] or "", row[1] or "")
        except sqlite3.Error:
            latest = UNREADABLE

        open_run: OpenRun | None | Unreadable
        try:
            row = conn.execute(
                f"SELECT id, request FROM runs WHERE {_HOLDS_LINE_SQL} "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        except sqlite3.Error:
            open_run = UNREADABLE
        else:
            open_run = None if row is None else OpenRun(
                row[0], row[1] or "", _read_step_now(conn, row[0])
            )

        return PageData(count, latest, open_run)
    finally:
        conn.close()


def read_runs_page_data() -> RunsPageData:
    """Read every run, highest id first, over one read-only connection.

    One statement is run, so the rows describe one moment. If the database, the
    ``runs`` table or any column the page needs could not be read, ``runs`` is
    ``UNREADABLE``; an empty table gives an empty tuple.
    """
    read_at = datetime.now(timezone.utc)
    try:
        conn = _connect()
    except sqlite3.Error:
        return RunsPageData(UNREADABLE, read_at)
    try:
        rows = conn.execute(
            "SELECT id, state, outcome, request, created_at, ended_at "
            "FROM runs ORDER BY id DESC"
        ).fetchall()
    except sqlite3.Error:
        return RunsPageData(UNREADABLE, read_at)
    finally:
        conn.close()
    runs = tuple(
        RunSummary(
            row[0],
            row[1] or "",
            row[2] or "",
            row[3] or "",
            _parse_time(row[4]),
            _parse_time(row[5]),
        )
        for row in rows
    )
    return RunsPageData(runs, read_at)


def read_run_page_data(run_id: int) -> RunPageData:
    """Read one run, its steps, lowest id first, and its newest events, highest id first.

    All are read over one read-only connection inside one read transaction, so
    they describe the same moment. If the run could not be read, ``run``, ``steps``
    and ``events`` are all ``UNREADABLE``. ``run`` is None only when the ``runs``
    table was read and has no row with that id; the steps and events are then not
    read and both are empty. Steps that could not be read are ``UNREADABLE`` and
    keep the run and the events; events that could not be read are ``UNREADABLE``
    and keep the run and the steps. At most ``LATEST_EVENTS`` events are read.
    """
    read_at = datetime.now(timezone.utc)
    run, steps, events = _read_one_and_its_rows(
        "SELECT id, state, outcome, request, created_at, ended_at, "
        "target, branch, reason, attempt_limit FROM runs WHERE id = ?",
        (run_id,),
        f"SELECT {_STEP_COLUMNS} FROM steps WHERE run_id = ? ORDER BY id",
        f"SELECT {_EVENT_COLUMNS} FROM events WHERE run_id = ? "
        f"ORDER BY id DESC LIMIT {LATEST_EVENTS}",
    )
    if run is not None and run is not UNREADABLE:
        run = RunDetail(
            RunSummary(
                run[0],
                run[1] or "",
                run[2] or "",
                run[3] or "",
                _parse_time(run[4]),
                _parse_time(run[5]),
            ),
            run[6] or "",
            run[7] or "",
            run[8] or "",
            run[9],
        )
    if steps is not UNREADABLE:
        steps = tuple(_step_summary(step) for step in steps)
    if events is not UNREADABLE:
        events = tuple(_event(event) for event in events)
    return RunPageData(run_id, run, steps, events, read_at)


def read_step_page_data(run_id: int, step_id: int) -> StepPageData:
    """Read one step of one run and its events, lowest event id first.

    Both are read over one read-only connection inside one read transaction, so
    they describe the same moment. If the step could not be read, ``step`` and
    ``events`` are both ``UNREADABLE``. ``step`` is None only when the ``steps``
    table was read and has no row with that id for that run; the events are then
    not read and ``events`` is empty. If only the events could not be read, the
    step is kept and ``events`` is ``UNREADABLE``.
    """
    read_at = datetime.now(timezone.utc)
    step, events = _read_one_and_its_rows(
        f"SELECT {_STEP_COLUMNS}, asked, produced FROM steps "
        "WHERE id = ? AND run_id = ?",
        (step_id, run_id),
        f"SELECT {_EVENT_COLUMNS} FROM events "
        "WHERE step_id = ? AND run_id = ? ORDER BY id",
    )
    if step is not None and step is not UNREADABLE:
        step = StepDetail(_step_summary(step), step[8] or "", _parse_json(step[9], dict))
    if events is not UNREADABLE:
        events = tuple(_event(event) for event in events)
    return StepPageData(run_id, step_id, step, events, read_at)


def _lines_changed(part) -> int | None:
    """Lines added plus removed in one part of a change size; None if malformed."""
    if not isinstance(part, dict):
        return None
    added = part.get("added")
    removed = part.get("removed")
    for count in (added, removed):
        if not isinstance(count, int) or isinstance(count, bool):
            return None
    return added + removed


def _parse_change_size(value) -> ChangeSize | None:
    """Return the size a ``change_size`` event's payload gives; None if malformed."""
    payload = _parse_json(value, dict)
    if payload is UNREADABLE:
        return None
    code = _lines_changed(payload.get("code"))
    tests = _lines_changed(payload.get("tests"))
    docs = _lines_changed(payload.get("docs"))
    if code is None or tests is None or docs is None:
        return None
    return ChangeSize(code, tests, docs)


def read_costs_page_data() -> CostsPageData:
    """Read every run with a recorded cost, grouped by codebase, over one read-only
    connection.

    All four statements run inside one read transaction, so they describe the same
    moment. If any of them, or the database, could not be read, ``codebases`` is
    ``UNREADABLE``. Runs are newest first, and codebases ordered by their newest run.
    """
    try:
        conn = _connect()
    except sqlite3.Error:
        return CostsPageData(UNREADABLE)
    try:
        conn.execute("BEGIN")
        runs = conn.execute(
            "SELECT id, target, run_kind, state, outcome, created_at FROM runs "
            "WHERE id IN (SELECT run_id FROM steps WHERE cost_estimate IS NOT NULL) "
            "ORDER BY id DESC"
        ).fetchall()
        step_costs = conn.execute(
            "SELECT run_id, name, SUM(cost_estimate) FROM steps "
            "WHERE cost_estimate IS NOT NULL GROUP BY run_id, name"
        ).fetchall()
        sizes = conn.execute(
            "SELECT run_id, payload FROM events WHERE kind = 'change_size' ORDER BY id"
        ).fetchall()
        questions = conn.execute(
            "SELECT run_id, COUNT(*) FROM questions "
            "WHERE answered_by = 'operator' GROUP BY run_id"
        ).fetchall()
    except sqlite3.Error:
        return CostsPageData(UNREADABLE)
    finally:
        conn.close()

    phases_by_run: dict[int, dict[str, float]] = {}
    for run_id, name, cost in step_costs:
        phases = phases_by_run.setdefault(run_id, {"design": 0.0, "build": 0.0, "review": 0.0})
        phases[step_phase(name or "")] += cost

    # Rows are in id order, so a run's newest event is the one kept.
    size_by_run = {run_id: _parse_change_size(payload) for run_id, payload in sizes}
    questions_by_run = dict(questions)

    runs_by_target: dict[str, list[RunCost]] = {}
    for run_id, target, kind, state, outcome, created_at in runs:
        phases = phases_by_run[run_id]
        run = RunCost(
            id=run_id,
            target=target or "",
            kind=kind or "",
            state=state or "",
            outcome=outcome or "",
            created_at=_parse_time(created_at),
            design=phases["design"],
            build=phases["build"],
            review=phases["review"],
            size=size_by_run.get(run_id),
            questions=questions_by_run.get(run_id, 0),
        )
        runs_by_target.setdefault(run.target, []).append(run)

    codebases = tuple(
        Codebase(target, tuple(target_runs)) for target, target_runs in runs_by_target.items()
    )
    return CostsPageData(codebases)


def factory_path() -> Path:
    """Return the folder of the factory's code, read from the environment now.

    ``TOMFACTORY_PATH`` names it; unset or empty, it is the ``tomfactory`` folder
    beside this repository's folder.
    """
    path = os.environ.get("TOMFACTORY_PATH")
    if not path:
        return Path(__file__).resolve().parent.parent / "tomfactory"
    return Path(path)


FACTORY_TIMEOUT = 30  # seconds the factory's command may take before it is unreadable


def _read_factory(*args: str):
    """Run the factory's command line with ``args`` and return the JSON it printed.

    The factory finds its home as the viewer finds the database, from
    ``TOMFACTORY_HOME``, which is passed on as it is. ``UNREADABLE`` if the command
    could not be run, timed out, failed, or printed something that is not JSON.
    """
    command = ["uv", "run", "--project", str(factory_path()), "python", "-m", "factory"]
    try:
        done = subprocess.run(
            [*command, *args], capture_output=True, text=True, timeout=FACTORY_TIMEOUT
        )
    except (OSError, subprocess.SubprocessError):
        return UNREADABLE
    if done.returncode != 0:
        return UNREADABLE
    try:
        return json.loads(done.stdout)
    except (ValueError, RecursionError):
        return UNREADABLE


class Stage(NamedTuple):
    """One stage of a run, as the factory publishes it (its FR-145)."""

    name: str  # a step's name, or an operator's wait: answers, agreement, approval
    by: str  # the step's persona, "code", or "operator" for a wait
    group: str  # planning, waiting, building or reviewing
    state: str  # done, current, to-come, failed or skipped
    tries: int  # how many times the step ran; 0 for a wait


def _parse_stages(value) -> tuple[Stage, ...] | Unreadable:
    """Return the stages a published ``stages`` list names; UNREADABLE if malformed."""
    if not isinstance(value, list):
        return UNREADABLE
    stages = []
    for item in value:
        if not isinstance(item, dict):
            return UNREADABLE
        *words, tries = (item.get(field) for field in Stage._fields)
        if not all(isinstance(word, str) for word in words):
            return UNREADABLE
        if not isinstance(tries, int) or isinstance(tries, bool):
            return UNREADABLE
        stages.append(Stage(*words, tries))
    return tuple(stages)


def read_stages(run_id: int) -> tuple[Stage, ...] | Unreadable:
    """Read the stages the factory publishes for one run: ``factory show <id> --json``,
    read-only, so the factory changes nothing in its home (its FR-146)."""
    view = _read_factory("show", str(run_id), "--json", "--read-only")
    if not isinstance(view, dict):
        return UNREADABLE
    return _parse_stages(view.get("stages"))


class Card(NamedTuple):
    """What the board knows about one run, and the rules that follow from it."""

    id: int
    state: str
    outcome: str  # "" until the run has ended
    request: str  # its first words, as the factory gives them
    stages: tuple[Stage, ...]

    @property
    def ended(self) -> bool:
        """Whether the run has ended: it has an outcome."""
        return _ended(self.outcome)

    @property
    def status(self) -> str:
        """The outcome once the run has ended, its state until then."""
        return self.outcome if self.ended else self.state

    @property
    def current(self) -> Stage | None:
        """The stage the run is at: the step it is on or the wait it waits at."""
        return next((stage for stage in self.stages if stage.state == "current"), None)

    @property
    def column(self) -> str:
        """The board's column: done once ended; queued while it waits its turn;
        waiting whenever it waits for the operator, a question included; otherwise
        the group of the stage it is at."""
        if self.ended:
            return "done"
        if self.state == QUEUED:
            return "queued"
        if self.state == "awaiting_approval":
            return "waiting"
        if self.current is not None:
            return self.current.group
        return "planning" if self.state == "planning" else "building"


def in_line(cards: tuple[Card, ...]) -> tuple[Card, ...]:
    """The queued runs among ``cards``, first in line first: the lowest id is next."""
    queued = [card for card in cards if card.column == "queued"]
    return tuple(sorted(queued, key=lambda card: card.id))


def _card(run) -> Card | Unreadable:
    """Return the card for one run in ``factory status --brief``; UNREADABLE if malformed."""
    if not isinstance(run, dict):
        return UNREADABLE
    fields = ("id", "state", "outcome", "request_words")
    run_id, state, outcome, request = (run.get(field) for field in fields)
    if not isinstance(run_id, int) or isinstance(run_id, bool):
        return UNREADABLE
    if not isinstance(state, str) or not isinstance(request, str):
        return UNREADABLE
    if outcome is not None and not isinstance(outcome, str):
        return UNREADABLE
    stages = _parse_stages(run.get("stages"))
    if stages is UNREADABLE:
        return UNREADABLE
    return Card(run_id, state, outcome or "", request, stages)


def read_board() -> tuple[Card, ...] | Unreadable:
    """Read the factory's ten most recent runs, newest first, as a board needs them:
    ``factory status --brief``, without any step's prompt.

    ``UNREADABLE`` if the command could not be read or any run in it is malformed.
    """
    runs = _read_factory("status", "--brief", "--read-only")
    if not isinstance(runs, list):
        return UNREADABLE
    cards = tuple(_card(run) for run in runs)
    return UNREADABLE if UNREADABLE in cards else cards


REFRESH_SECONDS = 5  # how often the page of a run that has not ended reloads itself


# The one stylesheet, inlined in every page's head so each page is whole on its own:
# nothing to fetch on a live page's reload, and a saved page keeps its look. Outcome
# colours and symbols key off the data-status and data-result attributes, which hold
# the word shown, so the word itself is always on the page and colour is never alone.
STYLESHEET = """\
:root {
  color-scheme: light dark;
  --bg: #f7f6f2; --surface: #ffffff; --sunken: #f0eee8;
  --text: #1f2328; --muted: #646a73; --faint: #8b9099;
  --rule: #e2dfd7; --rule-strong: #cfcbc1;
  --accent: #0e6b6b;
  --ok: #1a7f37; --bad: #b42318; --attn: #9a6700; --live: #0b5cad; --neutral: #646a73;
  --sans: system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  --mono: ui-monospace, "SF Mono", "Cascadia Mono", "JetBrains Mono", Menlo, Consolas,
    "DejaVu Sans Mono", monospace;
  --fs-xs: 0.75rem; --fs-sm: 0.8125rem; --fs-md: 0.9375rem; --fs-lg: 1.125rem;
  --fs-xl: 1.5rem;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #131518; --surface: #1a1d21; --sunken: #101215;
    --text: #e4e2dd; --muted: #9ba1a9; --faint: #737982;
    --rule: #2a2e34; --rule-strong: #3a3f46;
    --accent: #5cc6c0;
    --ok: #56c271; --bad: #f2776c; --attn: #d9ad3c; --live: #6cb2ff; --neutral: #9ba1a9;
  }
}
*, *::before, *::after { box-sizing: border-box; }
html { background: var(--bg); }
body {
  margin: 0 auto; max-width: 84rem; padding: 1.75rem 2rem 4rem;
  font: var(--fs-md)/1.5 var(--sans); color: var(--text); background: var(--bg);
  border-top: 3px solid var(--accent);
  font-variant-numeric: tabular-nums;
}
h1 {
  font-size: var(--fs-xl); font-weight: 650; letter-spacing: -0.01em;
  margin: 0 0 1.25rem; line-height: 1.25;
}
h2 {
  font-size: var(--fs-sm); font-weight: 650; text-transform: uppercase;
  letter-spacing: 0.06em; color: var(--muted);
  margin: 2.25rem 0 0.6rem; padding-bottom: 0.35rem; border-bottom: 1px solid var(--rule);
}
p { margin: 0.4rem 0; max-width: 80ch; }
a { color: var(--accent); text-decoration-thickness: 1px; text-underline-offset: 2px; }
a:hover { text-decoration-thickness: 2px; }
strong { font-weight: 650; }
pre, code, .run-id, .run-created, .run-duration, .step-attempt, .step-duration,
.step-checks, .step-started, .step-ended, .event-time, .event-kind, .check-name, #run-branch, #run-target,
#run-attempt-limit, #step-name, #step-attempt, #step-duration, #run-count {
  font-family: var(--mono); font-size: var(--fs-sm);
}

/* Facts about one run or one step: a two-column list. */
dl#run, dl#step {
  display: grid; grid-template-columns: max-content minmax(0, 1fr);
  align-items: baseline; gap: 0.35rem 1.5rem; margin: 0 0 1.5rem; padding: 1rem 1.25rem;
  background: var(--surface); border: 1px solid var(--rule); border-radius: 6px;
}
dl#step { width: fit-content; min-width: min(100%, 28rem); }
dl#run dt, dl#step dt { color: var(--muted); font-size: var(--fs-sm); }
dl#run dd, dl#step dd { margin: 0; min-width: 0; overflow-wrap: anywhere; }
#run-request:not(:target) {
  max-width: 80ch; max-height: 13.5rem; overflow: auto; padding: 0.5rem 0.75rem;
  background: var(--sunken); border: 1px solid var(--rule); border-radius: 4px;
}
#run-reason { max-width: 80ch; }

/* Tables: dense rows, quiet rules, numbers right-aligned. */
table {
  width: 100%; border-collapse: collapse; background: var(--surface);
  border: 1px solid var(--rule); border-radius: 6px; font-size: var(--fs-md);
}
th {
  text-align: left; font-size: var(--fs-xs); font-weight: 650; color: var(--muted);
  text-transform: uppercase; letter-spacing: 0.05em; white-space: nowrap;
  padding: 0.5rem 0.75rem; border-bottom: 1px solid var(--rule-strong);
  background: var(--sunken); position: sticky; top: 0;
}
td {
  padding: 0.35rem 0.75rem; border-bottom: 1px solid var(--rule); vertical-align: baseline;
}
td a { text-decoration: none; }
td a:hover { text-decoration: underline; }
tbody tr:last-child td { border-bottom: 0; }
tbody tr:hover td { background: color-mix(in srgb, var(--accent) 5%, transparent); }
.run-id, .run-created, .run-duration, .step-attempt, .step-duration, .event-time,
.step-started, .step-ended, .run-status, .step-result, .check-result { white-space: nowrap; }
.run-duration, .step-attempt, .step-duration { text-align: right; }
table#runs th:nth-child(5), table#steps th:nth-child(3), table#steps th:nth-child(6) {
  text-align: right;
}
.run-request, .event-summary { overflow-wrap: anywhere; }
.run-request { max-width: 60ch; }
.run-created, .event-time { color: var(--muted); }
.event-time { width: 1%; }
.event-kind { color: var(--muted); white-space: nowrap; width: 1%; }
.step-persona { color: var(--muted); }
.step-name { white-space: nowrap; }
.step-checks { color: var(--faint); font-size: var(--fs-xs); line-height: 1.6; }
.check-failed { color: var(--bad); font-weight: 650; }
.check-failed::before { content: "\\2717\\00a0"; }
.check-name { width: 1%; white-space: nowrap; }
.check-result { width: 1%; }
table.costs .num { text-align: right; white-space: nowrap; }
.trend { margin: 0.3rem 0; }

/* Outcome words: a colour, a symbol and the word itself. */
[data-status], [data-result] { font-weight: 600; }
[data-status]::before, [data-result]::before {
  display: inline-block; width: 1.1em; text-align: center; margin-right: 0.3em;
}
[data-status="accepted"], [data-status="answered"],
[data-result="passed"] { color: var(--ok); }
[data-status="accepted"]::before, [data-status="answered"]::before,
[data-result="passed"]::before { content: "\\2713"; }
[data-status="rejected"], [data-result="failed"] { color: var(--bad); }
[data-status="rejected"]::before, [data-result="failed"]::before { content: "\\2717"; }
[data-status="needs-me"] { color: var(--attn); }
[data-status="needs-me"]::before { content: "!"; }
[data-status="inconclusive"] { color: var(--neutral); }
[data-status="inconclusive"]::before { content: "?"; }
[data-status="queued"] { color: var(--neutral); }
[data-status="queued"]::before { content: "\\25cb"; }
[data-status="planning"], [data-status="awaiting_approval"], [data-status="working"],
[data-result="not finished"] { color: var(--live); }
[data-status="planning"]::before, [data-status="awaiting_approval"]::before,
[data-status="working"]::before, [data-result="not finished"]::before { content: "\\25cf"; }
tr:has([data-result="failed"]) td:first-child,
tr:has([data-status="rejected"]) td:first-child {
  box-shadow: inset 3px 0 0 var(--bad);
}
tr:has([data-status="needs-me"]) td:first-child { box-shadow: inset 3px 0 0 var(--attn); }
tr:has(mark) td, tr:has([data-result="not finished"]) td {
  background: color-mix(in srgb, var(--live) 7%, transparent);
}
mark { background: none; color: inherit; }

/* Long text: comfortable measure, scrolled inside its box instead of stretching. */
pre {
  margin: 0; padding: 0.75rem 1rem; max-height: 28rem; overflow: auto;
  white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.45;
  background: var(--sunken); border: 1px solid var(--rule); border-radius: 6px;
  tab-size: 4;
}
pre:empty { display: none; }
#step-asked:empty::before { content: "(empty)"; color: var(--faint); font-style: italic; }
dl#step-produced { margin: 0; }
dl#step-produced dt {
  font-family: var(--mono); font-size: var(--fs-sm); color: var(--muted);
  margin: 0.9rem 0 0.3rem;
}
dl#step-produced dt:first-child { margin-top: 0; }
dl#step-produced dd { margin: 0; max-width: 100ch; }
.check-note pre { max-height: 18rem; padding: 0.5rem 0.75rem; font-size: var(--fs-xs); }

/* Markdown: prose at a readable measure, code in its own scrolled box. */
.markdown { max-width: 100ch; }
.markdown > :first-child { margin-top: 0; }
.markdown p, .markdown li, .markdown blockquote { max-width: 80ch; }
.markdown p { margin: 0.5rem 0; }
.markdown ul, .markdown ol { margin: 0.4rem 0; padding-left: 1.5rem; max-width: 80ch; }
.markdown li { margin: 0.2rem 0; }
.markdown li > p { margin: 0.25rem 0; }
.markdown h3, .markdown h4, .markdown h5, .markdown h6 {
  margin: 1.1rem 0 0.4rem; line-height: 1.3; font-weight: 650;
}
.markdown h3 { font-size: var(--fs-lg); }
.markdown h4 { font-size: var(--fs-md); }
.markdown h5, .markdown h6 { font-size: var(--fs-sm); color: var(--muted); }
.markdown code {
  padding: 0.05em 0.3em; background: var(--sunken); border: 1px solid var(--rule);
  border-radius: 3px; font-size: 0.875em; overflow-wrap: anywhere;
}
.markdown pre.code {
  margin: 0.5rem 0; white-space: pre; overflow-wrap: normal; font-size: var(--fs-sm);
}
.markdown pre.code code {
  padding: 0; background: none; border: 0; font-size: inherit; overflow-wrap: normal;
}
.markdown blockquote {
  margin: 0.5rem 0; padding: 0.1rem 0 0.1rem 0.9rem; color: var(--muted);
  border-left: 3px solid var(--rule-strong);
}
.markdown hr { border: 0; border-top: 1px solid var(--rule); margin: 1rem 0; }
.markdown table.md-table {
  display: block; width: max-content; max-width: 100%; overflow-x: auto; margin: 0.5rem 0;
}
.markdown .md-table th {
  position: static; text-transform: none; letter-spacing: 0; white-space: normal;
  font-size: var(--fs-sm); color: var(--text);
}
.markdown .md-table td { vertical-align: top; font-size: var(--fs-sm); }

/* Folds: a long text's sections, closed, so its outline shows at a glance; a long
   log behind its last line. Each summary says how much is folded. */
details.fold {
  margin: 0.3rem 0; padding: 0 0.9rem; max-width: 100ch;
  background: var(--surface); border: 1px solid var(--rule); border-radius: 6px;
}
details.fold[open] { padding-bottom: 0.6rem; }
details.fold details.fold { background: var(--bg); }
details.fold > summary {
  display: flex; align-items: baseline; gap: 0.5rem; margin: 0 -0.9rem;
  padding: 0.4rem 0.9rem; cursor: pointer; list-style: none; border-radius: 6px;
}
details.fold > summary::-webkit-details-marker { display: none; }
details.fold > summary::before { content: "\\25b8"; flex: none; width: 0.8em; color: var(--faint); }
details.fold[open] > summary::before { content: "\\25be"; }
details.fold > summary:hover { background: color-mix(in srgb, var(--accent) 6%, transparent); }
details.fold[open] > summary {
  margin-bottom: 0.5rem; border-bottom: 1px solid var(--rule); border-radius: 6px 6px 0 0;
}
.fold-title { font-weight: 650; min-width: 0; }
.fold-size {
  flex: none; font-family: var(--mono); font-size: var(--fs-xs); color: var(--faint);
  white-space: nowrap;
}
details.log { padding: 0; max-width: none; }
details.log[open] { padding-bottom: 0; }
details.log > summary { margin: 0; }
details.log[open] > summary { margin: 0; }
details.log > summary .fold-title {
  font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
details.log > pre { border: 0; border-radius: 0 0 6px 6px; }

/* Reading mode: a long text's "read" link targets its block, which then covers the
   page on its own, every fold open; "close" goes back to where the block was. */
.read-link { margin: 0 0 0.35rem; font-size: var(--fs-xs); }
.read-link a { font-weight: 600; text-decoration: none; }
.reading-close { display: none; }
html:has(.readable:target) { overflow: hidden; }
.readable:target {
  position: fixed; inset: 0; z-index: 10; overflow: auto; margin: 0;
  max-width: none; max-height: none; border: 0; border-radius: 0;
  padding: 0 max(1.25rem, calc((100% - 74ch) / 2)) 4rem;
  background: var(--bg); color: var(--text); font-size: 1.0625rem; line-height: 1.65;
}
.readable:target .reading-close { display: block; position: sticky; top: 0; z-index: 1;
  max-width: none; margin: 0 0 1rem; padding: 0.75rem 0; text-align: right;
  font-size: var(--fs-sm); background: var(--bg); border-bottom: 1px solid var(--rule);
}
.readable:target details::details-content { content-visibility: visible; display: block; }
.readable:target details.fold {
  max-width: none; padding: 0; background: none; border: 0; border-radius: 0;
}
.readable:target details.fold > summary {
  margin: 1.75rem 0 0.5rem; padding: 0 0 0.3rem; cursor: default;
  font-size: var(--fs-lg); border-bottom: 1px solid var(--rule); border-radius: 0;
}
.readable:target details.fold details.fold > summary {
  margin-top: 1.25rem; font-size: var(--fs-md); border-bottom: 0;
}
.readable:target details.fold > summary::before { content: none; }
.readable:target details.fold > summary:hover { background: none; }
.readable:target details.log > summary { margin: 0 0 0.5rem; font-size: var(--fs-sm); }
.readable:target pre { max-height: none; }
.readable:target .markdown, .readable:target p, .readable:target li { max-width: none; }

/* One-line notices: what is running now, what is missing, what could not be read. */
#open-run, #current-step {
  padding: 0.6rem 0.9rem; margin: 0 0 1rem; max-width: none;
  background: color-mix(in srgb, var(--live) 8%, var(--surface));
  border: 1px solid color-mix(in srgb, var(--live) 30%, var(--rule));
  border-left: 3px solid var(--live); border-radius: 6px;
}
#open-run::before, #current-step::before {
  content: "\\25cf\\00a0"; color: var(--live);
}
#no-current-step, #latest-run-not-ended { color: var(--muted); margin: 0 0 1rem; }
[id$="-unavailable"], #run-not-found, #step-not-found {
  padding: 0.6rem 0.9rem; max-width: none; color: var(--text);
  background: color-mix(in srgb, var(--attn) 10%, var(--surface));
  border: 1px solid color-mix(in srgb, var(--attn) 35%, var(--rule));
  border-left: 3px solid var(--attn); border-radius: 6px;
}
[id$="-unavailable"]::before, #run-not-found::before, #step-not-found::before {
  content: "!\\00a0"; color: var(--attn); font-weight: 700;
}
[id^="no-"]:not(#no-current-step) { color: var(--muted); font-style: italic; }
#runs-link { font-weight: 600; }
#run-count { font-size: var(--fs-lg); }

/* The pipeline strip: a run's stages left to right, in their groups. Each stage
   shows its state as a symbol and a word; the colour only repeats them. */
#pipeline, #pipeline ol, .cards { list-style: none; margin: 0; padding: 0; }
#pipeline { display: flex; flex-wrap: wrap; gap: 0.75rem 1.25rem; margin-bottom: 1.5rem; }
.stage-group-name, .board-column h3 {
  display: block; font-size: var(--fs-xs); font-weight: 650; color: var(--muted);
  text-transform: uppercase; letter-spacing: 0.05em; margin: 0 0 0.3rem;
}
.stage-group ol { display: flex; flex-wrap: wrap; gap: 0.35rem; }
.stage {
  display: flex; flex-direction: column; min-width: 7.5rem; padding: 0.35rem 0.6rem;
  background: var(--surface); border: 1px solid var(--rule);
  border-top: 3px solid var(--rule-strong); border-radius: 4px; line-height: 1.35;
}
.stage-name { font-family: var(--mono); font-size: var(--fs-sm); font-weight: 600; }
.stage-by { color: var(--muted); font-size: var(--fs-xs); }
.stage-state { font-size: var(--fs-xs); font-weight: 600; }
.stage-state::before { display: inline-block; width: 1.1em; text-align: center; }
[data-stage="done"] { border-top-color: var(--ok); }
[data-stage="done"] .stage-state { color: var(--ok); }
[data-stage="done"] .stage-state::before { content: "\\2713"; }
[data-stage="current"] {
  border-top-color: var(--live); border-color: color-mix(in srgb, var(--live) 45%, var(--rule));
  background: color-mix(in srgb, var(--live) 9%, var(--surface));
}
[data-stage="current"] .stage-state { color: var(--live); }
[data-stage="current"] .stage-state::before { content: "\\25cf"; }
[data-stage="to-come"] { background: transparent; border-style: dashed; border-top-style: solid; }
[data-stage="to-come"] .stage-name { color: var(--muted); font-weight: 500; }
[data-stage="to-come"] .stage-state { color: var(--faint); }
[data-stage="to-come"] .stage-state::before { content: "\\25cb"; }
[data-stage="failed"] { border-top-color: var(--bad); }
[data-stage="failed"] .stage-state { color: var(--bad); }
[data-stage="failed"] .stage-state::before { content: "\\2717"; }
[data-stage="skipped"] { background: transparent; border-top-color: var(--rule); }
[data-stage="skipped"] .stage-name { color: var(--faint); text-decoration: line-through; }
[data-stage="skipped"] .stage-state { color: var(--faint); }
[data-stage="skipped"] .stage-state::before { content: "\\2013"; }

/* The board: one column per stage group, one card per run. What waits on the
   operator is the column that matters most, so it is marked out. */
#board {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(12rem, 1fr));
  gap: 0.75rem; margin-bottom: 1.5rem;
}
.board-column {
  padding: 0.6rem 0.7rem; background: var(--sunken);
  border: 1px solid var(--rule); border-radius: 6px; min-width: 0;
}
#column-waiting {
  background: color-mix(in srgb, var(--attn) 9%, var(--surface));
  border-color: color-mix(in srgb, var(--attn) 40%, var(--rule));
  border-top: 3px solid var(--attn);
}
#column-waiting h3 { color: var(--attn); }
.column-count { font-family: var(--mono); color: var(--faint); margin-left: 0.25rem; }
.cards { display: flex; flex-direction: column; gap: 0.4rem; }
.card {
  padding: 0.45rem 0.6rem; background: var(--surface); border: 1px solid var(--rule);
  border-radius: 4px; line-height: 1.35; overflow-wrap: anywhere;
}
.card > a { font-family: var(--mono); font-size: var(--fs-sm); font-weight: 650; }
.card-place {
  font-family: var(--mono); font-size: var(--fs-xs); color: var(--muted); margin-right: 0.25rem;
}
.card-status { font-size: var(--fs-xs); margin-left: 0.25rem; }
.card-stage { display: block; font-size: var(--fs-sm); margin-top: 0.2rem; }
.card-request { display: block; color: var(--muted); font-size: var(--fs-sm); margin-top: 0.2rem; }
.no-cards { color: var(--faint); font-style: italic; font-size: var(--fs-sm); }
.more-cards { font-size: var(--fs-sm); margin-top: 0.5rem; }
@media (max-width: 40rem) {
  body { padding: 1.25rem 1rem 3rem; }
  .stage { min-width: 6rem; }
}
"""


def _document(title: str, body: str, refresh: int | None = None) -> str:
    """Return a full HTML document; ``body`` is lines each ending in a newline.

    With ``refresh``, the document asks to be reloaded after that many seconds.
    """
    reload = "" if refresh is None else f'<meta http-equiv="refresh" content="{refresh}">\n'
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        f"{reload}"
        f"<title>{title}</title>\n"
        f"<style>\n{STYLESHEET}</style>\n"
        "</head>\n"
        "<body>\n"
        f"{body}"
        "</body>\n"
        "</html>\n"
    )


def _status_hook(status: str) -> str:
    """Return the attribute the stylesheet colours a run's outcome or state by."""
    return f' data-status="{html.escape(status)}"'


def _result_hook(result: str) -> str:
    """Return the attribute the stylesheet colours a step's or check's result by."""
    return f' data-result="{html.escape(result)}"'


def _render_latest(latest: LatestRun | None | Unreadable) -> str:
    """Return the page lines for the latest run, each ending in a newline."""
    if latest is UNREADABLE:
        return (
            '<p id="latest-run-unavailable">Latest run unavailable: '
            "could not read outcome and reason from the runs table</p>\n"
        )
    if latest is None:
        return ""
    if not latest.ended:
        return '<p id="latest-run-not-ended">Latest run has not ended yet</p>\n'
    lines = (
        '<p>Latest run outcome: <strong id="latest-run-outcome"'
        f'{_status_hook(latest.outcome)}>{html.escape(latest.outcome)}</strong></p>\n'
    )
    if latest.reason != "":
        lines += (
            '<p>Latest run reason: <span id="latest-run-reason">'
            f"{html.escape(latest.reason)}</span></p>\n"
        )
    return lines


def _render_open_run(open_run: OpenRun | None | Unreadable) -> str:
    """Return the page line for the run that holds the line; nothing if there is none."""
    if open_run is None:
        return ""
    if open_run is UNREADABLE:
        return (
            '<p id="open-run-unavailable">Open run unavailable: '
            "could not read the runs table</p>\n"
        )
    step = _current_step_phrase(open_run.id, open_run.step)
    return (
        f'<p id="open-run">Run <a href="/runs/{open_run.id}">{open_run.id}</a> '
        f"has not ended: {html.escape(_first_words(open_run.request))}. {step}</p>\n"
    )


# The board's columns, left to right: each group's key, as the factory publishes it,
# and its heading. "queued" is the factory's run state, a run waiting its turn;
# "done" is the board's own: a run that has ended.
BOARD_COLUMNS = (
    ("queued", "Queued"),
    ("planning", "Planning"),
    ("waiting", "Waiting on you"),
    ("building", "Building"),
    ("reviewing", "Reviewing"),
    ("done", "Done"),
)
COLUMN_NAMES = dict(BOARD_COLUMNS)
DONE_SHOWN = 5  # how many of the newest ended runs the board's Done column shows


def _stage_label(stage: Stage) -> str:
    """Return a stage's name as shown: an operator's wait is "your approval" and so on."""
    return f"your {stage.name}" if stage.by == "operator" else stage.name


def _card_stage(card: Card) -> str:
    """Return what a card says of the stage its run is at; "" for none."""
    stage = card.current
    if stage is None or card.ended:
        return ""
    if stage.by == "operator":
        return f"waits for {_stage_label(stage)}"
    return f"at {stage.name}"


def _render_card(card: Card, place: int | None = None) -> str:
    """Return the board's line for one run, ending in a newline; with ``place``, its
    place in line comes first."""
    place_line = ""
    if place is not None:
        place_line = f'<span class="card-place">Place {place}</span> '
    stage = _card_stage(card)
    stage_line = ""
    if stage:
        stage_line = f' <span class="card-stage">{html.escape(stage)}</span>'
    request = html.escape(_first_words(card.request))
    return (
        f'<li class="card" id="card-{card.id}">{place_line}'
        f'<a href="/runs/{card.id}">Run {card.id}</a> '
        f'<span class="card-status"{_status_hook(card.status)}>'
        f"{html.escape(card.status)}</span>{stage_line} "
        f'<span class="card-request">{request}</span></li>\n'
    )


def _render_column(key: str, items: list[str], more: bool) -> str:
    """Return the board's lines for one column, from its rendered card lines."""
    if items:
        listing = '<ol class="cards">\n' + "".join(items) + "</ol>\n"
    else:
        listing = '<p class="no-cards">Nothing here</p>\n'
    more_line = ""
    if more:
        more_line = '<p class="more-cards"><a href="/runs">All runs</a></p>\n'
    return (
        f'<section class="board-column" id="column-{key}">\n'
        f'<h3>{COLUMN_NAMES[key]} <span class="column-count">{len(items)}</span></h3>\n'
        f"{listing}{more_line}</section>\n"
    )


def _render_board(board: tuple[Card, ...] | Unreadable | None) -> str:
    """Return the page lines for the board, each ending in a newline; none if not read.

    The Queued column is in line order, each card with its place (1 is next). The
    others are newest first, as the factory gives them; the Done column keeps the
    newest ``DONE_SHOWN`` and links to every run when there are more.
    """
    if board is None:
        return ""
    if board is UNREADABLE:
        return (
            "<h2>Board</h2>\n"
            '<p id="board-unavailable">Board unavailable: '
            "could not run the factory's status command</p>\n"
        )
    columns = ""
    for key, _ in BOARD_COLUMNS:
        if key == "queued":
            queue = in_line(board)
            items = [_render_card(card, place) for place, card in enumerate(queue, start=1)]
            more = False
        else:
            cards = [card for card in board if card.column == key]
            shown = cards[:DONE_SHOWN] if key == "done" else cards
            items = [_render_card(card) for card in shown]
            more = len(shown) < len(cards)
        columns += _render_column(key, items, more)
    return '<h2>Board</h2>\n<div id="board">\n' + columns + "</div>\n"


def render_page(
    data: PageData, board: tuple[Card, ...] | Unreadable | None = None
) -> str:
    """Return the full HTML page for the given page data, and the board if read."""
    count, latest, open_run = data
    if count is UNREADABLE:
        status = (
            '<p id="run-count-unavailable">Run count unavailable: '
            f"no readable runs table in {html.escape(str(db_path()))}</p>"
        )
    else:
        status = f'<p>Runs recorded: <strong id="run-count">{count}</strong></p>'
    return _document(
        "tomfactory viewer",
        "<h1>Hello from the factory</h1>\n"
        f"{_render_open_run(open_run)}"
        f"{_render_board(board)}"
        '<p><a id="runs-link" href="/runs">All runs</a></p>\n'
        '<p><a id="costs-link" href="/costs">Costs</a></p>\n'
        f"{status}\n"
        f"{_render_latest(latest)}",
    )


REQUEST_WORDS = 10  # how many words of a request the runs page shows


def _first_words(text: str) -> str:
    """Return the first ``REQUEST_WORDS`` words of ``text``, with … if there were more."""
    words = text.split()
    shown = " ".join(words[:REQUEST_WORDS])
    return shown + "…" if len(words) > REQUEST_WORDS else shown


def _format_time(dt: datetime | None) -> str:
    return "unknown" if dt is None else dt.strftime("%Y-%m-%d %H:%M:%S UTC")


def _format_duration(td: timedelta | None) -> str:
    """Return whole seconds as e.g. ``42s``, ``3m 7s``, ``2h 0m 7s`` or ``1d 0h 3m 7s``."""
    if td is None:
        return "unknown"
    minutes, seconds = divmod(max(int(td.total_seconds()), 0), 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = [(days, "d"), (hours, "h"), (minutes, "m"), (seconds, "s")]
    while len(parts) > 1 and parts[0][0] == 0:
        parts.pop(0)
    return " ".join(f"{amount}{unit}" for amount, unit in parts)


def _render_run_row(run: RunSummary, read_at: datetime) -> str:
    """Return the table line for one run, ending in a newline."""
    span = run.duration(read_at)
    duration = _format_duration(span)
    if span is not None and not run.ended:
        duration += " so far"
    status = html.escape(run.status)
    if run.holds_line:
        status = f"<mark>{status}</mark>"  # the run that holds the line stands out
    return (
        f'<tr id="run-{run.id}">'
        f'<td class="run-id"><a href="/runs/{run.id}">{run.id}</a></td>'
        f'<td class="run-status"{_status_hook(run.status)}>{status}</td>'
        f'<td class="run-request">{html.escape(_first_words(run.request))}</td>'
        f'<td class="run-created">{_format_time(run.created_at)}</td>'
        f'<td class="run-duration">{duration}</td>'
        "</tr>\n"
    )


def render_runs_page(data: RunsPageData) -> str:
    """Return the full HTML runs page for the given data, rows in the order given."""
    runs, read_at = data
    if runs is UNREADABLE:
        listing = (
            '<p id="runs-unavailable">Runs unavailable: '
            "could not read the runs table</p>\n"
        )
    elif not runs:
        listing = '<p id="no-runs">No runs recorded yet</p>\n'
    else:
        listing = (
            '<table id="runs">\n'
            "<thead>\n"
            "<tr><th>Id</th><th>Status</th><th>Request</th><th>Created</th>"
            "<th>Duration</th></tr>\n"
            "</thead>\n"
            "<tbody>\n"
            + "".join(_render_run_row(run, read_at) for run in runs)
            + "</tbody>\n"
            "</table>\n"
        )
    return _document("Runs - tomfactory viewer", "<h1>Runs</h1>\n" + listing)


def _render_check(check: Check) -> str:
    """Return one check's name, marked if the check failed."""
    name = html.escape(check.name)
    if check.passed:
        return f'<span class="check">{name}</span>'
    return f'<span class="check check-failed">{name} (failed)</span>'


def _check_result(check: Check) -> str:
    """Return ``passed`` or ``failed``."""
    return "passed" if check.passed else "failed"


def _step_result(step: StepSummary) -> str:
    """Return ``not finished``, ``passed`` or ``failed``."""
    if step.passed is None:
        return "not finished"
    return "passed" if step.passed else "failed"


def _step_duration(step: StepSummary, read_at: datetime) -> str:
    """Return the step's duration as text, ``so far`` if known and still growing."""
    span = step.duration(read_at)
    duration = _format_duration(span)
    if span is not None and not step.finished:
        duration += " so far"
    return duration


def _step_end(step: StepSummary) -> str:
    """Return when the step ended as text; empty while it has not finished."""
    if not step.finished:
        return ""
    return _format_time(step.ended_at)


def _step_link(run_id: int, step: StepSummary) -> str:
    """Return the step's name, linked to its page."""
    return f'<a href="/runs/{run_id}/steps/{step.id}">{html.escape(step.name)}</a>'


def _current_step_phrase(run_id: int, step: StepSummary | None) -> str:
    """Return the words saying which step a run is on, or that none is running."""
    if step is None:
        return "No step is running now"
    return f"Current step: {_step_link(run_id, step)}"


def _render_current_step(data: RunPageData) -> str:
    """Return the page line saying which step a live run is on; nothing otherwise."""
    if not data.live:
        return ""
    step = data.current_step
    phrase = _current_step_phrase(data.run_id, step)
    if step is None:
        return f'<p id="no-current-step">{phrase}</p>\n'
    return f'<p id="current-step">{phrase}, {_step_duration(step, data.read_at)}</p>\n'


def _render_step_row(run_id: int, step: StepSummary, read_at: datetime) -> str:
    """Return the table line for one step, ending in a newline."""
    if step.checks is UNREADABLE:
        checks = "unreadable"
    else:
        checks = ", ".join(_render_check(check) for check in step.checks)
    result = _step_result(step)
    return (
        f'<tr id="step-{step.id}">'
        f'<td class="step-name">{_step_link(run_id, step)}</td>'
        f'<td class="step-persona">{html.escape(step.persona)}</td>'
        f'<td class="step-attempt">{step.attempt}</td>'
        f'<td class="step-started">{_format_time(step.started_at)}</td>'
        f'<td class="step-ended">{_step_end(step)}</td>'
        f'<td class="step-duration">{_step_duration(step, read_at)}</td>'
        f'<td class="step-result"{_result_hook(result)}>{result}</td>'
        f'<td class="step-checks">{checks}</td>'
        "</tr>\n"
    )


def _render_steps(
    run_id: int, steps: tuple[StepSummary, ...] | Unreadable, read_at: datetime
) -> str:
    """Return the page lines for a run's steps, each ending in a newline."""
    if steps is UNREADABLE:
        return (
            '<p id="steps-unavailable">Steps unavailable: '
            "could not read the steps table</p>\n"
        )
    if not steps:
        return '<p id="no-steps">No steps recorded yet</p>\n'
    return (
        '<table id="steps">\n'
        "<thead>\n"
        "<tr><th>Name</th><th>Persona</th><th>Attempt</th><th>Started</th>"
        "<th>Ended</th><th>Duration</th><th>Result</th><th>Checks</th></tr>\n"
        "</thead>\n"
        "<tbody>\n"
        + "".join(_render_step_row(run_id, step, read_at) for step in steps)
        + "</tbody>\n"
        "</table>\n"
    )


def _render_run_facts(run: RunDetail) -> str:
    """Return the page lines describing the run itself, each ending in a newline."""
    summary = run.summary
    label = "Outcome" if summary.ended else "State"
    lines = (
        '<dl id="run">\n'
        + _render_request(summary.request)
        + f'<dt>Target</dt><dd id="run-target">{html.escape(run.target)}</dd>\n'
        f'<dt>Branch</dt><dd id="run-branch">{html.escape(run.branch) or "none"}</dd>\n'
        f'<dt>{label}</dt><dd id="run-status"{_status_hook(summary.status)}>'
        f"{html.escape(summary.status)}</dd>\n"
    )
    if summary.ended and run.reason != "":
        lines += f'<dt>Reason</dt><dd id="run-reason">{html.escape(run.reason)}</dd>\n'
    return (
        lines
        + f'<dt>Attempt limit</dt><dd id="run-attempt-limit">{run.attempt_limit}</dd>\n'
        "</dl>\n"
    )


def _render_request(request: str) -> str:
    """Return the run's request as Markdown, with a reading mode when it is long."""
    long = _render_long_markdown("run-request", request)
    if long is None:
        return (
            '<dt>Request</dt><dd id="run-request" class="markdown">'
            f"{render_markdown(request)}</dd>\n"
        )
    return f"<dt>Request</dt><dd>{long}</dd>\n"


def _stage_words(stage: Stage) -> str:
    """Return a stage's state in words: "to come"; "done, 2 tries" for one sent back."""
    words = stage.state.replace("-", " ")
    return f"{words}, {stage.tries} tries" if stage.tries > 1 else words


def _render_stage(stage: Stage) -> str:
    """Return the strip's line for one stage, ending in a newline."""
    by = "you" if stage.by == "operator" else stage.by
    return (
        f'<li class="stage" data-stage="{html.escape(stage.state)}">'
        f'<span class="stage-name">{html.escape(_stage_label(stage))}</span> '
        f'<span class="stage-by">{html.escape(by)}</span> '
        f'<span class="stage-state">{html.escape(_stage_words(stage))}</span></li>\n'
    )


def _render_pipeline(stages: tuple[Stage, ...] | Unreadable | None) -> str:
    """Return the page lines for a run's pipeline strip, each ending in a newline.

    Nothing if the stages were not read. Consecutive stages of one group share its
    heading, so a dialogue's waits read as "Waiting on you".
    """
    if stages is None:
        return ""
    heading = "<h2>Pipeline</h2>\n"
    if stages is UNREADABLE:
        return heading + (
            '<p id="pipeline-unavailable">Pipeline unavailable: '
            "could not run the factory's show command</p>\n"
        )
    if not stages:
        return heading + '<p id="no-pipeline">No stages published for this run</p>\n'
    groups = ""
    for group, members in groupby(stages, key=lambda stage: stage.group):
        name = html.escape(COLUMN_NAMES.get(group, group))
        groups += (
            f'<li class="stage-group" data-group="{html.escape(group)}">'
            f'<span class="stage-group-name">{name}</span><ol>\n'
            + "".join(map(_render_stage, members))
            + "</ol></li>\n"
        )
    return heading + '<ol id="pipeline">\n' + groups + "</ol>\n"


def render_run_page(
    data: RunPageData, stages: tuple[Stage, ...] | Unreadable | None = None
) -> str:
    """Return the full HTML page for one run, its steps and events in the order given,
    and its pipeline strip if its stages were read."""
    run_id, run, steps, events, read_at = data
    if run is None:
        return _document(
            "Run not found - tomfactory viewer",
            "<h1>Run not found</h1>\n"
            f'<p id="run-not-found">No run with id {run_id}</p>\n',
        )
    if run is UNREADABLE:
        body = (
            '<p id="run-unavailable">Run unavailable: '
            "could not read the runs table</p>\n"
        )
    else:
        body = (
            _render_run_facts(run)
            + _render_pipeline(stages)
            + _render_current_step(data)
            + _render_steps(run_id, steps, read_at)
            + "<h2>Latest activity</h2>\n"
            + _render_events(events)
        )
    return _document(
        f"Run {run_id} - tomfactory viewer",
        f"<h1>Run {run_id}</h1>\n" + body,
        refresh=REFRESH_SECONDS if data.live else None,
    )


# ------------------------------------------------------------------------- long texts
#
# A step's prompt, a plan and an agent's reply are Markdown; test output is a log.
# Both come from agents, so they are untrusted: every character of them is escaped,
# and the only markup on the page is the markup written here. A Markdown link keeps
# its target only if it is http(s) or relative.
#
# The renderer covers the subset the factory's texts use: headings, paragraphs,
# lists (nested), emphasis, inline code, fenced code, tables, block quotes, rules and
# links. It reads the text into blocks, each already HTML, then folds the blocks of a
# long text by its headings.

LONG_TEXT_BYTES = 2048  # a text this long folds by section and gets a reading mode
LONG_LOG_LINES = 20  # a log with more lines than this folds too, however few bytes

_HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*")
_FENCE = re.compile(r"( *)(`{3,}(?!.*`)|~{3,})(.*)")  # no ` after a ``` fence: inline code
_RULE = re.compile(r" {0,3}([-*_])(?: *\1){2,} *")
_QUOTE = re.compile(r" {0,3}> ?(.*)")
_LIST_ITEM = re.compile(r"( *)([-*+]|\d{1,9}[.)])(?:[ \t]+(.*))?")
_TABLE_DIVIDER = re.compile(r" *\|? *:?-+:? *(?:\| *:?-+:? *)*\|? *")

# Inline: a code span or a link, found before the rest of the text is escaped, so
# neither is emphasised inside nor broken by escaping.
_CODE_OR_LINK = re.compile(
    r"(?P<ticks>`+)(?P<code>.+?)(?<!`)(?P=ticks)(?!`)"
    r"|\[(?P<label>[^\[\]\n]+)\]\((?P<href>[^()\s]*)\)"
)
_PLACEHOLDER = re.compile(r"\x00(\d+)\x00")
# Emphasis is found in text already escaped, whose only markup is placeholders.
_STRONG = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_EM = re.compile(r"(?<![*\w])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![*\w])")
_EM_UNDERSCORE = re.compile(r"(?<!\w)_(?=[^\s_])(.+?)(?<=[^\s_])_(?!\w)")
_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*):")
_UNSAFE_IN_HREF = re.compile(r"[\x00-\x20\x7f\\]")


def _safe_href(href: str) -> str | None:
    """Return a link's target if it is http(s) or relative, else None.

    Whitespace, control characters and backslashes are refused outright: browsers
    drop or reinterpret them, so ``java\\tscript:`` or ``/\\host`` would not mean
    what they seem to. ``//host`` is refused as well: it leaves the site.
    """
    if not href or href.startswith("//") or _UNSAFE_IN_HREF.search(href):
        return None
    scheme = _SCHEME.match(href)
    if scheme and scheme.group(1).lower() not in ("http", "https"):
        return None
    return href


def _inline(text: str) -> str:
    """Return one paragraph's or cell's text as HTML: escaped, with its inline markup."""
    pieces = []

    def hold(markup: str) -> str:
        pieces.append(markup)
        return f"\x00{len(pieces) - 1}\x00"

    def code_or_link(match: re.Match) -> str:
        if match.group("ticks"):
            code = match.group("code")
            if code.startswith(" ") and code.endswith(" ") and code.strip():
                code = code[1:-1]
            return hold(f"<code>{html.escape(code)}</code>")
        href = _safe_href(match.group("href"))
        if href is None:
            return hold(html.escape(match.group(0)))
        return hold(f'<a href="{html.escape(href)}">{_inline(match.group("label"))}</a>')

    held = _CODE_OR_LINK.sub(code_or_link, text.replace("\x00", "�"))
    marked = html.escape(held)
    marked = _STRONG.sub(r"<strong>\1</strong>", marked)
    marked = _EM.sub(r"<em>\1</em>", marked)
    marked = _EM_UNDERSCORE.sub(r"<em>\1</em>", marked)
    return _PLACEHOLDER.sub(lambda m: pieces[int(m.group(1))], marked)


class _Block(NamedTuple):
    """One block of a Markdown text, rendered, with what folding needs to know of it."""

    html: str  # the block as HTML, ending in a newline
    size: int  # bytes of the Markdown it came from, with the blank lines after it
    level: int = 0  # a heading's level, 1 to 6; 0 for any other block
    title: str = ""  # a heading's text as HTML
    paragraph: bool = False  # a plain paragraph, which a tight list item unwraps


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _starts_block(lines: list[str], i: int) -> bool:
    """Whether ``lines[i]`` begins a block other than a paragraph, so ends one."""
    line = lines[i]
    return bool(
        _HEADING.fullmatch(line) or _FENCE.fullmatch(line) or _RULE.fullmatch(line)
        or _QUOTE.fullmatch(line) or _LIST_ITEM.fullmatch(line) or _starts_table(lines, i)
    )  # fmt: skip


def _starts_table(lines: list[str], i: int) -> bool:
    return (
        "|" in lines[i]
        and i + 1 < len(lines)
        and "|" in lines[i + 1]
        and _TABLE_DIVIDER.fullmatch(lines[i + 1]) is not None
    )


def _read_fence(lines: list[str], i: int) -> tuple[str, int]:
    """A fenced code block, kept verbatim; one never closed runs to the end."""
    indent, fence, _ = _FENCE.fullmatch(lines[i]).groups()  # the info string is not shown
    close = re.compile(rf" *{re.escape(fence[0])}{{{len(fence)},}} *")
    code, i = [], i + 1
    while i < len(lines) and not close.fullmatch(lines[i]):
        line = lines[i]
        code.append(line[min(len(indent), _indent(line)) :])
        i += 1
    body = "".join(f"{html.escape(line)}\n" for line in code)
    return f'<pre class="code"><code>{body}</code></pre>\n', i + 1


def _table_cells(line: str) -> list[str]:
    """Split a table row at its bars, except bars in code spans or written ``\\|``."""
    row = line.strip()
    row = row[1:] if row.startswith("|") else row
    row = row[:-1] if row.endswith("|") and not row.endswith("\\|") else row
    cells, cell, in_code = [], "", False
    for i, char in enumerate(row):
        if char == "`":
            in_code = not in_code
        if char == "|" and not in_code and (i == 0 or row[i - 1] != "\\"):
            cells.append(cell)
            cell = ""
        else:
            cell += char
    return [c.strip().replace("\\|", "|") for c in cells + [cell]]


def _read_table(lines: list[str], i: int) -> tuple[str, int]:
    header = _table_cells(lines[i])
    rows, i = [], i + 2
    while i < len(lines) and lines[i].strip() and "|" in lines[i]:
        cells = _table_cells(lines[i])
        rows.append((cells + [""] * len(header))[: len(header)])
        i += 1

    def row(cells: list[str], tag: str) -> str:
        return "<tr>" + "".join(f"<{tag}>{_inline(c)}</{tag}>" for c in cells) + "</tr>\n"

    return (
        '<table class="md-table">\n<thead>\n' + row(header, "th") + "</thead>\n<tbody>\n"
        + "".join(row(cells, "td") for cells in rows) + "</tbody>\n</table>\n",
        i,
    )  # fmt: skip


def _read_quote(lines: list[str], i: int) -> tuple[str, int]:
    """A block quote: its ``>`` lines, and lines that run on its last paragraph."""
    quoted = []
    while i < len(lines) and lines[i].strip():
        match = _QUOTE.fullmatch(lines[i])
        if match is None and _starts_block(lines, i):
            break
        quoted.append(lines[i].strip() if match is None else match.group(1))
        i += 1
    return f"<blockquote>\n{_render_blocks(quoted)}</blockquote>\n", i


def _read_list(lines: list[str], i: int) -> tuple[str, int]:
    """A list: items at the first item's indent and kind; deeper lines belong to an item."""
    first = _LIST_ITEM.fullmatch(lines[i])
    indent, ordered = len(first.group(1)), first.group(2)[0].isdigit()
    items = []
    while i < len(lines):
        item = _LIST_ITEM.fullmatch(lines[i])
        if not item or len(item.group(1)) != indent or item.group(2)[0].isdigit() != ordered:
            break
        content = indent + len(item.group(2)) + 1  # the column the item's text starts at
        body, i = [item.group(3) or ""], i + 1
        while i < len(lines):
            line = lines[i]
            if not line.strip():
                after = next((j for j in range(i, len(lines)) if lines[j].strip()), None)
                if after is None or _indent(lines[after]) <= indent:
                    break  # the blank line ends the item; a sibling may follow it
                body.append("")
            elif _indent(line) > indent:
                body.append(line[min(content, _indent(line)) :])
            elif body[-1].strip() and not _starts_block(lines, i):
                body.append(line.strip())  # a line running on the item's paragraph
            else:
                break
            i += 1
        items.append(body)
        while i < len(lines) and not lines[i].strip():
            i += 1
    tag = "ol" if ordered else "ul"
    start = int(first.group(2)[:-1]) if ordered else 1
    opening = f'<{tag} start="{start}">' if start != 1 else f"<{tag}>"
    return opening + "\n" + "".join(_list_item(body) for body in items) + f"</{tag}>\n", i


def _list_item(body: list[str]) -> str:
    blocks = _blocks(body)
    if len(blocks) == 1 and blocks[0].paragraph:
        return f"<li>{blocks[0].html[3:-5]}</li>\n"  # a tight item: no <p> around its text
    return "<li>" + "".join(block.html for block in blocks) + "</li>\n"


def _read_paragraph(lines: list[str], i: int) -> tuple[str, int]:
    text = [lines[i].strip()]
    i += 1
    while i < len(lines) and lines[i].strip() and not _starts_block(lines, i):
        text.append(lines[i].strip())
        i += 1
    return f"<p>{_inline(chr(10).join(text))}</p>\n", i


def _blocks(lines: list[str], sizes: list[int] | None = None) -> list[_Block]:
    """Read lines of Markdown into blocks; ``sizes`` are the lines' bytes, if counted."""
    blocks, i = [], 0
    while i < len(lines):
        line, start = lines[i], i
        if not line.strip():
            i += 1
            continue
        heading = _HEADING.fullmatch(line)
        level, title, paragraph = 0, "", False
        if heading:
            level, title = len(heading.group(1)), _inline(heading.group(2))
            tag = f"h{min(level + 2, 6)}"
            markup, i = f"<{tag}>{title}</{tag}>\n", i + 1
        elif _FENCE.fullmatch(line):
            markup, i = _read_fence(lines, i)
        elif _RULE.fullmatch(line):
            markup, i = "<hr>\n", i + 1
        elif _starts_table(lines, i):
            markup, i = _read_table(lines, i)
        elif _QUOTE.fullmatch(line):
            markup, i = _read_quote(lines, i)
        elif _LIST_ITEM.fullmatch(line):
            markup, i = _read_list(lines, i)
        else:
            (markup, i), paragraph = _read_paragraph(lines, i), True
        while i < len(lines) and not lines[i].strip():
            i += 1  # the blank lines after a block count towards its size
        size = sum(sizes[start:i]) if sizes else 0
        blocks.append(_Block(markup, size, level, title, paragraph))
    return blocks


def _render_blocks(lines: list[str]) -> str:
    return "".join(block.html for block in _blocks(lines))


def _text_blocks(text: str) -> list[_Block]:
    """Read a whole text into blocks, each knowing its size in bytes."""
    raw = text.replace("\x00", "�").splitlines(keepends=True)
    return _blocks([line.rstrip("\r\n") for line in raw], [len(line.encode()) for line in raw])


def render_markdown(text: str) -> str:
    """Return Markdown as HTML: every character of the text escaped, nothing folded.

    Headings become ``h3`` to ``h6``, below the page's own ``h1`` and ``h2``.
    """
    return "".join(block.html for block in _text_blocks(text))


def _size_words(size: int) -> str:
    """Return a size in bytes as e.g. ``850 B``, ``2.9 KB`` or ``12 KB``."""
    if size < 1024:
        return f"{size} B"
    kilobytes = size / 1024
    return f"{kilobytes:.1f} KB" if kilobytes < 10 else f"{round(kilobytes)} KB"


def _split_at(blocks: list[_Block], starts: Callable[[_Block], bool]) -> tuple:
    """Split blocks into those before the first that ``starts`` a fold, and the folds:
    each a heading and the blocks under it."""
    lead, folds = [], []
    for block in blocks:
        if starts(block):
            folds.append((block, []))
        elif folds:
            folds[-1][1].append(block)
        else:
            lead.append(block)
    return lead, folds


def _fold(heading: _Block, body: list[_Block], inner: bool) -> str:
    """Return a closed ``<details>``: the heading and its size, then what is under it.

    With ``inner``, the headings under it fold in turn, one level deep.
    """
    size = heading.size + sum(block.size for block in body)
    if inner:
        lead, parts = _split_at(body, lambda block: block.level > 0)
        shown = "".join(b.html for b in lead) + "".join(_fold(*p, False) for p in parts)
    else:
        shown = "".join(block.html for block in body)
    return (
        f'<details class="fold" data-level="{heading.level}"><summary>'
        f'<span class="fold-title">{heading.title}</span> '
        f'<span class="fold-size">· {_size_words(size)}</span></summary>\n'
        f"{shown}</details>\n"
    )


def render_folded_markdown(text: str) -> str:
    """Return Markdown as HTML, a long text folded by its sections.

    A text under ``LONG_TEXT_BYTES``, or without headings, is ``render_markdown``'s.
    Otherwise what comes before the first heading stays open, and each section is a
    closed fold. A section starts at a heading of level one or two (or the text's
    shallowest level, if deeper); deeper headings fold inside it. Folding by level
    alone would not do: the factory's prompts embed whole documents, whose headings
    start again at level one, and would swallow the prompt's own later sections.
    """
    blocks = _text_blocks(text)
    levels = [block.level for block in blocks if block.level]
    if len(text.encode()) < LONG_TEXT_BYTES or not levels:
        return "".join(block.html for block in blocks)
    top = max(2, min(levels))
    lead, sections = _split_at(blocks, lambda block: 0 < block.level <= top)
    return "".join(b.html for b in lead) + "".join(_fold(*s, True) for s in sections)


def _is_long_log(text: str) -> bool:
    return len(text.encode()) >= LONG_TEXT_BYTES or len(text.splitlines()) > LONG_LOG_LINES


def render_log(text: str) -> str:
    """Return a program's raw output, preformatted; a long one folds behind its
    last non-blank line (where a test runner prints its summary), its size and its
    line count."""
    pre = f"<pre>{html.escape(text)}</pre>\n"
    if not _is_long_log(text):
        return pre
    said = [line for line in text.splitlines() if line.strip()]
    last = said[-1] if said else ""
    facts = f"{_size_words(len(text.encode()))}, {len(text.splitlines())} lines"
    return (
        '<details class="fold log"><summary>'
        f'<code class="fold-title">{html.escape(last)}</code> '
        f'<span class="fold-size">· {facts}</span></summary>\n{pre}</details>\n'
    )


def _readable(block_id: str, content: str, kind: str) -> str:
    """Return a long text's block with its reading mode: a link that shows the block
    alone over the page, and inside it a link back to where it was.

    ``kind`` is the block's class, ``markdown`` or ``log``. The stylesheet's
    ``:target`` rule does the showing, so the browser's Back button closes it too.
    """
    return (
        f'<p class="read-link" id="{block_id}-place">'
        f'<a href="#{block_id}">⤢ read</a></p>\n'
        f'<div id="{block_id}" class="{kind} readable">\n'
        f'<p class="reading-close"><a href="#{block_id}-place">✕ close</a></p>\n'
        f"{content}</div>\n"
    )


def _render_long_markdown(block_id: str, text: str) -> str | None:
    """A Markdown text long enough for a reading mode, as its readable block; else None."""
    if len(text.encode()) < LONG_TEXT_BYTES:
        return None
    return _readable(block_id, render_folded_markdown(text), "markdown")


def _produced_id(key: str, taken: set[str]) -> str:
    """Return the id of a produced field's block: made from its key (untrusted), safe
    in a URL and not one of ``taken``, which it joins."""
    slug = re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")
    block_id = f"produced-{slug or 'field'}"
    candidate, n = block_id, 1
    while candidate in taken:
        n += 1
        candidate = f"{block_id}-{n}"
    taken.add(candidate)
    return candidate


def _render_produced(produced: dict | Unreadable) -> str:
    """Return the page lines for what a step produced, each ending in a newline."""
    if produced is UNREADABLE:
        return (
            '<p id="produced-unavailable">Produced unavailable: '
            "could not read what the step produced</p>\n"
        )
    if not produced:
        return '<p id="no-produced">Nothing produced</p>\n'
    lines, taken = '<dl id="step-produced">\n', set()
    for key, value in produced.items():
        block_id = _produced_id(key, taken)
        lines += f"<dt>{html.escape(key)}</dt>{_render_produced_value(block_id, key, value)}\n"
    return lines + "</dl>\n"


LOG_FIELDS = frozenset({"output"})  # produced fields holding a program's raw output


def _render_produced_value(block_id: str, key: str, value) -> str:
    """Return one produced value as a ``<dd>``: text as Markdown (output as a log), a
    list of texts as a list, anything else as indented JSON in a log."""
    if isinstance(value, str) and key not in LOG_FIELDS:
        long = _render_long_markdown(block_id, value)
        if long is None:
            return f'<dd class="markdown">{render_markdown(value)}</dd>'
        return f"<dd>{long}</dd>"
    if isinstance(value, list) and value and all(isinstance(item, str) for item in value):
        items = "".join(_list_item(item.splitlines()) for item in value)
        return f'<dd class="markdown"><ul>\n{items}</ul>\n</dd>'
    text = value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False)
    return f"<dd>{_render_long_log(block_id, text)}</dd>"


def _render_long_log(block_id: str, text: str) -> str:
    """A log as a plain ``<pre>``, or, when long, as its readable block."""
    if not _is_long_log(text):
        return f"<pre>{html.escape(text)}</pre>"
    return _readable(block_id, render_log(text), "log")


def _render_check_rows(checks: tuple[Check, ...] | Unreadable) -> str:
    """Return the page lines for a step's checks, each ending in a newline."""
    if checks is UNREADABLE:
        return (
            '<p id="checks-unavailable">Checks unavailable: '
            "could not read the checks of this step</p>\n"
        )
    if not checks:
        return '<p id="no-checks">No checks recorded</p>\n'
    return (
        '<table id="checks">\n'
        "<thead>\n"
        "<tr><th>Name</th><th>Result</th><th>Note</th></tr>\n"
        "</thead>\n"
        "<tbody>\n"
        + "".join(
            f'<tr><td class="check-name">{html.escape(check.name)}</td>'
            f'<td class="check-result"{_result_hook(_check_result(check))}>'
            f"{_check_result(check)}</td>"
            f'<td class="check-note">{_render_long_log(f"check-{n}-note", check.note)}</td>'
            "</tr>\n"
            for n, check in enumerate(checks, start=1)
        )
        + "</tbody>\n"
        "</table>\n"
    )


def _render_events(events: tuple[Event, ...] | Unreadable) -> str:
    """Return the page lines for events, each ending in a newline."""
    if events is UNREADABLE:
        return (
            '<p id="events-unavailable">Events unavailable: '
            "could not read the events table</p>\n"
        )
    if not events:
        return '<p id="no-events">No events recorded</p>\n'
    return (
        '<table id="events">\n'
        "<thead>\n"
        "<tr><th>Time</th><th>Kind</th><th>Summary</th></tr>\n"
        "</thead>\n"
        "<tbody>\n"
        + "".join(
            f'<tr id="event-{event.id}">'
            f'<td class="event-time">{_format_time(event.at)}</td>'
            f'<td class="event-kind">{html.escape(event.kind)}</td>'
            f'<td class="event-summary">{html.escape(event.summary)}</td></tr>\n'
            for event in events
        )
        + "</tbody>\n"
        "</table>\n"
    )


def _render_step_facts(step: StepDetail, read_at: datetime) -> str:
    """Return the page lines describing the step itself, each ending in a newline."""
    summary = step.summary
    persona = html.escape(summary.persona) or "none"
    return (
        '<dl id="step">\n'
        f'<dt>Name</dt><dd id="step-name">{html.escape(summary.name)}</dd>\n'
        f'<dt>Persona</dt><dd id="step-persona">{persona}</dd>\n'
        f'<dt>Attempt</dt><dd id="step-attempt">{summary.attempt}</dd>\n'
        f'<dt>Result</dt><dd id="step-result"{_result_hook(_step_result(summary))}>'
        f"{_step_result(summary)}</dd>\n"
        "<dt>Duration</dt>"
        f'<dd id="step-duration">{_step_duration(summary, read_at)}</dd>\n'
        "</dl>\n"
        "<h2>Asked</h2>\n"
        + (
            _render_long_markdown("step-asked", step.asked)
            or f'<div id="step-asked" class="markdown">{render_markdown(step.asked)}</div>\n'
        )
    )


def render_step_page(data: StepPageData) -> str:
    """Return the full HTML page for one step, its events in the order given."""
    run_id, step_id, step, events, read_at = data
    if step is None:
        return _document(
            "Step not found - tomfactory viewer",
            "<h1>Step not found</h1>\n"
            f'<p id="step-not-found">No step with id {step_id} in run {run_id}</p>\n',
        )
    if step is UNREADABLE:
        body = (
            '<p id="step-unavailable">Step unavailable: '
            "could not read the steps table</p>\n"
        )
    else:
        body = (
            _render_step_facts(step, read_at)
            + "<h2>Produced</h2>\n"
            + _render_produced(step.produced)
            + "<h2>Checks</h2>\n"
            + _render_check_rows(step.summary.checks)
            + "<h2>Events</h2>\n"
            + _render_events(events)
        )
    heading = f"Step {step_id} of run {run_id}"
    return _document(f"{heading} - tomfactory viewer", f"<h1>{heading}</h1>\n" + body)


def _money(amount: float) -> str:
    """Return an amount of US dollars as shown, e.g. ``$1,234.50``."""
    return f"${amount:,.2f}"


def _change_words(recent: float, before: float) -> str:
    """Return how ``recent`` compares with ``before``: "down 30%", "up 12%" and so on."""
    if before == 0:
        return "unchanged" if recent == 0 else "up from nothing"
    percent = round((recent - before) / before * 100)
    if percent < 0:
        return f"down {-percent}%"
    if percent > 0:
        return f"up {percent}%"
    return "unchanged"


def _accepted_runs(count: int) -> str:
    """Return e.g. "1 accepted run" or "10 accepted runs"."""
    if count == 1:
        return "1 accepted run"
    return f"{count} accepted runs"


def _measured_note(runs: int, measured: int, valued: str) -> str:
    """Return e.g. " (9 with lines of code changed)" when only some of a window's
    runs were measured, and "" when all were."""
    if measured == runs:
        return ""
    return f" ({measured} {valued})"


def _trend_sentence(label: str, trend: Trend, valued: str) -> str:
    """Return the sentence that says a trend in words. ``valued`` says what a run
    needs before it is measured, e.g. "with lines of code changed"."""
    if trend.recent is None:
        return f"{label}: nothing to measure yet."
    recent_runs = _accepted_runs(trend.recent_runs)
    recent_note = _measured_note(trend.recent_runs, trend.recent_measured, valued)
    recent = f"{_money(trend.recent)} over the last {recent_runs}{recent_note}"
    if trend.before is None:
        return f"{label}: {recent}; nothing earlier to compare with."
    change = _change_words(trend.recent, trend.before)
    before_note = _measured_note(trend.before_runs, trend.before_measured, valued)
    before = f"{_money(trend.before)} over the {trend.before_runs} before them{before_note}"
    return f"{label}: {recent}, against {before}: {change}."


# The Costs table's headings: the run's own, then the numeric ones, right-aligned.
COST_HEADINGS = ("Run", "Date", "Kind", "Outcome")
COST_NUM_HEADINGS = (
    "Cost", "Design", "Tests and build", "Review and docs", "Code lines", "Test lines",
    "Doc lines", "Per 100 lines", "Questions",
)


def _render_cost_row(run: RunCost) -> str:
    """Return the Costs table's line for one run, ending in a newline."""
    date = "unknown" if run.created_at is None else run.created_at.strftime("%Y-%m-%d")
    cost = _money(run.total)
    if not run.ended:
        cost += " so far"
    if run.size is None:
        sizes = ["", "", ""]
    else:
        sizes = [str(run.size.code), str(run.size.tests), str(run.size.docs)]
    per_100 = "" if run.per_100_lines is None else _money(run.per_100_lines)
    numbers = [
        cost, _money(run.design), _money(run.build), _money(run.review),
        *sizes, per_100, str(run.questions),
    ]
    return (
        f'<tr id="cost-run-{run.id}"><td><a href="/runs/{run.id}">{run.id}</a></td>'
        f"<td>{date}</td><td>{html.escape(run.kind)}</td>"
        f"<td{_status_hook(run.status)}>{html.escape(run.status)}</td>"
        + "".join(f'<td class="num">{number}</td>' for number in numbers)
        + "</tr>\n"
    )


def _render_codebase(codebase: Codebase) -> str:
    """Return the Costs page's section for one codebase: its trend, then its runs."""
    trends = (
        _trend_sentence("Median cost per run", codebase.cost_trend, "with a cost"),
        _trend_sentence(
            "Median cost per 100 lines of code", codebase.per_100_trend,
            "with lines of code changed",
        ),
    )
    headings = "".join(f"<th>{heading}</th>" for heading in COST_HEADINGS) + "".join(
        f'<th class="num">{heading}</th>' for heading in COST_NUM_HEADINGS
    )
    return (
        '<section class="codebase">\n'
        f"<h2>{html.escape(codebase.target)}</h2>\n"
        + "".join(f'<p class="trend">{trend}</p>\n' for trend in trends)
        + '<table class="costs">\n'
        "<thead>\n"
        f"<tr>{headings}</tr>\n"
        "</thead>\n"
        "<tbody>\n"
        + "".join(_render_cost_row(run) for run in codebase.runs)
        + "</tbody>\n"
        "</table>\n"
        "</section>\n"
    )


def render_costs_page(data: CostsPageData) -> str:
    """Return the full HTML Costs page: each codebase's trend and costed runs."""
    note = (
        '<p id="costs-note">Costs are the agent program\'s estimates at API prices, '
        "in US dollars. A run still open shows what it has spent so far.</p>\n"
    )
    if data.codebases is UNREADABLE:
        listing = (
            '<p id="costs-unavailable">Costs unavailable: could not read the runs, '
            "steps, events and questions tables</p>\n"
        )
    elif not data.codebases:
        listing = '<p id="no-costs">No run has a recorded cost yet</p>\n'
    else:
        listing = "".join(_render_codebase(codebase) for codebase in data.codebases)
    return _document("Costs - tomfactory viewer", "<h1>Costs</h1>\n" + note + listing)


class Response(NamedTuple):
    """What a route answers with: the HTTP status and the HTML body."""

    status: int
    body: str


def _home_route() -> Response:
    return Response(200, render_page(read_page_data(), read_board()))


def _runs_route() -> Response:
    return Response(200, render_runs_page(read_runs_page_data()))


def _run_route(run_id: str) -> Response:
    data = read_run_page_data(int(run_id))
    if data.run is None:
        return Response(404, render_run_page(data))
    stages = read_stages(int(run_id)) if isinstance(data.run, RunDetail) else None
    return Response(200, render_run_page(data, stages))


def _step_route(run_id: str, step_id: str) -> Response:
    data = read_step_page_data(int(run_id), int(step_id))
    return Response(404 if data.step is None else 200, render_step_page(data))


def _costs_route() -> Response:
    return Response(200, render_costs_page(read_costs_page_data()))


# Every path served, tried in order against the whole path. Each function takes the
# pattern's groups as strings and returns a Response. Any other path is a 404.
_ROUTES = (
    (re.compile(r"/"), _home_route),
    (re.compile(r"/runs"), _runs_route),
    (re.compile(r"/runs/([1-9][0-9]{0,17})"), _run_route),
    (re.compile(r"/runs/([1-9][0-9]{0,17})/steps/([1-9][0-9]{0,17})"), _step_route),
    (re.compile(r"/costs"), _costs_route),
)


class _Handler(BaseHTTPRequestHandler):
    def end_headers(self) -> None:
        """Mark every response, pages and refusals alike, as never to be stored."""
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        for pattern, route in _ROUTES:
            match = pattern.fullmatch(path)
            if match is not None:
                response = route(*match.groups())
                break
        else:
            self.send_error(404)
            return
        body = response.body.encode("utf-8")
        self.send_response(response.status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def make_server(host: str = "127.0.0.1", port: int = 8000) -> ThreadingHTTPServer:
    """Return a bound server that has not started serving."""
    return ThreadingHTTPServer((host, port), _Handler)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Hello-world factory viewer.")
    parser.add_argument("--port", type=int, default=8000, help="port to listen on")
    args = parser.parse_args(argv)

    server = make_server(port=args.port)
    print(f"Serving on http://127.0.0.1:{args.port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

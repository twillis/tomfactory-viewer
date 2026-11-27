# Run 111

*A change run, started 2026-11-27 02:44 UTC.*

## The request

Viewer queued lane: the board shows the factory's queue.

Ask (from the operator, through the orchestrator), refined with him 2026-11-26. The factory now queues requests (tomfactory FR-161, merged 2026-11-27): a request made while another run holds the line is a run with state `queued` in `factory status --brief`, with no current stage (every stage `to-come`), until its turn comes. The operator: "in the viewer there's only ever one run in a lane". His pick, when asked how queued requests should show: "A 'queued' lane": queued requests appear in their own lane, in order, before planning; each card shows its place and its first words.

**Who must be able to do what.** The operator looking at the board sees what is waiting its turn: a "queued" column, left of planning, holding each queued run as a card, first in line at the top, each showing its place in line (1 is next), its number and its first words. A queued run never appears in any other column. Nothing else on the board changes.

**Settled, not to be asked:** the data comes from `factory status --brief --read-only`, as now (a run's `state` is `queued`; first in line is the lowest id); no new factory command. A run that was queued and then abandoned is an ended run, in done, as any other.

**Out:** reordering the queue; any control on the board (the board stays read-only).

**Done when:** with runs queued behind an open one, the board shows them in the queued column in order with their places, and the open run where it is today.

## Sent back with

- The operator approves this plan with one change taken into it, and nothing else: the home page's open-run line (read_page_data's _NOT_ENDED_SQL, ORDER BY id DESC LIMIT 1) names the run that holds the line, so it leaves out queued runs (state != 'queued' as well as not ended), and the /runs page does not <mark> a queued run as the open one. Add the test for each. Drop that Warning from the architect's backlog list, since this run does it; keep the Suggestion about the ten-run limit. Everything else as planned.

## The approved plan (version 2)

# Plan: the board's queued lane, and the open run is the one holding the line

## What changes

1. **The board** (as approved before). The home page's board gets a sixth column, **Queued**, left of Planning. It holds every run in `factory status --brief --read-only` whose `state` is `queued` and that has not ended. First in line (lowest id) is at the top. Each card shows its place in line (1 is next), then the card every column already shows: the run's number linked to its page, its state (`queued`) and the first 10 words of its request. A queued run is in no other column. A run that was queued and then abandoned has an outcome, so it is in Done like any other ended run. The open run stays in the column it is in today. The other five columns, the Done limit and the "unavailable" line all stay as they are. There is no new factory command and no control on the board.
2. **The run that holds the line** (the operator's ruling, given when he sent the earlier plan of this run back, recorded in this run's request under "The operator added"):
   - The home page's open-run line names the run that holds the line: it has no outcome, and its state is not `queued`.
   - The `/runs` page `<mark>`s only that run, never a queued one.

   A test for each. The ruling is applied whole here, so nothing of it goes to the backlog.

Assumption (minor, not asked): a queued card keeps the status word `queued`, so every card on the board has the same shape and the same renderer. If the operator wants the word left off, that is a one-line tidy.

Assumption (minor, not asked): on `/runs`, a queued run's row is unchanged apart from the mark. Its status reads `queued` and its duration still counts from `created_at` and says "so far". The ruling is about the mark only.

## Files

### `viewer.py` (builder)

**Data layer: the rule for which run holds the line**

1. Just below `_NOT_ENDED_SQL` and `_ended`, add the second rule in both forms. Extend the comment block in the same style:
   ```python
   # The run that holds the line: not ended, and not queued behind it (the factory's
   # FR-161). Change the rule here, in both forms.
   QUEUED = "queued"  # the state of a run waiting its turn
   _HOLDS_LINE_SQL = f"({_NOT_ENDED_SQL}) AND state IS NOT 'queued'"  # a WHERE condition on ``runs``


   def _holds_line(state: str, outcome: str) -> bool:
       """Whether a run with this state and outcome, as read, holds the line."""
       return not _ended(outcome) and state != QUEUED
   ```
   - The parentheses are needed: `_NOT_ENDED_SQL` contains `OR`, and without them `AND` would bind only to its second half.
   - `IS NOT` rather than `!=`: a NULL `state` then still holds the line. This matches the Python form, where a NULL state is read as `""`.

2. `RunSummary`: add the property
   ```python
   @property
   def holds_line(self) -> bool:
       """Whether this run holds the line: not ended and not queued."""
       return _holds_line(self.state, self.outcome)
   ```

3. `read_page_data`: the open-run statement becomes
   ```python
   row = conn.execute(
       f"SELECT id, request FROM runs WHERE {_HOLDS_LINE_SQL} "
       "ORDER BY id DESC LIMIT 1"
   ).fetchone()
   ```
   Everything around it is unchanged: a `sqlite3.Error` gives `UNREADABLE`. A `runs` table without a `state` column now gives `UNREADABLE` for the open run, as a table without `outcome` already does.
   - Docstring: "``open_run`` only when it was read and no run holds the line".
   - `OpenRun` docstring: "the run that holds the line".
   - `PageData.open_run` comment: "None only when no run holds the line".

**Data layer: the board** (as approved)

4. `Card.column`: just after `if self.ended: return "done"`, add
   ```python
   if self.state == QUEUED:
       return "queued"
   ```
   It goes before the `awaiting_approval` check and the current-stage lookup. Update the docstring: "done once ended; queued while it waits its turn; waiting whenever …".

5. New function just after `Card`, before `_card`:
   ```python
   def in_line(cards: tuple[Card, ...]) -> tuple[Card, ...]:
       """The queued runs among ``cards``, first in line first: the lowest id is next."""
       queued = [card for card in cards if card.column == "queued"]
       return tuple(sorted(queued, key=lambda card: card.id))
   ```
   This is the one place that states the queue's order. The presentation layer counts places from it.

6. Module docstring:
   - The home page shows the run that holds the line first: not ended and not queued.
   - `/runs` marks that run.
   - The board paragraph adds "queued runs in line, first in line first".

**Presentation layer**

7. `_render_run_row`: mark when `run.holds_line`, not when `not run.ended`. The comment becomes "the run that holds the line stands out". The "so far" rule stays on `not run.ended`.

8. `BOARD_COLUMNS`: add `("queued", "Queued")` as the first entry. Update the comment above it: "queued" is the factory's run state, and "done" is still the board's own.

9. `_render_card(card: Card, place: int | None = None)`: when `place` is given, start the item with `<span class="card-place">Place {place}</span> ` before the `<a>`. Everything else stays byte-for-byte as now. A queued card is:
   `<li class="card" id="card-12"><span class="card-place">Place 1</span> <a href="/runs/12">Run 12</a> <span class="card-status" data-status="queued">queued</span> <span class="card-request">…</span></li>\n`
   It has no stage line, because no stage is current.

10. `_render_column(key: str, items: list[str], more: bool)`: it takes the rendered card lines, and the count is `len(items)`. Its output is otherwise unchanged.

11. `_render_board` loop:
    ```python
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
    ```
    Docstring: the Queued column is in line order, and the others are newest first as the factory gives them.

12. `STYLESHEET`:
    - In the outcome-words block, add `[data-status="queued"] { color: var(--neutral); }` and `[data-status="queued"]::before { content: "\\25cb"; }` (○).
    - In the board block, add `.card-place { font-family: var(--mono); font-size: var(--fs-xs); color: var(--muted); margin-right: 0.25rem; }`.

    `#board` is already `auto-fit`, so the grid needs no change.

### `tests/test_viewer.py` (test writer)

Written first. Each must fail before the build.

**Fixtures**

- New constant `QUEUEING_RUNS_DDL`, written out in full beside `RUNS_DDL`: the same `runs` table with `'queued'` added to the `state` CHECK list, and without the `one_open_run` index. Comment: the runs table as the factory's FR-161 leaves it, as far as the viewer depends on it. This is assumed, because `docs/run-store.md` predates FR-161.
- `make_run_db` gains `runs_ddl=RUNS_DDL` and uses it in place of `RUNS_DDL`.
- `loose_open_run`'s table gains a `state TEXT` column, left NULL, so it still reads as `OpenRun(1, "", None)`.

**The run that holds the line** (the ruling)

- New rows in `OPEN_RUNS`, each with `"runs_ddl": QUEUEING_RUNS_DDL`:
  - running 7 with queued 8 and 9 (`state="queued"`, `outcome=None`, `ended_at=None`) → `no_step`, which is run 7, not 9;
  - only a queued run 8 → `None`;
  - running 7, queued 8, and run 9 queued then abandoned (`state="ended"`, outcome `needs-me`) → `no_step`.
- Refusal: a loose `runs` table with `outcome` and `request` but no `state` column → `open_run is UNREADABLE`, and the count is kept. Add it beside `test_read_page_data_keeps_the_count_when_runs_has_no_outcome_or_reason_columns`, or as a second case of it.
- New parametrised `test_run_summary_holds_the_line_when`, over `(state, outcome, expected)`:
  - `("working", "", True)`
  - `("planning", "", True)`
  - `("", "", True)`
  - `("queued", "", False)`
  - `("queued", "needs-me", False)`
  - `("ended", "accepted", False)`
- `RUN_ROWS` gains `({**NOT_ENDED, "state": "queued"}, (7, "queued", RUN_REQUEST, CREATED_TEXT, "3m 7s so far"))`, id `a_queued_run_is_not_marked`.
- `test_render_runs_page_marks_only_the_run_that_has_not_ended`: add a queued run 9 before 8. There is still exactly one `<mark>`, on run 8, and the row `run_row(9, "queued", RUN_REQUEST, duration="3m 7s so far")` is in the page. Rename the test to `…marks_only_the_run_that_holds_the_line`.
- Served: a new test beside `test_get_home_shows_the_open_run_first_and_get_runs_marks_it`, using `make_run_db(home, runs_ddl=QUEUEING_RUNS_DDL, runs=[RUNNING, {"run_id": 8, **QUEUED_RUN}])`. `QUEUED_RUN = {"state": "queued", "outcome": None, "ended_at": None}` is a new constant beside `RUNNING`.
  - The home page contains `open_run_line()` (run 7) once and no `href="/runs/8">8</a>` in a `<p id="open-run">`.
  - `/runs` has exactly one `<mark>`, `<mark>working</mark>`.

**The board** (as approved)

- Helpers:
  - `board()` gains a first keyword `queued=()` and renders `column("queued", "Queued", *queued)` before Planning. Every existing board test's expected board then has an empty Queued column.
  - `card_item()` gains `place=None` and, when it is given, puts `<span class="card-place">Place {place}</span> ` before the link.
- `test_a_card_is_in_the_column_of`, new rows:
  - `("queued", "", every stage to-come, "queued")`
  - `("queued", "", [], "queued")`
  - `("queued", "", at_stage("build", "building"), "queued")`
  - `("ended", "needs-me", every stage to-come, "done")`
  - `("queued", "rejected", [], "done")`
- New parametrised `test_in_line_gives`:
  - no queued runs → `()`
  - queued 14, 13, 12 given newest first, mixed with open 11 and ended 10 → ids `(12, 13, 14)`
  - one queued run → that one
  - a queued-then-ended run → left out
- New `test_render_page_draws_queued_runs_in_line_with_their_places`: cards 14, 13, 12 (queued), 11 (working, at build) and 10 (accepted), newest first. The board equals `board(queued=[card_item(12, "queued", place=1), card_item(13, "queued", place=2), card_item(14, "queued", place=3)], building=[card_item(11, "working", "at build")], done=[card_item(10, "accepted")])`.
- One parametrised escaping test for a queued card: a `NASTY_NAME` request is shown escaped, and a `LONG_REQUEST` is shown as `TEN_WORDS + "…"`.
- Served: the fake factory's `status --brief --read-only` gives `status_view(9, "queued", stages=<all to-come>)`, `status_view(8, "queued", …)` and `status_view(7, "awaiting_approval", stages=WAITING_FOR_APPROVAL)`.
  - In order inside `<section class="board-column" id="column-queued">`: `card_item(8, "queued", place=1)`, then `card_item(9, "queued", place=2)`.
  - Card 7 is in `column-waiting`.
  - The factory was asked only `BRIEF` for the board.

**Refusals.** The new one is a `runs` table with no `state` column, which makes the open run unreadable; its test is above. A malformed queued run on the board is refused by the existing `test_read_board_is_unreadable_when` cases. Ties cannot happen, because run ids are unique.

### `docs/viewer.md`, `CHANGELOG.md` (documenter)

- `docs/viewer.md`, top list:
  - The home page shows first the run that holds the line.
  - `/runs` highlights that run.
- "The run that has not ended": rename it to "The run that holds the line".
  - Replace "`state` is not consulted. run-store.md guarantees at most one such run" with: a run holds the line when its `outcome` is `NULL` or empty and its `state` is not `queued`.
  - Since the factory queues requests (its FR-161), the queued runs behind it are not named here; they are on the board.
- "All runs": the `<mark>` goes on the run that holds the line. A queued run's status reads `queued`, unmarked.
- "The board":
  - There are six columns, with **Queued** first: runs waiting their turn, first in line at the top, each card starting "Place 1", "Place 2", ….
  - An abandoned queued run is in Done.
  - Places are counted among the runs `factory status --brief` gives.
- `CHANGELOG.md`, Unreleased:
  - Added: the Queued column, `in_line`, `BOARD_COLUMNS` gaining `queued` first, the "Place n" on queued cards, `QUEUED`, `_holds_line` and `RunSummary.holds_line`.
  - Changed: the home page's open run and the `/runs` mark leave out queued runs; `_render_column` takes rendered lines.

### `docs/backlog.md` (architect)

This run answers no existing backlog entry, so the architect closes none. The architect adds one finding that this request left out of scope:

- **Suggestion**, `viewer.py`: places in line are counted among the runs `status --brief` gives, said to be the ten most recent. If more runs are queued than fit, the oldest queued runs, which are first in line, drop off and every place is wrong. Confirm what FR-161's `--brief` gives queued runs, and have the board say when the queue is cut. (Ideal: absorb change over time.)

The earlier plan's Warning about the open run is dropped, because this run does it. That is the operator's ruling.

## Where it differs from what it carries over

- **Card order.** Every other column keeps the factory's newest-first order. Queued is ordered by id, lowest first, as the request says. That rule lives in `in_line`.
- **Card shape.** A queued card is the existing card with a place in front, and with no stage line.
- **The open run.** Until now it was "no outcome", and `state` was not consulted. Now it is "no outcome and not queued". The rule sits as one SQL constant and one Python function next to `_NOT_ENDED_SQL` and `_ended`.
- **The `/runs` mark.** It was on every run not ended, and is now on the run that holds the line. "So far" on the duration still follows "not ended", so a queued run's wait is still counted.

## Left for the operator at merge

- `docs/run-store.md` describes the factory's schema: the `state` CHECK without `queued`, the `one_open_run` index, and "at most one run that has not ended". It has been out of date since FR-161, and the viewer does not own it.
- `RUNS_DDL` in the tests stays a copy of that document. `QUEUEING_RUNS_DDL` is the assumed FR-161 shape; replace both when the document is updated.

## How to tell it works

Run `python -m pytest -q -p no:cacheprovider`.

By hand, with runs queued behind an open one:
- <http://127.0.0.1:8000/> shows the Queued column leftmost, with "Place 1" on the lowest id.
- The open run is in its usual column and is the run the "has not ended" line names.
- <http://127.0.0.1:8000/runs> marks only that run.

## How it follows the ideals

- Well-defined layers with explicit interfaces: the queue order (`in_line`) and the line-holding rule (`_HOLDS_LINE_SQL`, `_holds_line`, `RunSummary.holds_line`) live in the data layer, and the presentation layer only asks them.
- Readable top to bottom: the new rule sits as a named constant and a plain function beside the existing not-ended rule, and the board loop uses named intermediate values with no clever one-liners.
- Following Python's strengths: NamedTuple properties, a sorted() with a key, enumerate(start=1), and sqlite3's own conn.execute form for the changed query.
- Parametrised tests: column placement, in_line, holds_line, the open-run cases, the runs-page rows and queued-card escaping are each one test with a table of cases.

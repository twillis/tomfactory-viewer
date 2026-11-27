# Run 122: accepted

*A change run, started 2026-11-27 18:58 UTC, took 126m 53s, an estimated $1.77 of agent time.*

## The request

Run V3b, costs trend counts: a trend line names the accepted runs in its window, not only those with a value.

Ask (from the operator, through the orchestrator), 2026-11-27. Run 120 (the Costs page) was rejected at review for one
fault, and the operator chose to keep its merge and fix it here ("Keep it, queue the fix"). The review, in its words:
"The plan defines Trend.recent_runs and before_runs as the accepted runs in each window. The code counts only the runs
with a value (_trend returns len(recent) after dropping None values) ... If 3 of the last 10 accepted runs have no
change size or changed no code, the page says 'over the last 7 accepted runs', but those 7 are not the last 7 accepted
runs." Measured on the live page: "Median cost per 100 lines of code: $4.64 over the last 9 accepted runs" where the
window holds 10.

**What must change:** in `viewer.py` `_trend`, the window counts are the accepted runs in each window
(`len(recent_window)`, `len(before_window)`), and the medians stay over the runs in it that have a value. Where some
runs in a window have no value, the sentence says so (for example "over the last 10 accepted runs (9 with a change
size)"), so the number is never read as something else. Add the per-100 cases the review asked for to `TREND_CASES`:
a window where some accepted runs have no size, checking the counts and the words. `docs/viewer.md` says the same.

**Exceptions:** nothing else on the Costs page changes. Layers: `viewer.py`'s trend and sentence, the tests, the docs.

**Done when:** the live page's per-100 line names 10 accepted runs and how many had a size; the tests cover it.

## The approved plan (version 1)

# Run V3b: a trend line names the accepted runs in its window

## The fault, read from the code

`viewer.py` `_trend` (lines 343–352) cuts the windows correctly (`recent_window = accepted[:TREND_RUNS]`, `before_window = accepted[TREND_RUNS : 2 * TREND_RUNS]`). It then returns `len(recent)` and `len(before)`, which count only the runs left after the None values are dropped. Run 120's plan, the docs and the field comment (`recent_runs: int  # accepted runs measured in that window`) all promise the count of accepted runs in the window. This run makes the code keep that promise. It also adds the count of runs that have a value, so the sentence can say how many the median covers.

## Where it differs from what it carries over

- **`Trend` gets two new fields** (run 120's plan had four). They are needed because the sentence must say how many runs in the window have a value. It cannot get that number from anywhere else.
- **The sentence gets a note in brackets** when not every run in a window has a value. The words are "with lines of code changed", not the request's example "with a change size". Assumption: a run whose size says it changed 0 lines of code has a change size but no per-100 value. "9 with a change size" would then be wrong, and the review named both causes ("have no change size or changed no code"). The operator can ask for the example's words instead; it is one string.
- Nothing else carries over differently. The medians, the windows, `TREND_RUNS`, "nothing to measure yet", "nothing earlier to compare with", the change words and the table rows stay exactly as they are.

## viewer.py (builder)

### `Trend`: the windows' sizes, and how many in each were measured

```python
class Trend(NamedTuple):
    """A median over a codebase's recent accepted runs, and over the ones before them."""

    recent: float | None  # median over the recent window's measured runs; None if none
    recent_runs: int  # accepted runs in the recent window
    recent_measured: int  # of those, the runs with a value: what the median is over
    before: float | None
    before_runs: int
    before_measured: int
```

The fields are grouped by window, in this order.

### `_trend`: count the window, take the median over the values

Add one small helper above `_trend`, so the value is worked out once per run (today it is called twice):

```python
def _measured_values(
    window: list[RunCost], value: Callable[[RunCost], float | None]
) -> list[float]:
    """The values of the runs in ``window`` that have one."""
    values = [value(run) for run in window]
    return [measured for measured in values if measured is not None]
```

`_trend` becomes:

```python
    accepted = [run for run in runs if run.outcome == "accepted"]
    recent_window = accepted[:TREND_RUNS]
    before_window = accepted[TREND_RUNS : 2 * TREND_RUNS]
    recent = _measured_values(recent_window, value)
    before = _measured_values(before_window, value)
    return Trend(
        _median(recent), len(recent_window), len(recent),
        _median(before), len(before_window), len(before),
    )
```

Its docstring becomes: "... Each window counts all its accepted runs. Its median is over the runs whose value is not None."

### `_trend_sentence`: say when a window has runs without a value

The new signature is `_trend_sentence(label: str, trend: Trend, valued: str) -> str`. `valued` says what a run needs before it is measured, for example `"with lines of code changed"`. Add a helper beside `_accepted_runs`:

```python
def _measured_note(runs: int, measured: int, valued: str) -> str:
    """Return e.g. " (9 with lines of code changed)" when only some of a window's
    runs were measured, and "" when all were."""
    if measured == runs:
        return ""
    return f" ({measured} {valued})"
```

In `_trend_sentence`, build each part from named values:

```python
    if trend.recent is None:
        return f"{label}: nothing to measure yet."
    recent_note = _measured_note(trend.recent_runs, trend.recent_measured, valued)
    recent = f"{_money(trend.recent)} over the last {_accepted_runs(trend.recent_runs)}{recent_note}"
    if trend.before is None:
        return f"{label}: {recent}; nothing earlier to compare with."
    change = _change_words(trend.recent, trend.before)
    before_note = _measured_note(trend.before_runs, trend.before_measured, valued)
    before = f"{_money(trend.before)} over the {trend.before_runs} before them{before_note}"
    return f"{label}: {recent}, against {before}: {change}."
```

If a line is longer than the project's formatter allows, split it into more named values. Do not compress it.

### `_render_codebase`

Pass the phrase for each metric:

```python
        _trend_sentence("Median cost per run", codebase.cost_trend, "with a cost"),
        _trend_sentence("Median cost per 100 lines of code", codebase.per_100_trend,
                        "with lines of code changed"),
```

Every run has a cost (`total` is never None), so the cost line never shows its note. The phrase is passed anyway, so the presentation layer never assumes it.

### When nothing in a window was measured

The forms stay as they are today. If the recent window has no value, the line says "nothing to measure yet." If the before window has accepted runs but none with a value, it says "nothing earlier to compare with."

## tests/test_viewer.py (test writer, first; the tests must fail before the build)

1. **The field-order test** at the `("Trend", ...)` line: change it to `("Trend", "recent recent_runs recent_measured before before_runs before_measured")`.
2. **`TREND_CASES` / `test_codebase_trend_with`**: the third column becomes the full per-100 `Trend` as a 6-tuple, and the test asserts `codebase.per_100_trend == viewer.Trend(*per_100)`. That way every case checks the per-100 counts, not only the medians. Change the comment above the table to say so. The existing cases, with their trends as (recent, recent_runs, recent_measured, before, before_runs, before_measured):
   - `no_accepted_runs`: cost `(None, 0, 0, None, 0, 0)`; per-100 `(None, 0, 0, None, 0, 0)`
   - `three_accepted_runs_and_nothing_before`: cost `(2.0, 3, 3, None, 0, 0)`; per-100 `(None, 3, 0, None, 0, 0)`
   - `windows_of_ten_and_ten_the_oldest_five_ignored`: both `(5.5, 10, 10, 15.5, 10, 10)`
   - `rejected_and_open_runs_skipped`: cost `(2.0, 3, 3, None, 0, 0)`; per-100 `(None, 3, 0, None, 0, 0)`
   - `an_even_count_takes_the_mean_of_the_middle_two`: cost `(2.5, 2, 2, None, 0, 0)`; per-100 `(None, 2, 0, None, 0, 0)`
   - `per_100_leaves_out_runs_without_a_value`: cost `(3.5, 4, 4, None, 0, 0)`; per-100 `(2.5, 4, 2, None, 0, 0)`. This is the case that shows the fault.
   - **New: `per_100_counts_every_accepted_run_in_each_window`**. There are 20 accepted runs, costs 1 to 20 newest first, with code lines 100 except: cost 10 has no size, cost 11 changed 0 lines of code, and cost 12 has no size. Write it with a named mapping above the table: `CODE_LINES_WITH_GAPS = {10: None, 11: 0, 12: None}  # the costs whose runs have no per-100 value`, and runs `[("accepted", float(c), CODE_LINES_WITH_GAPS.get(c, 100)) for c in range(1, 21)]`. Expected: cost `(5.5, 10, 10, 15.5, 10, 10)`; per-100 `(5.0, 10, 9, 16.5, 10, 8)`.
3. **`test_trend_sentence_says`**: the call becomes `viewer._trend_sentence("Median cost per 100 lines of code", viewer.Trend(*trend), "with lines of code changed")`, and the assert uses that label. Each existing case's trend grows to 6 fields, with measured equal to runs (for example `down`: `(7.0, 10, 10, 10.0, 10, 10)`). Their words do not change. New cases:
   - `some_recent_runs_without_a_value`: `(4.64, 10, 9, None, 0, 0)` → `"$4.64 over the last 10 accepted runs (9 with lines of code changed); nothing earlier to compare with."`
   - `some_runs_without_a_value_in_both_windows`: `(5.0, 10, 9, 16.5, 10, 8)` → `"$5.00 over the last 10 accepted runs (9 with lines of code changed), against $16.50 over the 10 before them (8 with lines of code changed): down 70%."`
   - `some_earlier_runs_without_a_value`: `(7.0, 10, 10, 10.0, 10, 1)` → `"$7.00 over the last 10 accepted runs, against $10.00 over the 10 before them (1 with lines of code changed): down 30%."`
   - `recent_runs_but_none_measured`: `(None, 10, 0, None, 0, 0)` → `"nothing to measure yet."`
   - `earlier_runs_but_none_measured`: `(2.5, 3, 3, None, 2, 0)` → `"$2.50 over the last 3 accepted runs; nothing earlier to compare with."`
4. **`RENDERED_COSTS`, new case `a_per_100_line_with_an_unsized_accepted_run`**. This ties the per-100 words to the page, which is the run's "done when". Codebase `ERP` with `run_cost(v, 3, review=1.0, size=v.ChangeSize(200, 0, 0))`, `run_cost(v, 2, review=1.0)` and `run_cost(v, 1, review=1.0, size=v.ChangeSize(100, 0, 0))`. Expected: `codebase_section(ERP, ["Median cost per run: $1.00 over the last 3 accepted runs; nothing earlier to compare with.", "Median cost per 100 lines of code: $0.75 over the last 3 accepted runs (2 with lines of code changed); nothing earlier to compare with."], [cost_row(3, "accepted", ["$1.00", "$0.00", "$0.00", "$1.00", "200", "0", "0", "$0.50", "0"]), cost_row(2, "accepted", ["$1.00", "$0.00", "$0.00", "$1.00", "", "", "", "", "0"]), cost_row(1, "accepted", ["$1.00", "$0.00", "$0.00", "$1.00", "100", "0", "0", "$1.00", "0"])])`. The two existing rendered cases keep their expected text. Where every run is measured, or none is, nothing on the page changes.

The new cases above cover each choice the build makes: a note only when some runs lack a value, no note when all have one, a note on each window on its own, and the forms used when nothing was measured.

## docs/viewer.md (documenter)

In the **Trend.** paragraph (the "Each line says the two medians..." sentence), change "the line gives the count" so it says: each window counts all its accepted runs, and the line gives that count. The median is over the runs in it that have a value. When only some have one, the line says how many in brackets, for example "over the last 10 accepted runs (9 with lines of code changed)". The documenter also adds a CHANGELOG.md entry.

## Architect

This run answers no backlog entry: no entry describes this fault. The architect closes none.

Left for the backlog as a later tidy (no ruling settles these):
- When the before window has accepted runs but none with a value, the line still says "nothing earlier to compare with" and does not say there were earlier runs that could not be measured.
- The singular form "(1 with lines of code changed)" reads correctly but has no plural rule of its own.

## Left for the operator at merge

- Check that the live page's per-100 line names 10 accepted runs and how many had lines of code changed. No step can open the running page.
- Nothing outside docs/, CHANGELOG.md and the code goes out of date.

## How it follows the ideals

- Well-defined layers: the data layer (`_trend`) now gives both counts in the `Trend` hand-off, and the presentation layer (`_trend_sentence`) only words them, with the per-metric phrase passed in by `_render_codebase` instead of assumed.
- Readable top to bottom: the value is worked out once, in a small named helper (`_measured_values`), the note in brackets has its own named helper (`_measured_note`), and each sentence part is a named intermediate value, not one compressed expression.
- Following the language: plain NamedTuple fields, list comprehensions and f-strings, as the module already uses.
- Parametrised tests: every new case is a row in the existing tables (`TREND_CASES`, the sentence table, `RENDERED_COSTS`), with no new test functions.

## How it went

| Step | Attempt | Result |
|------|---------|--------|
| plan | 1 | passed |
| baseline | 1 | passed |
| write_tests | 1 | passed |
| red | 1 | passed |
| build | 1 | passed |
| test | 1 | passed |
| architecture_review | 1 | passed |
| document | 1 | passed |
| review | 1 | passed |
| finish | 1 | passed |

**Outcome: accepted.** the tests pass and the review found the result matches the request, the plan and the ideals

## The review: accept

- In viewer.py, _trend now counts all the accepted runs in each window (len(recent_window), len(before_window)), and each median is still over the runs that have a value. This is the fix the request asked for.
- When only some runs in a window have a value, the sentence adds a note in brackets saying how many. When every run has one, no note appears. The wording is 'with lines of code changed' rather than the request's example 'with a change size'. The approved plan explains why: a run that changed 0 lines of code has a size but no per-100 value, so 'with a change size' would give the wrong count. If you prefer your words, it is one string in _render_codebase.
- The new trend case gives the right numbers by hand: the newest window has 9 values (1 to 9, median 5.0) and the window before it has 8 (13 to 20, median 16.5). The trend table now checks whole six-field results, so every case also checks the counts.
- The new page case gives the right numbers: two runs cost $0.50 and $1.00 per 100 lines, so the median is $0.75 over 3 accepted runs with 2 measured. This covers the request's 'done when' in the tests.
- The sentence tests cover a note on the newest window only, on the earlier window only, on both, no note when every run has a value, and the existing wording when no run has a value.
- Nothing else on the Costs page changes. The cost line passes 'with a cost', but every run has a cost, so it never shows a note. docs/viewer.md and CHANGELOG.md describe the new behaviour accurately.
- The phrase 'with lines of code changed' sits in the page-rendering code but restates the rule for when a run has a per-100 value. The approved plan chose this, and the backlog records it as a warning. It is acceptable now but should be fixed before a third trend line is added.
- At merge, open /costs and check that the per-100 line names 10 accepted runs and how many changed lines of code. No step in the run could open the running page.

## What changed

The Costs page's trend lines now count every accepted run in each window, not only the runs with a value. Before, a line could say "over the last 9 accepted runs" when its window held 10, because runs with no per-100 value were dropped before counting. Each median is still taken over the runs in its window that have a value. When only some runs in a window have one, the line says how many in brackets, for example "over the last 10 accepted runs (9 with lines of code changed)". The cost line never has brackets, since every run has a cost. The bracket says "with lines of code changed" rather than the request's "with a change size", because a run that changed 0 lines has a size but no per-100 value; that wording is one string if the operator prefers the other. `Trend` gains `recent_measured` and `before_measured`, so its field order changed and positional construction must change. Only `viewer.py`, the tests and the docs changed; nothing else on the page changed. The factory's test run passed (678 passed in 32.71s), including the new per-100 cases and the rendered case for an unsized accepted run. The live page has not been opened, so the check that the per-100 line of the ERP codebase names 10 accepted runs, with how many had lines of code changed, is still for the operator at merge. `docs/viewer.md` (the Trend paragraph) and `CHANGELOG.md` (a Changed entry) say the same. Known gap, left in `docs/backlog.md`: "nothing earlier to compare with" does not say that earlier accepted runs existed but had no value.

## Smells

Measured by the factory and reported, never a reason a step went back: tidy them at merge or in a later tidy.

- none

## What the factory measured

- The tests after the build, as the factory ran them (test, attempt 1): passed. The test command's last line: `678 passed in 32.71s`
- Lines of tests this run added: 66; the codebase's budget for one run: 300, so within it.
- Lines of tests this run removed or rewrote: 25; test files deleted: none. A test cut removes lines: none were cut only if this is 0.
- Smells found: none.
- Coverage: not measured on this codebase.

## The tests before and after the build

### Before the build

```text
......................F................................................. [ 10%]
........................................................................ [ 21%]
........................................................................ [ 31%]
........................................................................ [ 42%]
........................................................................ [ 53%]
........................................................................ [ 63%]
..............FFFFFFFFFFFFFFFFFFFF..F................................... [ 74%]
........................................................................ [ 84%]
........................................................................ [ 95%]
..............................                                           [100%]
=================================== FAILURES ===================================
_ test_hand_off_type_has_its_fields_in_order[Trend-recent recent_runs recent_measured before before_runs before_measured] _

viewer = <module 'viewer' from '/home/twillis/.tomfactory/workspaces/122/viewer.py'>
name = 'Trend'
fields = 'recent recent_runs recent_measured before before_runs before_measured'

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
>       assert getattr(viewer, name)._fields == tuple(fields.split())
E       AssertionError: assert ('recent', 'r...'before_runs') == ('recent', 'r...ore_measured')
E         
E         At index 2 diff: 'before' != 'recent_measured'
E         Right contains 2 more items, first extra item: 'before_runs'
E         Use -v to get more diff

tests/test_viewer.py:913: AssertionError
__________________ test_codebase_trend_with[no_accepted_runs] __________________

viewer = <module 'viewer' from '/home/twillis/.tomfactory/workspaces/122/viewer.py'>
runs = [('rejected', 1.0, 100)], cost_trend = (None, 0, 0, None, 0, 0)
per_100 = (None, 0, 0, None, 0, 0)

    @pytest.mark.parametrize("runs, cost_trend, per_100", TREND_CASES)
    def test_codebase_trend_with(viewer, runs, cost_trend, per_100):
        codebase = viewer.Codebase(ERP, runs_of(viewer, runs))
>       assert codebase.cost_trend == viewer.Trend(*cost_trend)
                                      ^^^^^^^^^^^^^^^^^^^^^^^^^
E       TypeError: Trend.__new__() takes 5 positional arguments but 7 were given

tests/test_viewer.py:2590: TypeError
_______ test_codebase_trend_with[three_accepted_runs_and_nothing_before] _______

viewer = <module 'viewer' from '/home/twillis/.tomfactory/workspaces/122/viewer.py'>
runs = [('accepted', 3.0, None), ('accepted', 1.0, None), ('accepted', 2.0, None)]
cost_trend = (2.0, 3, 3, None, 0, 0), per_100 = (None, 3, 0, None, 0, 0)

    @pytest.mark.parametrize("runs, cost_trend, per_100", TREND_CASES)
    def test_codebase_trend_with(viewer, runs, cost_trend, per_100):
        codebase = viewer.Codebase(ERP, runs_of(viewer, runs))
>       assert codebase.cost_trend == viewer.Trend(*cost_trend)
                                      ^^^^^^^^^^^^^^^^^^^^^^^^^
E       TypeError: Trend.__new__() takes 5 positional arguments but 7 were given

tests/test_viewer.py:2590: TypeError
___ test_codebase_trend_with[windows_of_ten_and_ten_the_oldest_five_ignored] ___

viewer = <module 'viewer' from '/home/twillis/.tomfactory/workspaces/122/viewer.py'>
runs = [('accepted', 1.0, 100), ('accepted', 2.0, 100), ('accepted', 3.0, 100), ('accepted', 4.0, 100), ('accepted', 5.0, 100), ('accepted', 6.0, 100), ...]
cost_trend = (5.5, 10, 10, 15.5, 10, 10), per_100 = (5.5, 10, 10, 15.5, 10, 10)

    @pytest.mark.parametrize("runs, cost_trend, per_100", TREND_CASES)
    def test_codebase_trend_with(viewer, runs, cost_trend, per_100):
        codebase = viewer.Codebase(ERP, runs_of(viewer, runs))
>       assert codebase.cost_trend == viewer.Trend(*cost_trend)
                                      ^^^^^^^^^^^^^^^^^^^^^^^^^
E       TypeError: Trend.__new__() takes 5 positional arguments but 7 were given

tests/test_viewer.py:2590: TypeError
___________ test_codebase_trend_with[rejected_and_open_runs_skipped] ___________

viewer = <module 'viewer' from '/home/twillis/.tomfactory/workspaces/122/viewer.py'>
runs = [('accepted', 1.0, None), ('rejected', 100.0, None), ('', 100.0, None), ('accepted', 3.0, None), ('accepted', 2.0, None)]
cost_trend = (2.0, 3, 3, None, 0, 0), per_100 = (None, 3, 0, None, 0, 0)

    @pytest.mark.parametrize("runs, cost_trend, per_100", TREND_CASES)
    def test_codebase_trend_with(viewer, runs, cost_trend, per_100):
        codebase = viewer.Codebase(ERP, runs_of(viewer, runs))
>       assert codebase.cost_trend == viewer.Trend(*cost_trend)
                                      ^^^^^^^^^^^^^^^^^^^^^^^^^
E       TypeError: Trend.__new__() takes 5 positional arguments but 7 were given

tests/test_viewer.py:2590: TypeError
___ test_codebase_trend_with[an_even_count_takes_the_mean_of_the_middle_two] ___

viewer = <module 'viewer' from '/home/twillis/.tomfactory/workspaces/122/viewer.py'>
runs = [('accepted', 1.0, None), ('accepted', 4.0, None)]
cost_trend = (2.5, 2, 2, None, 0, 0), per_100 = (None, 2, 0, None, 0, 0)

    @pytest.mark.parametrize("runs, cost_trend, per_100", TREND_CASES)
    def test_codebase_trend_with(viewer, runs, cost_trend, per_100):
        codebase = viewer.Codebase(ERP, runs_of(viewer, runs))
>       assert codebase.cost_trend == viewer.Trend(*cost_trend)
                                      ^^^^^^^^^^^^^^^^^^^^^^^^^

… 480 lines left out …
______

viewer = <module 'viewer' from '/home/twillis/.tomfactory/workspaces/122/viewer.py'>
trend = (7.0, 10, 10, 10.0, 10, 1)
words = '$7.00 over the last 10 accepted runs, against $10.00 over the 10 before them (1 with lines of code changed): down 30%.'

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
>       sentence = viewer._trend_sentence(label, viewer.Trend(*trend), "with lines of code changed")
                                                 ^^^^^^^^^^^^^^^^^^^^
E       TypeError: Trend.__new__() takes 5 positional arguments but 7 were given

tests/test_viewer.py:2628: TypeError
___________ test_trend_sentence_says[recent_runs_but_none_measured] ____________

viewer = <module 'viewer' from '/home/twillis/.tomfactory/workspaces/122/viewer.py'>
trend = (None, 10, 0, None, 0, 0), words = 'nothing to measure yet.'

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
>       sentence = viewer._trend_sentence(label, viewer.Trend(*trend), "with lines of code changed")
                                                 ^^^^^^^^^^^^^^^^^^^^
E       TypeError: Trend.__new__() takes 5 positional arguments but 7 were given

tests/test_viewer.py:2628: TypeError
___________ test_trend_sentence_says[earlier_runs_but_none_measured] ___________

viewer = <module 'viewer' from '/home/twillis/.tomfactory/workspaces/122/viewer.py'>
trend = (2.5, 3, 3, None, 2, 0)
words = '$2.50 over the last 3 accepted runs; nothing earlier to compare with.'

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
>       sentence = viewer._trend_sentence(label, viewer.Trend(*trend), "with lines of code changed")
                                                 ^^^^^^^^^^^^^^^^^^^^
E       TypeError: Trend.__new__() takes 5 positional arguments but 7 were given

tests/test_viewer.py:2628: TypeError
_ test_render_costs_page_is_exactly_the_planned_document_for[a_per_100_line_with_an_unsized_accepted_run] _

viewer = <module 'viewer' from '/home/twillis/.tomfactory/workspaces/122/viewer.py'>
codebases = <function <lambda> at 0x778b4da64900>
body = '<section class="codebase">\n<h2>/work/bttr_erp</h2>\n<p class="trend">Median cost per run: $1.00 over the last 3 acce...m">0</td><td class="num">0</td><td class="num">$1.00</td><td class="num">0</td></tr>\n</tbody>\n</table>\n</section>\n'

    @pytest.mark.parametrize("codebases, body", RENDERED_COSTS)
    def test_render_costs_page_is_exactly_the_planned_document_for(viewer, codebases, body):
        page = viewer.render_costs_page(viewer.CostsPageData(codebases(viewer)))
>       assert page == document("Costs - tomfactory viewer", "Costs", COSTS_NOTE_LINE + body)
E       assert '<!doctype ht...y>\n</html>\n' == '<!doctype ht...y>\n</html>\n'
E         
E         Skipping 17840 identical leading characters in diff, use -v to show
E         -  the last 3 accepted runs (2 with lines of code changed); nothing earlier to compare with.</p>
E         ?           ^              -------------------------------
E         +  the last 2 accepted runs; nothing earlier to compare with.</p>
E         ?           ^
E           <table class="costs">...
E         
E         ...Full output truncated, use '-vv' to show

tests/test_viewer.py:2723: AssertionError
=========================== short test summary info ============================
FAILED tests/test_viewer.py::test_hand_off_type_has_its_fields_in_order[Trend-recent recent_runs recent_measured before before_runs before_measured]
FAILED tests/test_viewer.py::test_codebase_trend_with[no_accepted_runs] - Typ...
FAILED tests/test_viewer.py::test_codebase_trend_with[three_accepted_runs_and_nothing_before]
FAILED tests/test_viewer.py::test_codebase_trend_with[windows_of_ten_and_ten_the_oldest_five_ignored]
FAILED tests/test_viewer.py::test_codebase_trend_with[rejected_and_open_runs_skipped]
FAILED tests/test_viewer.py::test_codebase_trend_with[an_even_count_takes_the_mean_of_the_middle_two]
FAILED tests/test_viewer.py::test_codebase_trend_with[per_100_leaves_out_runs_without_a_value]
FAILED tests/test_viewer.py::test_codebase_trend_with[per_100_counts_every_accepted_run_in_each_window]
FAILED tests/test_viewer.py::test_trend_sentence_says[down] - TypeError: Tren...
FAILED tests/test_viewer.py::test_trend_sentence_says[up] - TypeError: Trend....
FAILED tests/test_viewer.py::test_trend_sentence_says[a_change_rounding_to_0]
FAILED tests/test_viewer.py::test_trend_sentence_says[nothing_against_nothing]
FAILED tests/test_viewer.py::test_trend_sentence_says[some_against_nothing]
FAILED tests/test_viewer.py::test_trend_sentence_says[nothing_before] - TypeE...
FAILED tests/test_viewer.py::test_trend_sentence_says[nothing_at_all] - TypeE...
FAILED tests/test_viewer.py::test_trend_sentence_says[one_run_each] - TypeErr...
FAILED tests/test_viewer.py::test_trend_sentence_says[some_recent_runs_without_a_value]
FAILED tests/test_viewer.py::test_trend_sentence_says[some_runs_without_a_value_in_both_windows]
FAILED tests/test_viewer.py::test_trend_sentence_says[some_earlier_runs_without_a_value]
FAILED tests/test_viewer.py::test_trend_sentence_says[recent_runs_but_none_measured]
FAILED tests/test_viewer.py::test_trend_sentence_says[earlier_runs_but_none_measured]
FAILED tests/test_viewer.py::test_render_costs_page_is_exactly_the_planned_document_for[a_per_100_line_with_an_unsized_accepted_run]
22 failed, 656 passed in 33.81s
```

### After the build

```text
........................................................................ [ 10%]
........................................................................ [ 21%]
........................................................................ [ 31%]
........................................................................ [ 42%]
........................................................................ [ 53%]
........................................................................ [ 63%]
........................................................................ [ 74%]
........................................................................ [ 84%]
........................................................................ [ 95%]
..............................                                           [100%]
678 passed in 32.71s
```

## Time and cost

| Step | Attempt | Model | Outcome | Minutes | Cost |
|------|---------|-------|---------|---------|------|
| plan | 1 | standard | passed | 2.2 | $0.56 |
| baseline | 1 | - | passed | 0.5 | $0.00 |
| write_tests | 1 | standard | passed | 1.1 | $0.38 |
| red | 1 | - | passed | 0.6 | $0.00 |
| build | 1 | standard | passed | 0.5 | $0.21 |
| test | 1 | - | passed | 0.5 | $0.00 |
| architecture_review | 1 | standard | passed | 0.6 | $0.39 |
| document | 1 | light | passed | 0.4 | $0.01 |
| review | 1 | standard | passed | 0.5 | $0.22 |
| finish | 1 | - | passed | 0.0 | $0.00 |

Total: 7.0 minutes of steps, $1.77.
Waiting for the operator, and between steps: 7.6 minutes.

## Commits on the run's branch

- `a90e029 Plan: Run V3b: a trend line names the accepted runs in its window`
- `bb75ac8 Tests: The tests check that a Trend has six fields: each window's…`
- `a16f38d Build: In viewer.py, Trend now has six fields: each window counts all…`
- `3aafe9b Backlog: A correct, well-scoped fix: windows now count all their…`
- `3d2ac60 Docs: The Costs page's trend lines now count every accepted run in…`

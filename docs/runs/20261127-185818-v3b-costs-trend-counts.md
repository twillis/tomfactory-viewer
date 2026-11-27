# Run 122

*A change run, started 2026-11-27 18:58 UTC.*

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

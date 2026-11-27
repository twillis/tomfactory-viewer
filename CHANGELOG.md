# Changelog

## Unreleased

### Added

- `viewer.py`: a Costs page at `/costs`, linked from the home page beside "All runs". For each codebase, newest first, one row per run with a recorded step cost: its date, kind and outcome, its cost split into design, tests and build, and review and docs, its change size (code, test and doc lines added plus removed), its cost per 100 lines of code changed, and the questions the operator answered. Above each codebase's table, two lines give the median cost per run and per 100 lines over the last 10 accepted runs against the 10 before, in words ("down 30%"). Costs are the agent program's estimates at API prices; open runs show "so far". Reads only, one read-only connection; no JavaScript. New: `TREND_RUNS`, `DESIGN_STEPS`, `BUILD_STEPS`, `step_phase`, `ChangeSize`, `RunCost`, `Trend`, `Codebase`, `CostsPageData`, `read_costs_page_data`, `render_costs_page`. See "Costs" in [docs/viewer.md](docs/viewer.md).
  - Things to know:
    - The phase lists copy the factory's step names; a step the factory adds or renames counts as review and docs until the lists are updated. This is in `docs/backlog.md`.
    - The `change_size` event's payload is read as the factory writes it (`code`, `tests`, `docs`, each with `added` and `removed`). `docs/run-store.md` does not describe it yet.
    - If any of the four tables cannot be read, the whole page is one "Costs unavailable" line. This is in `docs/backlog.md`.
- `viewer.py`: the board has a Queued column, left of Planning, for runs the factory queues behind the run that holds the line (its FR-161). Each queued run is a card in line order, first in line at the top, starting "Place 1" (the next run), then its number, state and request. A queued run is in no other column; one abandoned after it was queued is in Done. New: `QUEUED`, `in_line`, `RunSummary.holds_line`; `BOARD_COLUMNS` gains `queued` first; `_render_card` takes an optional `place`. See "The board" in [docs/viewer.md](docs/viewer.md).
  - Things to know: places are counted among the runs `factory status --brief` gives (the ten most recent). If more runs are queued than that, the places are wrong, and the board does not say so. This is in `docs/backlog.md`.
- `viewer.py`: long texts are readable. Prompts, plans, requests and agents' replies are rendered as Markdown (headings, paragraphs, lists, emphasis, inline and fenced code, tables, block quotes, links), with every character still escaped and a link kept only if it is http(s) or relative. A long text (2 KB or more) folds by section, each a closed `<details>` whose summary is the heading and the section's size, so the outline shows at a glance; a long log (a produced `output`, a check's note) folds behind its first line and size. Each long text has a "⤢ read" link to a reading mode that shows it alone over the page with every section open, closed by "✕ close" or Back; no JavaScript. A list of texts in what a step produced is a bulleted list instead of JSON. The renderer is the viewer's own, standard library only. New: `render_markdown`, `render_folded_markdown`, `render_log`, `LONG_TEXT_BYTES`, `LONG_LOG_LINES`, `LOG_FIELDS`. See "Long texts" in [docs/viewer.md](docs/viewer.md).
- `viewer.py`: a pipeline strip on each run's page and a board on the home page, both drawn from the stages the factory publishes (its FR-145) through its own command line, `factory show <id> --json --read-only` and `factory status --brief --read-only`, run with `uv run --project $TOMFACTORY_PATH`. The viewer keeps no copy of the factory's step tables. The strip shows the run's stages left to right in their groups, each done, current, to come, failed or skipped, as a symbol and a word. The board has five columns, Planning, Waiting on you (marked out), Building, Reviewing and Done (the newest five), one card per recent run. New: `factory_path()`, `FACTORY_TIMEOUT`, `Stage`, `Card`, `read_stages`, `read_board`, `BOARD_COLUMNS`, `DONE_SHOWN`; `render_page` and `render_run_page` take the board and the stages as an optional second argument, and draw nothing for them when it is left out. See "The board" and "The pipeline strip" in [docs/viewer.md](docs/viewer.md).
- Things to know about the strip and the board:
  - They need the factory's code (`TOMFACTORY_PATH`, by default the `tomfactory` folder beside this repository's) and uv. Without them each shows an "unavailable" line, and the rest of the page is unchanged.
  - Both commands are run read-only (the factory's FR-146): the factory ends no run and migrates nothing, and a home it would have to change makes that part "unavailable". The viewer's own reads stay read-only too.
  - The board reads `factory status --brief` (the factory's FR-147), without any step's prompt: about 15 KB for ten runs in about 0.16 s, where `status --json` was about 20 MB.

- `viewer.py`: a hello-world observability page. It says hello and shows the number of rows in the `runs` table of `factory.db`, found in `$TOMFACTORY_HOME` (default `~/.tomfactory`). The database is opened read-only and the app uses only the Python standard library. Start it with `python viewer.py` and open <http://127.0.0.1:8000/>. See [docs/viewer.md](docs/viewer.md).
- `tests/test_viewer.py`: tests for the viewer.
- `viewer.py`: the page now shows the outcome and reason of the most recent run, which is the row in `runs` with the highest `id`. If that run's `outcome` is empty (`NULL` or `""`), the page says "Latest run has not ended yet" instead. To see it, run `python viewer.py` and open <http://127.0.0.1:8000/>. See "Latest run" in [docs/viewer.md](docs/viewer.md).
- `docs/backlog.md`: findings from the architecture review of this change. The two that were warnings (the page could not tell an empty table from unreadable columns, and the count and latest run were read on separate connections) are fixed and removed. Five suggestions remain: three from that review and two from the review of the fix.
- `viewer.py`: a second page at `/runs` listing every run, highest `id` first. Each row shows the run's id, its outcome once ended or its state until then, the first 10 words of the request, when it was created (UTC), and how long it took or has been running ("so far"). The home page links to it with "All runs", just below the heading. To see it, run `python viewer.py` and open <http://127.0.0.1:8000/runs>. See "All runs" in [docs/viewer.md](docs/viewer.md).
- Things to know about the `/runs` page:
  - A run whose driver died but which is not marked ended shows its stored state and a duration that keeps growing.
  - A timestamp not written exactly as `2026-11-18T21:04:05Z` shows "unknown" for created and for the duration.
  - An empty `runs` table shows "No runs recorded yet". An unreadable database, table or column shows "Runs unavailable: could not read the runs table", with status 200.
  - There is no paging and no link back to the home page. `/runs/` and `/runs/7` return 404.
- `docs/backlog.md`: eight findings from the architecture review of the `/runs` page, one warning and seven suggestions. None is fixed in this change. The warning is that the standard-library-only import test also rejects imports of this codebase's own modules, so the viewer's layers cannot be split into separate files.
- `viewer.py`: a page at `/runs/<id>/steps/<step id>` showing one step in full: its name, persona, attempt, result and duration, what it was asked, what it produced (one entry per key), each check with its result and note, and its events in `id` order with time, kind and summary. To see it, run `python viewer.py`, open the page of a run and follow a step's name. See "One step" in [docs/viewer.md](docs/viewer.md).
- Things to know about the step page:
  - An unknown step, a step that belongs to another run and an unknown run all give the same 404 page, "No step with id … in run …". It does not say which.
  - An unreadable database or `steps` table shows "Step unavailable: could not read the steps table", with status 200. Unreadable `produced`, `checks` or `events` each show their own "unavailable" line and the rest of the page is kept.
  - Every event of the step is on the one page; there is no paging. Event payloads are not shown, and there is no link back to the run.
- `docs/backlog.md`: seven suggestions from the architecture review of the step page. None is fixed in this change.
- `viewer.py`: the run page (`/runs/<id>`), while the run has not ended, now reloads itself every 5 seconds and says which step the run is on and for how long, for example "Current step: test, 3m 7s so far", or "No step is running now". The page of an ended run is unchanged and does not refresh. To see it, run `python viewer.py` and open the page of a run in progress. See "One run while it is running" in [docs/viewer.md](docs/viewer.md).
- Things to know about the live run page:
  - The current step is the run's newest step row, if it has not finished. It is not read from `runs.current_step`.
  - The refresh is a `<meta http-equiv="refresh">` tag; there is no JavaScript.
  - The "run not found" and "could not read the runs table" pages do not refresh. An open page of a running run that hits one unreadable read stops refreshing until reloaded by hand.
  - A run whose driver died but which is not marked ended keeps refreshing, with a step time that keeps growing.
  - The home, runs and step pages still do not refresh.
- `docs/backlog.md`: five findings from the architecture review of the live run page, one warning and four suggestions. None is fixed in this change. The warning is that the current step is taken as the last step in display order, so listing steps newest first would silently name the oldest step as current.
- `viewer.py`: the run page (`/runs/<id>`) now ends with a "Latest activity" section listing the run's 20 most recent events, newest first, each with its time, kind and summary. It is read on every page load, so it updates every 5 seconds while the run has not ended. To see it, run `python viewer.py` and open the page of a run. See "Latest activity" in [docs/viewer.md](docs/viewer.md).
- Things to know about the latest activity section:
  - "Most recent" is by highest event `id`, not by `at`.
  - Events of the whole run are listed, including those that belong to no step. They do not link to their step, and payloads are not shown.
  - The page does not say when the run has more than 20 events, and there is no paging.
  - A run with no events shows "No events recorded". Unreadable events show "Events unavailable: could not read the events table" and the run and its steps are kept; unreadable steps no longer prevent the events from being shown.
  - The "run not found" and "could not read the runs table" pages have no such section.
- `docs/backlog.md`: six findings from the architecture review of the latest activity section, one warning and five suggestions. None is fixed in this change. The warning is that the run page and the step page show the same events table in opposite orders, and the run page never says it is showing 20 of more.
- `viewer.py`: if a run has not ended, the home page now shows it first, under the heading: "Run 7 has not ended: <first 10 words of the request>. Current step: test", with links to the run and the step, or "No step is running now". On `/runs`, that run's status is wrapped in `<mark>` so it stands out. To see it, run `python viewer.py` while a run is in progress and open <http://127.0.0.1:8000/> and <http://127.0.0.1:8000/runs>. See "The run that has not ended" in [docs/viewer.md](docs/viewer.md).
- Things to know about the open-run line:
  - It uses the same rules as the other pages: not ended means an empty `outcome`, and the current step is the newest step row if unfinished.
  - The "Latest run has not ended yet" line is kept, so a page can say the run has not ended twice.
  - The home page still does not refresh itself and shows no step time.
  - When the runs cannot be read the page shows "Open run unavailable: could not read the runs table". A `runs` table without a `request` column now gives this line too, even though the count and latest run still show.
  - When the `steps` table cannot be read the line says "No step is running now", with nothing saying the steps were unreadable.
- `docs/backlog.md`: six findings from the architecture review of the open-run line, two warnings and four suggestions. None is fixed in this change. The warnings are the unreadable-steps case above, and that "newest step" is still decided separately by the home page (in SQL) and by the run page (the last of its list), so the two could disagree if the run page's step order changed.

### Changed

- `viewer.py`: the Costs page's trend lines count the accepted runs in each window, not only the runs with a value. Before, "over the last 9 accepted runs" could describe a window of 10 in which one run had no per-100 value. Each median is still over the runs that have a value; when only some do, the line says how many in brackets, for example "over the last 10 accepted runs (9 with lines of code changed)". `Trend` has two new fields, `recent_measured` and `before_measured`, and its order is now `recent, recent_runs, recent_measured, before, before_runs, before_measured`, so code that builds it by position must change. `_trend_sentence` takes a third argument, the words for a run that has a value. New: `_measured_values`, `_measured_note`. Nothing else on the page changed. To see it, open `/costs` and read the per-100 line of a codebase; to check it, run `python -m pytest -q -p no:cacheprovider`. See "Trend" in [docs/viewer.md](docs/viewer.md).
  - Things to know:
    - A run whose change size is 0 lines of code has a size but no per-100 value, so it is counted in brackets as "with lines of code changed".
    - "Nothing earlier to compare with" still does not say that earlier accepted runs existed but had no value. This is in `docs/backlog.md`.
- `viewer.py`: the run page's steps table has two new columns, Started and Ended, between Attempt and Duration, in UTC as the other times are; Ended is empty while a step is still running. Every response, pages and refusals alike, now carries `Cache-Control: no-store`, so a browser never shows a stored copy and a reload, back or forward, or the run page's refresh, shows the factory's state as it is now. New: `_step_end`, `_Handler.end_headers`. See "The steps table" and "Limits" in [docs/viewer.md](docs/viewer.md).
  - Things to know:
    - A finished step whose `ended_at` cannot be read shows "unknown" under Ended; an unreadable `started_at` shows "unknown" under Started.
    - The step page does not show Started or Ended yet, so it says less than the row that links to it. This is in `docs/backlog.md`.
    - The Duration column is now the sixth; the stylesheet's right-alignment follows it.
    - A request line with no HTTP version gets no headers from the server library at all, so such a reply is not covered by the header.
- `viewer.py`: the run that holds the line is the one with no outcome and a state other than `queued`. The home page's open-run line and the `/runs` mark now name that run, and leave out a run queued behind it. The rule is `_HOLDS_LINE_SQL` in SQL and `_holds_line` in Python, next to `_NOT_ENDED_SQL` and `_ended`. `_render_column` takes the rendered card lines instead of the cards. A queued run's duration still says "so far".
- `viewer.py`: on the run page, each step's name in the steps table is now a link to that step's page. Nothing else in the row changed.
- `viewer.py`: `Check` has a third field, `note` (default `""`). `read_run_page_data` gives the same results as before, now through a shared helper, `_read_one_and_its_rows`, that the step page also uses.
- `viewer.py`: the home page has one new line, the "All runs" link, between the heading and the count. Nothing else on it changed.
- `viewer.py`: the page now says "Latest run unavailable: could not read outcome and reason from the runs table" when the latest run could not be read, and stays silent only when the `runs` table has no rows. The count and the latest run are read on one read-only connection in one read transaction, so a page shows one moment. `count_runs()` and `latest_run()` are replaced by `read_page_data()`, and `render_page` takes one `PageData` value. To see the new line, follow "To see the unavailable line" in [docs/viewer.md](docs/viewer.md); to check everything, run `python -m pytest -q -p no:cacheprovider`.
- Things to know about this change:
  - When the database or the `runs` table is missing, the page now shows two lines, "Run count unavailable" and then "Latest run unavailable". Before, it showed only the first.
  - The "Latest run unavailable" line always gives the same cause, "could not read outcome and reason from the runs table", even when the real cause is a missing file or a locked database. The data layer records that a fact could not be read, not why. This is in `docs/backlog.md`.
  - Code that calls `count_runs()`, `latest_run()` or `render_page(count, latest)` must change: the first two are gone, not kept as wrappers.

- `viewer.py`: `RunPageData` has a new field, `events`, between `steps` and `read_at`, so code that builds it by position must change. `_read_one_and_its_rows` now takes `(one_sql, params, *rows_sql)` and returns one set of rows per statement, each readable or not on its own. The step page's output is unchanged.
- `viewer.py`: `PageData` has a third field, `open_run` (an `OpenRun(id, request, step)`, `None` or `UNREADABLE`), with default `None`. Two-argument constructions still work, but the default states "no run is open", so leaving the field out claims that as fact. This is in `docs/backlog.md`.

### Beyond the request

- A `--port` option (default 8000), so the app can start when port 8000 is taken.
- When the database or the `runs` table is missing, the page still loads and shows "Run count unavailable" in place of the count.
- The server listens on `127.0.0.1` only.
- When the `runs` table has no rows, the page adds nothing below the count. A `runs` table without `outcome` or `reason` columns shows "Latest run unavailable" instead, so a renamed column no longer makes the latest-run lines disappear without a message.
- An ended run with an empty `reason` shows the outcome line only. A run with an empty `outcome` is shown as not ended even if `reason` has text, and that text is not shown.
- The run's id is not shown.

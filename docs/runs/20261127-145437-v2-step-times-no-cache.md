# Run 116

*A change run, started 2026-11-27 14:54 UTC.*

## The request

Run V2, viewer: step times and pages that are never stale.

Ask (from the operator, through the orchestrator), 2026-11-27, looking at a run's page: "need timestamps for latest
activity rows", then "Stamp is for the list above latest activity. Like it says results passed but nothing indicating
when"; and "sometimes it doesn't display the correct state until a hard r fresh".

**Who must be able to do what.**
- On a run's page, the steps table (above "Latest activity") shows, for each step, when it started and when it ended,
  beside its duration and result, so the operator can see when a step passed or failed. A step still running shows
  its start and no end. Times are written as the page already writes them (`_format_time`, as the activity table does).
- Every page the viewer serves (the board, a run's page, a step's page, every other page and its refusals) is never
  shown from a browser's cache: a plain reload, back and forward, a reopened tab and the run page's own refresh
  always show the factory's state as it is now. Measured by the orchestrator on 2026-11-27: responses carry no
  caching header today (only Content-Type and Content-Length, `viewer.py` around line 2110), so a browser may reuse
  an old copy. `Cache-Control: no-store` on every response is the usual answer; the planner may choose another if it
  says why.

**Exceptions, said here so they are not asked:** no JavaScript; the board gains no refresh of its own (not asked); the
times stay in UTC as the rest of the page shows them.

**Layers this change touches:** `viewer.py`'s presentation (the steps table) and its HTTP responses, and the tests.

**Done when:** a run's page shows each step's start and end; every response carries the no-cache header; the tests
show both.

## The approved plan (version 1)

# Plan: step times on the run page, and no response ever cached

## What changes, in one paragraph
Two new columns go into the run page's steps table, **Started** and **Ended**, between Attempt and Duration. Started shows `_format_time(step.started_at)`. Ended is empty while the step is unfinished, otherwise `_format_time(step.ended_at)`. Every HTTP response gets `Cache-Control: no-store`. This is done by overriding `end_headers` once in `_Handler`. Python's `BaseHTTPRequestHandler` sends every response through `end_headers`, including its own `send_error` refusals (the unserved-path 404 and the 501 for POST/HEAD). So one override covers every page and every refusal, with no other code to touch.

## Why `no-store`
The request names `no-store` and nothing argues for another value. `no-cache` would still let the browser keep a copy and reuse it after asking the server whether it is still current. The viewer sends no `ETag` or `Last-Modified`, so it has no way to answer that question. `no-store` tells the browser and any proxy to keep nothing, so reload, back/forward, a reopened tab and the run page's `<meta http-equiv="refresh">` all fetch again. `Pragma` and `Expires` are left out: they only matter for HTTP/1.0 caches, and the request does not ask for them.

## Files

### `viewer.py` (builder)
1. **New presentation helper**, placed right after `_step_duration`:
   ```python
   def _step_end(step: StepSummary) -> str:
       """Return when the step ended as text; empty while it has not finished."""
       if not step.finished:
           return ""
       return _format_time(step.ended_at)
   ```
   A finished step whose `ended_at` cannot be read shows `unknown`, just as its Duration already does.
2. **`_render_step_row`**: between the `step-attempt` cell and the `step-duration` cell, add
   `f'<td class="step-started">{_format_time(step.started_at)}</td>'`
   `f'<td class="step-ended">{_step_end(step)}</td>'`
3. **`_render_steps`**: the header row becomes
   `<tr><th>Name</th><th>Persona</th><th>Attempt</th><th>Started</th><th>Ended</th><th>Duration</th><th>Result</th><th>Checks</th></tr>`
4. **`STYLESHEET`**:
   - add `.step-started, .step-ended` to the monospace rule (the one that lists `.event-time`) and to the `white-space: nowrap` rule (the one that lists `.run-created`, `.event-time`). They then look like the Created and activity Time columns.
   - Duration's header moves from the 4th column to the 6th, so change `table#steps th:nth-child(4)` to `table#steps th:nth-child(6)`. Leave `th:nth-child(3)` (Attempt) as it is.
5. **`_Handler`**: add one method above `do_GET`:
   ```python
   def end_headers(self) -> None:
       """Mark every response, pages and refusals alike, as never to be stored."""
       self.send_header("Cache-Control", "no-store")
       super().end_headers()
   ```
   Leave `do_GET` unchanged. No other function changes. The data layer already supplies `started_at`, `ended_at` and `finished` on `StepSummary`.

### `tests/test_viewer.py` (test writer)
- **Helpers**:
  - add `ENDED_TEXT = "2026-11-18 21:07:12 UTC"` beside `CREATED_TEXT`. It is `ENDED_DT` in the page's format.
  - add `started=CREATED_TEXT, ended=ENDED_TEXT` as the **last** two parameters of `step_row`, so the positional `PASSED_STEP_ROW`/`FAILED_STEP_ROW` calls keep working. They emit `<td class="step-started">{started}</td><td class="step-ended">{ended}</td>` between the attempt and duration cells.
  - add `<th>Started</th><th>Ended</th>` after Attempt in `STEPS_TABLE_OPEN`.
  - add `"ended": ""` to `SO_FAR`.
- **`STEP_ROWS`** (one table of cases for the row rule) becomes:
  - a passed step: start and end shown (default row).
  - a failed step: start and end shown (`FAILED_STEP_ROW`).
  - an unfinished step: start shown, Ended empty, `3m 7s so far`.
  - a finished step without `ended_at`: start shown, Ended `unknown`, Duration `unknown`.
  - an unfinished step without `started_at`: Started `unknown`, Ended empty, Duration `unknown`.
  - **new**: a finished step without `started_at`: Started `unknown`, Ended `ENDED_TEXT`, Duration `unknown`.
  - unreadable checks: unchanged apart from the new cells.
- **`LIVE_RUN_DOCUMENTS`**: the case with no start time needs `started="unknown", ended=""`. The other unfinished rows get their empty Ended through `SO_FAR`.
- **No-store on pages**: in `test_get_answers_200_with_the_page_rendered_from_what_was_read` (4 pages × 2 queries), add `assert headers.get_all("Cache-Control") == ["no-store"]`. This also checks the header is sent exactly once.
- **No-store on refusals**: a new parametrised test, `test_every_refusal_is_marked_no_store`, with a table of `(method, path, status)`:
  - `GET /runs/99` → 404 (run not found; database with run 7)
  - `GET /runs/7/steps/99` → 404 (step not found)
  - `GET /runs/8/steps/1` → 404 (a step under another run; use `TWO_RUNS`)
  - `GET /nope` → 404 (unserved path, from `send_error`)
  - `POST /` → 501
  - `HEAD /` → 501
  
  Each case asserts the status and `headers.get_all("Cache-Control") == ["no-store"]`.
- **No-store with no database**: in `test_get_answers_200_with_the_unavailable_page_when_there_is_no_database`, take the headers and assert the same header list.

### `docs/viewer.md`, `CHANGELOG.md` (documenter)
- In "One run while it is running", or just before "Latest activity", say what the steps table shows: columns Name, Persona, Attempt, Started, Ended, Duration, Result, Checks. Started and Ended are in UTC as `2026-11-18 21:04:05 UTC`. Ended is empty while a step runs and `unknown` when it cannot be read.
- Add a sentence under "Limits" or "Start it": every response, refusals included, carries `Cache-Control: no-store`, so a browser never shows a stored copy.
- Add one CHANGELOG entry.

### Architect
This run settles no backlog entry. The run 12 entry "the page of a live run that gets one `UNREADABLE` read comes back without the refresh tag and stays stale until reloaded by hand" is about a missing refresh tag, not about caching, so it stays open.

## How this differs from what it carries over
- Started uses `_format_time` exactly as the Created column and the activity Time column do.
- Ended does not pass a missing time straight to `_format_time`, which would print `unknown`. A step that is still running has no end yet, rather than an unknown one, and the request says it "shows its start and no end". So the cell is empty. Only a finished step with an unreadable `ended_at` says `unknown`.

## Assumptions
- The step page (`/runs/<id>/steps/<id>`) does not get Started/Ended. The request asks for them only on the run page's steps table. The step page's note "the same facts as the step's row on the run page" is still true as a subset.
- http.server's own 400 replies to malformed request lines also go through `end_headers`, so they get the header too. They are not tested: a request line with no version gets no headers at all from http.server, and these replies come from the library, not from the viewer.

## Done when
The tests above pass: each step row shows its start and end, and every page and refusal carries exactly one `Cache-Control: no-store`. The full suite passes with `python -m pytest -q -p no:cacheprovider`.

## Left for the operator at merge
Nothing outside `docs/` and `CHANGELOG.md` goes out of date.

## How it follows the ideals

- Well-defined layers: the step times are drawn only from fields the data layer already supplies on `StepSummary`, and the caching rule lives only in the HTTP layer (`_Handler.end_headers`), so neither layer reaches into the other.
- Readable top to bottom: `_step_end` is a named three-line function with a plain `if`, and the header rule is one documented override instead of a header repeated at each send site.
- Follow the language's strengths: overriding `end_headers` is how `BaseHTTPRequestHandler` is meant to be extended, and it covers the library's own `send_error` refusals with no extra code.
- Parametrised tests: the row rule stays one `STEP_ROWS` table with one new case, and every refusal is one `(method, path, status)` table in a single test.

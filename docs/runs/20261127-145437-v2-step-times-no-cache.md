# Run 116: accepted

*A change run, started 2026-11-27 14:54 UTC, took 60m 43s, an estimated $1.94 of agent time.*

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

- The run page's steps table now has Started and Ended columns between Attempt and Duration. Both use _format_time as the activity table does, so the times are in UTC. A running step shows its start and an empty Ended cell, which is what the request asked.
- Every response now carries Cache-Control: no-store through a single end_headers override in _Handler. Pages, the viewer's own 404s and the library's 404 and 501 refusals all pass through it.
- The tests check that the header appears exactly once on all four pages with and without a query string, on the unavailable page, and on six refusals (three not-found cases, an unserved path, POST and HEAD). The steps-table cases cover a passed step, a failed step, a running step, and steps with no readable start or end.
- The change follows the plan item by item, including the helper's place and name, the header row, the stylesheet edits and Duration's right-alignment moving from column 4 to 6, the test tables and the doc sections.
- The step page still shows no Started or Ended. The plan named this as an assumption, and the backlog and docs record it.
- Replies to request lines with no HTTP version get no headers from the server library, so they cannot carry the header. The plan named this, the CHANGELOG records it, and it does not fall short of the request.
- The test run reports 598 passed. I accepted from reading the code and ran nothing myself.

## What changed

The run page's steps table has two new columns, Started and Ended, between Attempt and Duration, in UTC as the other times are. Ended is empty while a step is still running, and shows "unknown" when a finished step's end time cannot be read; Started shows "unknown" when its start time cannot be read. Every response the viewer sends, including the 404 and 501 refusals and the unavailable pages, now carries `Cache-Control: no-store`, so reloads, back and forward, reopened tabs and the run page's refresh fetch the current state. docs/viewer.md gained a "The steps table" section and a Limits bullet with a curl check for the header. The CHANGELOG has one entry under Changed. Two things the operator should know: the step page does not show Started or Ended yet (recorded in docs/backlog.md by the architect), and a malformed request line with no HTTP version gets no headers from the server library, so it is not covered by the header.

## Smells

Measured by the factory and reported, never a reason a step went back: tidy them at merge or in a later tidy.

- none

## What the factory measured

- The tests after the build, as the factory ran them (test, attempt 1): passed. The test command's last line: `598 passed in 30.57s`
- Lines of tests this run added: 44; the codebase's budget for one run: 300, so within it.
- Lines of tests this run removed or rewrote: 11; test files deleted: none. A test cut removes lines: none were cut only if this is 0.
- Smells found: none.
- Coverage: not measured on this codebase.

## The tests before and after the build

### Before the build

```text
........................................................................ [ 12%]
........................................................................ [ 24%]
.........................F.............................................. [ 36%]
........................................................................ [ 48%]
....................................................F..F...........FFFF. [ 60%]
....FFFFFFFF.......................FFFFFFFFFFFF......................... [ 72%]
...........FFFFFF....................................................... [ 84%]
........................................................................ [ 96%]
......................                                                   [100%]
=================================== FAILURES ===================================
______ test_rendering_does_not_open_the_database_or_look_up_its_path[run] ______

viewer = <module 'viewer' from '/home/twillis/.tomfactory/workspaces/116/viewer.py'>
home = PosixPath('/tmp/pytest-of-twillis/pytest-0/test_rendering_does_not_open_t6')
monkeypatch = <_pytest.monkeypatch.MonkeyPatch object at 0x72d043023700>
render = <function <lambda> at 0x72d043077e20>, forbid_db_path = True
shown = '<dl id="run">\n<dt>Request</dt><dd id="run-request" class="markdown"><p>given by the caller</p>\n</dd>\n<dt>Target</d..."step-duration">3m 7s</td><td class="step-result" data-result="passed">passed</td><td class="step-checks"></td></tr>\n'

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
    
>       assert shown.format(db=db) in render(viewer)
E       assert '<dl id="run">\n<dt>Request</dt><dd id="run-request" class="markdown"><p>given by the caller</p>\n</dd>\n<dt>Target</d..."step-duration">3m 7s</td><td class="step-result" data-result="passed">passed</td><td class="step-checks"></td></tr>\n' in '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<title>Run 7 - tomfactory viewer</title>\n<style>\...</td></tr>\n</tbody>\n</table>\n<h2>Latest activity</h2>\n<p id="no-events">No events recorded</p>\n</body>\n</html>\n'
E        +  where '<dl id="run">\n<dt>Request</dt><dd id="run-request" class="markdown"><p>given by the caller</p>\n</dd>\n<dt>Target</d..."step-duration">3m 7s</td><td class="step-result" data-result="passed">passed</td><td class="step-checks"></td></tr>\n' = <built-in method format of str object at 0x64aeb6678520>(db='/tmp/pytest-of-twillis/pytest-0/test_rendering_does_not_open_t6/factory.db')
E        +    where <built-in method format of str object at 0x64aeb6678520> = '<dl id="run">\n<dt>Request</dt><dd id="run-request" class="markdown"><p>given by the caller</p>\n</dd>\n<dt>Target</d..."step-duration">3m 7s</td><td class="step-result" data-result="passed">passed</td><td class="step-checks"></td></tr>\n'.format
E        +  and   '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<title>Run 7 - tomfactory viewer</title>\n<style>\...</td></tr>\n</tbody>\n</table>\n<h2>Latest activity</h2>\n<p id="no-events">No events recorded</p>\n</body>\n</html>\n' = <function <lambda> at 0x72d043077e20>(<module 'viewer' from '/home/twillis/.tomfactory/workspaces/116/viewer.py'>)

tests/test_viewer.py:1329: AssertionError
__ test_render_run_page_is_exactly_the_planned_document_for[a_run_with_steps] __

viewer = <module 'viewer' from '/home/twillis/.tomfactory/workspaces/116/viewer.py'>
render = <function <lambda> at 0x72d043071f80>, heading = 'Run 7'
body = '<dl id="run">\n<dt>Request</dt><dd id="run-request" class="markdown"><p>Add a page for one run</p>\n</dd>\n<dt>Target...ts (failed)</span></td></tr>\n</tbody>\n</table>\n<h2>Latest activity</h2>\n<p id="no-events">No events recorded</p>\n'

    @pytest.mark.parametrize("render, heading, body", RUN_DOCUMENTS)
    def test_render_run_page_is_exactly_the_planned_document_for(
        viewer, render, heading, body
    ):
>       assert render(viewer) == document(f"{heading} - tomfactory viewer", heading, body)
E       AssertionError: assert '<!doctype ht...y>\n</html>\n' == '<!doctype ht...y>\n</html>\n'
E         
E         Skipping 17811 identical leading characters in diff, use -v to show
E         - t</th><th>Started</th><th>Ended</th><th>Duration</th><th>Result</th><th>Checks</th></tr>
E         ?  ------------------------------
E         + t</th><th>Duration</th><th>Result</th><th>Checks</th></tr>
E           </thead>
E           <tbody>...
E         
E         ...Full output truncated, use '-vv' to show

tests/test_viewer.py:2075: AssertionError
_ test_render_run_page_is_exactly_the_planned_document_for[a_run_with_events_after_its_steps] _

viewer = <module 'viewer' from '/home/twillis/.tomfactory/workspaces/116/viewer.py'>
render = <function <lambda> at 0x72d043072160>, heading = 'Run 7'
body = '<dl id="run">\n<dt>Request</dt><dd id="run-request" class="markdown"><p>Add a page for one run</p>\n</dd>\n<dt>Target...event-time">unknown</td><td class="event-kind">check</td><td class="event-summary">red</td></tr>\n</tbody>\n</table>\n'

    @pytest.mark.parametrize("render, heading, body", RUN_DOCUMENTS)
    def test_render_run_page_is_exactly_the_planned_document_for(
        viewer, render, heading, body
    ):
>       assert render(viewer) == document(f"{heading} - tomfactory viewer", heading, body)
E       AssertionError: assert '<!doctype ht...y>\n</html>\n' == '<!doctype ht...y>\n</html>\n'
E         
E         Skipping 17811 identical leading characters in diff, use -v to show
E         - t</th><th>Started</th><th>Ended</th><th>Duration</th><th>Result</th><th>Checks</th></tr>
E         ?  ------------------------------
E         + t</th><th>Duration</th><th>Result</th><th>Checks</th></tr>
E           </thead>
E           <tbody>...
E         
E         ...Full output truncated, use '-vv' to show

tests/test_viewer.py:2075: AssertionError
_ test_render_run_page_of_a_run_not_ended_refreshes_every_5_seconds_and_shows[an_unfinished_newest_step_linked_with_its_time_so_far] _

viewer = <module 'viewer' from '/home/twillis/.tomfactory/workspaces/116/viewer.py'>
steps = <function <lambda> at 0x72d043072520>
lines = '<p id="current-step">Current step: <
… 501 lines left out …
ody = fetch(port, path)
        assert status == 200
>       assert headers.get_all("Cache-Control") == ["no-store"]
E       AssertionError: assert None == ['no-store']
E        +  where None = get_all('Cache-Control')
E        +    where get_all = <http.client.HTTPMessage object at 0x72d042245f90>.get_all

tests/test_viewer.py:2436: AssertionError
----------------------------- Captured stderr call -----------------------------
127.0.0.1 - - [27/Nov/2026 10:52:13] "GET /runs/7/steps/1 HTTP/1.1" 200 -
____________ test_every_refusal_is_marked_no_store[a_run_not_found] ____________

home = PosixPath('/tmp/pytest-of-twillis/pytest-0/test_every_refusal_is_marked_n0')
port = 45695, method = 'GET', path = '/runs/99', status = 404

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
>       assert headers.get_all("Cache-Control") == ["no-store"]
E       AssertionError: assert None == ['no-store']
E        +  where None = get_all('Cache-Control')
E        +    where get_all = <http.client.HTTPMessage object at 0x72d0421e62b0>.get_all

tests/test_viewer.py:2614: AssertionError
----------------------------- Captured stderr call -----------------------------
127.0.0.1 - - [27/Nov/2026 10:52:32] "GET /runs/99 HTTP/1.1" 404 -
___________ test_every_refusal_is_marked_no_store[a_step_not_found] ____________

home = PosixPath('/tmp/pytest-of-twillis/pytest-0/test_every_refusal_is_marked_n1')
port = 41493, method = 'GET', path = '/runs/7/steps/99', status = 404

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
>       assert headers.get_all("Cache-Control") == ["no-store"]
E       AssertionError: assert None == ['no-store']
E        +  where None = get_all('Cache-Control')
E        +    where get_all = <http.client.HTTPMessage object at 0x72d0421e6a30>.get_all

tests/test_viewer.py:2614: AssertionError
----------------------------- Captured stderr call -----------------------------
127.0.0.1 - - [27/Nov/2026 10:52:32] "GET /runs/7/steps/99 HTTP/1.1" 404 -
_______ test_every_refusal_is_marked_no_store[a_step_under_another_run] ________

home = PosixPath('/tmp/pytest-of-twillis/pytest-0/test_every_refusal_is_marked_n2')
port = 38073, method = 'GET', path = '/runs/8/steps/1', status = 404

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
>       assert headers.get_all("Cache-Control") == ["no-store"]
E       AssertionError: assert None == ['no-store']
E        +  where None = get_all('Cache-Control')
E        +    where get_all = <http.client.HTTPMessage object at 0x72d0421e6df0>.get_all

tests/test_viewer.py:2614: AssertionError
----------------------------- Captured stderr call -----------------------------
127.0.0.1 - - [27/Nov/2026 10:52:33] "GET /runs/8/steps/1 HTTP/1.1" 404 -
___________ test_every_refusal_is_marked_no_store[an_unserved_path] ____________

home = PosixPath('/tmp/pytest-of-twillis/pytest-0/test_every_refusal_is_marked_n3')
port = 42095, method = 'GET', path = '/nope', status = 404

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
>       assert headers.get_all("Cache-Control") == ["no-store"]
E       AssertionError: assert None == ['no-store']
E        +  where None = get_all('Cache-Control')
E        +    where get_all = <http.client.HTTPMessage object at 0x72d0421e71b0>.get_all

tests/test_viewer.py:2614: AssertionError
----------------------------- Captured stderr call -----------------------------
127.0.0.1 - - [27/Nov/2026 10:52:33] code 404, message Not Found
127.0.0.1 - - [27/Nov/2026 10:52:33] "GET /nope HTTP/1.1" 404 -
________________ test_every_refusal_is_marked_no_store[a_post] _________________

home = PosixPath('/tmp/pytest-of-twillis/pytest-0/test_every_refusal_is_marked_n4')
port = 41779, method = 'POST', path = '/', status = 501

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
>       assert headers.get_all("Cache-Control") == ["no-store"]
E       AssertionError: assert None == ['no-store']
E        +  where None = get_all('Cache-Control')
E        +    where get_all = <http.client.HTTPMessage object at 0x72d0421e7570>.get_all

tests/test_viewer.py:2614: AssertionError
----------------------------- Captured stderr call -----------------------------
127.0.0.1 - - [27/Nov/2026 10:52:34] code 501, message Unsupported method ('POST')
127.0.0.1 - - [27/Nov/2026 10:52:34] "POST / HTTP/1.1" 501 -
________________ test_every_refusal_is_marked_no_store[a_head] _________________

home = PosixPath('/tmp/pytest-of-twillis/pytest-0/test_every_refusal_is_marked_n5')
port = 35939, method = 'HEAD', path = '/', status = 501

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
>       assert headers.get_all("Cache-Control") == ["no-store"]
E       AssertionError: assert None == ['no-store']
E        +  where None = get_all('Cache-Control')
E        +    where get_all = <http.client.HTTPMessage object at 0x72d0421e76b0>.get_all

tests/test_viewer.py:2614: AssertionError
----------------------------- Captured stderr call -----------------------------
127.0.0.1 - - [27/Nov/2026 10:52:34] code 501, message Unsupported method ('HEAD')
127.0.0.1 - - [27/Nov/2026 10:52:34] "HEAD / HTTP/1.1" 501 -
=========================== short test summary info ============================
FAILED tests/test_viewer.py::test_rendering_does_not_open_the_database_or_look_up_its_path[run]
FAILED tests/test_viewer.py::test_render_run_page_is_exactly_the_planned_document_for[a_run_with_steps]
FAILED tests/test_viewer.py::test_render_run_page_is_exactly_the_planned_document_for[a_run_with_events_after_its_steps]
FAILED tests/test_viewer.py::test_render_run_page_of_a_run_not_ended_refreshes_every_5_seconds_and_shows[an_unfinished_newest_step_linked_with_its_time_so_far]
FAILED tests/test_viewer.py::test_render_run_page_of_a_run_not_ended_refreshes_every_5_seconds_and_shows[an_unfinished_step_with_no_start_time_running_for_unknown]
FAILED tests/test_viewer.py::test_render_run_page_of_a_run_not_ended_refreshes_every_5_seconds_and_shows[markup_in_the_step_name_escaped]
FAILED tests/test_viewer.py::test_render_run_page_of_a_run_not_ended_refreshes_every_5_seconds_and_shows[a_finished_newest_step_so_no_step_is_running]
FAILED tests/test_viewer.py::test_render_run_page_shows_the_exact_row_of[a_passed_step]
FAILED tests/test_viewer.py::test_render_run_page_shows_the_exact_row_of[a_failed_step]
FAILED tests/test_viewer.py::test_render_run_page_shows_the_exact_row_of[a_step_not_yet_finished_shows_its_start_no_end_and_says_so_far]
FAILED tests/test_viewer.py::test_render_run_page_shows_the_exact_row_of[a_finished_step_without_ended_at_has_unknown_end_and_duration]
FAILED tests/test_viewer.py::test_render_run_page_shows_the_exact_row_of[an_unfinished_step_without_started_at_has_unknown_start_and_no_end]
FAILED tests/test_viewer.py::test_render_run_page_shows_the_exact_row_of[a_finished_step_without_started_at_still_shows_its_end]
FAILED tests/test_viewer.py::test_render_run_page_shows_the_exact_row_of[unreadable_checks]
FAILED tests/test_viewer.py::test_render_run_page_shows_other_steps_checks_beside_unreadable_ones
FAILED tests/test_viewer.py::test_get_answers_200_with_the_page_rendered_from_what_was_read[home-no_query]
FAILED tests/test_viewer.py::test_get_answers_200_with_the_page_rendered_from_what_was_read[home-query_string]
FAILED tests/test_viewer.py::test_get_answers_200_with_the_page_rendered_from_what_was_read[runs-no_query]
FAILED tests/test_viewer.py::test_get_answers_200_with_the_page_rendered_from_what_was_read[runs-query_string]
FAILED tests/test_viewer.py::test_get_answers_200_with_the_page_rendered_from_what_was_read[run-no_query]
FAILED tests/test_viewer.py::test_get_answers_200_with_the_page_rendered_from_what_was_read[run-query_string]
FAILED tests/test_viewer.py::test_get_answers_200_with_the_page_rendered_from_what_was_read[step-no_query]
FAILED tests/test_viewer.py::test_get_answers_200_with_the_page_rendered_from_what_was_read[step-query_string]
FAILED tests/test_viewer.py::test_get_answers_200_with_the_unavailable_page_when_there_is_no_database[home]
FAILED tests/test_viewer.py::test_get_answers_200_with_the_unavailable_page_when_there_is_no_database[runs]
FAILED tests/test_viewer.py::test_get_answers_200_with_the_unavailable_page_when_there_is_no_database[run]
FAILED tests/test_viewer.py::test_get_answers_200_with_the_unavailable_page_when_there_is_no_database[step]
FAILED tests/test_viewer.py::test_every_refusal_is_marked_no_store[a_run_not_found]
FAILED tests/test_viewer.py::test_every_refusal_is_marked_no_store[a_step_not_found]
FAILED tests/test_viewer.py::test_every_refusal_is_marked_no_store[a_step_under_another_run]
FAILED tests/test_viewer.py::test_every_refusal_is_marked_no_store[an_unserved_path]
FAILED tests/test_viewer.py::test_every_refusal_is_marked_no_store[a_post] - ...
FAILED tests/test_viewer.py::test_every_refusal_is_marked_no_store[a_head] - ...
33 failed, 565 passed in 31.14s
```

### After the build

```text
........................................................................ [ 12%]
........................................................................ [ 24%]
........................................................................ [ 36%]
........................................................................ [ 48%]
........................................................................ [ 60%]
........................................................................ [ 72%]
........................................................................ [ 84%]
........................................................................ [ 96%]
......................                                                   [100%]
598 passed in 30.57s
```

## Time and cost

| Step | Attempt | Model | Outcome | Minutes | Cost |
|------|---------|-------|---------|---------|------|
| plan | 1 | standard | passed | 1.9 | $0.68 |
| baseline | 1 | - | passed | 0.5 | $0.00 |
| write_tests | 1 | standard | passed | 1.1 | $0.45 |
| red | 1 | - | passed | 0.5 | $0.00 |
| build | 1 | standard | passed | 0.6 | $0.21 |
| test | 1 | - | passed | 0.5 | $0.00 |
| architecture_review | 1 | standard | passed | 0.7 | $0.38 |
| document | 1 | light | passed | 0.4 | $0.01 |
| review | 1 | standard | passed | 0.5 | $0.20 |
| finish | 1 | - | passed | 0.0 | $0.00 |

Total: 6.7 minutes of steps, $1.94.
Waiting for the operator, and between steps: 22.7 minutes.

## Commits on the run's branch

- `960a0ad Plan: step times on the run page, and no response ever cached`
- `e93d677 Tests: The tests check that each run-page step row shows Started (via…`
- `3d757e4 Build: Added Started and Ended columns to the run page's steps table…`
- `ff16615 Backlog: A small, well-placed change: one end_headers override covers…`
- `d2e28aa Docs: The run page's steps table has two new columns, Started and…`

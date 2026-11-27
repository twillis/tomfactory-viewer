# tomfactory viewer

Five web pages about the factory's runs.

- The home page, at `/`, says "Hello from the factory" and shows how many runs the factory has recorded, which is the number of rows in the `runs` table. Below the count it shows the outcome and reason of the most recent run. It links to the runs page ("All runs") and to the Costs page ("Costs"). The home page shows first the run that holds the line: not ended and not queued behind another run. See "The run that holds the line" below. The runs queued behind it are on the board.
- The runs page, at `/runs`, lists every run, newest first, and highlights the run that holds the line. See "All runs" below.
- The run page, at `/runs/<id>`, shows one run, a table of its steps and its latest activity, the run's 20 newest events. An unknown id gives a 404 page. Until the run has ended, the page also says which step the run is on now and reloads itself every 5 seconds. See "One run while it is running" and "Latest activity" below.
- The step page, at `/runs/<id>/steps/<step id>`, shows one step in full. See "One step" below.
- The Costs page, at `/costs`, shows what each run cost, per codebase, with its change size, its cost per 100 lines of code changed and its trend. See "Costs" below.
- The home page also has a board, one card per recent run in a column by stage group, and the run page a pipeline strip, the run's stages left to right. Both are drawn from the stages the factory publishes. See "The board" and "The pipeline strip" below.

## Start it

From the repository root:

```
python viewer.py
```

Then open <http://127.0.0.1:8000/>. Press Ctrl+C to stop.

To use another port:

```
python viewer.py --port 9000
```

## Requirements

Python 3.10 or later. There is nothing to install; the app uses only the standard library.

The board and the pipeline strip also need the factory's code and [uv](https://docs.astral.sh/uv/), which runs it. Without them those two show an "unavailable" line and every other part of every page is as before.

## Where it reads from

`factory.db` in the directory named by `TOMFACTORY_HOME`. If the variable is unset or empty, it uses `~/.tomfactory`.

```
TOMFACTORY_HOME=/path/to/home python viewer.py
```

The database is opened read-only (`mode=ro`). The viewer never creates the file or its directory and never writes to the database.

The board and the pipeline strip are not read from the database. The factory decides a run's stages from its own step tables, and the viewer keeps no copy of them, so it asks the factory, running its command line:

```
uv run --project <factory> python -m factory status --brief --read-only      # the board
uv run --project <factory> python -m factory show <id> --json --read-only   # one run's strip
```

`<factory>` is the folder of the factory's code, named by `TOMFACTORY_PATH`; unset or empty, it is the `tomfactory` folder beside this repository's. `TOMFACTORY_HOME` is passed on as it is, so the factory reads the same home as the viewer.

```
TOMFACTORY_HOME=/path/to/home TOMFACTORY_PATH=/path/to/tomfactory python viewer.py
```

Both are read-only (the factory's FR-146): the factory opens its database read-only, ends no run whose driver has died and brings no older database up to date; a home it would have to change is refused, and that part of the page is "unavailable". `status --brief` (its FR-147) gives the board only what it needs, without any step's prompt: about 15 KB for the ten most recent runs. A command that cannot be run, fails, takes more than 30 seconds or prints something that is not the published shape makes that part "unavailable".

Every page reads the database afresh on every request, so reloading a page shows the current values. Only the page of a run that has not ended reloads itself, every 5 seconds; the other pages do not refresh themselves.

## Latest run

The latest run is the row in `runs` with the highest `id`. The page reads its `outcome` and `reason` columns and shows one of the following below the count:

- **The run has ended** (its `outcome` is not empty):

  > Latest run outcome: **passed**
  >
  > Latest run reason: all green

  The reason line is left out if `reason` is empty.

- **The run has not ended** (its `outcome` is `NULL` or the empty string):

  > Latest run has not ended yet

  Only the latest row counts. If it has not ended, the page says so even when older runs have ended. Any text in `reason` is not shown until `outcome` is filled in.

- **There are no runs** (the `runs` table has no rows): nothing is added. The count shows 0.

- **The latest run could not be read** (the database, the `runs` table, or either of the `outcome` and `reason` columns is missing):

  > Latest run unavailable: could not read outcome and reason from the runs table

  In the missing-column case the count is still shown above this line. The wording is the same whatever the cause, so it also appears when the file is missing or the database is locked; the line above it tells you whether the count could be read.

The run's id is not shown. Outcome and reason text is HTML-escaped.

The count, the latest run and the run that holds the line are read on one read-only connection, inside one read transaction, so the home page shows them all from the same moment.

## The run that holds the line

If a run holds the line, the home page shows one line about it first, directly under the heading and above the "All runs" link:

> Run [7](http://127.0.0.1:8000/runs/7) has not ended: Add a page for one run. Current step: [test](http://127.0.0.1:8000/runs/7/steps/12)

The id links to the run's page and the step name to the step's page. The request is cut to its first 10 words, followed by `…` if there were more, as on `/runs`. When no step is running, the line ends "No step is running now" instead of naming a step.

The line has three forms:

- **A run holds the line:** the line above.
- **Every run has ended, or there are no runs:** nothing is added.
- **The runs could not be read** (the database, the `runs` table, or its `outcome` or `request` column is missing, or the database is locked):

  > Open run unavailable: could not read the runs table

It follows the same two rules as the other pages, so they cannot disagree:

- **A run holds the line** when its `outcome` is `NULL` or the empty string and its `state` is not `queued`. The factory queues requests (its FR-161), so several runs can be open at once; a run queued behind the one holding the line is not named here, and is on the board. [run-store.md](run-store.md) does not yet describe the `queued` state.
- **The step it is on now** is the run's newest step row (highest `id`), if that step has not finished, as on the run page. It is not taken from `runs.current_step`.

Things to know:

- **The existing latest-run lines are unchanged.** When the run that holds the line is also the latest, the page shows both this line and "Latest run has not ended yet" further down.
- **The home page still does not refresh itself.** Reload it to see the run move to its next step. It shows no step time; the run page does.
- **If the `steps` table cannot be read**, the line says "No step is running now", as the run page does, but with no line saying the steps were unavailable. This is in `docs/backlog.md`.
- **A run whose driver died** but which has not been marked ended stays on the home page until the next `factory` command ends it.
- Request and step-name text is HTML-escaped.

### To see it

Start the viewer while the factory has a run in progress and open <http://127.0.0.1:8000/>. The line is the first thing under the heading; follow the id to the run's page.

## When the count is not available

If `factory.db` is missing, is not a SQLite database, or has no `runs` table, the page still loads and shows this in place of the count:

> Run count unavailable: no readable runs table in /path/to/factory.db

The "Latest run unavailable" line appears below it, and the "Open run unavailable" line above it, because neither can be read either.

The count appears on the next reload once the database is readable.

### To see the unavailable line

Make a database whose `runs` table has no `outcome` or `reason` column, and point the viewer at it:

```
mkdir /tmp/tf-demo
python -c "import sqlite3; c = sqlite3.connect('/tmp/tf-demo/factory.db'); c.execute('CREATE TABLE runs (id INTEGER PRIMARY KEY)'); c.execute('INSERT INTO runs DEFAULT VALUES'); c.commit()"
TOMFACTORY_HOME=/tmp/tf-demo python viewer.py
```

<http://127.0.0.1:8000/> shows "Open run unavailable: …" under the heading, then "Runs recorded: 1" and then "Latest run unavailable: …". With `TOMFACTORY_HOME` set to an empty directory, it shows all three unavailable lines.

## All runs

<http://127.0.0.1:8000/runs> shows a table with one row per run in the `runs` table, highest `id` first. The home page links to it; the runs page has no link back.

| Column | What it shows |
| --- | --- |
| Id | The run's `id`. |
| Status | The run's `outcome` once it has ended (`accepted`, `rejected` or `needs-me`), and its `state` until then (`queued`, `planning`, `awaiting_approval` or `working`). A run has ended when its `outcome` is not empty, the same rule the home page uses. |
| Request | The first 10 words of `request`, followed by `…` if there were more. Line breaks and runs of spaces become single spaces. |
| Created | `created_at`, in UTC, as `2026-11-18 21:04:05 UTC`. |
| Duration | For an ended run, `ended_at` minus `created_at`. For a run that has not ended, the time since `created_at`, followed by "so far". |

Durations are in whole seconds, starting at the largest unit that is not zero: `42s`, `3m 7s`, `2h 0m 7s`, `1d 0h 3m 7s`.

Status and request text is HTML-escaped.

The status of the run that holds the line is wrapped in `<mark>`, so browsers highlight it (there is no stylesheet). Ended runs are not marked, and neither is a queued run: its status reads `queued`, and its duration counts from `created_at` and says "so far", as for any run not ended.

In place of the table the page shows:

- **The `runs` table has no rows:**

  > No runs recorded yet

- **The runs could not be read** (the database, the `runs` table, or any of the columns `id`, `state`, `outcome`, `request`, `created_at` and `ended_at` is missing, or the database is locked):

  > Runs unavailable: could not read the runs table

  The page still returns 200. The wording is the same whatever the cause.

Things to know:

- **A run whose driver died** but which has not been marked ended is shown with its stored state and a duration that keeps growing. The page does not check whether the driver is alive. See guarantee 6 in [run-store.md](run-store.md).
- **Timestamps** are read only in the form `2026-11-18T21:04:05Z`. A timestamp in any other form (fractional seconds, a numeric offset, no `Z`) shows "unknown" under Created, and the Duration that depends on it is also "unknown". The other rows are not affected.
- **An ended run that ended before it was created**, by its timestamps, shows `0s`, not a negative duration.
- **There is no paging.** Every run is on the one page, and each request reads the full `request` text of every run.
- All rows come from one statement on one read-only connection, so a page shows one moment.

### To see it

With a factory database in place, start the viewer and open <http://127.0.0.1:8000/runs>, or follow "All runs" from the home page. With `TOMFACTORY_HOME` set to an empty directory, the page shows the "Runs unavailable" line.

## One run while it is running

<http://127.0.0.1:8000/runs/7> shows run 7 and a table of its steps. While the run has not ended (its `outcome` is empty, the same rule as on the other pages; `state` is not consulted), the page differs in two ways.

**It reloads itself every 5 seconds.** The page head carries `<meta http-equiv="refresh" content="5">`. There is no JavaScript and no extra HTTP header. Each reload reads the database afresh. The first reload after the run ends comes back without the tag, so the refreshing stops by itself.

**It says which step the run is on now**, in one line between the facts of the run and the steps table:

> Current step: [test](http://127.0.0.1:8000/runs/7/steps/12), 3m 7s so far

The name links to the step's page. The time is the time since the step's `started_at`, in the same form as the Duration column, and is "unknown" when `started_at` cannot be read. When no step is running, the line is instead:

> No step is running now

The page of an ended run has neither the tag nor either line.

Things to know:

- **The current step is the run's newest step row** (highest `id`), if that step has not finished (its `passed` is `NULL`). It is not taken from `runs.current_step`: [run-store.md](run-store.md) does not say how that name relates to the step rows, and a step row has the `started_at` the running time needs. Using the rows also means the line cannot disagree with the steps table below it.
- **"No step is running now"** appears when the newest step has finished, when the run has no steps yet (between steps, or while `awaiting_approval`), and when the steps could not be read. An older unfinished step under a finished newer one is not named.
- **Only a run that was read and has not ended refreshes.** The "run not found" page and the "could not read the runs table" page do not, because the page cannot know that run has not ended. So an open page of a running run that hits one unreadable read (for example, a locked database) stops refreshing and stays stale until you reload it by hand. Nothing on the page says so. This is in `docs/backlog.md`.
- **A run whose driver died** but which has not been marked ended keeps refreshing every 5 seconds, with a step time that keeps growing, until the next `factory` command ends it. The page does not check whether the driver is alive. See guarantee 6 in [run-store.md](run-store.md).
- **A reload is a whole-page reload**, so the browser may lose your scroll position on a run with many steps.
- The home, runs and step pages do not refresh, including the page of a step that is still running.

### To see it

Start the viewer while the factory has a run in progress, open <http://127.0.0.1:8000/runs> and go to that run's page (`/runs/<id>`). The "Current step" time grows by about 5 seconds at each reload, and the line changes as the run moves from step to step. When the run ends, the line disappears and the page stops reloading. To check for the tag from a shell:

```
curl -s http://127.0.0.1:8000/runs/<id> | grep http-equiv
```

It prints the meta line for a run that has not ended and nothing for one that has.

## The steps table

The run page's steps table, above "Latest activity", has one row per step and these columns, left to right: Name, Persona, Attempt, Started, Ended, Duration, Result, Checks.

- **Started** is the step's `started_at`, in UTC, as `2026-11-18 21:04:05 UTC`. It shows "unknown" when `started_at` cannot be read.
- **Ended** is the step's `ended_at`, in UTC, in the same form. It is empty while the step has not finished, so a step still running shows its start and no end. A finished step whose `ended_at` cannot be read shows "unknown".
- Duration and Result are as before.

Things to know:

- The step page does not show Started or Ended yet, so it says less than the row that links to it. This is in `docs/backlog.md`.

### To see it

Start the viewer and open the page of a run with steps (`/runs/<id>`). The Started and Ended cells sit between Attempt and Duration. For a step still running, open a run in progress: that step has a Started time and an empty Ended cell.

## Latest activity

The page of a run, ended or not, finishes with a "Latest activity" section below the steps table. It lists the run's 20 most recent rows of `events`, newest first, in a table of Time (UTC, as `2026-11-18 21:04:05 UTC`), Kind and Summary. It is the same table the step page shows under Events, in the opposite order.

In place of the table the section shows:

- **The run has no events:**

  > No events recorded

- **The events could not be read** (the `events` table or a column the page reads is missing, or the read failed). The facts of the run and the steps table are still shown:

  > Events unavailable: could not read the events table

The "Run not found" page and the "could not read the runs table" page have no such section.

Things to know:

- **"Most recent" means highest `id`, not latest `at`.** [run-store.md](run-store.md) guarantees that event ids only increase, and the rest of the viewer orders by id. An event whose `at` is out of step with its id is listed by its id.
- **It updates when the page loads, and has no mechanism of its own.** The events are read with the run and its steps on every request, so the 5-second reload of a run that has not ended keeps the section current. The page of an ended run does not reload itself.
- **The events are those of the whole run**, including events that belong to no step (`step_id` is `NULL`, such as `run_state`). Every kind is shown as stored, including kinds the viewer does not know.
- **The page does not say when there are more than 20.** There is no count, no paging and no "more" link. To see every event of a step, open that step's page. This is in `docs/backlog.md`.
- **An event does not name or link to its step**, and its payload is not shown, as [run-store.md](run-store.md) advises.
- **The events and the steps fail separately.** If the `steps` table cannot be read, the events are still shown, and the other way round.
- Times are in whole seconds, and kind and summary text is HTML-escaped. The run, its steps and its events are read on one read-only connection, inside one read transaction, so a page shows one moment.

### To see it

Start the viewer and open the page of any run (`/runs/<id>`); the section is at the bottom. For a run in progress, new events appear at the top of the table within 5 seconds. To count the rows from a shell (at most 20):

```
curl -s http://127.0.0.1:8000/runs/<id> | grep -c '<tr id="event-'
```

## One step

<http://127.0.0.1:8000/runs/7/steps/12> shows step 12 of run 7, under the heading "Step 12 of run 7". Each step name in the steps table on the run page links to that step's page. The step page has no link back to the run.

From top to bottom the page shows:

| Part | What it shows |
| --- | --- |
| Name, Persona, Attempt, Result, Duration | The same facts as the step's row on the run page. Persona is `none` when the step has no persona. Result is `passed`, `failed` or `not finished`. Duration is followed by "so far" while the step is unfinished. |
| Asked | `steps.asked`, the prompt, rendered as Markdown and, when long, folded by section (see "Long texts" below). |
| Produced | One entry per key of the `steps.produced` object, in stored order. Text is rendered as Markdown, except `output` (a program's raw output), which is shown as it is; a list of texts is a bulleted list, each item Markdown; any other value (an empty list, a number, an object) is shown as indented JSON. |
| Checks | One row per check in `steps.checks`, in the order the checks ran: name, `passed` or `failed`, and the check's note as it is, with its line breaks kept. The note cell is empty when the check has no note. |
| Events | One row per row of `events` for this step, lowest `id` first: time (UTC, as `2026-11-18 21:04:05 UTC`), kind and summary. |

All stored text is HTML-escaped.

In place of a part, the page shows:

- **`produced` is `NULL` or `{}`:**

  > Nothing produced

- **The step has no checks yet** (`checks` is `NULL` or an empty list):

  > No checks recorded

- **The step has no events:**

  > No events recorded

- **A part could not be read.** Each line is specific to its part, and the rest of the page is still shown:

  > Produced unavailable: could not read what the step produced

  when `produced` is not a JSON object;

  > Checks unavailable: could not read the checks of this step

  when `checks` is not a JSON list of checks with a text `name` and a true-or-false `passed`;

  > Events unavailable: could not read the events table

  when the `events` table is missing or lacks a column the page reads.

- **The step itself could not be read** (the database or the `steps` table is missing or locked, or a column is missing). The heading stays, and the page returns 200:

  > Step unavailable: could not read the steps table

### Step not found

The page returns 404, with the heading "Step not found" and the line

> No step with id 99 in run 7

in three cases: there is no step with that id, the step belongs to another run, or there is no run with that id. The message is the same for all three; the page does not say which.

Things to know:

- **Every event of the step is on the one page.** There is no paging, and an agent step writes one event per tool use and per piece of agent text, so a long step makes a long page. This is in `docs/backlog.md`.
- **Event payloads are not shown**, only each event's summary, as [run-store.md](run-store.md) advises. Also not shown: the step's kind, failure, tokens and cost, and a check's `timed_out`.
- **Event times are in whole seconds.** Events in the same second are told apart by their order, which is by `id`. A time not written exactly as `2026-11-18T21:04:05Z` shows "unknown".
- **A check's note that is not text** (missing, `null`, a number) is shown as empty; it does not make the checks unreadable.
- The step and its events are read on one read-only connection, inside one read transaction, so a page shows one moment.

### Long texts

The factory's prompts, plans, requests and agents' replies are Markdown, and are shown rendered: headings, paragraphs, lists (nested), **bold** and *emphasis*, `inline code`, fenced code blocks, tables, block quotes, rules and links. Raw output (a produced `output`, a check's note, a value shown as JSON) stays monospace.

- **Everything stays escaped.** The texts hold agents' output, so no HTML in them reaches the page: `<script>` shows as the text `<script>`. A link keeps its target only if it is `http://`, `https://` or relative (`/runs/7`, `../x`, `#a`); any other link (`javascript:`, `data:`, `//host`, a target with a space, a tab or a backslash) is shown as the text it was.
- **A long text folds by section.** A Markdown text of 2 KB or more (`LONG_TEXT_BYTES`) with headings shows its outline: each section is closed, its summary the heading and the section's size, such as "Design · 11 KB". Click a summary to open it. What comes before the first heading stays open. A section starts at a heading of level one or two; deeper headings fold inside it, one level deep. Prompts embed whole documents (the constitution, the ideals, a plan) whose headings start again at level one, so they show as sections of their own in the outline rather than swallowing the prompt's later sections. A shorter text, or one without headings, is not folded.
- **A long log folds behind its last non-blank line** (where a test runner prints its summary), its size and its line count, when it is 2 KB or more or has more than 20 lines (`LONG_LOG_LINES`). It scrolls in its box once opened.
- **Reading mode.** Each long text has a "⤢ read" link above it. It shows that text alone over the whole page, at a reading width, with every section open; "✕ close" (or the browser's Back button) returns to where the text was. It is CSS only (the `:target` rule): the link's address names the block, such as `/runs/98/steps/1302#step-asked`, and can be shared or bookmarked. The blocks are `#step-asked`, `#produced-<key>` (such as `#produced-plan`), `#check-<n>-note`, and on a run's page `#run-request`. Opening every section in reading mode needs a browser with `::details-content` (Chrome 131, Firefox 143, Safari 18.4 or later); an older one shows the outline, and each section opens on a click.

### To see it

With a factory database in place, start the viewer, open <http://127.0.0.1:8000/runs>, go to the page of a run (`/runs/<id>`) and follow a step's name. To see the not-found page, open a step id that does not exist, such as <http://127.0.0.1:8000/runs/1/steps/999999>.

## Costs

<http://127.0.0.1:8000/costs> shows, for each codebase (each run's `target`), a heading with the codebase's full path, two lines of trend, and a table of its runs, newest first. The home page links to it ("Costs"). Only runs with at least one step that has a recorded `cost_estimate` have a row; a run with none is left out.

The costs are the agent program's estimates at API prices, in US dollars. They are not a bill. A run still open shows what it has spent so far.

| Column | What it shows |
| --- | --- |
| Run | The run's `id`, linked to its page. |
| Date | The date part of `created_at`, `YYYY-MM-DD` in UTC, or "unknown" if it cannot be read. |
| Kind | The run's `run_kind` (`change`, `tidy-tests`, `tidy-code`); empty if it is NULL. |
| Outcome | As on `/runs`: the outcome once the run has ended, its state until then, marked the same way. |
| Cost | The sum of the `cost_estimate` of all the run's steps, every attempt included. "so far" follows it while the run is open. |
| Design | The sum for the design steps: `plan`, `check_plan`, `amend_plan`, `specify`, `clarify`, `tasks`, `analyze`, `recheck_plan`, `merge_questions`, `spike_plan`, `answer_question`, and the dialogue's speakers (`dialogue_*`). |
| Tests and build | The sum for `write_tests`, `mend_tests`, `tidy_tests`, `build`, `tidy_code` and `probe`. |
| Review and docs | The sum for every other step. |
| Code lines, Test lines, Doc lines | The lines of code, tests and docs the run changed: added plus removed, from the run's `change_size` event. Empty when there is none. |
| Per 100 lines | The run's cost per 100 lines of code changed. Empty when the run has no size or changed no code. |
| Questions | How many questions the operator answered for the run. |

The phase lists are kept in `viewer.py` beside the reader: a step named in none of them counts as review and docs.

**Change size.** The run's `change_size` event (the newest one, if there is more than one) carries, for each part, `added` and `removed` line counts. The viewer adds the two for each part. If the payload is not in that form, the three size cells and the per-100 cell are empty. A run with no branch has no change size. [run-store.md](run-store.md) does not yet describe this event.

**Questions.** Only questions whose `answered_by` is `operator` count. Questions answered by anyone else, and questions not yet answered, are not counted.

**Trend.** Above each table, two lines, for the codebase's accepted runs (`outcome` is `accepted`, any kind), newest first:

- "Median cost per run": the median cost of the newest 10 accepted runs, against the median of the 10 before them.
- "Median cost per 100 lines of code": the same over each run's cost per 100 lines.

Each window counts all its accepted runs, and the line gives that count. The median is over the runs in the window that have a value. A run has no per-100 value when it has no change size or changed no lines of code. When only some runs in a window have a value, the line says how many in brackets, for example "over the last 10 accepted runs (9 with lines of code changed)". The cost line never has brackets, since every run has a cost.

Each line says the two medians and the change in words, such as "down 30%", "up 12%" or "unchanged". With fewer than 10 accepted runs in a window, the window holds what there is, and the line gives the count. With nothing earlier to compare with, it says so. If the newest window has no run with a value, it says "nothing to measure yet". The median is the usual one: with an even count, the mean of the two middle values.

**Unavailable.** If the database, or any of its `runs`, `steps`, `events` or `questions` tables, cannot be read, the whole page is one line:

> Costs unavailable: could not read the runs, steps, events and questions tables

### To see it

Start the viewer with a factory database that has recorded costs and open <http://127.0.0.1:8000/costs>. With no run recorded a cost, the page says "No run has a recorded cost yet". With `TOMFACTORY_HOME` set to an empty directory, it shows the "Costs unavailable" line.

## The board

On the home page, under the open-run line, a board shows the factory's recent runs (the ten `factory status` gives), one card per run, in six columns, Queued first:

- **Queued**: runs waiting their turn behind the run that holds the line, first in line at the top. Each card starts with its place: "Place 1" is next, then "Place 2", and so on. Places are counted among the runs `factory status --brief` gives, so if more runs are queued than it gives, the places are wrong. The board does not say when the queue is cut; this is in `docs/backlog.md`.
- **Planning**, **Building** and **Reviewing**: a run that is working, in the group of the stage it is at.
- **Waiting on you**: a run waiting for you, whether for your answers, your agreement, your approval or the answer to a step's question. It is marked out in the attention colour.
- **Done**: a run that has ended, the newest five; when there are more, it links to every run ("All runs"). A queued run that was then abandoned has an outcome, so it is here.

A queued run is in the Queued column and in no other. Each card shows the run's number (linked to its page), its outcome or state as on `/runs` (a colour, a symbol and the word), what it is at ("at build", "waits for your approval") and the first 10 words of its request. A queued card has its place in front and no stage. A column with no runs says "Nothing here". If the factory's status command could not be read, the board is one line:

> Board unavailable: could not run the factory's status command

The home page does not refresh itself, so reload it to see a run move.

## The pipeline strip

On a run's page, under the facts about the run, the strip shows its stages left to right, in their groups (Planning, Waiting on you, Building, Reviewing). Each stage shows its name, who does it (a persona, `code`, or `you` for your waits, shown as "your answers", "your agreement", "your approval") and its state, as a symbol and a word:

- ✓ **done**, and "done, 2 tries" where it was sent back and done again
- ● **current**: the step it is on, or the wait it waits at
- ○ **to come**
- ✗ **failed**: where an ended run stopped short, or advice that failed and was carried past
- – **skipped**: what an ended run never reached, or a dialogue's answers when nothing was asked

The stages differ by kind of run (a planning dialogue, a plain plan, spec kit, a tidy, a spike); the factory gives each run its own. A run in a dialogue's second round shows the speakers before the current one done, and the rest, your answers among them, to come again. A run the factory publishes no stages for (its codebase can no longer be read, or it ran before its table changed) says "No stages published for this run"; one whose stages could not be read says "Pipeline unavailable: could not run the factory's show command". While the run has not ended the page reloads every 5 seconds, so the strip moves with it.

The strip is read separately from the rest of the page, so the two may be a moment apart.

## Limits

- The server listens on `127.0.0.1` only, so it is reachable from the same machine and not from the network. There is no option to change the address.
- Only `GET /`, `GET /runs`, `GET /runs/<id>`, `GET /runs/<id>/steps/<step id>` and `GET /costs` are served, with or without a query string. An id is a plain number of at most 18 digits with no leading zero. Any other path returns 404, including `/runs/`, `/runs/7/`, `/runs/07`, `/runs/7/steps`, `/runs/7/steps/1/` and `/costs/`.
- A database in WAL mode is tested only while another connection has it open. Not tested: a WAL database that nothing else has open, or one in a directory the viewer cannot write to. SQLite may create `factory.db-shm` and `factory.db-wal` beside the database even for a read-only connection, or fail to open it if the directory is not writable; in the second case the page shows the "unavailable" message.
- Every response carries `Cache-Control: no-store`: every page, every refusal (the 404s, and the 501 for POST and HEAD), and the unavailable pages. A browser keeps no copy, so a reload, back or forward, a reopened tab and the run page's own refresh all fetch the factory's state as it is now. To check from a shell:

  ```
  curl -s -i http://127.0.0.1:8000/ | grep -i cache-control
  ```

## Tests

```
python -m pytest -q -p no:cacheprovider
```

The tests are in `tests/test_viewer.py` and need pytest.

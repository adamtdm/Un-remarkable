# Tasks: roles, behaviour and user stories

The agreed behaviour for task recognition and sync in both the Mac app and the web container. Each story has an
ID; tests name the story they cover (e.g. `@Test("B-4 …")`, `def test_B4_…`). Agreed 8 Dec 2026.

This file is shared: the same text lives at `docs/TASKS.md` in both the Mac repo (un-remarkable-mac) and the
container repo (Un-remarkable). Change both together.

## 1. Roles: one task engine per library

The Mac app and the container can each **run the task engine**: scan notes for tasks, keep the task list, write the
Tasks notebook and talk to Todoist (and other providers). Each install decides whether it does. A library has
exactly one engine; everything else is a **client** that shows the engine's list and sends it changes.

| Setup | Engine | Clients |
|---|---|---|
| Mac only (no server) | Mac | — |
| Server only (no Mac) | Server | Web UI, Android |
| Server and Mac (e.g. writing on the tablet, sync on the server, searching on the Mac) | Server | Mac, Web UI, Android |

| ID | Story | Acceptance |
|---|---|---|
| R-1 | As a Mac-only user, the Mac does everything, so I don't need a server. | "Operate as a server" on and no task server configured → the Mac scans, keeps the list, writes the Tasks notebook, syncs providers. |
| R-2 | As a server user, the server does the work around the clock, so tasks sync while the Mac is asleep. | Container setting "Run the task engine" on → it scans, keeps the list, writes notebooks, syncs providers on its schedule. |
| R-3 | As a Mac user with a server, my Mac shows the server's tasks and does no task work itself. | Mac pointed at an engine server (companion URL): no scanning, no notebook writes, no provider calls. List, tick, add, edit and delete go through the server's `/api/tasks` routes. |
| R-4 | Two engines never run against one library. | `GET /api/tasks/engine` reports whether the server is the engine. A Mac set to run the engine, with a companion URL that reports `engine: true`, does not start its engine and says why in Settings. |
| R-5 | As a client, I can still see my tasks when the server is unreachable. | The Mac shows the last list it fetched, read-only, with "Server unreachable since HH:MM". Nothing queues locally for later. |
| R-6 | Moving the engine doesn't resend tasks. | Handing over (export/import of the task store, IDs and provider links included) leaves Todoist unchanged: zero creates on the first sync of the new engine. |
| R-7 | Every surface shows the same number. | Open count on the web, the Mac and the Tasks notebook heading are equal after a sync. |
| R-8 | Meeting action items reach the engine. | A Mac client sends its own ("Me") meeting action items to the server as captured tasks, each with a stable ID, so re-sending is a no-op. |

## 2. Rules for every mode

| ID | Story | Acceptance |
|---|---|---|
| I-1 | A task keeps one identity everywhere. | One task ID across the engine, clients, the Tasks notebook and the provider. Its link to the provider (provider, list, external ID) is stored on the task. |
| I-2 | Moving, reprinting or re-reading a task doesn't make a new one. | A task found in a note is keyed by document + normalised text, **not page**. Moving it to another page, reflowing, or a rescan with the same text is a no-op. |
| I-3 | Small text wobble doesn't make a new one. | Normalisation is shared by both apps: case, whitespace, trailing full stop, Markdown emphasis (`**`, `__`), leading markers (`*`, `- `, `[ ]`, `[x]`). Golden vectors in `docs/task-fixtures.json` pass in both test suites. |
| I-4 | A task goes to a provider at most once, ever. | A task with a provider link is never created there again. The link is recorded before the next scan can run; a failed create retries the same task, never a copy. |
| I-5 | Deleted stays deleted. | Deleting a task leaves a tombstone. Rescans, OCR re-reads and provider pulls never bring it back. |
| I-6 | Notebooks the app prints are never mined as notes. | The Tasks notebook and any provider mirror notebooks are marked as generated (document tag, so either app recognises them whoever wrote them). Scans skip them; they are only read for ticks and hand-added lines (stories N-5, B-5, B-6). |
| I-7 | An unchanged page costs nothing. | Each page version (`.rm` hash) is scanned once; handwriting OCR only runs on changed pages. |
| I-8 | Both apps find the same tasks. | Same rules: `*` (to the next `*`, sentence end or line end), `[ ]`/`[x]`, `TODO:`/`FIXME:`; bullet-aware on typed pages; handwritten `*` tasks, struck through = done. Golden vectors shared as in I-3. |

## 3. Behaviour by mode

**Notebook only**: tasks live in the engine, printed to the Tasks notebook. **External only**: tasks are sent to
the provider, which holds the list; no Tasks notebook. **Notebook + external**: the provider holds the list, and the
Tasks notebook is a printed view of it that you can tick on the tablet.

| When… | Notebook only | External only | Notebook + external |
|---|---|---|---|
| Where the list lives | Engine | Provider | Provider for sent tasks; engine for unsent ones |
| You write a task in a note | **N-1** Appears in the list and the Tasks notebook | **E-1** Created once in the routed project (document → folder → default) | **B-1** Created once in the provider, then printed in the notebook |
| You edit that line in the note | **N-2** Same task, new text | **E-2** Ignored: the provider owns the text once it has the task | **B-2** As E-2 |
| You remove that line from the note | **N-3** Task removed | **E-3** Left alone in the provider (a scan never deletes remotely) | **B-3** As E-3 |
| You tick or strike it in the note | **N-4** Done | **E-4** Completed in the provider | **B-4** Completed in the provider; drops off the notebook |
| You tick it in the Tasks notebook | **N-5** Done | — | **B-5** Completed in the provider |
| You write a new line in the Tasks notebook | **N-6** New captured task | — | **B-6** Created in the default project, then printed normally |
| You tick, add, edit or delete it on the Mac or web | **N-7** Applied; notebook reprints | **E-7** Applied to the provider | **B-7** Applied to the provider; notebook reprints |
| You complete or delete it in the provider | — | **E-8** Shown as done / removed | **B-8** Done / removed; drops off the notebook |
| You add a task in the provider | — | **E-9** Shown in the list (followed projects) | **B-9** Printed in the notebook (followed projects) |
| An out-of-date notebook still shows `[ ]` for a task done elsewhere | **N-10** Stays done | — | **B-10** Stays done; a printed `[ ]` never reopens a task. Only un-ticking a `[x]` the engine printed reopens it. |
| Count shown | Open tasks in the engine | Open in followed projects + unsent | As external only |

Defaults chosen (change here if needed):
- **One Tasks notebook**, with a section per followed provider project, rather than one notebook per project.
  Fewer generated notebooks to mark and keep in step.
- **Edits after sending don't update the provider** (E-2). Nothing in the provider is ever overwritten from a scan.

## 4. Known faults these stories fix (seen 8 Dec 2026)

| Fault | Stories |
|---|---|
| Server re-read its own Travel checklist mirror, didn't recognise the `**Heading**` lines, sent 16 to Inbox twice (4 Dec, 32 duplicates). | I-3, I-4, I-6 |
| Mac scans the server's mirror notebooks as notes: all 123 of its open tasks are Travel checklist / Inbox items. | I-6, R-3 |
| Mac and server scan separately with different rules and budgets: 123 vs 218 open. | R-3, R-7, I-8 |
| Ticks in the Mac's Tasks notebook never reach Todoist; Todoist completions never reach the Mac. | R-3, B-5, B-8 |
| A stale `[ ]` line in a mirror can reopen a task completed in Todoist. | B-10 |
| Page index is part of task identity: a task moving page is a new task (and a new Todoist item). | I-2 |

## 5. Tests

- A fake provider (in-memory projects and tasks, counts every create) in both suites; no live Todoist in normal runs.
- Fixture notebooks for: typed `*`/checkbox/TODO pages, a Markdown-heavy page, a task moved between pages, a
  generated notebook with Markdown headings, a stale notebook.
- Every story above has at least one test named with its ID. The faults in section 4 each get a regression test.
- Shared golden vectors (`docs/task-fixtures.json`: input text → found tasks, normalised keys) run in Swift and Python.
- Cross-app: a Mac client against a running container (fake provider) checks R-3, R-4, R-7.

## 6. Order of work

1. Shared rules: normalisation, golden vectors, page-free identity (I-2, I-3, I-8); generated-notebook tag (I-6).
2. Container: engine switch and `GET /api/tasks/engine`; fix B-10 and the self-mining fault.
3. Mac client mode (R-3, R-4, R-5, R-8) over the existing `/api/tasks` routes.
4. Mac engine: port the provider sync (Todoist first) from the container's `tasks/` module (E-*, B-*).
5. Engine hand-over (R-6), then clean up existing duplicates in Todoist and the local stores.

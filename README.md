# Un-remarkable

A self-hosted companion for reMarkable tablets that mirrors your cloud library to your own machine and adds a web reader, full-text search, a consolidated Tasks notebook, daily deliveries and an MCP server for AI assistants.

It runs as one Docker container, talks to the reMarkable cloud directly (the `sync15` protocol the official apps use) and works with the Paper Pro, reMarkable 2 and reMarkable 1. No jailbreak, nothing installed on the tablet.

> **Unofficial.** Not affiliated with or endorsed by reMarkable AS. It uses the same undocumented cloud API as the official apps, and that API can change without notice.

## Screenshots

Screenshots will live in [`docs/screenshots/`](docs/screenshots/).

| Library | Reader (dark) | Tasks | Converter |
|---|---|---|---|
| _TODO: `docs/screenshots/library.png`_ | _TODO: `docs/screenshots/reader-dark.png`_ | _TODO: `docs/screenshots/tasks.png`_ | _TODO: `docs/screenshots/converter.png`_ |

## Walkthrough

- _TODO: 90-second walkthrough video (link to follow)_
- _TODO: setting up the MCP server with an AI assistant (link to follow)_

## Why it exists

The tablet is a great place to write and read. Getting things back out is harder:

- Your notes live in reMarkable's cloud, and the official apps are mainly for viewing and moving files. There's no local copy you own, no way to script against it and no API for an AI assistant.
- Tasks are scattered across notebooks. There's nothing that collects the `*` marks you wrote in a meeting into one list.
- Heavy comics and scanned PDFs page slowly on e-ink. Nothing in the official tools resizes them for the screen.
- If you want something on the tablet every morning (a news digest, a crossword), you have to send it by hand.

Un-remarkable is a small always-on server that fills those gaps, while the tablet and the official apps carry on as normal.

## Features

### Reading
- **Web reader** for notebooks, PDFs and EPUBs, with your ink, highlights and typed text drawn as vectors from the `.rm` v6 files (older v3/v5 too).
- **Dark mode** that keeps pen colours readable: ink is redrawn with a hand-tuned dark palette, and images pasted into notebooks have their lightness inverted with their hues kept.
- **Remembers each book**: table of contents, bookmarks, page scrubber, two-page spreads (cover on its own if you like) and right-to-left manga order, saved per book.
- **Continue Reading** shelf. Your page position is written back to the cloud, so the tablet opens where you stopped in the browser.
- **Fullscreen mode** with edge-tap zones (previous / menu / next), swipe or tap page turns, and keyboard paging (←/→, `j`/`k`, `g` to jump, `f` for fullscreen).
- **Highlights**: everything you highlighted on the tablet, per book or across the library, exportable as Markdown.
- **Add to Home Screen** on iOS, Android or desktop as a standalone web app (no offline mode).

### Finding
- **Full-text search** (SQLite FTS5) over titles, tags, typed text, tablet highlights and the text of PDFs and EPUBs.
- **Exclude** a document or a whole folder (recursively) from search and task scanning, so novels and comics don't flood results.
- **Command palette** (⌘K / Ctrl+K) to jump to any document or folder, or run any action.
- **Library views**: grid or list, sorting, breadcrumbs, and a badge on files over 30 MB or 150 pages that would benefit from optimising.

Handwriting is not full-text searchable in this app. It is read only for task extraction (below). The Mac app can index handwriting into search.

### Capturing and tasks
- **Write `*` before a task** anywhere in a handwritten notebook. After each sync, a vision model (Gemini, OpenAI-compatible or local Ollama) reads only the pages that changed and pulls out the tasks. Cross a task out on the page and it is marked done.
- **Typed tasks** are found without AI: `*`, `- [ ]` and `TODO:`.
- **One Tasks notebook on the tablet**: open tasks, grouped by the notebook they came from, written as a native notebook and updated in place (never duplicated). It can be switched off when the Mac app owns it (see [How the three apps fit together](#how-the-three-apps-fit-together)).
- **Quick capture** (`c`): add a task to the Tasks notebook, or a timestamped note to a "Quick Notes" notebook.
- **Typed notebooks**: write or paste text and Markdown in the browser and get a native `.rm` v6 notebook (`---` starts a new page). Edit a page's typed text from the reader.

Meeting recording isn't part of the container; it's in the [Mac](https://github.com/adamtdm/un-remarkable-for-mac) and [Android](https://github.com/adamtdm/un-remarkable-android) apps.

### Deliveries and sending to the tablet
- **Daily newspaper**: a multi-column PDF built from your RSS feeds (full article text where it can be extracted), Wikipedia's featured article and the weather, delivered to a folder at a set time. Includes a feed catalogue, feed discovery for a site and feed validation.
- **Daily puzzles**: the Guardian quick and cryptic crosswords (cropped to fill the screen) and a generated sudoku.
- **Converter**: turns heavy PDFs, CBZ comics, EPUBs (rendered to fixed pages) and images (JPEG, PNG, WebP) into lean single-layer PDFs sized to the tablet's screen. Five quality stops, two-page spread splitting and right-to-left (manga) order. Profiles for Paper Pro (portrait or landscape), reMarkable 2 and reMarkable 1.
- **Bulk import** PDFs, EPUBs, CBZs, Markdown files and images into any folder, optionally converting on the way. Each image becomes a single-page PDF.
- **Export** a document as an annotated PDF, or a folder as a ZIP.

### AI and MCP
- **MCP server** over Streamable HTTP (`/mcp`) and stdio, with 17 tools: `list_documents`, `list_folders`, `search`, `get_document`, `get_page_text`, `get_page_image`, `recent_changes`, `sync_status`, `list_tasks`, `complete_task`, `append_task`, `quick_capture`, `create_notebook`, `update_page_text`, `create_folder`, `move_document`, `delete_document`.
- An assistant can search your notes, read or render a page, and write back: create notebooks, add tasks, file documents.
- **Vision provider settings** in the web UI: provider, model list and a connection test. Keys can come from the environment or Settings.

### Sync and library
- **Continuous sync** with the reMarkable cloud (every 2 minutes by default). It checks the root hash first and downloads only documents that changed, with a live sync monitor and activity log.
- **Content-addressed store**: every file is kept by SHA-256 in `data/blobs/`, and each sync records a snapshot of the library (listed at `/api/snapshots`).
- **Two-way**: new notebooks, folders, moves, deletes, typed-text edits, the Tasks notebook and reading positions are written back to the cloud.
- **Folders**: create, nest, drag-and-drop to move (cycle-safe), delete. Deleting removes the item from the cloud outright; it doesn't go to the reMarkable trash.

## Compared with the official reMarkable apps

The official desktop, mobile and web apps are supported, maintained and the right way to manage your tablet. Un-remarkable adds things they don't set out to do:

| | Official apps | Un-remarkable |
|---|---|---|
| Where your library lives | reMarkable cloud | Mirrored to your own disk, kept by content hash |
| Collect `*` tasks into one notebook | Not offered | Yes, from typed and handwritten notes |
| AI assistant access (MCP) | Not offered | 17 read and write tools |
| Scheduled news and puzzles on the tablet | Not offered | Daily newspaper, crosswords and sudoku |
| Resize comics and scans for the screen | Not offered | 5-stop converter with spread splitting |
| Reading in the browser | View documents | Dark mode, spreads, manga order, bookmarks, position synced back |
| Screen share, support, guaranteed compatibility | Yes | No. Unofficial and can break when the API changes |

## Install and quick start

You need Docker with Compose and a reMarkable account with cloud sync switched on.

```bash
git clone https://github.com/adamtdm/Un-remarkable.git
cd Un-remarkable
cp .env.example .env        # optional: change the port, sync interval or AI keys
docker compose up -d
curl http://localhost:8099/api/status
```

Then pair it with your account:

1. Open `http://<server>:8099`.
2. Get a one-time code from [my.remarkable.com/device/desktop/connect](https://my.remarkable.com/device/desktop/connect).
3. Enter the 8-character code in the web UI and press **Pair Device**. Your library starts mirroring straight away.

You can also pair from the command line: `docker exec rmcompanion rmcompanion auth <code>`.

### Configuration

| Variable | Default | What it does |
|---|---|---|
| `RMC_PORT` | `8099` | Host port for the web UI, REST API and MCP endpoint |
| `RMC_SYNC_INTERVAL_SECONDS` | `120` | Time between sync checks |
| `RMC_MAX_CONCURRENT_DOWNLOADS` | `6` | Parallel downloads during sync |
| `RMC_TASK_ENGINE` | `true` | Run task recognition, provider sync and task notebook writes. The **Run the task engine** setting in the Tasks view overrides this default. |
| `RMC_TASKS_NOTEBOOK_SYNC` | `true` | Print the consolidated Tasks notebook. The **Keep Tasks notebook on tablet** setting overrides this default. Explicit project mirrors have their own settings. |
| `RMC_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `GEMINI_API_KEY`, `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `VISION_PROVIDER`, `VISION_MODEL` | none | Optional vision provider for handwritten tasks (can also be set in Settings) |

Data lives in `./data` next to `docker-compose.yml` (mounted at `/data`). The device token is stored in `data/secrets/`.

### Security model

There is no login. Anyone who can reach the port can read and change your library, so keep it on your home network or a private network such as Tailscale, never the open internet. Other websites can't use it from your browser: the server sends no CORS headers and rejects writes that the browser marks as cross-site.

### Connect an AI assistant (MCP)

Over HTTP, add `http://<server>:8099/mcp` to your MCP client. Over stdio (for example, Claude Desktop):

```json
{
  "mcpServers": {
    "remarkable": {
      "command": "docker",
      "args": ["exec", "-i", "rmcompanion", "rmcompanion", "mcp"]
    }
  }
}
```

### Handwritten tasks

Add a vision provider in **Settings** (Gemini's `gemini-flash-lite-latest` is the default). The first sync of a library doesn't OCR anything, so to pick up `*` tasks you'd already written, open **Tasks**, press **Scan Documents**, then **Sync to 'Tasks' Notebook**.

## Architecture

```
reMarkable cloud (sync15)
        │  HTTPS: root index → document indexes → blobs
        ▼
┌──────────────────────────── container ────────────────────────────┐
│ cloud/      pairing, token refresh, sync15 client                 │
│ sync/       background loop, change detection, writes to cloud    │
│ store/      SHA-256 blob store + SQLite (metadata, FTS5, tasks)   │
│ render/     .rm parser (rmscene), SVG/PNG/PDF rendering, palettes │
│ index/      text indexer (typed text, highlights, PDF/EPUB text)  │
│ intelligence/ task rules + vision OCR providers                   │
│ editor/     native .rm v6 notebook writer (typed text, Tasks)     │
│ converter/  PyMuPDF optimiser for PDF/EPUB/CBZ                    │
│ delivery/   newspaper, puzzles, RSS catalogue                     │
│ web/        FastAPI REST API + static web UI (vanilla JS)         │
│ mcp/        MCP server (Streamable HTTP at /mcp, and stdio)       │
└───────────────────────────────────────────────────────────────────┘
        ▲
        │  browser, PWA, MCP clients on your network
```

Stack: Python 3.11+, FastAPI and Uvicorn, httpx, SQLite with FTS5, [rmscene](https://github.com/ricklupton/rmscene) for `.rm` files, PyMuPDF for PDFs and conversion, the `mcp` SDK. The web UI is plain HTML, CSS and JavaScript with no build step.

```
data/
├── blobs/aa/bb/aabb…   content-addressed files (.rm pages, PDFs, metadata)
├── cache/              rendered pages, thumbnails, converted files (last 20 jobs)
├── db/library.db       SQLite: documents, snapshots, FTS5 index, tasks, settings
└── secrets/            device token
```

## How the three apps fit together

Un-remarkable is three independent apps. Each one talks to the reMarkable cloud directly over `sync15`; they don't share a database or talk to each other. The cloud is the shared source of truth, so anything one app writes (a notebook, a delivery, a moved file) reaches the tablet and the other apps through the normal sync.

| | [Container](https://github.com/adamtdm/Un-remarkable) (this repo) | [Android](https://github.com/adamtdm/un-remarkable-android) | [Mac](https://github.com/adamtdm/un-remarkable-for-mac) |
|---|---|---|---|
| Runs on | A home server or always-on machine | Your phone | Your Mac |
| Best for | Always-on jobs, browser access, MCP on your network | Reading, capture and meetings on the go | Reading, meetings, Ask and search at a desk |
| Background jobs | Tasks notebook, deliveries | None | Optional ("Operate as a server") |

**Only one app should maintain the tablet's Tasks notebook.** Both the container and the Mac app can rebuild it, and if both do they overwrite each other. Pick one: in the container, untick **Keep Tasks notebook on tablet** in the Tasks view (or set `RMC_TASKS_NOTEBOOK_SYNC=false`); in the Mac app, switch off the Tasks notebook under Settings › Server. The same goes for deliveries: switch them on in one app only, or you'll get two copies. The Android app doesn't write the Tasks notebook.

The Mac app can also add this container's search results to its own (Settings › Search › Companion server).

### Using a Mac and a container with the same library

Choose one installation to own tasks. For an always-on container, enable **Run the task engine** and point a Mac client that supports server tasks at the container's companion URL. For a Mac-owned library, disable **Run the task engine** on the container before enabling the Mac engine. The container continues mirroring documents and serving the reader and search in either role.

| Client operation | HTTP contract |
|---|---|
| Discover the owner | `GET /api/tasks/engine` returns `{"engine":true}` or `{"engine":false}`. |
| Change the container's role | `PUT /api/tasks/engine` with `{"enabled":false}` or `{"enabled":true}`. An in-progress task operation returns HTTP 409. |
| Read the engine list | `GET /api/tasks`, optionally with `?status=open` or `?status=completed`. Each row includes `id`, `clean_text`, `status`, and its provider link. |
| Capture a meeting action | `POST /api/tasks` with `{"id":"meeting-123-action-1","text":"Send the minutes"}`. Reuse the action's ID for retries. Edits, completion and deletion survive a replay. The existing `/api/tasks/create-item` route accepts the same payload. |
| Change a task | `POST /api/tasks/{id}/status` with `{"status":"completed"}` or `{"status":"open"}`, `PATCH /api/tasks/{id}` with `{"text":"Updated title"}`, or `DELETE /api/tasks/{id}`. Task writes on a disabled engine return HTTP 409. |

To move ownership, turn off the old engine, then save its `GET /api/tasks/export` response. Import the JSON with `POST /api/tasks/import` on the disabled destination. Import checks conflicting IDs and links before committing. Configure the same provider accounts, followed projects and routing on the destination, then enable it. The version 1 export carries task IDs, tombstones, pending operations, provider links, source-page history and printed checkbox history. Provider credentials stay on the installation that holds them.

New followed projects use the consolidated Tasks notebook by default. The engine tags its generated notebooks in the reMarkable `.content` document's `tags` array with the name `un-remarkable:generated-tasks`. Both engines should use that exact tag to skip ordinary task recognition. The shared parser examples are in [task-fixtures.json](docs/task-fixtures.json). The role and offline-client behavior are specified in [TASKS.md](docs/TASKS.md).

## Develop

```bash
python3.11 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest            # unit tests
.venv/bin/ruff check src tests
.venv/bin/rmcompanion run   # http://localhost:8099, data in ./data
```

After editing `app.js` or `style.css`, bump the `?v=` query on them in `web/static/index.html` so browsers fetch the new files. Rebuild the container with `docker compose up -d --build`.

## Licence

[MIT](LICENSE). The `.rm` test fixtures come from [rmscene](https://github.com/ricklupton/rmscene) (MIT).

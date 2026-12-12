# Companion API (contract v1)

The HTTP contract between a **companion** (the container, or the Mac in "Operate as a server" mode) and its
**clients** (Android, the Mac in client mode, the web UI). Agreed 12 Dec 2026.

This file is shared: the same text lives at `docs/COMPANION_API.md` in the container repo (Un-remarkable), the
Android repo (un-remarkable-android) and the Mac repo (un-remarkable-mac). Change all three together. Task
behaviour is specified in `docs/TASKS.md`; this file only fixes the wire format.

## 1. Roles

- A **companion** does the processing: indexing, OCR, task engine, AI meeting notes, Ask, deliveries.
- A **client** reads and records. It never runs a second task engine against a library a companion serves.
- When the companion can't be reached, clients fall back to the **cloud bus** (section 6): they write small changes
  into generated notebooks, and the companion picks them up at its next sync.

## 2. Discovery and auth

- Clients store one **companion URL** (e.g. `http://192.168.1.20:8099` or a tailnet name) and an optional **token**.
- `GET /api/status` never needs a token. It returns at least:

```json
{"contract": 1, "app": "container", "version": "0.x", "auth_required": true,
 "engine": true, "capabilities": ["search", "tasks", "highlights", "meetings", "ask", "handwriting", "converter", "office"]}
```

  `app` is `"container"` or `"mac"`. `capabilities` lists the optional sections this companion serves; clients
  hide features that are missing. Extra keys are allowed (the container also returns `sync` and `demo_mode`).
- **Token**: when the companion has a token set, every other `/api/*` route and `/mcp` require it, as
  `Authorization: Bearer <token>`. A missing or wrong token gets `401 {"detail": "token required"}`. With no token
  set, the companion behaves as today (no auth), so existing clients keep working.
- **Browser UI**: `POST /api/auth/session` with `{"token": "…"}` sets an `HttpOnly; SameSite=Strict` cookie that
  is accepted in place of the header (images and downloads can't send headers). `DELETE /api/auth/session` clears it.
- Compare tokens in constant time. The token is set with `RMC_API_TOKEN` or in Settings; Settings can also
  generate one (32 random bytes, URL-safe base64).

## 3. Errors

JSON `{"detail": "<plain English>"}` with: `400` bad input · `401` token · `404` unknown ID · `409` conflict (e.g.
task engine disabled, work in progress) · `422` validation · `503` dependency unavailable (cloud, AI provider not
configured). Clients show `detail` as is.

## 4. Routes

All bodies are JSON (`Content-Type: application/json`) unless stated. IDs are reMarkable document UUIDs.

### Library (existing, listed for clients)

| Route | Notes |
|---|---|
| `GET /api/documents?parent=<id>` | Folder listing |
| `GET /api/documents/{id}` | Metadata, pages, tags |
| `PATCH /api/documents/{id}` | **New.** `{"name": "…"}` renames; `{"pinned": true}` sets favourite. Syncs to the cloud |
| `DELETE /api/documents/{id}` | Moves to the tablet's Trash |
| `POST /api/documents/{id}/restore` | **New.** Moves out of Trash to its previous parent (or root) |
| `GET /api/documents/{id}/pages/{n}/png?dark=1` | Rendered page |

### Search

`GET /api/search?q=…&limit=25&only_notes=false` →
`[{"doc_id", "title", "page_idx", "snippet", "file_type", "score"}]`. `snippet` marks matches with `<mark>…</mark>`.
Covers titles, tags, typed text, PDF text and converted handwriting.

### Tasks (existing; behaviour in TASKS.md)

| Route | Body / result |
|---|---|
| `GET /api/tasks/engine` | `{"engine": bool}` |
| `GET /api/tasks?status=open\|completed` | `[{"id", "clean_text", "status", "doc_id", "doc_title", "page_idx", "provider", "external_id", "created_at", "completed_at"}]` |
| `POST /api/tasks` | `{"id"?: "stable-client-id", "text": "…"}`. Re-sending the same `id` is a no-op |
| `POST /api/tasks/{id}/status` | `{"status": "completed" \| "open"}` |
| `PATCH /api/tasks/{id}` | `{"text": "…"}` |
| `DELETE /api/tasks/{id}` | Leaves a tombstone |

Task writes on a companion whose engine is off return `409`.

### Highlights (existing)

`GET /api/highlights` → `{"books": [{"doc_id", "title", "last_opened", "highlights": [{"page_idx", "text", "color"}]}]}`.

### Handwriting

`POST /api/documents/{id}/pages/{n}/handwriting` with `{"language"?: "en_GB"}` →
`{"text": "…", "engine": "remarkable" | "vision"}`. Default engine: reMarkable's own handwriting conversion
(the tablet's "Convert to text"), which needs no AI key. `?all=1` converts every page:
`{"pages": [{"page_idx", "text"}]}`.

### Ask

`POST /api/ask` with `{"question": "…", "doc_ids"?: [..]}` →
`{"answer": "…", "sources": [{"doc_id", "title", "page_idx", "snippet"}]}`. `503` when no AI provider is set.

### Meetings

| Route | Body / result |
|---|---|
| `POST /api/meetings` | `{"id": "stable-client-id", "title", "started_at": ISO-8601, "ended_at", "attendees": [..], "notes": "typed notes", "transcript": [{"speaker": "Me", "start": seconds, "text"}], "linked_doc_id"?: "…"}` → `202 {"id", "status": "processing"}`. Re-sending the same `id` returns the existing meeting |
| `GET /api/meetings` | `[{"id", "title", "started_at", "status": "processing" \| "done" \| "failed", "doc_id"?}]` newest first |
| `GET /api/meetings/{id}` | The meeting plus `"summary": {"overview", "decisions": [..], "actions": [{"owner", "text"}], "questions": [..]}`, `"markdown"`, `"doc_id"` of the notebook written to the tablet, and `"error"` when failed |

On success the companion writes a typed notebook into the "Meeting Notes" folder (tag
`un-remarkable:meeting-notes`) and turns actions owned by "Me" into tasks with IDs `meeting-<id>-action-<n>`.

### Converter (existing)

`GET /api/converter/profiles` · `POST /api/converter/upload` (multipart: `file`, `profile`, `quality_stop`,
`split_spreads`, `manga`, `push`) · `GET /api/converter/jobs/{id}` · `GET /api/converter/jobs/{id}/download`.
Stops and profiles are fixed in `docs/converter-profiles.json`; every app's converter uses the same table.

When `capabilities` includes `"office"`, the upload route also accepts Word, PowerPoint, Excel and OpenDocument
files (`.doc .docx .odt .rtf .ppt .pptx .odp .xls .xlsx .ods`). They're converted with LibreOffice into a text PDF
(searchable, not rasterised); quality and device settings don't apply. The job's `output_filename` is
`<name>.pdf`, and when the companion is signed in to the reMarkable cloud the PDF is pushed to the tablet as
`<name>`. Send `push=false` to skip that push when the client delivers the PDF itself. Clients without their own Office engine (Android) send these files here.

## 5. Offline behaviour for clients

- Cache the last successful task list, search results and highlights. When the companion is unreachable, show them
  read-only with "Companion unreachable since HH:MM" (TASKS.md R-5). Don't queue task writes for later; use the
  cloud bus instead (section 6) when the client can.
- Retry the companion on app start, on pull-to-refresh and every 5 minutes while open.

## 6. Cloud bus (no companion reachable)

Generated documents carry tags in the `.content` `tags` array (`[{"name": "<tag>", "timestamp": <ms>}]`). Every app
recognises these:

| Tag | Written by | Read by | Meaning |
|---|---|---|---|
| `un-remarkable:generated-tasks` | Task engine | Everyone | The Tasks notebook. Scans skip it. Clients may tick `[ ]` → `[x]` and append new lines (TASKS.md N-5, N-6) |
| `un-remarkable:meeting-pending` | Clients | Companions | A recorded meeting waiting for AI notes |
| `un-remarkable:meeting-notes` | Companions | Everyone | Finished meeting notes |
| `un-remarkable:delivery` | Companions | Everyone | Newspaper and puzzles |

**Pending meeting notebook.** A typed notebook in the "Meeting Notes" folder, tagged
`un-remarkable:meeting-pending`, whose first page's typed text is exactly:

```
UNREMARKABLE-MEETING v1
id: <stable id>
title: <title>
started_at: <ISO-8601>
ended_at: <ISO-8601>
attendees: <comma-separated, may be empty>
--- notes ---
<typed notes, any number of lines>
--- transcript ---
[<seconds>] <speaker>: <text>
[<seconds>] <speaker>: <text>
```

Pages after the first continue the transcript. A companion that finds one processes it exactly like
`POST /api/meetings`, then rewrites **the same document** (same ID) as the finished notes, swaps the tag to
`un-remarkable:meeting-notes`, and records the meeting ID so a re-sync never processes it twice.

## 7. Versioning

`contract` goes up only for breaking changes. New optional routes are announced in `capabilities` instead.

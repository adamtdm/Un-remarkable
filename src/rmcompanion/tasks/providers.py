"""Async HTTP provider clients for Google Tasks, Todoist (API v1), and Notion (2025-09-03)."""

from __future__ import annotations

import contextlib
import json
import logging
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import httpx

from rmcompanion.tasks.models import ExternalTask, ExternalTaskList, ProviderKind

logger = logging.getLogger(__name__)

GOOGLE_TASKS_SCOPE = "https://www.googleapis.com/auth/tasks"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_TASKS_BASE = "https://tasks.googleapis.com/tasks/v1"

TODOIST_API_BASE = "https://api.todoist.com/api/v1"

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_API_VERSION = "2025-09-03"


def _error_message(resp: httpx.Response) -> str:
    """Extract a readable error message from a non-2xx JSON or plain-text response."""
    with contextlib.suppress(ValueError):
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                return str(err.get("message") or err.get("status") or resp.text)
            if err:
                desc = data.get("error_description")
                return f"{err}: {desc}" if desc else str(err)
            if data.get("message"):
                return str(data["message"])
    return resp.text[:300] or f"HTTP {resp.status_code}"


class ExternalTaskProvider(ABC):
    """Common interface for external task managers."""

    kind: ProviderKind

    def __init__(self, http_client: httpx.AsyncClient | None = None, timeout: float = 20.0) -> None:
        self._injected_client = http_client
        self._timeout = timeout

    @contextlib.asynccontextmanager
    async def _client(self):
        if self._injected_client is not None:
            yield self._injected_client
            return
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            yield client

    @abstractmethod
    async def test_connection(self) -> dict[str, Any]:
        """Verify credentials and return diagnostic info."""

    @abstractmethod
    async def list_lists(self) -> list[ExternalTaskList]:
        """Return available task lists / projects / databases."""

    @abstractmethod
    async def list_tasks(
        self,
        list_id: str,
        options: dict[str, Any] | None = None,
    ) -> list[ExternalTask]:
        """Fetch tasks from a specific list."""

    async def find_created_task(self, list_id: str, marker: str, options: dict[str, Any]) -> ExternalTask | None:
        for task in await self.list_tasks(list_id, options):
            if marker in task.notes.splitlines():
                return task
        return None

    async def missing_task_status(self, external_id: str) -> str:
        # Google Tasks and Notion include completed tasks in a full list.
        return "deleted"

    @abstractmethod
    async def create_task(
        self,
        list_id: str,
        title: str,
        notes: str = "",
        options: dict[str, Any] | None = None,
    ) -> ExternalTask:
        """Create a new task in a specific list."""

    @abstractmethod
    async def set_task_completed(
        self,
        list_id: str,
        external_id: str,
        completed: bool,
        options: dict[str, Any] | None = None,
    ) -> None:
        """Mark a remote task completed or open."""

    @abstractmethod
    async def update_task(
        self,
        list_id: str,
        external_id: str,
        title: str,
        options: dict[str, Any] | None = None,
    ) -> None:
        """Update the title/content of a remote task."""

    @abstractmethod
    async def delete_task(
        self,
        list_id: str,
        external_id: str,
        options: dict[str, Any] | None = None,
    ) -> None:
        """Delete (or archive) a remote task."""


# ---------------------------------------------------------------------------
# Todoist (Unified API v1)
# ---------------------------------------------------------------------------


class TodoistProvider(ExternalTaskProvider):
    """Todoist API v1 client using a personal or OAuth Bearer token."""

    kind: ProviderKind = "todoist"

    def __init__(
        self,
        api_token: str,
        http_client: httpx.AsyncClient | None = None,
        base_url: str = TODOIST_API_BASE,
    ) -> None:
        super().__init__(http_client=http_client)
        self.api_token = api_token.strip()
        self.base_url = base_url.rstrip("/")

    def _headers(self) -> dict[str, str]:
        if not self.api_token:
            raise ValueError("Todoist API token is required")
        return {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
        }

    async def _get_paginated(self, path: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        async with self._client() as client:
            while True:
                q = dict(params or {})
                if cursor:
                    q["cursor"] = cursor
                resp = await client.get(f"{self.base_url}{path}", headers=self._headers(), params=q)
                if resp.status_code >= 400:
                    raise RuntimeError(f"Todoist API error ({resp.status_code}): {_error_message(resp)}")
                data = resp.json()
                if isinstance(data, list):
                    items.extend(data)
                    break
                batch = data.get("results", [])
                if isinstance(batch, list):
                    items.extend(batch)
                cursor = data.get("next_cursor")
                if not cursor:
                    break
        return items

    async def test_connection(self) -> dict[str, Any]:
        projects = await self.list_lists()
        return {"ok": True, "provider": self.kind, "list_count": len(projects)}

    async def list_lists(self) -> list[ExternalTaskList]:
        raw = await self._get_paginated("/projects")
        lists: list[ExternalTaskList] = []
        for p in raw:
            pid = str(p.get("id", "")).strip()
            if not pid:
                continue
            lists.append(
                ExternalTaskList(
                    provider="todoist",
                    id=pid,
                    name=str(p.get("name") or "Untitled"),
                    metadata={"is_inbox": bool(p.get("inbox_project") or p.get("is_inbox_project"))},
                )
            )
        return lists

    async def list_tasks(
        self,
        list_id: str,
        options: dict[str, Any] | None = None,
    ) -> list[ExternalTask]:
        params = {"project_id": list_id} if list_id else {}
        raw = await self._get_paginated("/tasks", params=params)
        tasks: list[ExternalTask] = []
        for t in raw:
            tid = str(t.get("id", "")).strip()
            content = str(t.get("content", "")).strip()
            if not tid or not content:
                continue
            due_obj = t.get("due")
            due_str = str(due_obj.get("date", "")) if isinstance(due_obj, dict) else ""
            completed = bool(t.get("checked") or t.get("is_completed"))
            tasks.append(
                ExternalTask(
                    provider="todoist",
                    list_id=str(t.get("project_id") or list_id),
                    external_id=tid,
                    title=content,
                    completed=completed,
                    notes=str(t.get("description") or ""),
                    due=due_str,
                    updated_at=str(t.get("updated_at") or t.get("added_at") or ""),
                )
            )
        return tasks

    async def missing_task_status(self, external_id: str) -> str:
        async with self._client() as client:
            response = await client.get(f"{self.base_url}/tasks/{external_id}", headers=self._headers())
            if response.status_code in (404, 410):
                return "deleted"
            response.raise_for_status()
            item = response.json()
            return "completed" if item.get("checked") or item.get("is_completed") else "open"

    async def create_task(
        self,
        list_id: str,
        title: str,
        notes: str = "",
        options: dict[str, Any] | None = None,
    ) -> ExternalTask:
        payload: dict[str, Any] = {"content": title.strip()}
        if list_id:
            payload["project_id"] = list_id
        if notes.strip():
            payload["description"] = notes.strip()
        async with self._client() as client:
            request_id = (options or {}).get("request_id")
            if request_id:
                temp_id = str(uuid.uuid5(uuid.NAMESPACE_URL, request_id))
                command = {"type": "item_add", "uuid": request_id, "temp_id": temp_id, "args": payload}
                resp = await client.post(f"{self.base_url}/sync", data={"commands": json.dumps([command])},
                                         headers={"Authorization": self._headers()["Authorization"]})
                resp.raise_for_status()
                result = resp.json()
                status = result.get("sync_status", {}).get(request_id)
                if status != "ok":
                    raise RuntimeError(f"Todoist create command failed: {status}")
                remote_id = result["temp_id_mapping"][temp_id]
                return ExternalTask(provider="todoist", list_id=list_id, external_id=str(remote_id),
                                    title=title, notes=notes)
            resp = await client.post(f"{self.base_url}/tasks", headers=self._headers(), json=payload)
            if resp.status_code >= 400:
                raise RuntimeError(f"Todoist create task failed ({resp.status_code}): {_error_message(resp)}")
            t = resp.json()
        return ExternalTask(
            provider="todoist",
            list_id=str(t.get("project_id") or list_id),
            external_id=str(t["id"]),
            title=str(t.get("content") or title),
            completed=bool(t.get("checked") or t.get("is_completed")),
            notes=str(t.get("description") or notes),
        )

    async def set_task_completed(
        self,
        list_id: str,
        external_id: str,
        completed: bool,
        options: dict[str, Any] | None = None,
    ) -> None:
        action = "close" if completed else "reopen"
        async with self._client() as client:
            resp = await client.post(
                f"{self.base_url}/tasks/{external_id}/{action}",
                headers=self._headers(),
            )
            if resp.status_code >= 400 and resp.status_code != 404:
                raise RuntimeError(f"Todoist {action} failed ({resp.status_code}): {_error_message(resp)}")

    async def update_task(
        self,
        list_id: str,
        external_id: str,
        title: str,
        options: dict[str, Any] | None = None,
    ) -> None:
        async with self._client() as client:
            resp = await client.post(
                f"{self.base_url}/tasks/{external_id}",
                headers=self._headers(),
                json={"content": title.strip()},
            )
            if resp.status_code >= 400 and resp.status_code != 404:
                raise RuntimeError(f"Todoist update failed ({resp.status_code}): {_error_message(resp)}")

    async def delete_task(
        self,
        list_id: str,
        external_id: str,
        options: dict[str, Any] | None = None,
    ) -> None:
        async with self._client() as client:
            resp = await client.delete(
                f"{self.base_url}/tasks/{external_id}",
                headers=self._headers(),
            )
            if resp.status_code >= 400 and resp.status_code != 404:
                raise RuntimeError(f"Todoist delete failed ({resp.status_code}): {_error_message(resp)}")


# ---------------------------------------------------------------------------
# Google Tasks (REST API v1 + OAuth 2.0)
# ---------------------------------------------------------------------------


def build_google_auth_url(client_id: str, redirect_uri: str, state: str) -> str:
    """Build the Google OAuth 2.0 authorization URL for Google Tasks."""
    params = {
        "client_id": client_id.strip(),
        "redirect_uri": redirect_uri.strip(),
        "response_type": "code",
        "scope": GOOGLE_TASKS_SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


async def exchange_google_code(
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Exchange an OAuth authorization code for access and refresh tokens."""
    data = {
        "client_id": client_id.strip(),
        "client_secret": client_secret.strip(),
        "code": code.strip(),
        "redirect_uri": redirect_uri.strip(),
        "grant_type": "authorization_code",
    }
    if http_client is not None:
        resp = await http_client.post(GOOGLE_TOKEN_URL, data=data)
    else:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(GOOGLE_TOKEN_URL, data=data)
    if resp.status_code >= 400:
        raise RuntimeError(f"Google OAuth token exchange failed ({resp.status_code}): {_error_message(resp)}")
    body = resp.json()
    expires_in = float(body.get("expires_in", 3600))
    return {
        "access_token": body.get("access_token", ""),
        "refresh_token": body.get("refresh_token", ""),
        "token_expires_at": time.time() + max(expires_in - 60.0, 60.0),
    }


class GoogleTasksProvider(ExternalTaskProvider):
    """Google Tasks v1 REST client with automatic OAuth2 token refresh."""

    kind: ProviderKind = "google_tasks"

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        access_token: str = "",
        refresh_token: str = "",
        token_expires_at: float = 0.0,
        on_token_refreshed: Callable[[str, float], None] | None = None,
        http_client: httpx.AsyncClient | None = None,
        base_url: str = GOOGLE_TASKS_BASE,
    ) -> None:
        super().__init__(http_client=http_client)
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.access_token = access_token.strip()
        self.refresh_token = refresh_token.strip()
        self.token_expires_at = float(token_expires_at or 0.0)
        self.on_token_refreshed = on_token_refreshed
        self.base_url = base_url.rstrip("/")

    async def _ensure_access_token(self, force_refresh: bool = False) -> str:
        now = time.time()
        if not force_refresh and self.access_token and (self.token_expires_at == 0.0 or now < self.token_expires_at):
            return self.access_token
        if not self.refresh_token:
            if self.access_token and not force_refresh:
                return self.access_token
            raise ValueError("Google Tasks is not connected (missing refresh token)")
        if not self.client_id or not self.client_secret:
            raise ValueError("Google OAuth Client ID and Client Secret are required to refresh tokens")

        async with self._client() as client:
            resp = await client.post(
                GOOGLE_TOKEN_URL,
                data={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "refresh_token": self.refresh_token,
                    "grant_type": "refresh_token",
                },
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"Google OAuth refresh failed ({resp.status_code}): {_error_message(resp)}")
            body = resp.json()

        self.access_token = str(body.get("access_token", "")).strip()
        expires_in = float(body.get("expires_in", 3600))
        self.token_expires_at = time.time() + max(expires_in - 60.0, 60.0)
        if self.on_token_refreshed and self.access_token:
            self.on_token_refreshed(self.access_token, self.token_expires_at)
        return self.access_token

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        token = await self._ensure_access_token()
        async with self._client() as client:
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            resp = await client.request(method, f"{self.base_url}{path}", headers=headers, params=params, json=json_body)
            if resp.status_code == 401 and self.refresh_token:
                token = await self._ensure_access_token(force_refresh=True)
                headers["Authorization"] = f"Bearer {token}"
                resp = await client.request(
                    method, f"{self.base_url}{path}", headers=headers, params=params, json=json_body
                )
            if resp.status_code >= 400:
                resp.raise_for_status()
            if not resp.content:
                return {}
            return resp.json()

    async def test_connection(self) -> dict[str, Any]:
        lists = await self.list_lists()
        return {"ok": True, "provider": self.kind, "list_count": len(lists)}

    async def list_lists(self) -> list[ExternalTaskList]:
        lists: list[ExternalTaskList] = []
        page_token: str | None = None
        for _ in range(30):
            params: dict[str, Any] = {"maxResults": 100}
            if page_token:
                params["pageToken"] = page_token
            data = await self._request("GET", "/users/@me/lists", params=params)
            for item in data.get("items", []):
                lid = str(item.get("id", "")).strip()
                if not lid:
                    continue
                lists.append(
                    ExternalTaskList(
                        provider="google_tasks",
                        id=lid,
                        name=str(item.get("title") or "Untitled"),
                    )
                )
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return lists

    async def list_tasks(
        self,
        list_id: str,
        options: dict[str, Any] | None = None,
    ) -> list[ExternalTask]:
        tasks: list[ExternalTask] = []
        page_token: str | None = None
        target_list = list_id or "@default"
        while True:
            params: dict[str, Any] = {
                "maxResults": 100,
                "showCompleted": "true",
                "showHidden": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            data = await self._request("GET", f"/lists/{target_list}/tasks", params=params)
            for item in data.get("items", []):
                if item.get("deleted"):
                    continue
                tid = str(item.get("id", "")).strip()
                title = str(item.get("title", "")).strip()
                if not tid or not title:
                    continue
                tasks.append(
                    ExternalTask(
                        provider="google_tasks",
                        list_id=target_list,
                        external_id=tid,
                        title=title,
                        completed=item.get("status") == "completed",
                        notes=str(item.get("notes") or ""),
                        due=str(item.get("due") or ""),
                        updated_at=str(item.get("updated") or ""),
                    )
                )
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return tasks

    async def create_task(
        self,
        list_id: str,
        title: str,
        notes: str = "",
        options: dict[str, Any] | None = None,
    ) -> ExternalTask:
        target_list = list_id or "@default"
        body: dict[str, Any] = {"title": title.strip()}
        if notes.strip():
            body["notes"] = notes.strip()
        item = await self._request("POST", f"/lists/{target_list}/tasks", json_body=body)
        return ExternalTask(
            provider="google_tasks",
            list_id=target_list,
            external_id=str(item["id"]),
            title=str(item.get("title") or title),
            completed=item.get("status") == "completed",
            notes=str(item.get("notes") or notes),
        )

    async def set_task_completed(
        self,
        list_id: str,
        external_id: str,
        completed: bool,
        options: dict[str, Any] | None = None,
    ) -> None:
        target_list = list_id or "@default"
        body: dict[str, Any] = {"status": "completed"} if completed else {"status": "needsAction", "completed": None}
        await self._request("PATCH", f"/lists/{target_list}/tasks/{external_id}", json_body=body)

    async def update_task(
        self,
        list_id: str,
        external_id: str,
        title: str,
        options: dict[str, Any] | None = None,
    ) -> None:
        target_list = list_id or "@default"
        await self._request("PATCH", f"/lists/{target_list}/tasks/{external_id}", json_body={"title": title.strip()})

    async def delete_task(
        self,
        list_id: str,
        external_id: str,
        options: dict[str, Any] | None = None,
    ) -> None:
        target_list = list_id or "@default"
        try:
            await self._request("DELETE", f"/lists/{target_list}/tasks/{external_id}")
        except RuntimeError as exc:
            if "(404)" in str(exc) or "(410)" in str(exc):
                return
            raise


# ---------------------------------------------------------------------------
# Notion (API Version 2025-09-03 — Data Sources & Pages)
# ---------------------------------------------------------------------------


def _notion_rich_text_plain(parts: list[dict[str, Any]] | None) -> str:
    if not parts:
        return ""
    return "".join(str(p.get("plain_text") or p.get("text", {}).get("content") or "") for p in parts).strip()


def detect_notion_schema(properties: dict[str, Any], overrides: dict[str, Any] | None = None) -> dict[str, str]:
    """Auto-detect title and completion (checkbox / status / select) properties on a Notion data source."""
    overrides = overrides or {}
    title_prop = str(overrides.get("title_property") or "").strip()
    status_prop = str(overrides.get("status_property") or "").strip()
    status_type = str(overrides.get("status_type") or "").strip()
    done_value = str(overrides.get("done_value") or "").strip()
    open_value = str(overrides.get("open_value") or "").strip()

    # 1. Title property
    if not title_prop or title_prop not in properties:
        for name, prop in properties.items():
            if isinstance(prop, dict) and prop.get("type") == "title":
                title_prop = name
                break
    title_prop = title_prop or "Name"

    # 2. Completion property
    if status_prop and status_prop in properties:
        prop = properties[status_prop]
        status_type = status_type or str(prop.get("type", ""))
    else:
        checkboxes: list[str] = []
        statuses: list[str] = []
        selects: list[str] = []
        for name, prop in properties.items():
            if not isinstance(prop, dict):
                continue
            ptype = prop.get("type")
            if ptype == "checkbox":
                checkboxes.append(name)
            elif ptype == "status":
                statuses.append(name)
            elif ptype == "select":
                selects.append(name)

        def _pick_preferred(names: list[str], keywords: tuple[str, ...]) -> str:
            for kw in keywords:
                for n in names:
                    if kw in n.lower():
                        return n
            return names[0] if names else ""

        if checkboxes:
            status_prop = _pick_preferred(checkboxes, ("done", "complete", "check", "status"))
            status_type = "checkbox"
        elif statuses:
            status_prop = _pick_preferred(statuses, ("status", "state", "done"))
            status_type = "status"
        elif selects:
            status_prop = _pick_preferred(selects, ("status", "state", "done"))
            status_type = "select"

    # 3. Determine done / open option names for status or select properties
    if status_prop and status_prop in properties and status_type in ("status", "select"):
        meta = properties[status_prop].get(status_type, {}) or {}
        options = meta.get("options", []) or []
        opt_names = [str(o.get("name", "")) for o in options if o.get("name")]
        opt_by_id = {str(o.get("id", "")): str(o.get("name", "")) for o in options if o.get("id")}

        if status_type == "status":
            groups = meta.get("groups", []) or []
            if not done_value:
                for g in groups:
                    if str(g.get("name", "")).lower() in ("complete", "completed", "done"):
                        ids = g.get("option_ids", []) or []
                        if ids and ids[0] in opt_by_id:
                            done_value = opt_by_id[ids[0]]
                            break
            if not open_value:
                for g in groups:
                    if str(g.get("name", "")).lower() in ("to-do", "todo", "not started"):
                        ids = g.get("option_ids", []) or []
                        if ids and ids[0] in opt_by_id:
                            open_value = opt_by_id[ids[0]]
                            break

        if not done_value:
            done_value = next(
                (n for n in opt_names if any(k in n.lower() for k in ("done", "complete", "closed", "finished"))),
                opt_names[-1] if opt_names else "Done",
            )
        if not open_value:
            open_value = next(
                (n for n in opt_names if n != done_value and any(k in n.lower() for k in ("to do", "to-do", "todo", "not started", "open", "inbox"))),
                next((n for n in opt_names if n != done_value), "Not started"),
            )

    return {
        "title_property": title_prop,
        "status_property": status_prop,
        "status_type": status_type,
        "done_value": done_value,
        "open_value": open_value,
    }


class NotionProvider(ExternalTaskProvider):
    """Notion API client supporting Notion-Version 2025-09-03 data sources and pages."""

    kind: ProviderKind = "notion"

    def __init__(
        self,
        api_token: str,
        http_client: httpx.AsyncClient | None = None,
        base_url: str = NOTION_API_BASE,
        notion_version: str = NOTION_API_VERSION,
    ) -> None:
        super().__init__(http_client=http_client)
        self.api_token = api_token.strip()
        self.base_url = base_url.rstrip("/")
        self.notion_version = notion_version
        self._schema_cache: dict[str, tuple[str, dict[str, str]]] = {}

    def _headers(self) -> dict[str, str]:
        if not self.api_token:
            raise ValueError("Notion integration token is required")
        return {
            "Authorization": f"Bearer {self.api_token}",
            "Notion-Version": self.notion_version,
            "Content-Type": "application/json",
        }

    async def _request(self, method: str, path: str, json_body: dict[str, Any] | None = None) -> dict[str, Any]:
        async with self._client() as client:
            resp = await client.request(method, f"{self.base_url}{path}", headers=self._headers(), json=json_body)
            if resp.status_code >= 400:
                resp.raise_for_status()
            return resp.json() if resp.content else {}

    async def test_connection(self) -> dict[str, Any]:
        me = await self._request("GET", "/users/me")
        lists = await self.list_lists()
        return {
            "ok": True,
            "provider": self.kind,
            "bot_name": me.get("name", ""),
            "list_count": len(lists),
        }

    async def list_lists(self) -> list[ExternalTaskList]:
        lists: list[ExternalTaskList] = []
        cursor: str | None = None
        for _ in range(20):
            body: dict[str, Any] = {
                "filter": {"value": "data_source", "property": "object"},
                "page_size": 100,
            }
            if cursor:
                body["start_cursor"] = cursor
            data = await self._request("POST", "/search", json_body=body)
            for item in data.get("results", []):
                if item.get("in_trash") or item.get("archived"):
                    continue
                ds_id = str(item.get("id", "")).strip()
                if not ds_id:
                    continue
                name = _notion_rich_text_plain(item.get("title")) or "Untitled Database"
                schema = detect_notion_schema(item.get("properties", {}) or {})
                self._schema_cache[ds_id] = (ds_id, schema)
                lists.append(
                    ExternalTaskList(
                        provider="notion",
                        id=ds_id,
                        name=name,
                        metadata=schema,
                    )
                )
            if not data.get("has_more"):
                break
            cursor = data.get("next_cursor")
            if not cursor:
                break
        return lists

    async def resolve_data_source(
        self,
        list_id: str,
        options: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, str]]:
        """Resolve a data_source_id (or database_id) and its detected property schema."""
        cache_key = f"{list_id}:{sorted((options or {}).items())}"
        if cache_key in self._schema_cache:
            return self._schema_cache[cache_key]

        async with self._client() as client:
            resp = await client.get(f"{self.base_url}/data_sources/{list_id}", headers=self._headers())
            if resp.status_code == 200:
                ds = resp.json()
                ds_id = str(ds.get("id") or list_id)
                schema = detect_notion_schema(ds.get("properties", {}) or {}, overrides=options)
                self._schema_cache[cache_key] = (ds_id, schema)
                return ds_id, schema

            # Fallback: user may have pasted a Notion Database ID instead of a Data Source ID.
            if resp.status_code in (400, 404):
                db_resp = await client.get(f"{self.base_url}/databases/{list_id}", headers=self._headers())
                if db_resp.status_code == 200:
                    db_obj = db_resp.json()
                    sources = db_obj.get("data_sources") or []
                    if sources and sources[0].get("id"):
                        ds_id = str(sources[0]["id"])
                        ds_resp = await client.get(f"{self.base_url}/data_sources/{ds_id}", headers=self._headers())
                        if ds_resp.status_code == 200:
                            ds = ds_resp.json()
                            schema = detect_notion_schema(ds.get("properties", {}) or {}, overrides=options)
                            self._schema_cache[cache_key] = (ds_id, schema)
                            return ds_id, schema
                    # Legacy database response with inline properties
                    schema = detect_notion_schema(db_obj.get("properties", {}) or {}, overrides=options)
                    self._schema_cache[cache_key] = (list_id, schema)
                    return list_id, schema

            raise RuntimeError(f"Notion data source lookup failed ({resp.status_code}): {_error_message(resp)}")

    @staticmethod
    def _extract_completed(props: dict[str, Any], schema: dict[str, str]) -> bool:
        status_prop = schema.get("status_property", "")
        status_type = schema.get("status_type", "")
        done_val = schema.get("done_value", "").lower()
        if not status_prop or status_prop not in props:
            return False
        p = props[status_prop]
        if not isinstance(p, dict):
            return False
        if status_type == "checkbox" or p.get("type") == "checkbox":
            return bool(p.get("checkbox"))
        if status_type == "status" or p.get("type") == "status":
            val = p.get("status") or {}
            name = str(val.get("name", "")).lower()
            return bool(name and (name == done_val or any(k in name for k in ("done", "complete"))))
        if status_type == "select" or p.get("type") == "select":
            val = p.get("select") or {}
            name = str(val.get("name", "")).lower()
            return bool(name and (name == done_val or any(k in name for k in ("done", "complete"))))
        return False

    @staticmethod
    def _build_status_property_update(schema: dict[str, str], completed: bool) -> dict[str, Any]:
        status_prop = schema.get("status_property", "")
        status_type = schema.get("status_type", "")
        if not status_prop:
            return {}
        if status_type == "checkbox":
            return {status_prop: {"checkbox": bool(completed)}}
        if status_type == "status":
            target = schema.get("done_value", "Done") if completed else schema.get("open_value", "Not started")
            return {status_prop: {"status": {"name": target}}}
        if status_type == "select":
            target = schema.get("done_value", "Done") if completed else schema.get("open_value", "To Do")
            return {status_prop: {"select": {"name": target}}}
        return {}

    async def list_tasks(
        self,
        list_id: str,
        options: dict[str, Any] | None = None,
    ) -> list[ExternalTask]:
        ds_id, schema = await self.resolve_data_source(list_id, options=options)
        title_prop = schema["title_property"]
        tasks: list[ExternalTask] = []
        cursor: str | None = None

        while True:
            body: dict[str, Any] = {"page_size": 100}
            if cursor:
                body["start_cursor"] = cursor
            data = await self._request("POST", f"/data_sources/{ds_id}/query", json_body=body)
            for page in data.get("results", []):
                if page.get("in_trash") or page.get("archived"):
                    continue
                pid = str(page.get("id", "")).strip()
                props = page.get("properties") or {}
                title_obj = props.get(title_prop) or {}
                title = _notion_rich_text_plain(title_obj.get("title"))
                if not pid or not title:
                    continue
                tasks.append(
                    ExternalTask(
                        provider="notion",
                        list_id=list_id,
                        external_id=pid,
                        title=title,
                        completed=self._extract_completed(props, schema),
                        updated_at=str(page.get("last_edited_time") or ""),
                    )
                )
            if not data.get("has_more"):
                break
            cursor = data.get("next_cursor")
            if not cursor:
                break
        return tasks

    async def find_created_task(self, list_id: str, marker: str, options: dict[str, Any]) -> ExternalTask | None:
        # The create request stores its origin in the page's first paragraph.
        for task in await self.list_tasks(list_id, options):
            blocks = await self._request("GET", f"/blocks/{task.external_id}/children")
            for block in blocks.get("results", []):
                text = _notion_rich_text_plain(block.get("paragraph", {}).get("rich_text"))
                if marker in text.splitlines():
                    return task
        return None

    async def create_task(
        self,
        list_id: str,
        title: str,
        notes: str = "",
        options: dict[str, Any] | None = None,
    ) -> ExternalTask:
        ds_id, schema = await self.resolve_data_source(list_id, options=options)
        title_prop = schema["title_property"]
        props: dict[str, Any] = {
            title_prop: {"title": [{"text": {"content": title.strip()}}]},
        }
        props.update(self._build_status_property_update(schema, completed=False))
        payload: dict[str, Any] = {
            "parent": {"data_source_id": ds_id},
            "properties": props,
        }
        if notes.strip():
            payload["children"] = [
                {
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [{"type": "text", "text": {"content": notes.strip()[:2000]}}],
                    },
                }
            ]
        page = await self._request("POST", "/pages", json_body=payload)
        return ExternalTask(
            provider="notion",
            list_id=list_id,
            external_id=str(page["id"]),
            title=title.strip(),
            completed=False,
            notes=notes.strip(),
        )

    async def set_task_completed(
        self,
        list_id: str,
        external_id: str,
        completed: bool,
        options: dict[str, Any] | None = None,
    ) -> None:
        _, schema = await self.resolve_data_source(list_id, options=options)
        props = self._build_status_property_update(schema, completed=completed)
        if not props:
            logger.debug("Notion data source %s has no detected completion property; skipping remote status update", list_id)
            return
        await self._request("PATCH", f"/pages/{external_id}", json_body={"properties": props})

    async def update_task(
        self,
        list_id: str,
        external_id: str,
        title: str,
        options: dict[str, Any] | None = None,
    ) -> None:
        _, schema = await self.resolve_data_source(list_id, options=options)
        title_prop = schema["title_property"]
        props = {title_prop: {"title": [{"text": {"content": title.strip()}}]}}
        await self._request("PATCH", f"/pages/{external_id}", json_body={"properties": props})

    async def delete_task(
        self,
        list_id: str,
        external_id: str,
        options: dict[str, Any] | None = None,
    ) -> None:
        try:
            await self._request("PATCH", f"/pages/{external_id}", json_body={"archived": True})
        except RuntimeError as exc:
            if "(404)" in str(exc):
                return
            raise

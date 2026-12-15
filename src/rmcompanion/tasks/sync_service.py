"""Two-way external task synchronization service (Google Tasks, Todoist, Notion <-> reMarkable)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import secrets
import time
import uuid
from typing import Any

import httpx

from rmcompanion.config import Settings, get_settings
from rmcompanion.editor.notebook_editor import (
    NotebookEditor,
    extract_page_typed_text,
    has_handwriting_strokes,
    layout_task_pages,
    select_tasks_for_notebook,
)
from rmcompanion.intelligence.task_extractor import (
    TASKS_NOTEBOOK_STATE_KEY,
    TaskExtractor,
    tasks_notebook_sync_enabled,
)
from rmcompanion.store.db import Database
from rmcompanion.task_role import task_role_lock
from rmcompanion.task_rules import GENERATED_TASK_TAG, normalize_task_text
from rmcompanion.tasks.models import (
    PROVIDER_LABELS,
    ExternalTaskList,
    ProviderKind,
    RoutingTarget,
    SyncedTaskListConfig,
    TaskSyncConfig,
)
from rmcompanion.tasks.providers import (
    ExternalTaskProvider,
    GoogleTasksProvider,
    NotionProvider,
    TodoistProvider,
    build_google_auth_url,
    exchange_google_code,
)

logger = logging.getLogger(__name__)

TASK_SYNC_CONFIG_KEY = "task_sync_config"
GOOGLE_OAUTH_STATE_KEY = "google_tasks_oauth_state"


def _mask_secret(secret: str) -> str:
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "****"
    return f"{s[:4]}...{s[-4:]}"


class TaskSyncService:
    """Orchestrates two-way sync between reMarkable notebooks and Google Tasks / Todoist / Notion."""

    def __init__(
        self,
        db: Database,
        editor: NotebookEditor,
        sync_engine: Any,
        task_extractor: TaskExtractor | None = None,
        settings: Settings | None = None,
        provider_factory: Any = None,
    ) -> None:
        self.db = db
        self.editor = editor
        self.sync_engine = sync_engine
        self.task_extractor = task_extractor
        self.settings = settings or getattr(db, "settings", None) or get_settings()
        self._provider_factory = provider_factory
        self._sync_lock = asyncio.Lock()
        self._create_lock = asyncio.Lock()
        self._notebook_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Configuration & Secrets
    # ------------------------------------------------------------------

    def _is_demo_mode(self) -> bool:
        return bool(getattr(self.sync_engine, "demo_mode", False))

    def _get_raw_config(self) -> TaskSyncConfig:
        """Load persisted task sync config directly from SQLite without env fallbacks."""
        raw = self.db.get_state(TASK_SYNC_CONFIG_KEY, "")
        if raw:
            try:
                return TaskSyncConfig(**json.loads(raw))
            except Exception as e:
                logger.warning("Corrupt task_sync_config in DB, using defaults: %s", e)
        return TaskSyncConfig()

    def get_config(self) -> TaskSyncConfig:
        """Load persisted task sync config with environment variable fallbacks."""
        cfg = self._get_raw_config()

        if self._is_demo_mode():
            return cfg

        # Apply container environment fallbacks without mutating stored DB secrets
        if not cfg.providers.todoist.api_token and self.settings.todoist_api_token:
            cfg.providers.todoist.api_token = self.settings.todoist_api_token.strip()
        if not cfg.providers.notion.api_token and self.settings.notion_api_token:
            cfg.providers.notion.api_token = self.settings.notion_api_token.strip()
        if not cfg.providers.google_tasks.client_id and self.settings.google_client_id:
            cfg.providers.google_tasks.client_id = self.settings.google_client_id.strip()
        if not cfg.providers.google_tasks.client_secret and self.settings.google_client_secret:
            cfg.providers.google_tasks.client_secret = self.settings.google_client_secret.strip()
        return cfg

    def save_config(self, cfg: TaskSyncConfig, *, preserve_env_empty: bool = True) -> TaskSyncConfig:
        """Persist task sync config to SQLite without freezing .env fallback secrets."""
        to_save = TaskSyncConfig(**cfg.model_dump())
        if preserve_env_empty and not self._is_demo_mode():
            raw = self._get_raw_config()
            if not raw.providers.todoist.api_token and to_save.providers.todoist.api_token == self.settings.todoist_api_token.strip():
                to_save.providers.todoist.api_token = ""
            if not raw.providers.notion.api_token and to_save.providers.notion.api_token == self.settings.notion_api_token.strip():
                to_save.providers.notion.api_token = ""
            if not raw.providers.google_tasks.client_id and to_save.providers.google_tasks.client_id == self.settings.google_client_id.strip():
                to_save.providers.google_tasks.client_id = ""
            if not raw.providers.google_tasks.client_secret and to_save.providers.google_tasks.client_secret == self.settings.google_client_secret.strip():
                to_save.providers.google_tasks.client_secret = ""
        self.db.set_state(TASK_SYNC_CONFIG_KEY, json.dumps(to_save.model_dump()))
        return cfg

    def get_public_config(self) -> dict[str, Any]:
        """Return config safe for the Web UI (secrets masked, never raw)."""
        cfg = self.get_config()
        raw_db: dict[str, Any] = {}
        raw = self.db.get_state(TASK_SYNC_CONFIG_KEY, "")
        if raw:
            with contextlib.suppress(ValueError):
                raw_db = json.loads(raw)

        db_providers = raw_db.get("providers", {}) if isinstance(raw_db, dict) else {}

        def _token_source(db_val: str, env_val: str) -> str:
            if db_val:
                return "database"
            if env_val:
                return "environment"
            return "none"

        g = cfg.providers.google_tasks
        t = cfg.providers.todoist
        n = cfg.providers.notion

        return {
            "enabled": cfg.enabled,
            "sync_interval_minutes": cfg.sync_interval_minutes,
            "last_sync_at": cfg.last_sync_at,
            "last_error": cfg.last_error,
            "providers": {
                "todoist": {
                    "enabled": t.enabled,
                    "connected": bool(t.api_token),
                    "api_token_set": bool(t.api_token),
                    "api_token_masked": _mask_secret(t.api_token),
                    "token_source": _token_source(
                        db_providers.get("todoist", {}).get("api_token", ""),
                        self.settings.todoist_api_token,
                    ),
                    "use_folder": t.use_folder,
                    "folder_name": t.folder_name or "Todoist",
                },
                "notion": {
                    "enabled": n.enabled,
                    "connected": bool(n.api_token),
                    "api_token_set": bool(n.api_token),
                    "api_token_masked": _mask_secret(n.api_token),
                    "token_source": _token_source(
                        db_providers.get("notion", {}).get("api_token", ""),
                        self.settings.notion_api_token,
                    ),
                    "use_folder": n.use_folder,
                    "folder_name": n.folder_name or "Notion",
                },
                "google_tasks": {
                    "enabled": g.enabled,
                    "connected": bool(g.refresh_token or g.access_token),
                    "client_id": g.client_id,
                    "client_secret_set": bool(g.client_secret),
                    "client_secret_masked": _mask_secret(g.client_secret),
                    "redirect_uri": g.redirect_uri,
                    "account_email": g.account_email,
                    "has_refresh_token": bool(g.refresh_token),
                    "use_folder": g.use_folder,
                    "folder_name": g.folder_name or "Google Tasks",
                },
            },
            "synced_lists": [sl.model_dump() for sl in cfg.synced_lists],
            "handwritten_routing": cfg.handwritten_routing.model_dump(),
        }

    def update_provider_credentials(
        self,
        provider: ProviderKind,
        *,
        enabled: bool | None = None,
        api_token: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        redirect_uri: str | None = None,
        use_folder: bool | None = None,
        folder_name: str | None = None,
        clear_credentials: bool = False,
    ) -> dict[str, Any]:
        """Update credentials or folder settings for one provider, preserving secrets when omitted/blank."""
        cfg = self._get_raw_config()
        if provider == "todoist":
            p = cfg.providers.todoist
            if clear_credentials:
                p.api_token = ""
                p.enabled = False
            else:
                if api_token is not None and api_token.strip():
                    p.api_token = api_token.strip()
                    if enabled is None:
                        p.enabled = True
                if enabled is not None:
                    p.enabled = enabled
                if use_folder is not None:
                    p.use_folder = use_folder
                if folder_name is not None:
                    p.folder_name = folder_name.strip() or "Todoist"
        elif provider == "notion":
            p = cfg.providers.notion
            if clear_credentials:
                p.api_token = ""
                p.enabled = False
            else:
                if api_token is not None and api_token.strip():
                    p.api_token = api_token.strip()
                    if enabled is None:
                        p.enabled = True
                if enabled is not None:
                    p.enabled = enabled
                if use_folder is not None:
                    p.use_folder = use_folder
                if folder_name is not None:
                    p.folder_name = folder_name.strip() or "Notion"
        elif provider == "google_tasks":
            g = cfg.providers.google_tasks
            if clear_credentials:
                g.access_token = ""
                g.refresh_token = ""
                g.token_expires_at = 0.0
                g.account_email = ""
                g.enabled = False
            else:
                if client_id is not None:
                    g.client_id = client_id.strip()
                if client_secret is not None and client_secret.strip():
                    g.client_secret = client_secret.strip()
                if redirect_uri is not None:
                    g.redirect_uri = redirect_uri.strip()
                if enabled is not None:
                    g.enabled = enabled
                if use_folder is not None:
                    g.use_folder = use_folder
                if folder_name is not None:
                    g.folder_name = folder_name.strip() or "Google Tasks"
        self.save_config(cfg, preserve_env_empty=False)
        return self.get_public_config()

    def update_sync_settings(
        self,
        *,
        enabled: bool | None = None,
        sync_interval_minutes: int | None = None,
        synced_lists: list[dict[str, Any]] | None = None,
        handwritten_routing: dict[str, Any] | None = None,
        provider_folders: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Update general sync settings, synced list definitions, provider folder toggles, or handwritten routing."""
        cfg = self.get_config()
        if enabled is not None:
            cfg.enabled = enabled
        if sync_interval_minutes is not None:
            cfg.sync_interval_minutes = max(1, min(int(sync_interval_minutes), 1440))
        if provider_folders is not None:
            for prov_key, f_cfg in provider_folders.items():
                if prov_key not in ("todoist", "notion", "google_tasks") or not isinstance(f_cfg, dict):
                    continue
                prov_obj = getattr(cfg.providers, prov_key)
                if "use_folder" in f_cfg:
                    prov_obj.use_folder = bool(f_cfg["use_folder"])
                if "folder_name" in f_cfg:
                    prov_obj.folder_name = str(f_cfg["folder_name"]).strip() or PROVIDER_LABELS[prov_key]
        if synced_lists is not None:
            existing_by_id = {sl.id: sl for sl in cfg.synced_lists}
            existing_by_key = {(sl.provider, sl.external_list_id): sl for sl in cfg.synced_lists}
            parsed: list[SyncedTaskListConfig] = []
            for raw_item in synced_lists:
                item = SyncedTaskListConfig(**raw_item)
                # Preserve existing notebook_doc_id and id if matching an already-tracked external list
                prev = existing_by_id.get(item.id) or existing_by_key.get((item.provider, item.external_list_id))
                if prev:
                    if not item.notebook_doc_id:
                        item.notebook_doc_id = prev.notebook_doc_id
                    if "id" not in raw_item or not raw_item.get("id"):
                        item.id = prev.id
                if not item.notebook_title.strip():
                    item.notebook_title = item.external_list_name
                parsed.append(item)
            cfg.synced_lists = parsed
            # Auto-enable any configured provider that has at least one enabled synced list
            # so saving lists never silently stalls behind provider.enabled=False.
            for sl in parsed:
                if not sl.enabled:
                    continue
                if sl.provider == "todoist" and cfg.providers.todoist.api_token:
                    cfg.providers.todoist.enabled = True
                elif sl.provider == "notion" and cfg.providers.notion.api_token:
                    cfg.providers.notion.enabled = True
                elif sl.provider == "google_tasks" and (
                    cfg.providers.google_tasks.refresh_token or cfg.providers.google_tasks.access_token
                ):
                    cfg.providers.google_tasks.enabled = True
        if handwritten_routing is not None:
            from rmcompanion.tasks.models import HandwrittenRoutingConfig

            cfg.handwritten_routing = HandwrittenRoutingConfig(**handwritten_routing)
            if cfg.handwritten_routing.enabled and cfg.handwritten_routing.default_target:
                dt_prov = cfg.handwritten_routing.default_target.provider
                if dt_prov == "todoist" and cfg.providers.todoist.api_token:
                    cfg.providers.todoist.enabled = True
                elif dt_prov == "notion" and cfg.providers.notion.api_token:
                    cfg.providers.notion.enabled = True
                elif dt_prov == "google_tasks" and (
                    cfg.providers.google_tasks.refresh_token or cfg.providers.google_tasks.access_token
                ):
                    cfg.providers.google_tasks.enabled = True
        self.save_config(cfg)
        return self.get_public_config()

    # ------------------------------------------------------------------
    # Google OAuth2 Flow
    # ------------------------------------------------------------------

    def start_google_oauth(self, default_redirect_uri: str) -> dict[str, str]:
        """Generate a Google Tasks OAuth2 authorization URL and persist CSRF state."""
        cfg = self.get_config()
        g = cfg.providers.google_tasks
        if not g.client_id or not g.client_secret:
            raise ValueError("Save your Google OAuth Client ID and Client Secret first")
        redirect_uri = g.redirect_uri.strip() or default_redirect_uri.strip()
        state = secrets.token_urlsafe(24)
        self.db.set_state(
            GOOGLE_OAUTH_STATE_KEY,
            json.dumps({"state": state, "redirect_uri": redirect_uri, "created_at": time.time()}),
        )
        return {
            "auth_url": build_google_auth_url(g.client_id, redirect_uri, state),
            "redirect_uri": redirect_uri,
            "state": state,
        }

    async def complete_google_oauth(
        self,
        code: str,
        state: str = "",
        redirect_uri_override: str = "",
        verify_state: bool = True,
    ) -> dict[str, Any]:
        """Exchange Google OAuth code for tokens and save to config."""
        cfg = self.get_config()
        g = cfg.providers.google_tasks
        if not g.client_id or not g.client_secret:
            raise ValueError("Google OAuth Client ID and Client Secret are not configured")

        saved_state_raw = self.db.get_state(GOOGLE_OAUTH_STATE_KEY, "")
        saved_redirect = ""
        saved_state = ""
        saved_created_at = 0.0
        if saved_state_raw:
            with contextlib.suppress(ValueError, TypeError):
                st_obj = json.loads(saved_state_raw)
                if isinstance(st_obj, dict):
                    saved_redirect = str(st_obj.get("redirect_uri") or "")
                    saved_state = str(st_obj.get("state") or "")
                    saved_created_at = float(st_obj.get("created_at") or 0.0)

        if verify_state:
            if not saved_state or not state:
                raise ValueError("OAuth state expired or missing; please restart Google connection")
            # A state without a timestamp (legacy/corrupt row) never expires otherwise: treat as stale.
            if not saved_created_at or not 0 <= time.time() - saved_created_at <= 900:
                self.db.set_state(GOOGLE_OAUTH_STATE_KEY, "")
                raise ValueError("OAuth state expired; please restart Google connection")
            if not secrets.compare_digest(saved_state, state):
                raise ValueError("Invalid OAuth state parameter; please restart Google connection")

        redirect_uri = redirect_uri_override.strip() or g.redirect_uri.strip() or saved_redirect
        if not redirect_uri:
            raise ValueError("Missing OAuth redirect URI")

        tokens = await exchange_google_code(g.client_id, g.client_secret, code, redirect_uri)
        g.access_token = tokens["access_token"]
        if tokens.get("refresh_token"):
            g.refresh_token = tokens["refresh_token"]
        g.token_expires_at = tokens["token_expires_at"]
        g.enabled = True
        self.save_config(cfg)
        self.db.set_state(GOOGLE_OAUTH_STATE_KEY, "")
        return self.get_public_config()

    # ------------------------------------------------------------------
    # Provider Instantiation
    # ------------------------------------------------------------------

    def get_provider(self, provider: ProviderKind, require_enabled: bool = False) -> ExternalTaskProvider | None:
        """Instantiate the requested external task provider client if configured."""
        if self._is_demo_mode() or not self.db.task_engine_enabled:
            return None
        cfg = self.get_config()
        if self._provider_factory is not None:
            return self._provider_factory(provider, cfg)

        if provider == "todoist":
            p = cfg.providers.todoist
            if not p.api_token or (require_enabled and not p.enabled):
                return None
            return TodoistProvider(api_token=p.api_token)

        if provider == "notion":
            p = cfg.providers.notion
            if not p.api_token or (require_enabled and not p.enabled):
                return None
            return NotionProvider(api_token=p.api_token)

        if provider == "google_tasks":
            g = cfg.providers.google_tasks
            if (not g.refresh_token and not g.access_token) or (require_enabled and not g.enabled):
                return None

            def _persist_refreshed(new_access: str, new_exp: float) -> None:
                fresh_cfg = self.get_config()
                fresh_cfg.providers.google_tasks.access_token = new_access
                fresh_cfg.providers.google_tasks.token_expires_at = new_exp
                self.save_config(fresh_cfg)

            return GoogleTasksProvider(
                client_id=g.client_id,
                client_secret=g.client_secret,
                access_token=g.access_token,
                refresh_token=g.refresh_token,
                token_expires_at=g.token_expires_at,
                on_token_refreshed=_persist_refreshed,
            )
        return None

    async def test_provider(self, provider: ProviderKind) -> dict[str, Any]:
        client = self.get_provider(provider, require_enabled=False)
        if client is None:
            raise ValueError(f"{PROVIDER_LABELS.get(provider, provider)} is not configured")
        return await client.test_connection()

    async def fetch_provider_lists(self, provider: ProviderKind) -> list[ExternalTaskList]:
        client = self.get_provider(provider, require_enabled=False)
        if client is None:
            raise ValueError(f"{PROVIDER_LABELS.get(provider, provider)} is not configured")
        return await client.list_lists()

    # ------------------------------------------------------------------
    # Generated Notebook Tracking
    # ------------------------------------------------------------------

    def get_generated_notebook_ids(self) -> set[str]:
        """Return all document IDs managed by task sync (consolidated + dedicated notebooks)."""
        ids: set[str] = set()
        consolidated = self.db.get_state(TASKS_NOTEBOOK_STATE_KEY, "")
        if consolidated:
            ids.add(consolidated)
        cfg = self.get_config()
        for sl in cfg.synced_lists:
            if sl.notebook_doc_id:
                ids.add(sl.notebook_doc_id)
        return ids

    # ------------------------------------------------------------------
    # Routing Resolution (Handwritten -> External List)
    # ------------------------------------------------------------------

    def resolve_routing_target(self, doc_id: str) -> RoutingTarget | None:
        """Resolve which external list a task from doc_id should be delivered to.

        Priority:
        1. Exact document override
        2. Closest ancestor folder override (walking up parent_id chain)
        3. Global default_target
        """
        cfg = self.get_config()
        routing = cfg.handwritten_routing
        if not routing.enabled:
            return None

        if doc_id:
            # 1. Exact document match
            for ov in routing.overrides:
                if ov.target_type == "document" and ov.doc_id == doc_id:
                    return RoutingTarget(
                        provider=ov.provider,
                        external_list_id=ov.external_list_id,
                        external_list_name=ov.external_list_name,
                        options=ov.options,
                    )

            # 2. Walk ancestor folders
            folder_overrides = {ov.doc_id: ov for ov in routing.overrides if ov.target_type == "folder"}
            if folder_overrides:
                curr = doc_id
                visited: set[str] = set()
                while curr and curr not in visited:
                    visited.add(curr)
                    doc = self.db.get_document(curr)
                    if not doc:
                        break
                    parent_id = doc.get("parent_id", "")
                    if parent_id and parent_id in folder_overrides:
                        ov = folder_overrides[parent_id]
                        return RoutingTarget(
                            provider=ov.provider,
                            external_list_id=ov.external_list_id,
                            external_list_name=ov.external_list_name,
                            options=ov.options,
                        )
                    curr = parent_id

        return routing.default_target

    # ------------------------------------------------------------------
    # Outbound: Handwritten / Local Tasks -> External Provider
    # ------------------------------------------------------------------

    async def push_task_to_external(
        self,
        task: dict[str, Any],
        target_override: RoutingTarget | None = None,
    ) -> bool:
        """Deliver a single local task to its routed external list."""
        async with self._create_lock:
            latest = self.db.get_task(task["id"])
            if not self.db.task_engine_enabled or not latest or (latest["status"] != "open" and not latest.get("create_attempt_at")):
                return False
            return await self._create_external_task(latest, target_override)

    async def _create_external_task(self, task: dict[str, Any], target_override: RoutingTarget | None) -> bool:
        if task.get("external_id"):
            return False  # Already linked externally
        if task.get("doc_id") and self.task_extractor and self.task_extractor.is_tasks_notebook(task["doc_id"]):
            return False

        target = (RoutingTarget.model_validate_json(task["create_target"]) if task.get("create_target")
                  else target_override or self.resolve_routing_target(task.get("doc_id") or ""))
        if not target or not target.external_list_id:
            return False

        if not task.get("create_target"):
            with self.db.connect() as conn:
                conn.execute("UPDATE tasks SET create_target=? WHERE id=?", (target.model_dump_json(), task["id"]))
        client = self.get_provider(target.provider, require_enabled=True)
        if client is None:
            return False

        title = (task.get("clean_text") or task.get("raw_text") or "").strip()
        if not title:
            return False

        doc_name = task.get("doc_name") or ""
        if not doc_name and task.get("doc_id"):
            doc = self.db.get_document(task["doc_id"])
            doc_name = (doc or {}).get("visible_name", "")
        page_num = int(task.get("page_idx") or 0) + 1
        notes = f"From reMarkable: {doc_name} (page {page_num})" if doc_name else "Captured from Un-remarkable"

        marker = f"Un-remarkable task {task['id']}"
        request_id = str(uuid.uuid5(uuid.NAMESPACE_URL, task["id"]))
        attempt_at = task.get("create_attempt_at")
        created = None
        if attempt_at:
            created = await client.find_created_task(target.external_list_id, marker, target.options)
            can_replay = target.provider == "todoist" and time.time() - attempt_at < 14 * 86400
            if not created and (not can_replay or task["status"] != "open"):
                raise RuntimeError("Previous create is unconfirmed. Waiting to recover its provider link.")
        if not created:
            with self.db.connect() as conn:
                conn.execute("UPDATE tasks SET create_target=?, create_attempt_at=COALESCE(create_attempt_at, ?) WHERE id=?",
                             (target.model_dump_json(), time.time(), task["id"]))
            try:
                created = await client.create_task(
                    list_id=target.external_list_id, title=title, notes=f"{marker}\n{notes}",
                    options={**target.options, "request_id": request_id},
                )
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.HTTPStatusError) as exc:
                if not isinstance(exc, httpx.HTTPStatusError) or 400 <= exc.response.status_code < 500:
                    with self.db.connect() as conn:
                        conn.execute("UPDATE tasks SET create_attempt_at=NULL WHERE id=?", (task["id"],))
                raise
        list_name = target.external_list_name or self._lookup_list_name(target.provider, target.external_list_id)
        self.db.set_task_external_link(
            task["id"],
            external_provider=target.provider,
            external_list_id=target.external_list_id,
            external_list_name=list_name,
            external_id=created.external_id,
            created_title=title,
        )
        logger.info(
            "Delivered task %s ('%s') to %s list '%s' (remote id=%s)",
            task["id"],
            title[:40],
            target.provider,
            list_name or target.external_list_id,
            created.external_id,
        )
        return True

    async def push_pending_handwritten_tasks(self) -> dict[str, Any]:
        """Deliver all un-pushed local reMarkable tasks to their configured external list."""
        cfg = self.get_config()
        routing = cfg.handwritten_routing

        pushed = 0
        errors: list[str] = []
        candidates = self.db.list_unpushed_local_tasks()
        for task in candidates:
            is_captured = not task.get("doc_id")
            if not task.get("create_target") and (not routing.enabled or (is_captured and not routing.push_captured)):
                continue
            if not task.get("create_target") and not is_captured and task.get("marker_type") != "star" and not routing.push_typed:
                continue
            try:
                if await self.push_task_to_external(task):
                    pushed += 1
            except Exception as e:
                logger.warning("Failed pushing task %s to external provider: %s", task.get("id"), e)
                errors.append(f"{task.get('clean_text', '')[:30]}: {e}")
        return {"pushed": pushed, "errors": errors}

    async def propagate_task_status(self, task_id: str, status: str) -> bool:
        """Push a local completion or reopen to the task's linked external provider."""
        task = self.db.get_task(task_id)
        if not task:
            return False
        provider_kind = task.get("external_provider") or ""
        external_id = task.get("external_id") or ""
        list_id = task.get("external_list_id") or ""
        if not provider_kind or not external_id:
            return False

        client = self.get_provider(provider_kind, require_enabled=False)  # type: ignore[arg-type]
        if client is None:
            return False

        options = self._lookup_list_options(provider_kind, list_id)
        completed = status == "completed"
        try:
            await client.set_task_completed(list_id, external_id, completed=completed, options=options)
            self.db.clear_task_pending_action(task_id)
            logger.info(
                "Propagated status '%s' for task %s to %s (%s)",
                status,
                task_id,
                provider_kind,
                external_id,
            )
            return True
        except Exception as e:
            logger.warning("Failed propagating status '%s' for task %s to %s: %s", status, task_id, provider_kind, e)
            return False

    async def propagate_task_update(self, task_id: str) -> bool:
        """Push a local title edit to the task's linked external provider."""
        task = self.db.get_task(task_id)
        if not task or task.get("status") == "deleted":
            return False
        provider_kind = task.get("external_provider") or ""
        external_id = task.get("external_id") or ""
        list_id = task.get("external_list_id") or ""
        title = (task.get("clean_text") or "").strip()
        if not provider_kind or not external_id or not title:
            return False

        client = self.get_provider(provider_kind, require_enabled=False)  # type: ignore[arg-type]
        if client is None:
            return False

        options = self._lookup_list_options(provider_kind, list_id)
        try:
            await client.update_task(list_id, external_id, title=title, options=options)
            self.db.clear_task_pending_action(task_id)
            logger.info("Propagated title edit for task %s to %s (%s)", task_id, provider_kind, external_id)
            return True
        except Exception as e:
            logger.warning("Failed propagating title edit for task %s to %s: %s", task_id, provider_kind, e)
            return False

    async def propagate_task_delete(self, task_id: str) -> bool:
        """Push a local delete to the task's linked external provider."""
        task = self.db.get_task(task_id)
        if not task:
            return False
        provider_kind = task.get("external_provider") or ""
        external_id = task.get("external_id") or ""
        list_id = task.get("external_list_id") or ""
        if not provider_kind or not external_id:
            return False

        client = self.get_provider(provider_kind, require_enabled=False)  # type: ignore[arg-type]
        if client is None:
            return False

        options = self._lookup_list_options(provider_kind, list_id)
        try:
            await client.delete_task(list_id, external_id, options=options)
            self.db.clear_task_pending_action(task_id)
            logger.info("Propagated delete for task %s to %s (%s)", task_id, provider_kind, external_id)
            return True
        except Exception as e:
            logger.warning("Failed propagating delete for task %s to %s: %s", task_id, provider_kind, e)
            return False

    async def flush_pending_external_actions(self) -> dict[str, int]:
        """Retry any local status/update/delete changes that haven't yet synced to their external provider."""
        flushed = 0
        failed = 0
        for task in self.db.list_tasks_with_pending_actions():
            action = task.get("pending_external_action") or ""
            tid = task["id"]
            ok = False
            if action == "delete" or task.get("status") == "deleted":
                ok = await self.propagate_task_delete(tid)
            elif action == "update":
                ok = await self.propagate_task_update(tid)
            elif action == "status":
                ok = await self.propagate_task_status(tid, task.get("status", "open"))
            if ok:
                flushed += 1
            else:
                failed += 1
        return {"flushed": flushed, "failed": failed}

    # ------------------------------------------------------------------
    # Inbound: External Provider Lists -> Local SQLite
    # ------------------------------------------------------------------

    async def pull_list(self, list_cfg: SyncedTaskListConfig) -> dict[str, Any]:
        """Pull remote tasks from one configured external list and reconcile with SQLite."""
        async with self._create_lock:
            return await self._pull_list(list_cfg)

    async def _pull_list(self, list_cfg: SyncedTaskListConfig) -> dict[str, Any]:
        client = self.get_provider(list_cfg.provider, require_enabled=True)
        if client is None:
            return {"list_id": list_cfg.id, "skipped": True, "reason": "provider not enabled or connected"}

        if list_cfg.provider == "notion":
            # Notion omits page children (including our capture ID) from list responses.
            # Recover pending creates from their page contents before importing that list.
            for task in self.db.list_unpushed_local_tasks():
                if task.get("create_attempt_at") and task.get("create_target"):
                    pending = RoutingTarget.model_validate_json(task["create_target"])
                    if (pending.provider, pending.external_list_id) == (list_cfg.provider, list_cfg.external_list_id):
                        return {"list_id": list_cfg.id, "skipped": True, "reason": "awaiting create confirmation"}
        remote_tasks = await client.list_tasks(list_cfg.external_list_id, options=list_cfg.options or None)
        now = time.time()
        seen_external_ids: set[str] = set()
        added = 0
        updated = 0
        completed_remotely = 0

        for rt in remote_tasks:
            seen_external_ids.add(rt.external_id)
            existing = self.db.find_task_by_external(list_cfg.provider, list_cfg.external_list_id, rt.external_id)
            if not existing and rt.notes.startswith("Un-remarkable task "):
                tid = rt.notes.splitlines()[0].removeprefix("Un-remarkable task ")
                local = self.db.get_task(tid)
                if local and local.get("create_target") and not local["external_id"]:
                    target = RoutingTarget.model_validate_json(local["create_target"])
                    if (target.provider, target.external_list_id) == (list_cfg.provider, list_cfg.external_list_id):
                        self.db.set_task_external_link(tid, external_provider=target.provider,
                                                       external_list_id=target.external_list_id,
                                                       external_list_name=list_cfg.external_list_name,
                                                       external_id=rt.external_id, created_title=rt.title)
                        existing = self.db.get_task(tid)
            remote_status = "completed" if rt.completed else "open"

            if existing:
                # Never re-import a soft-deleted tombstone or clobber an unsynced local edit/check-off.
                if existing.get("status") == "deleted":
                    if existing.get("pending_external_action") == "delete":
                        await self.propagate_task_delete(existing["id"])
                    continue
                if existing.get("pending_external_action"):
                    continue

                changed = False
                if existing["clean_text"] != rt.title:
                    self.db.update_task_text(existing["id"], rt.title, mark_pending=False)
                    changed = True
                if existing["status"] != remote_status:
                    self.db.set_task_status(existing["id"], remote_status, mark_pending=False)
                    changed = True
                    if remote_status == "completed":
                        completed_remotely += 1
                if existing.get("external_list_name") != list_cfg.external_list_name:
                    self.db.set_task_external_link(
                        existing["id"],
                        external_provider=list_cfg.provider,
                        external_list_id=list_cfg.external_list_id,
                        external_list_name=list_cfg.external_list_name,
                        external_id=rt.external_id,
                    )
                else:
                    self.db.touch_task_external_synced(existing["id"])
                if changed:
                    updated += 1
            else:
                if rt.completed:
                    continue  # Don't import ancient already-completed tasks we've never seen
                fp = hashlib.sha256(
                    f"ext:{list_cfg.provider}:{list_cfg.external_list_id}:{rt.external_id}".encode()
                ).hexdigest()
                self.db.upsert_task({
                    "id": f"task_{uuid.uuid4().hex[:12]}",
                    "doc_id": "",
                    "page_idx": 0,
                    "raw_text": rt.title,
                    "clean_text": rt.title,
                    "status": "open",
                    "marker_type": "external",
                    "fingerprint": fp,
                    "created_at": now,
                    "completed_at": None,
                    "external_provider": list_cfg.provider,
                    "external_list_id": list_cfg.external_list_id,
                    "external_list_name": list_cfg.external_list_name,
                    "external_id": rt.external_id,
                    "external_synced_at": now,
                    "sync_source": "external",
                })
                added += 1

        # Any locally-open task linked to this list that disappeared remotely was completed or removed
        local_linked = self.db.list_tasks_for_external_list(list_cfg.provider, list_cfg.external_list_id, status="open")
        for lt in local_linked:
            if lt.get("external_id") and lt["external_id"] not in seen_external_ids:
                if lt.get("pending_external_action"):
                    continue
                status = await client.missing_task_status(lt["external_id"])
                if status == "deleted":
                    self.db.delete_task(lt["id"], mark_pending=False)
                elif status == "completed":
                    self.db.set_task_status(lt["id"], status, mark_pending=False)
                    completed_remotely += 1

        return {
            "list_id": list_cfg.id,
            "name": list_cfg.external_list_name,
            "provider": list_cfg.provider,
            "remote_count": len(remote_tasks),
            "added": added,
            "updated": updated,
            "completed_remotely": completed_remotely,
        }

    # ------------------------------------------------------------------
    # Tablet Notebook Maintenance (via reMarkable sync15 API)
    # ------------------------------------------------------------------

    async def ensure_folder(self, folder_name: str) -> str:
        """Find or create a folder on local DB and reMarkable Cloud."""
        clean = folder_name.strip()
        if not clean:
            return ""
        folders = self.db.list_documents(file_type="collection", include_deleted=False)
        for f in folders:
            if f.get("parent_id") != "trash" and f.get("visible_name", "").lower() == clean.lower():
                return f["id"]

        folder = self.editor.create_folder(name=clean, parent_id="")
        folder_id = folder["id"]
        with contextlib.suppress(Exception):
            await self.sync_engine.create_remote_folder(folder_id, clean, parent_id="")
        return folder_id

    def _resolve_list_folder_name(self, cfg: TaskSyncConfig, sl: SyncedTaskListConfig) -> str:
        """Resolve the tablet folder for a dedicated synced list notebook.

        The provider-level folder toggle wins when enabled; otherwise falls back to any explicit per-list folder.
        """
        prov_cfg = getattr(cfg.providers, sl.provider, None)
        if prov_cfg is not None and getattr(prov_cfg, "use_folder", False):
            return (getattr(prov_cfg, "folder_name", "") or PROVIDER_LABELS.get(sl.provider, sl.provider)).strip()
        return sl.folder_name.strip()

    async def capture_task(self, text: str, notebook_title: str, stable_id: str | None = None,
                           target: RoutingTarget | None = None) -> dict[str, Any]:
        result = self.editor.append_task_to_tasks_notebook(text, notebook_title, stable_id, print_notebook=False)
        row = self.db.get_task(result["task_id"])
        pushed = False
        if row and (target or self.get_config().handwritten_routing.push_captured):
            pushed = await self.push_task_to_external(row, target)
        notebooks = await self.rebuild_task_notebooks(title=notebook_title)
        doc_id = self.db.get_state(TASKS_NOTEBOOK_STATE_KEY, "") if tasks_notebook_sync_enabled(self.db) else ""
        result.update(id=doc_id, notebook_sync=bool(doc_id), external_pushed=int(pushed))
        for notebook in notebooks.get("updated_notebooks", []):
            if notebook["id"] == doc_id:
                result.update(task_count=notebook["task_count"], page_count=notebook["page_count"])
        return result

    async def rebuild_task_notebooks(self, force: bool = False, title: str | None = None) -> dict[str, Any]:
        async with self._notebook_lock:
            return await self._rebuild_task_notebooks(force, title)

    async def _publish_print(self, doc_id: str, signature: str) -> None:
        key = f"task_published_sig:{doc_id}"
        if self.db.get_state(key, "") != signature and await self.sync_engine.push_local_notebook(doc_id):
            self.db.set_state(key, signature)

    async def _rebuild_task_notebooks(self, force: bool, requested_title: str | None) -> dict[str, Any]:
        if not self.db.task_engine_enabled:
            return {"skipped": True, "updated_notebooks": []}
        cfg = self.get_config()
        updated_notebooks: list[dict[str, Any]] = []

        # 1. Dedicated notebooks per external list (always maintained when explicitly enabled by the user)
        for sl in cfg.synced_lists:
            if not sl.enabled or sl.target_mode != "dedicated":
                continue
            title = (sl.notebook_title or sl.external_list_name or "Tasks").strip()
            folder_name = self._resolve_list_folder_name(cfg, sl)
            parent_id = await self.ensure_folder(folder_name) if folder_name else ""
            tasks = select_tasks_for_notebook(
                self.db.list_tasks_for_external_list(sl.provider, sl.external_list_id)
            )
            printed_ids: list[list[str]] = []
            pages = layout_task_pages(title, tasks, default_group=sl.external_list_name or title, printed_ids=printed_ids)
            content_sig = hashlib.sha256(
                json.dumps({"title": title, "parent_id": parent_id, "pages": pages, "task_ids": printed_ids}).encode("utf-8")
            ).hexdigest()

            doc_id = sl.notebook_doc_id
            existing_doc = self.db.get_document(doc_id) if doc_id else None
            if not existing_doc or existing_doc.get("deleted"):
                # Adopt existing notebook with matching title & parent if present
                match = next(
                    (
                        d
                        for d in self.db.list_documents(include_deleted=False)
                        if d.get("visible_name") == title
                        and d.get("file_type") == "notebook"
                        and (d.get("parent_id") or "") == parent_id
                    ),
                    None,
                )
                doc_id = match["id"] if match else str(uuid.uuid4())
                if sl.notebook_doc_id != doc_id:
                    sl.notebook_doc_id = doc_id
                    # Persist notebook_doc_id BEFORE create_notebook so TaskExtractor skips our generated lines.
                    self.save_config(cfg)

            hash_key = f"task_notebook_sig:{doc_id}"
            if not force and self.db.get_state(hash_key, "") == content_sig and self.editor.task_page_layout_current(existing_doc) and any(
                t["tag"] == GENERATED_TASK_TAG for t in existing_doc["tags"]
            ):
                await self._publish_print(doc_id, content_sig)
                continue

            with self.db.connect() as conn:
                conn.execute("DELETE FROM search_index WHERE doc_id = ? AND source != 'title'", (doc_id,))
            res = self.editor.create_notebook(title=title, parent_id=parent_id, pages_content=pages, doc_id=doc_id, printed_ids=printed_ids)
            self.db.set_state(hash_key, content_sig)
            self.db.set_state(f"task_published_sig:{doc_id}", "")
            await self._publish_print(doc_id, content_sig)
            updated_notebooks.append({"id": doc_id, "title": title, "task_count": len(tasks), "page_count": res["page_count"]})

        # 2. Consolidated "Tasks" notebook (gated by Keep Tasks notebook on tablet switch for Mac app coexistence)
        if not tasks_notebook_sync_enabled(self.db):
            return {
                "skipped": False,
                "consolidated_skipped": True,
                "notebook_sync": False,
                "updated_notebooks": updated_notebooks,
            }

        known_id = self.db.get_state(TASKS_NOTEBOOK_STATE_KEY, "")
        consolidated_title = requested_title or ((self.db.get_document(known_id) or {}).get("visible_name") if known_id else None) or "Tasks"
        all_visible = self.db.list_tasks()
        consolidated_tasks = select_tasks_for_notebook(
            [
                t
                for t in all_visible
                if (not known_id or t.get("doc_id") != known_id) and (t["status"] == "open" or not t.get("external_id"))
            ]
        )

        # Only rebuild consolidated notebook if it already exists, or there are tasks for it, or forced
        should_maintain_consolidated = bool(known_id or consolidated_tasks or force)
        if should_maintain_consolidated:
            printed_ids = []
            pages = layout_task_pages(consolidated_title, consolidated_tasks, printed_ids=printed_ids)
            content_sig = hashlib.sha256(
                json.dumps({"title": consolidated_title, "pages": pages, "task_ids": printed_ids}).encode("utf-8")
            ).hexdigest()
            hash_key = f"task_notebook_sig:{known_id or 'consolidated'}"
            doc = self.db.get_document(known_id)
            tagged = any(t["tag"] == GENERATED_TASK_TAG for t in (doc or {}).get("tags", []))
            if force or not tagged or self.db.get_state(hash_key, "") != content_sig or not self.editor.task_page_layout_current(doc):
                res = self.editor.sync_tasks_to_notebook(
                    consolidated_title,
                )
                self.db.set_state(f"task_notebook_sig:{res['id']}", content_sig)
                known_id = res["id"]
                self.db.set_state(f"task_published_sig:{known_id}", "")
                updated_notebooks.append({
                    "id": res["id"],
                    "title": consolidated_title,
                    "task_count": res["task_count"],
                    "completed_count": res["completed_count"],
                    "page_count": res["page_count"],
                })

            await self._publish_print(known_id, content_sig)

        return {"skipped": False, "consolidated_skipped": False, "updated_notebooks": updated_notebooks}

    # ------------------------------------------------------------------
    # Two-Way Tablet Changes (Typed + Handwritten) on Synced Task Notebooks
    # ------------------------------------------------------------------

    async def _create_task_from_generated_notebook(
        self,
        clean_text: str,
        list_cfg: SyncedTaskListConfig | None,
    ) -> str | None:
        """Create a brand-new task added directly inside a generated task notebook and sync it externally."""
        text = clean_text.strip().rstrip(".")
        if not text:
            return None
        scope = f"{list_cfg.provider}:{list_cfg.external_list_id}" if list_cfg else "consolidated"
        fp = hashlib.sha256(f"tablet-added:{scope}:{normalize_task_text(text)}".encode()).hexdigest()
        now = time.time()
        new_id = f"task_{uuid.uuid4().hex[:12]}"
        tid = self.db.upsert_task({
            "id": new_id,
            "doc_id": "",
            "page_idx": 0,
            "raw_text": text,
            "clean_text": text,
            "status": "open",
            "marker_type": "star",
            "fingerprint": fp,
            "created_at": now,
            "sync_source": "remarkable",
        })
        created = self.db.get_task(tid)
        if not created or created["status"] != "open":
            return None

        if list_cfg is not None:
            target = RoutingTarget(
                provider=list_cfg.provider,
                external_list_id=list_cfg.external_list_id,
                external_list_name=list_cfg.external_list_name,
                options=list_cfg.options,
            )
            with contextlib.suppress(Exception):
                await self.push_task_to_external(created, target_override=target)
        else:
            with contextlib.suppress(Exception):
                await self.push_task_to_external(created)
        return created["id"]

    async def handle_generated_notebook_strokes(self, doc_id: str, page_idxs: list[int]) -> list[str]:
        """Inspect changed pages of a synced task notebook for:
        - Typed [x] / [ ] flips or newly typed tasks (Type Folio — works without Vision OCR)
        - Hand-drawn cross-outs / checkmarks and newly handwritten tasks (via Vision OCR)

        Returns IDs of tasks marked completed.
        """
        doc = self.db.get_document(doc_id)
        if not self.db.task_engine_enabled or not doc or doc.get("deleted"):
            return []

        cfg = self.get_config()
        consolidated_id = self.db.get_state(TASKS_NOTEBOOK_STATE_KEY, "")
        list_cfg: SyncedTaskListConfig | None = None
        if doc_id == consolidated_id:
            if not tasks_notebook_sync_enabled(self.db):
                return []
            all_nb_tasks = self.db.list_tasks()
        else:
            list_cfg = next((sl for sl in cfg.synced_lists if sl.notebook_doc_id == doc_id), None)
            if not list_cfg or not list_cfg.enabled or list_cfg.target_mode != "dedicated":
                return []
            all_nb_tasks = self.db.list_tasks_for_external_list(list_cfg.provider, list_cfg.external_list_id)

        by_id = {t["id"]: t for t in all_nb_tasks}
        by_text: dict[str, list] = {}
        for task in all_nb_tasks:
            by_text.setdefault(normalize_task_text(task["clean_text"]), []).append(task)
        known_norms = set(by_text)

        file_map = {f["file_id"]: f["blob_hash"] for f in doc.get("files", [])}
        pages_by_idx = {p["page_idx"]: p for p in doc.get("pages", []) if not p.get("deleted")}
        completed_ids: list[str] = []
        changed_any = False

        for p_idx in page_idxs:
            page = pages_by_idx.get(p_idx)
            if not page:
                continue
            blob_hash = file_map.get(f"{doc_id}/{page['page_id']}.rm")
            if not blob_hash or not self.editor.blob_store.has(blob_hash):
                continue
            scan_key = f"task_mirror_scan:{doc_id}:{page['page_id']}"
            version = f"{blob_hash}:{bool(self.task_extractor and self.task_extractor.vision_provider)}"
            if self.db.get_state(scan_key, "") == version:
                continue
            snapshot = json.loads(self.db.get_state(f"task_print:{doc_id}:{page['page_id']}", "{}"))
            printed_lines = snapshot.get("lines", [])
            ids = iter(snapshot.get("ids", []))
            printed_boxes = {}
            printed_by_text: dict[str, list] = {}
            heading = ""
            for line in printed_lines[2:]:
                if line.startswith(("[x] ", "[ ] ")):
                    norm = normalize_task_text(line[3:])
                    entry = (next(ids, None), line.startswith("[x]"))
                    printed_boxes.setdefault((heading, norm), []).append(entry)
                    printed_by_text.setdefault(norm, []).append(entry)
                elif line:
                    heading = line
            rm_bytes = self.editor.blob_store.get(blob_hash)
            typed = extract_page_typed_text(rm_bytes, include_markers=True)
            heading = ""
            headings = {line for line in printed_lines if not line.startswith(("[x] ", "[ ] "))}
            for raw_line in typed.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if line in headings or line.startswith(("#", "**", "__")):
                    heading = line
                    continue
                box = re.match(r"^(?:-\s*)?\[([xX ]?)\]\s+(.+)$", line)
                star = re.match(r"^(?:-\s*)?\*(?!\*)\s*(.+)$", line)
                if not box and not star and not snapshot:
                    continue  # Without a print baseline we cannot distinguish headings from new plain lines.
                text = box[2] if box else (star[1] if star else line)
                norm = normalize_task_text(text)
                if not norm:
                    continue
                printed = printed_boxes.get((heading, norm)) or printed_by_text.get(norm, [])
                if box and printed:
                    if len(printed) != 1:
                        continue
                    tid, was_done = printed[0]
                    task = by_id.get(tid)
                    done = box[1].lower() == "x"
                    if not task or was_done == done or (task["status"] == "completed") == done:
                        continue
                    status = "completed" if done else "open"
                    if self.db.set_task_status(tid, status):
                        task["status"] = status
                        if done:
                            completed_ids.append(tid)
                        changed_any = True
                        await self.propagate_task_status(tid, status)
                elif box and box[1].lower() == "x":
                    # A legacy notebook can supply a positive tick for a uniquely matching task.
                    matches = by_text.get(norm, [])
                    if len(matches) == 1 and matches[0]["status"] == "open":
                        tid = matches[0]["id"]
                        self.db.set_task_status(tid, "completed")
                        matches[0]["status"] = "completed"
                        completed_ids.append(tid)
                        changed_any = True
                        await self.propagate_task_status(tid, "completed")
                elif (
                    norm not in known_norms
                    and not printed
                    and await self._create_task_from_generated_notebook(text, list_cfg)
                ):
                    known_norms.add(norm)
                    changed_any = True

            if has_handwriting_strokes(rm_bytes) and self.task_extractor and self.task_extractor.vision_provider:
                page_ids = set(snapshot.get("ids", [])) if snapshot else set(by_id)
                candidates = [t for t in all_nb_tasks if t["id"] in page_ids and t["status"] == "open"]
                try:
                    analysis = await self.task_extractor.analyze_generated_notebook_page(doc_id, p_idx, candidates)
                except Exception:
                    logger.debug("Leaving generated page %s unscanned for OCR retry", page["page_id"])
                    continue
                for tid in analysis["completed"]:
                    if self.db.set_task_status(tid, "completed"):
                        completed_ids.append(tid)
                        changed_any = True
                        await self.propagate_task_status(tid, "completed")
                for text in analysis["added"]:
                    norm = normalize_task_text(text)
                    if norm and norm not in known_norms and norm not in printed_by_text and (
                        await self._create_task_from_generated_notebook(text, list_cfg)
                    ):
                        known_norms.add(norm)
                        changed_any = True

            self.db.set_state(scan_key, version)

        if changed_any:
            await self.rebuild_task_notebooks(force=False)
        return completed_ids

    # ------------------------------------------------------------------
    # Full Sync Cycle & Scheduler Hook
    # ------------------------------------------------------------------

    async def sync_all(self, force_notebooks: bool = False) -> dict[str, Any]:
        """Run a full two-way sync: push pending handwritten tasks, pull external lists, rebuild notebooks."""
        if self._is_demo_mode():
            return {"status": "demo", "pushed": 0, "pulled": [], "errors": []}
        if not self.db.task_engine_enabled:
            return {"status": "disabled"}
        if self._sync_lock.locked():
            return {"status": "in_progress"}

        async with self._sync_lock:
            cfg = self.get_config()
            if not cfg.enabled and not force_notebooks:
                return {"status": "disabled"}

            errors: list[str] = []

            # 0. Flush any pending local status/update/delete changes BEFORE pulling remote state
            flush_res = await self.flush_pending_external_actions()

            # 1. Push pending handwritten/typed/captured tasks out to external apps
            push_res = await self.push_pending_handwritten_tasks()
            errors.extend(push_res.get("errors", []))

            # 2. Pull enabled external lists in
            pull_results: list[dict[str, Any]] = []
            for sl in cfg.synced_lists:
                if not sl.enabled:
                    continue
                try:
                    res = await self.pull_list(sl)
                    pull_results.append(res)
                except Exception as e:
                    logger.warning("Failed pulling %s list '%s': %s", sl.provider, sl.external_list_name, e)
                    err_text = f"{PROVIDER_LABELS.get(sl.provider, sl.provider)} ({sl.external_list_name}): {e}"
                    errors.append(err_text)
                    pull_results.append({"list_id": sl.id, "name": sl.external_list_name, "error": str(e)})

            # 3. Rebuild any changed tablet notebooks
            nb_res = await self.rebuild_task_notebooks(force=force_notebooks)

            # 4. Record sync timestamp & status
            latest_cfg = self.get_config()
            latest_cfg.last_sync_at = time.time()
            latest_cfg.last_error = "; ".join(errors[:3]) if errors else ""
            self.save_config(latest_cfg)

            return {
                "status": "ok" if not errors else "partial",
                "flushed": flush_res.get("flushed", 0),
                "pushed": push_res.get("pushed", 0),
                "pulled": pull_results,
                "notebooks": nb_res,
                "errors": errors,
                "synced_at": latest_cfg.last_sync_at,
            }

    async def check_scheduled_sync(self) -> None:
        """Called periodically by SyncEngine's background loop."""
        if self._is_demo_mode() or not self.db.task_engine_enabled:
            return
        try:
            cfg = self.get_config()
            interval_s = max(60, cfg.sync_interval_minutes * 60)
            last_scan_raw = self.db.get_state("task_last_library_scan", "")
            if not last_scan_raw:
                # Fresh install: start the timer now instead of immediately OCRing every old notebook.
                self.db.set_state("task_last_library_scan", str(time.time()))
                return
            last_scan = float(last_scan_raw)
            if time.time() - last_scan < interval_s:
                return
            with task_role_lock(self.db):
                if not self.db.task_engine_enabled:
                    return
                if self.task_extractor:
                    generated = self.get_generated_notebook_ids()
                    for doc in self.db.list_documents():
                        if doc["id"] in generated:
                            doc_row = self.db.get_document(doc["id"])
                            if doc_row:
                                await self.handle_generated_notebook_strokes(
                                    doc["id"], [p["page_idx"] for p in doc_row.get("pages", [])]
                                )
                        elif doc["type"] != "CollectionType":
                            await self.task_extractor.scan_document_for_tasks(doc["id"])
                if cfg.enabled:
                    await self.sync_all()
                else:
                    await self.rebuild_task_notebooks()
                self.db.set_state("task_last_library_scan", str(time.time()))
        except Exception as e:
            logger.error("Error in scheduled external task sync: %s", e)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _lookup_list_name(self, provider: str, list_id: str) -> str:
        cfg = self.get_config()
        for sl in cfg.synced_lists:
            if sl.provider == provider and sl.external_list_id == list_id:
                return sl.external_list_name
        return ""

    def _lookup_list_options(self, provider: str, list_id: str) -> dict[str, Any] | None:
        cfg = self.get_config()
        for sl in cfg.synced_lists:
            if sl.provider == provider and sl.external_list_id == list_id:
                return sl.options or None
        routing = cfg.handwritten_routing
        if routing.default_target and routing.default_target.provider == provider and routing.default_target.external_list_id == list_id:
            return routing.default_target.options or None
        for ov in routing.overrides:
            if ov.provider == provider and ov.external_list_id == list_id:
                return ov.options or None
        return None

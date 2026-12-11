"""Pydantic models for external task providers, synced lists, and handwritten task routing."""

from __future__ import annotations

import uuid
from typing import Any, Literal

from pydantic import BaseModel, Field

ProviderKind = Literal["google_tasks", "todoist", "notion"]
TargetMode = Literal["dedicated", "consolidated"]

PROVIDER_LABELS: dict[str, str] = {
    "google_tasks": "Google Tasks",
    "todoist": "Todoist",
    "notion": "Notion",
}


class ExternalTaskList(BaseModel):
    """A remote task list, Todoist project, or Notion data source."""

    provider: ProviderKind
    id: str
    name: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class ExternalTask(BaseModel):
    """Normalized task returned by an external provider."""

    provider: ProviderKind
    list_id: str
    external_id: str
    title: str
    completed: bool = False
    notes: str = ""
    due: str = ""
    updated_at: str = ""


class TodoistProviderConfig(BaseModel):
    enabled: bool = False
    api_token: str = ""
    use_folder: bool = False
    folder_name: str = "Todoist"


class NotionProviderConfig(BaseModel):
    enabled: bool = False
    api_token: str = ""
    use_folder: bool = False
    folder_name: str = "Notion"


class GoogleTasksProviderConfig(BaseModel):
    enabled: bool = False
    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""
    access_token: str = ""
    refresh_token: str = ""
    token_expires_at: float = 0.0
    account_email: str = ""
    use_folder: bool = False
    folder_name: str = "Google Tasks"


class ProvidersConfig(BaseModel):
    google_tasks: GoogleTasksProviderConfig = Field(default_factory=GoogleTasksProviderConfig)
    todoist: TodoistProviderConfig = Field(default_factory=TodoistProviderConfig)
    notion: NotionProviderConfig = Field(default_factory=NotionProviderConfig)


class SyncedTaskListConfig(BaseModel):
    """An external task list mirrored to the reMarkable tablet."""

    id: str = Field(default_factory=lambda: f"list_{uuid.uuid4().hex[:10]}")
    provider: ProviderKind
    external_list_id: str
    external_list_name: str
    enabled: bool = True
    target_mode: TargetMode = "consolidated"
    notebook_title: str = ""
    folder_name: str = ""
    notebook_doc_id: str = ""
    options: dict[str, Any] = Field(default_factory=dict)


class RoutingTarget(BaseModel):
    """A destination list inside an external task manager."""

    provider: ProviderKind
    external_list_id: str
    external_list_name: str = ""
    options: dict[str, Any] = Field(default_factory=dict)


class RoutingOverride(BaseModel):
    """Per-notebook or per-folder override for where handwritten tasks are delivered."""

    id: str = Field(default_factory=lambda: f"route_{uuid.uuid4().hex[:10]}")
    target_type: Literal["document", "folder"] = "document"
    doc_id: str
    doc_name: str = ""
    provider: ProviderKind
    external_list_id: str
    external_list_name: str = ""
    options: dict[str, Any] = Field(default_factory=dict)


class HandwrittenRoutingConfig(BaseModel):
    """Controls automatic delivery of handwritten/typed/captured tasks to external apps."""

    enabled: bool = False
    default_target: RoutingTarget | None = None
    overrides: list[RoutingOverride] = Field(default_factory=list)
    push_captured: bool = True
    push_typed: bool = True


class TaskSyncConfig(BaseModel):
    """Top-level persisted configuration for external two-way task synchronization."""

    enabled: bool = True
    sync_interval_minutes: int = 5
    providers: ProvidersConfig = Field(default_factory=ProvidersConfig)
    synced_lists: list[SyncedTaskListConfig] = Field(default_factory=list)
    handwritten_routing: HandwrittenRoutingConfig = Field(default_factory=HandwrittenRoutingConfig)
    last_sync_at: float = 0.0
    last_error: str = ""

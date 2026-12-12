"""Companion Ask and Meetings routes."""

from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, Response
from pydantic import BaseModel, Field

from rmcompanion.capabilities import CAPABILITIES
from rmcompanion.intelligence.ask import ask_notes
from rmcompanion.intelligence.meetings import Meeting, MeetingService
from rmcompanion.intelligence.provider import NoAIProviderError, get_vision_provider
from rmcompanion.tasks.sync_service import TaskSyncService


class Question(BaseModel):
    question: str = Field(pattern=r"\S")
    doc_ids: list[str] | None = None


def intelligence_router(tasks: TaskSyncService) -> APIRouter:
    router = APIRouter()
    db = tasks.db
    service = MeetingService(tasks)
    tasks.sync_engine.on_sync_complete = service.pick_up_pending
    for capability in ("meetings", "ask"):
        if capability not in CAPABILITIES:
            CAPABILITIES.append(capability)

    @router.post("/ask")
    async def ask(payload: Question) -> dict[str, Any]:
        try:
            return await ask_notes(db, payload.question, payload.doc_ids)
        except NoAIProviderError as exc:
            raise HTTPException(503, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(502, "The AI provider could not answer. Check your settings.") from exc

    @router.get("/meetings")
    def list_meetings() -> list[dict[str, Any]]:
        return [{k: v for k, v in row.items() if v is not None and k != "ended_at"} for row in db.list_meetings()]

    @router.get("/meetings/{meeting_id}")
    def get_meeting(meeting_id: str) -> dict[str, Any]:
        meeting = db.get_meeting(meeting_id)
        if not meeting:
            raise HTTPException(404, "Meeting not found")
        return meeting

    @router.post("/meetings", status_code=202)
    async def create_meeting(payload: Meeting, background: BackgroundTasks, response: Response) -> dict[str, Any]:
        provider = get_vision_provider(db, db.settings)
        if not provider and not db.get_meeting(payload.id):
            raise HTTPException(503, "No AI provider configured. Set up Gemini, OpenAI or Ollama in Settings.")
        if not db.claim_meeting(payload.model_dump(mode="json")):
            response.status_code = 200
            return get_meeting(payload.id)
        background.add_task(service.process, payload, provider)
        return {"id": payload.id, "status": "processing"}

    return router

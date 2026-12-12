"""REST API router for handwriting-to-text conversion."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from rmcompanion.capabilities import CAPABILITIES
from rmcompanion.intelligence.handwriting import (
    HandwritingAuthError,
    HandwritingConverter,
    HandwritingError,
    HandwritingNetworkError,
    HandwritingServiceError,
    HandwritingUnavailableError,
)

if "handwriting" not in CAPABILITIES:
    CAPABILITIES.append("handwriting")


class HandwritingRequest(BaseModel):
    language: str | None = None


def get_handwriting_router(handwriting_converter: HandwritingConverter) -> APIRouter:
    """Create the FastAPI router exposing the handwriting conversion endpoint."""
    r = APIRouter(prefix="/api")

    @r.post("/documents/{doc_id}/pages/{page_idx}/handwriting")
    async def convert_page_handwriting(
        doc_id: str,
        page_idx: int,
        payload: HandwritingRequest | None = None,
        all: bool = Query(default=False),
    ) -> dict[str, Any]:
        """Convert handwriting on one page (or all pages when `?all=1`) to text."""
        language = payload.language.strip() if (payload and payload.language) else None
        try:
            pages, engine = await handwriting_converter.convert_document(
                doc_id, None if all else page_idx, language=language,
            )
            if all:
                return {"pages": pages}
            return {"text": pages[0]["text"], "engine": engine}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (FileNotFoundError, IndexError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (HandwritingAuthError, HandwritingUnavailableError, HandwritingNetworkError) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except HandwritingServiceError as exc:
            status = exc.status_code if exc.status_code in (400, 429) else 503
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        except HandwritingError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    return r

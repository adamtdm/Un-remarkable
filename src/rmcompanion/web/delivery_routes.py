"""Companion API v1 delivery and RSS feed routes."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from rmcompanion.delivery.manager import DeliveryManager
from rmcompanion.delivery.models import DeliverySettings
from rmcompanion.delivery.rss_directory import (
    CATEGORIES,
    POPULAR_FEEDS,
    PRESETS,
    discover_feed_url,
    search_popular_feeds,
    validate_feed,
    validate_public_http_url,
)

logger = logging.getLogger(__name__)


class FeedValidateRequest(BaseModel):
    url: str


def get_delivery_router(delivery_manager: DeliveryManager) -> APIRouter:
    """Create the FastAPI router for daily newspaper, puzzles, and RSS feed endpoints."""
    r = APIRouter(prefix="/api")

    @r.get("/delivery/settings")
    def get_delivery_settings() -> dict[str, Any]:
        """Get automated delivery preferences for news and puzzles."""
        return delivery_manager.get_settings().model_dump()

    @r.post("/delivery/settings")
    def update_delivery_settings(payload: DeliverySettings) -> dict[str, Any]:
        """Update automated delivery preferences for news and puzzles."""
        delivery_manager.update_settings(payload)
        return {"status": "ok", "settings": payload.model_dump()}

    @r.post("/delivery/newspaper/trigger")
    async def trigger_newspaper_delivery(force: bool = True) -> dict[str, Any]:
        """Trigger on-demand generation and delivery of today's morning newspaper."""
        try:
            res = await delivery_manager.deliver_newspaper(force=force)
            return res
        except Exception as e:
            logger.error("Failed delivering newspaper: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.post("/delivery/puzzles/trigger")
    async def trigger_puzzles_delivery(force: bool = True) -> dict[str, Any]:
        """Trigger on-demand fetch and delivery of today's crosswords and sudoku."""
        try:
            res = await delivery_manager.deliver_puzzles(force=force)
            return res
        except Exception as e:
            logger.error("Failed delivering puzzles: %s", e)
            raise HTTPException(status_code=500, detail=str(e))

    @r.get("/delivery/rss/catalog")
    def get_rss_catalog(
        query: str = Query("", description="Keyword search query"),
        category: str = Query("All", description="Category filter"),
    ) -> dict[str, Any]:
        """Get curated list of popular RSS feeds and preset packages."""
        feeds = search_popular_feeds(query=query, category=category)
        return {
            "ok": True,
            "categories": CATEGORIES,
            "presets": PRESETS,
            "feeds": feeds,
            "total_curated": len(POPULAR_FEEDS),
        }

    @r.post("/delivery/rss/discover")
    async def discover_rss_feeds(payload: FeedValidateRequest) -> dict[str, Any]:
        """Auto-discover RSS/Atom feeds from a given website URL or domain."""
        try:
            await validate_public_http_url(payload.url)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        discovered = await discover_feed_url(payload.url)
        return {
            "ok": True,
            "query": payload.url,
            "count": len(discovered),
            "discovered": discovered,
        }

    @r.post("/delivery/rss/validate")
    async def validate_rss_feed(payload: FeedValidateRequest) -> dict[str, Any]:
        """Validate an RSS feed URL and preview its recent articles."""
        result = await validate_feed(payload.url)
        return {"ok": True, "result": result}

    return r

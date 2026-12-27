from __future__ import annotations

import asyncio
from contextlib import aclosing
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from src.models.now_playing import NowPlaying
from src.streaming.sources.plex import PlexError

router = APIRouter()


@router.get("/health")
async def health(request: Request):
    streamer = request.app.state.streamer
    return JSONResponse(
        {
            "status": "ok" if streamer.ready else "unavailable",
            "source": "plex",
            "error": streamer.diagnostics()["error"],
        },
        status_code=200 if streamer.ready else 503,
    )


@router.get("/api/now-playing", response_model=NowPlaying)
async def now_playing(request: Request):
    streamer = request.app.state.streamer
    current = await streamer.now_playing.get() or NowPlaying(
        title="Ожидание эфира",
        source="Plex",
        mime_type="audio/mpeg",
    )
    artwork_url = (
        f"/api/artwork/{current.album_id}"
        if current.album_id and current.album_id.isascii() and current.album_id.isdecimal()
        else None
    )
    return current.model_copy(
        update={
            "position_seconds": streamer.current_position_seconds(),
            "artwork_url": artwork_url,
        }
    )


@router.get("/api/artwork/{album_id}")
async def artwork(request: Request, album_id: str):
    streamer = request.app.state.streamer
    source = streamer.source
    current = await streamer.now_playing.get()
    # Only on-air albums (and recently cached covers), never arbitrary Plex items.
    if not (current and current.album_id == album_id) and not source.cached_artwork(album_id):
        raise HTTPException(404, "Обложка недоступна")
    try:
        data, mime = await source.artwork(album_id)
    except PlexError:
        raise HTTPException(404, "Обложка недоступна") from None
    return Response(
        data,
        media_type=mime,
        headers={
            "Cache-Control": "public, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/api/queue")
async def queue(request: Request, count: int = Query(default=5, ge=0, le=50)):
    return await request.app.state.streamer.queue_preview(count)


@router.get("/api/master")
async def master(request: Request, queue_count: int = Query(default=5, ge=0, le=50)):
    streamer = request.app.state.streamer
    return {
        "now_playing": (await now_playing(request)).model_dump(),
        "queue": await streamer.queue_preview(queue_count),
        "stats": streamer.diagnostics(),
    }


@router.get("/api/stats")
async def stats(request: Request):
    # Technical stream counters; visitor statistics are at /api/analytics.
    return request.app.state.streamer.diagnostics()


@router.get("/api/schedule")
async def schedule(request: Request, timezone: str | None = Query(default=None, max_length=100)):
    if timezone is not None:
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise HTTPException(422, "Неизвестный часовой пояс") from None
    streamer = request.app.state.streamer
    return await streamer.program.schedule(streamer.now(), timezone=timezone)


@router.get("/stream")
async def stream(request: Request, play: str | None = Query(None, pattern="^[0-9a-f]{32}$")):
    streamer = request.app.state.streamer
    if not streamer.ready:
        raise HTTPException(503, "Эфир временно недоступен", headers={"Retry-After": "5"})
    analytics = request.app.state.analytics
    visitor = analytics.identify(request.cookies.get(analytics.cookie_name), play)

    async def measured_stream():
        async with aclosing(streamer.subscribe()) as audio:
            async for chunk in audio:
                yield chunk
                if play and chunk:
                    analytics.delivery.sent((visitor, play))

    return StreamingResponse(
        measured_stream(),
        media_type="audio/mpeg",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


def visitor_context(request: Request, stream_id: str):
    analytics = request.app.state.analytics
    visitor = analytics.identify(request.cookies.get(analytics.cookie_name), stream_id)
    ip, country = analytics.location(
        request.client.host if request.client else "unknown",
        request.headers.get("x-forwarded-for", ""),
    )
    return visitor, ip, country


def set_listener_cookie(request: Request, response: Response, visitor: str):
    analytics = request.app.state.analytics
    response.set_cookie(
        analytics.cookie_name,
        analytics.signed(visitor),
        max_age=365 * 86400,
        httponly=True,
        samesite="lax",
        secure=request.app.state.settings.secure_cookies,
    )


class ObservationEvent(BaseModel):
    token: str = Field(pattern="^[0-9a-f]{32}$")
    response: str | None = Field(default=None, max_length=2048)


@router.post("/api/observation")
async def observe(request: Request, event: ObservationEvent):
    status = await request.app.state.observation.record(event.token, event.response)
    if status is None:
        raise HTTPException(400, "Неизвестный сеанс")
    return {"mode": "observe_only", "status": status}


class ListeningEvent(BaseModel):
    stream_id: str = Field(pattern="^[0-9a-f]{32}$")
    action: Literal["start", "heartbeat", "stop"]
    session_id: str | None = Field(default=None, max_length=64)
    position: float = Field(ge=0, le=1_000_000_000, allow_inf_nan=False)


@router.post("/api/listening")
async def listening(request: Request, event: ListeningEvent):
    visitor, ip, country = visitor_context(request, event.stream_id)
    session_id = await asyncio.to_thread(
        request.app.state.analytics.listening,
        visitor,
        event.action,
        event.session_id,
        event.position,
        ip,
        country,
        stream_id=event.stream_id,
        user_agent=request.headers.get("user-agent", ""),
    )
    response = JSONResponse({"session_id": session_id})
    set_listener_cookie(request, response, visitor)
    return response


@router.get("/api/analytics")
async def analytics(request: Request, days: int = Query(default=30, ge=1, le=365)):
    return await asyncio.to_thread(request.app.state.analytics.summary, days)


@router.get("/stats", include_in_schema=False)
async def statistics_page():
    return FileResponse(
        Path(__file__).resolve().parents[1] / "pages" / "stats.html", media_type="text/html"
    )

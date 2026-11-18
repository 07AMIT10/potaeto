"""Standalone ASGI application for the potaeto-voice worker."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.voice import log_tts_engine_report, prewarm_tts
from app.api.voice import router as voice_router
from app.config import get_settings

logger = logging.getLogger(__name__)

settings = get_settings()


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Report the engine and warm it up before the first real request."""
    try:
        log_tts_engine_report()
    except Exception as exc:  # noqa: BLE001 - startup diagnostics must not block
        logger.warning("Could not report TTS engine at startup: %s", exc)
    try:
        await asyncio.to_thread(prewarm_tts)
    except Exception as exc:  # noqa: BLE001 - a cold engine must not block startup
        logger.warning("TTS pre-warm raised at startup: %s", exc)
    yield


app = FastAPI(
    title="Potaeto Voice Subsystem",
    description="Piper TTS and Whisper STT voice worker",
    version="0.1.0",
    lifespan=lifespan,
)

# Caddy proxies /v1/voice/* straight to this worker, so core's CORS middleware
# never sees these responses. The phone WebView reads the engine/audio metadata
# from custom headers, which a cross-origin browser only exposes when listed.
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.cors_origins),
    allow_origin_regex=r"^https?://.*|^tauri://.*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "X-TTS-Engine",
        "X-TTS-Cache",
        "X-TTS-Words",
        "X-TTS-Model-Loaded",
        "X-TTS-Wire",
        "X-Audio-Rate",
        "X-Audio-Channels",
        "X-Audio-Format",
    ],
)

app.include_router(voice_router)


@app.get("/health")
def health() -> dict[str, str]:
    """Health check endpoint for the voice worker."""
    return {"status": "ok", "service": "potaeto-voice"}

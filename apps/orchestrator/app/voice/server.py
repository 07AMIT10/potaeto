"""Standalone ASGI application for the potaeto-voice worker."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.voice import router as voice_router
from app.config import get_settings

settings = get_settings()

app = FastAPI(
    title="Potaeto Voice Subsystem",
    description="Piper TTS and Whisper STT voice worker",
    version="0.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.cors_origins),
    allow_origin_regex=r"^https?://.*|^tauri://.*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(voice_router)


@app.get("/health")
def health() -> dict[str, str]:
    """Health check endpoint for the voice worker."""
    return {"status": "ok", "service": "potaeto-voice"}

"""Voice module descriptor: TTS, STT, streaming, and duplex voice APIs."""

from __future__ import annotations

from app.module_system import PotaetoModule
from app.modules.voice.api import router as voice_router

MODULE = PotaetoModule(
    id="voice",
    title="Voice",
    summary=(
        "Local and remote TTS/STT engines, streaming and duplex voice "
        "sessions, voice auth, and synthesis/transcription endpoints."
    ),
    order=15,
    routers=(voice_router,),
)

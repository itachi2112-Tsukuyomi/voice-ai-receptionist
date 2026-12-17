"""Text-to-speech with Google Cloud TTS, straight into Twilio's 8 kHz mu-law format.

Each sentence picks a Hindi (hi-IN) or English (en-IN) voice depending on
whether it contains Devanagari, so mixed replies sound natural.
"""

from __future__ import annotations

from typing import Protocol

from app.config import Settings
from app.sentences import is_hindi


class TextToSpeech(Protocol):
    async def synthesize(self, text: str) -> bytes:
        """Return raw 8 kHz mono mu-law audio."""


def strip_wav_header(audio: bytes) -> bytes:
    """Google returns mu-law inside a WAV container; Twilio wants raw samples."""
    if audio[:4] != b"RIFF":
        return audio
    i = 12
    while i + 8 <= len(audio):
        chunk_id, size = audio[i:i + 4], int.from_bytes(audio[i + 4:i + 8], "little")
        if chunk_id == b"data":
            return audio[i + 8:i + 8 + size]
        i += 8 + size + (size & 1)
    return audio


class GoogleTTS:
    def __init__(self, settings: Settings) -> None:
        from google.cloud import texttospeech

        self._tts = texttospeech
        self._client = texttospeech.TextToSpeechAsyncClient()
        self._audio = texttospeech.AudioConfig(
            audio_encoding=texttospeech.AudioEncoding.MULAW,
            sample_rate_hertz=8000,
            speaking_rate=settings.tts_speaking_rate,
        )
        self._voices = {
            "hi": texttospeech.VoiceSelectionParams(language_code="hi-IN", name=settings.tts_voice_hi),
            "en": texttospeech.VoiceSelectionParams(language_code="en-IN", name=settings.tts_voice_en),
        }

    async def synthesize(self, text: str) -> bytes:
        voice = self._voices["hi" if is_hindi(text) else "en"]
        resp = await self._client.synthesize_speech(
            input=self._tts.SynthesisInput(text=text), voice=voice, audio_config=self._audio
        )
        return strip_wav_header(resp.audio_content)

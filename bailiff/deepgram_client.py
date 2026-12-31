"""HTTP-only Deepgram STT (nova-3) and TTS (aura-2-thalia-en) via Sprites gateway."""

from __future__ import annotations

import base64
import time
from typing import Any

import httpx

from .connectors import DEEPGRAM_GATEWAY_URL

MAX_AUDIO_BYTES = 5 * 1024 * 1024


class DeepgramClient:
    """Zero-secret Deepgram HTTP client returning transparent upstream HTTP statuses."""

    def __init__(
        self,
        base_url: str = DEEPGRAM_GATEWAY_URL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._transport = transport

    async def transcribe(self, audio_bytes: bytes, mime_type: str = "audio/webm") -> dict[str, Any]:
        if len(audio_bytes) > MAX_AUDIO_BYTES:
            return {
                "ok": False,
                "status": "REJECTED_TOO_LARGE",
                "http_status": 413,
                "transcript": "",
                "transcript_chars": 0,
                "ms": 0,
                "error": "Audio exceeds 5 MB limit",
            }
        started = time.monotonic()
        url = f"{self.base_url}/v1/listen?model=nova-3&smart_format=true"
        headers = {"Content-Type": mime_type or "audio/webm"}
        try:
            async with httpx.AsyncClient(timeout=20.0, transport=self._transport) as client:
                resp = await client.post(url, content=audio_bytes, headers=headers)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return {
                "ok": False,
                "status": "STT_ERROR",
                "http_status": 504,
                "transcript": "",
                "transcript_chars": 0,
                "ms": elapsed_ms,
                "error": str(exc)[:200],
            }

        elapsed_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code != 200:
            return {
                "ok": False,
                "status": "STT_ERROR",
                "http_status": resp.status_code,
                "transcript": "",
                "transcript_chars": 0,
                "ms": elapsed_ms,
                "error": resp.text[:200],
            }

        try:
            data = resp.json()
            transcript = (
                data.get("results", {})
                .get("channels", [{}])[0]
                .get("alternatives", [{}])[0]
                .get("transcript", "")
                .strip()
            )
        except (ValueError, IndexError, AttributeError):
            transcript = ""

        return {
            "ok": True,
            "status": "DEEPGRAM_OK",
            "http_status": resp.status_code,
            "transcript": transcript,
            "transcript_chars": len(transcript),
            "ms": elapsed_ms,
        }

    async def synthesize(self, text: str) -> dict[str, Any]:
        clean_text = text.strip()[:450]
        if not clean_text:
            return {
                "ok": False,
                "tts_status": "BROWSER_FALLBACK",
                "http_status": 400,
                "audio_b64": "",
                "bytes": 0,
                "ms": 0,
            }

        started = time.monotonic()
        url = f"{self.base_url}/v1/speak?model=aura-2-thalia-en"
        try:
            async with httpx.AsyncClient(timeout=15.0, transport=self._transport) as client:
                resp = await client.post(url, json={"text": clean_text})
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return {
                "ok": False,
                "tts_status": "BROWSER_FALLBACK",
                "http_status": 504,
                "audio_b64": "",
                "bytes": 0,
                "ms": elapsed_ms,
                "error": str(exc)[:200],
            }

        elapsed_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code != 200 or not resp.content:
            return {
                "ok": False,
                "tts_status": "BROWSER_FALLBACK",
                "http_status": resp.status_code,
                "audio_b64": "",
                "bytes": 0,
                "ms": elapsed_ms,
                "error": resp.text[:200],
            }

        return {
            "ok": True,
            "tts_status": "DEEPGRAM_OK",
            "http_status": resp.status_code,
            "audio_b64": base64.b64encode(resp.content).decode("ascii"),
            "bytes": len(resp.content),
            "ms": elapsed_ms,
        }

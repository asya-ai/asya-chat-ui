"""Asya TTS on the Eldigen Voice Platform (https://voice.eldigen.com/docs).

Voices are listed over REST; speech is only available over the `/v1/tts` WebSocket.
"""

from __future__ import annotations

import io
import json
import time
import wave
from typing import Any
from urllib.parse import quote

import httpx
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException
from websockets.sync.client import ClientConnection, connect

from app.services.tts.types import DEFAULT_ASYA_BASE_URL, TtsAudio, TtsError, TtsVoice

# /v1/tts always streams PCM16 little-endian, mono, 16 kHz.
_SAMPLE_RATE = 16000
_CHANNELS = 1
_SAMPLE_WIDTH = 2

_CONNECT_TIMEOUT = 15.0
_IDLE_TIMEOUT = 60.0
_TOTAL_TIMEOUT = 180.0
_MAX_FRAME_BYTES = 16 * 1024 * 1024

_REFERENCE = "message"

_CLOSE_REASONS = {
    1011: "the voice worker went away, try again",
    1012: "the voice service is restarting, try again",
    1013: "no voice worker is free, try again shortly",
    4001: "missing, invalid or expired API key",
    4002: "usage limit reached",
    4003: "the API key lacks the realtime scope",
    4004: "voice not found for this API key",
    4008: "the session timed out",
    4009: "the session was closed by an administrator",
}


def _normalize_token(value: str) -> str:
    token = value.strip().strip("\ufeff")
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def _normalize_base_url(value: str | None) -> str:
    base = (value or "").strip().rstrip("/") or DEFAULT_ASYA_BASE_URL
    return base.removesuffix("/v1")


def _error_detail(body: str | bytes | None) -> str:
    """Message from the platform's `{code, message, request_id}` error body."""
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else (body or "")
    try:
        data = json.loads(text)
    except ValueError:
        return text[:300]
    if isinstance(data, dict) and data.get("message"):
        return str(data["message"])
    return text[:300]


def _pcm_to_wav(pcm: bytes) -> bytes:
    if not pcm:
        raise TtsError("Asya synthesize returned no audio")
    if len(pcm) % (_SAMPLE_WIDTH * _CHANNELS) != 0:
        raise TtsError("Asya PCM payload invalid")
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wf:
        wf.setnchannels(_CHANNELS)
        wf.setsampwidth(_SAMPLE_WIDTH)
        wf.setframerate(_SAMPLE_RATE)
        wf.writeframes(pcm)
    return buffer.getvalue()


def _receive_audio(ws: ClientConnection) -> bytes:
    """Collect PCM until the `done` frame. A close before it means truncated audio."""
    deadline = time.monotonic() + _TOTAL_TIMEOUT
    pcm = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        frame = ws.recv(timeout=min(_IDLE_TIMEOUT, remaining))
        if isinstance(frame, bytes):
            pcm += frame
            continue
        try:
            event = json.loads(frame)
        except ValueError as exc:
            raise TtsError("Asya synthesize returned unexpected payload") from exc
        if not isinstance(event, dict):
            raise TtsError("Asya synthesize returned unexpected payload")
        if event.get("type") == "done" and event.get("reference") == _REFERENCE:
            if event.get("error"):
                raise TtsError(f"Asya synthesize failed: {event['error']}")
            return bytes(pcm)
        # Error frames carry `code` and no `type`.
        if "code" in event and "type" not in event:
            raise TtsError(
                f"Asya synthesize failed: {event.get('message') or event['code']}"
            )


class AsyaTtsProvider:
    id = "asya"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str | None = None,
        speed: float = 1.0,
    ) -> None:
        self._headers = {"Authorization": f"Bearer {_normalize_token(api_key)}"}
        self._base_url = _normalize_base_url(base_url)
        self._speed = max(0.5, min(2.0, float(speed)))

    def _get(self, path: str, *, error_prefix: str) -> Any:
        try:
            with httpx.Client(timeout=30.0) as client:
                response = client.get(f"{self._base_url}{path}", headers=self._headers)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise TtsError(f"{error_prefix}: {exc}") from exc
        if response.status_code >= 400:
            raise TtsError(
                f"{error_prefix} ({response.status_code}): {_error_detail(response.text)}"
            )
        try:
            return response.json()
        except ValueError as exc:
            raise TtsError(f"{error_prefix}: invalid JSON") from exc

    def list_voices(self) -> list[TtsVoice]:
        data = self._get("/v1/voices", error_prefix="Asya voices failed")
        if not isinstance(data, list):
            raise TtsError("Asya voices returned unexpected payload")
        voices: list[TtsVoice] = []
        for item in data:
            # Freshly cloned voices cannot speak until they are ready.
            if not isinstance(item, dict) or item.get("status") != "ready":
                continue
            voice_id = str(item.get("id") or "").strip()
            if not voice_id:
                continue
            name = str(item.get("name") or voice_id).strip()
            language = str(item.get("language") or "").strip() or None
            voices.append(
                TtsVoice(
                    id=voice_id,
                    name=f"{name} ({language})" if language else name,
                    language=language,
                )
            )
        if not voices:
            raise TtsError("Asya returned no voices for this account")
        return voices

    def _voice_language(self, voice_id: str) -> str | None:
        voice = self._get(
            f"/v1/voices/{quote(voice_id, safe='')}", error_prefix="Asya voice failed"
        )
        language = voice.get("language") if isinstance(voice, dict) else None
        return str(language).strip() or None if language else None

    def synthesize(self, text: str, voice_id: str) -> TtsAudio:
        start: dict[str, Any] = {
            "type": "start",
            "voice_id": voice_id,
            "speed": self._speed,
        }
        language = self._voice_language(voice_id)
        if language:
            start["languages"] = [language]

        # http -> ws, https -> wss
        url = f"ws{self._base_url.removeprefix('http')}/v1/tts"
        try:
            with connect(
                url,
                additional_headers=self._headers,
                open_timeout=_CONNECT_TIMEOUT,
                close_timeout=5,
                max_size=_MAX_FRAME_BYTES,
            ) as ws:
                try:
                    ws.send(json.dumps(start))
                    ws.send(
                        json.dumps({"type": "text", "text": text, "reference": _REFERENCE})
                    )
                    ws.send(json.dumps({"type": "end"}))
                except ConnectionClosed:
                    pass  # Rejected early; the reason is still waiting to be received.
                pcm = _receive_audio(ws)
        except InvalidStatus as exc:
            raise TtsError(
                f"Asya synthesize failed ({exc.response.status_code}): "
                f"{_error_detail(exc.response.body)}"
            ) from exc
        except ConnectionClosed as exc:
            code = exc.rcvd.code if exc.rcvd else None
            reason = _CLOSE_REASONS.get(code or 0) or "the connection closed early"
            raise TtsError(f"Asya synthesize failed: {reason}") from exc
        except TimeoutError as exc:
            raise TtsError("Asya synthesize timed out") from exc
        except (WebSocketException, OSError) as exc:
            raise TtsError(f"Asya synthesize failed: {exc}") from exc
        return TtsAudio(content=_pcm_to_wav(pcm), content_type="audio/wav")


def verify_asya_credentials(*, api_key: str, base_url: str | None = None) -> None:
    """Raises TtsError when the API key cannot call Asya."""
    AsyaTtsProvider(api_key=api_key, base_url=base_url).list_voices()

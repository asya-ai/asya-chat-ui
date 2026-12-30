import io
import json
import wave
from collections.abc import Iterator
from http import HTTPStatus
from threading import Thread

import pytest
from websockets.sync.server import ServerConnection, serve

from app.services.tts.providers.asya import AsyaTtsProvider
from app.services.tts.types import TtsError

VOICE_ID = "6f1d5c1e-0f5e-4b7e-9d0a-3f0f6a1b2c3d"
VOICE = {
    "id": VOICE_ID,
    "name": "Anna",
    "language": "lv",
    "default": True,
    "status": "ready",
}
PCM = b"\x01\x00\x02\x00"


class FakePlatform:
    """The voice platform's REST and WebSocket surface on one local port."""

    def __init__(self) -> None:
        self.mode = "ok"
        self.received: list[dict] = []
        self.url = ""

    def http(self, conn: ServerConnection, request):
        def reply(status: HTTPStatus, body: object):
            return conn.respond(status, json.dumps(body))

        if request.headers.get("Authorization") != "Bearer good":
            return reply(
                HTTPStatus.UNAUTHORIZED,
                {"code": "unauthorized", "message": "invalid API key", "request_id": "r"},
            )
        if request.path == "/v1/voices":
            pending = {**VOICE, "id": "pending", "status": "processing"}
            return reply(HTTPStatus.OK, [VOICE, pending])
        if request.path == f"/v1/voices/{VOICE_ID}":
            return reply(HTTPStatus.OK, VOICE)
        if request.path != "/v1/tts":
            return reply(
                HTTPStatus.NOT_FOUND,
                {"code": "not_found", "message": "not found", "request_id": "r"},
            )
        return None

    def ws(self, conn: ServerConnection) -> None:
        if self.mode == "busy":
            conn.close(1013)
            return
        self.received.append(json.loads(conn.recv()))
        if self.mode == "scope":
            conn.send(json.dumps({"code": "forbidden", "message": "no realtime", "request_id": "r"}))
            conn.close(4003)
            return
        conn.send(json.dumps({"type": "ready", "session_id": VOICE_ID}))
        text = json.loads(conn.recv())
        self.received += [text, json.loads(conn.recv())]
        conn.send(PCM[:2])
        if self.mode == "dropped":
            conn.close(1011)
            return
        conn.send(PCM[2:])
        error = "worker failed" if self.mode == "done_error" else None
        conn.send(json.dumps({"type": "done", "reference": text["reference"], "error": error}))


@pytest.fixture
def platform() -> Iterator[FakePlatform]:
    fake = FakePlatform()
    with serve(fake.ws, "127.0.0.1", 0, process_request=fake.http) as server:
        fake.url = f"http://127.0.0.1:{server.socket.getsockname()[1]}"
        thread = Thread(target=server.serve_forever)
        thread.start()
        yield fake
        server.shutdown()
        thread.join()


def _provider(platform: FakePlatform, **kwargs) -> AsyaTtsProvider:
    return AsyaTtsProvider(**{"api_key": "good", "base_url": platform.url, **kwargs})


def test_lists_only_ready_voices(platform: FakePlatform) -> None:
    voices = _provider(platform, api_key=" Bearer good ").list_voices()
    assert [(v.id, v.name, v.language) for v in voices] == [(VOICE_ID, "Anna (lv)", "lv")]


def test_invalid_key(platform: FakePlatform) -> None:
    with pytest.raises(TtsError, match=r"401.*invalid API key"):
        _provider(platform, api_key="bad").list_voices()


def test_synthesize_returns_wav(platform: FakePlatform) -> None:
    audio = _provider(platform, base_url=f"{platform.url}/v1/", speed=1.25).synthesize(
        "Sveiki", VOICE_ID
    )
    assert audio.content_type == "audio/wav"
    with wave.open(io.BytesIO(audio.content)) as wf:
        assert (wf.getframerate(), wf.getnchannels(), wf.getsampwidth()) == (16000, 1, 2)
        assert wf.readframes(10) == PCM
    start, text, end = platform.received
    assert start == {
        "type": "start",
        "voice_id": VOICE_ID,
        "speed": 1.25,
        "languages": ["lv"],
    }
    assert (text["type"], text["text"]) == ("text", "Sveiki")
    assert end == {"type": "end"}


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("scope", "no realtime"),
        ("busy", "no voice worker is free"),
        ("dropped", "worker went away"),
        ("done_error", "worker failed"),
    ],
)
def test_synthesize_failures(platform: FakePlatform, mode: str, message: str) -> None:
    platform.mode = mode
    with pytest.raises(TtsError, match=message):
        _provider(platform).synthesize("Hello", VOICE_ID)


def test_unknown_voice(platform: FakePlatform) -> None:
    with pytest.raises(TtsError, match="404"):
        _provider(platform).synthesize("Hello", "missing")

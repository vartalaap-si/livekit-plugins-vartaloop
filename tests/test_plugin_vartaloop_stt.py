from __future__ import annotations

import asyncio
import json
from collections import deque

import aiohttp
import pytest

from livekit import rtc
from livekit.agents import APIConnectOptions, APIStatusError
from livekit.agents import stt as stt_base

pytestmark = pytest.mark.plugin("vartaloop")

RATE = 16000


# --- options, URL and capabilities (no server) ---------------------------------------------


def test_capabilities_and_identity():
    from livekit.plugins.vartaloop import STT

    stt = STT(base_url="ws://localhost:8090")
    assert stt.capabilities.streaming is True
    assert stt.capabilities.interim_results is True
    # The server has no endpointing: the framework must drive the finalize via a flush.
    assert stt.capabilities.manual_flush is True
    assert stt.model == "vstt"
    assert stt.provider == "Vartaloop"


def test_ws_url_carries_and_encodes_the_query():
    from livekit.plugins.vartaloop import STT

    stt = STT(language="hi", script="deva", sample_rate=16000, base_url="https://stt.example")
    url = stt._opts.ws_url()
    # https -> wss, path appended
    assert url.startswith("wss://stt.example/v1/stt/stream?")
    assert "language=hi" in url and "script=deva" in url
    # the format's ';' and '/' are percent-encoded; the server url-decodes them
    assert "format=audio%2Fl16%3Brate%3D16000" in url

    stt2 = STT(sample_rate=8000, base_url="ws://host:8090", expect="digits", verbatim=True)
    url2 = stt2._opts.ws_url()
    assert url2.startswith("ws://host:8090/v1/stt/stream?")
    assert "rate%3D8000" in url2 and "expect=digits" in url2 and "verbatim=true" in url2


def test_options_are_validated():
    from livekit.plugins.vartaloop import STT

    with pytest.raises(ValueError):
        STT(sample_rate=44100)
    with pytest.raises(ValueError):
        STT(script="latin")
    with pytest.raises(ValueError):
        STT(expect="phone")


def test_v6_expressive_voices_are_recognised_by_the_tag_system():
    from livekit.plugins.vartaloop import _tags

    # v5 prefix scheme and v6 suffix scheme both read tags; plain v6 and base voices do not
    for v in ("hx_bela", "x_becca", "hx6_meera_x", "hx6_meera_x_en", "hx6_new_mahi_x"):
        assert _tags.is_expressive(v), v
    for v in ("saanvi", "kiara", "hx6_bela", "hx6_sahil"):
        assert not _tags.is_expressive(v), v


# --- the WebSocket protocol: audio in, partial/final out, finalize on flush -----------------


class _Msg:
    def __init__(self, type: aiohttp.WSMsgType, data=None) -> None:
        self.type = type
        self.data = data

    @classmethod
    def text(cls, payload: dict) -> "_Msg":
        return cls(aiohttp.WSMsgType.TEXT, json.dumps(payload))


class _FakeSTTWS:
    """A vstt-server: `ready` on connect, a `partial` once audio has flowed, a `final` per
    `finalize`, and a close on `end`. An `error` payload is sent instead of the final when set."""

    def __init__(self, *, error: dict | None = None) -> None:
        self.sent_text: list[dict] = []
        self.sent_bytes = 0
        self.close_code = None
        self._q: deque[_Msg] = deque()
        self._ev = asyncio.Event()
        self._audio_bytes = 0
        self._partial_sent = False
        self._turn = 0
        self._error = error
        self._q.append(_Msg.text({"type": "ready", "sample_rate": 16000, "chunk_ms": 560}))
        self._ev.set()

    async def send_bytes(self, data: bytes) -> None:
        self.sent_bytes += len(data)
        self._audio_bytes += len(data)
        if self._audio_bytes >= 3200 and not self._partial_sent:  # ~100 ms of 16 kHz
            self._partial_sent = True
            self._q.append(
                _Msg.text({"type": "partial", "text": "नम", "spoken": "nam", "audio_ms": 100})
            )
            self._ev.set()

    async def send_str(self, data: str) -> None:
        body = json.loads(data)
        self.sent_text.append(body)
        t = body.get("type")
        if t == "finalize":
            if self._error is not None:
                self._q.append(_Msg.text({"type": "error", **self._error}))
            else:
                self._turn += 1
                self._q.append(_Msg.text({
                    "type": "final",
                    "text": f"नमस्ते {self._turn}",
                    "spoken": f"namaste {self._turn}",
                    "script": "native", "audio_ms": 400, "finalize_ms": 30, "engine": {},
                }))
            self._audio_bytes = 0
            self._partial_sent = False
            self._ev.set()
        elif t == "end":
            self._q.append(_Msg(aiohttp.WSMsgType.CLOSE))
            self._ev.set()

    async def receive(self, timeout: float | None = None) -> _Msg:
        while not self._q:
            self._ev.clear()
            await self._ev.wait()
        return self._q.popleft()

    async def close(self) -> None:
        self.close_code = 1000


class _FakeSession:
    def __init__(self, ws: _FakeSTTWS) -> None:
        self._ws = ws
        self.closed = False

    async def ws_connect(self, *_args, **_kwargs) -> _FakeSTTWS:
        return self._ws


def _frame(ms: int) -> rtc.AudioFrame:
    n = RATE * ms // 1000
    return rtc.AudioFrame(
        data=b"\x00\x00" * n, sample_rate=RATE, num_channels=1, samples_per_channel=n
    )


async def _collect(stream, want: set, timeout: float = 5.0) -> list:
    got: list = []

    async def pump():
        async for ev in stream:
            got.append(ev)
            if want <= {e.type for e in got}:
                return

    await asyncio.wait_for(pump(), timeout)
    return got


def _new_stream(ws: _FakeSTTWS):
    from livekit.plugins.vartaloop import STT

    stt = STT(language="hi", base_url="ws://localhost:8090", http_session=_FakeSession(ws))
    return stt.stream(conn_options=APIConnectOptions(max_retry=0, timeout=5.0))


@pytest.mark.asyncio
async def test_a_flush_finalizes_and_yields_interim_then_final():
    ws = _FakeSTTWS()
    stream = _new_stream(ws)

    for _ in range(12):  # ~0.6 s of audio in 50 ms frames
        stream.push_frame(_frame(50))
    await asyncio.sleep(0.1)
    stream.flush()  # the framework's end-of-turn signal

    evs = await _collect(
        stream,
        {stt_base.SpeechEventType.INTERIM_TRANSCRIPT, stt_base.SpeechEventType.FINAL_TRANSCRIPT},
    )
    kinds = [e.type for e in evs]
    assert stt_base.SpeechEventType.START_OF_SPEECH in kinds
    assert stt_base.SpeechEventType.INTERIM_TRANSCRIPT in kinds
    finals = [e for e in evs if e.type == stt_base.SpeechEventType.FINAL_TRANSCRIPT]
    assert finals and finals[0].alternatives[0].text == "नमस्ते 1"
    # the flush went out as {"type":"finalize"} — the server's cue to commit the turn
    assert {"type": "finalize"} in ws.sent_text
    assert ws.sent_bytes > 0

    stream.end_input()
    await asyncio.wait_for(stream.aclose(), 5.0)


@pytest.mark.asyncio
async def test_two_turns_share_one_socket():
    ws = _FakeSTTWS()
    stream = _new_stream(ws)

    for _ in range(12):
        stream.push_frame(_frame(50))
    await asyncio.sleep(0.05)
    stream.flush()
    await _collect(stream, {stt_base.SpeechEventType.FINAL_TRANSCRIPT})

    for _ in range(12):
        stream.push_frame(_frame(50))
    await asyncio.sleep(0.05)
    stream.flush()
    evs = await _collect(stream, {stt_base.SpeechEventType.FINAL_TRANSCRIPT})
    finals = [e for e in evs if e.type == stt_base.SpeechEventType.FINAL_TRANSCRIPT]
    assert finals[-1].alternatives[0].text == "नमस्ते 2"
    # two finalizes on the same connection (one socket, two turns)
    assert sum(1 for m in ws.sent_text if m.get("type") == "finalize") == 2

    stream.end_input()
    await asyncio.wait_for(stream.aclose(), 5.0)


@pytest.mark.asyncio
async def test_end_input_sends_end_and_closes():
    ws = _FakeSTTWS()
    stream = _new_stream(ws)
    stream.push_frame(_frame(50))
    stream.end_input()
    # draining the stream completes once the server closes after `end`
    await asyncio.wait_for(_drain(stream), 5.0)
    assert {"type": "end"} in ws.sent_text


async def _drain(stream) -> None:
    async for _ in stream:
        pass


@pytest.mark.asyncio
async def test_a_server_error_is_a_retryable_api_status_error():
    ws = _FakeSTTWS(error={"status": 503, "error": "all stream slots are in use; retry"})
    stream = _new_stream(ws)
    for _ in range(12):
        stream.push_frame(_frame(50))
    await asyncio.sleep(0.05)
    stream.flush()

    with pytest.raises(APIStatusError) as exc_info:
        async for _ in stream:
            pass
    assert exc_info.value.status_code == 503
    assert exc_info.value.retryable is True

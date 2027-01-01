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
    assert stt.capabilities.aligned_transcript == "word"
    # The server ends utterances itself; the framework's flush still brings what is open.
    assert stt.capabilities.manual_flush is True
    assert "endpointing=160" in stt._opts.ws_url()
    assert "endpointing" not in STT(base_url="ws://localhost:8090", endpointing_ms=0)._opts.ws_url()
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
    with pytest.raises(ValueError):
        STT(endpointing_ms=-1)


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


# --- the server ends utterances itself ------------------------------------------------------


def _final(text: str, start_ms: float, end_ms: float, **kw) -> dict:
    n = len(text.split())
    step = (end_ms - start_ms) / max(1, n)
    words = [
        {"word": w, "start_ms": start_ms + i * step, "end_ms": start_ms + (i + 1) * step, "confidence": 0.9}
        for i, w in enumerate(text.split())
    ]
    return {"type": "final", "text": text, "spoken": text, "start_ms": start_ms, "end_ms": end_ms,
            "confidence": 0.9, "words": words, "speech_final": True, "from_finalize": False, **kw}


class _ScriptedWS(_FakeSTTWS):
    """Says what the test tells it to (`say`), breaks when told to (`drop`)."""

    def __init__(self) -> None:
        super().__init__()
        self.audio = bytearray()
        self.broken = False

    def say(self, payload: dict) -> None:
        self._q.append(_Msg.text(payload))
        self._ev.set()

    def drop(self) -> None:
        self.broken = True
        self._q.append(_Msg(aiohttp.WSMsgType.CLOSED))
        self._ev.set()

    async def send_bytes(self, data: bytes) -> None:
        if self.broken:
            raise ConnectionResetError("gone")
        self.audio += data

    async def send_str(self, data: str) -> None:
        body = json.loads(data)
        self.sent_text.append(body)
        if body["type"] == "end":
            self._q.append(_Msg(aiohttp.WSMsgType.CLOSE))
            self._ev.set()


class _ScriptedSession:
    def __init__(self, *sockets: _ScriptedWS) -> None:
        self.sockets = list(sockets)
        self.urls: list[str] = []
        self.closed = False

    async def ws_connect(self, url, **_kwargs) -> _ScriptedWS:
        self.urls.append(url)
        return self.sockets[len(self.urls) - 1]


def _numbered(ms_from: int, ms: int) -> rtc.AudioFrame:
    """Audio whose samples say where they belong: sample value = its millisecond."""
    data = b"".join((ms_from + k).to_bytes(2, "little") * (RATE // 1000) for k in range(ms))
    return rtc.AudioFrame(data, RATE, 1, RATE * ms // 1000)


@pytest.mark.asyncio
async def test_a_final_comes_without_a_flush_and_carries_word_times():
    from livekit.plugins.vartaloop import STT

    ws = _ScriptedWS()
    stt = STT(language="hi", base_url="ws://localhost:8090", http_session=_ScriptedSession(ws))
    stream = stt.stream(conn_options=APIConnectOptions(max_retry=0, timeout=5.0))
    stream.push_frame(_numbered(0, 1000))
    await asyncio.sleep(0.05)
    ws.say({"type": "speech_started", "start_ms": 100})
    ws.say({"type": "partial", "text": "घर", "words": [], "start_ms": 0, "end_ms": 600})
    ws.say(_final("घर जाना", 200, 800))
    evs = await _collect(stream, {stt_base.SpeechEventType.END_OF_SPEECH})
    assert [e.type for e in evs] == [
        stt_base.SpeechEventType.START_OF_SPEECH,
        stt_base.SpeechEventType.INTERIM_TRANSCRIPT,
        stt_base.SpeechEventType.FINAL_TRANSCRIPT,
        stt_base.SpeechEventType.END_OF_SPEECH,
    ]
    alt = evs[2].alternatives[0]
    off = stream.start_time_offset
    assert (alt.text, alt.confidence) == ("घर जाना", 0.9)
    assert alt.start_time - off == pytest.approx(0.2) and alt.end_time - off == pytest.approx(0.8)
    assert [str(w) for w in alt.words] == ["घर", "जाना"]
    assert alt.words[1].start_time - off == pytest.approx(0.5)
    assert not [m for m in ws.sent_text if m["type"] == "finalize"]
    stream.end_input()
    await asyncio.wait_for(stream.aclose(), 5.0)


@pytest.mark.asyncio
async def test_a_broken_connection_costs_no_words():
    """What no final has covered is sent again on the next connection, and times stay right."""
    from livekit.plugins.vartaloop import STT

    one, two = _ScriptedWS(), _ScriptedWS()
    ses = _ScriptedSession(one, two)
    stt = STT(language="hi", base_url="ws://localhost:8090", http_session=ses)
    stream = stt.stream(conn_options=APIConnectOptions(max_retry=2, retry_interval=0.05, timeout=5.0))
    stream.push_frame(_numbered(0, 3000))
    await asyncio.sleep(0.05)
    one.say(_final("पहला वाक्य", 200, 1000))
    await _collect(stream, {stt_base.SpeechEventType.FINAL_TRANSCRIPT})
    one.drop()
    await asyncio.sleep(0.3)
    stream.push_frame(_numbered(3000, 1000))
    await asyncio.sleep(0.05)
    assert len(ses.urls) == 2
    got = [int.from_bytes(two.audio[k: k + 2], "little") for k in range(0, len(two.audio), 2 * RATE // 1000)]
    assert got == list(range(1000, 4000))  # from the end of the last final on, in order, nothing twice
    # the second connection's clock starts at 1000 ms of the audio, 2000 ms before the first new frame
    two.say(_final("दूसरा", 500, 900))
    evs = await _collect(stream, {stt_base.SpeechEventType.FINAL_TRANSCRIPT})
    alt = evs[-1].alternatives[0]
    assert alt.text == "दूसरा" and alt.start_time - stream.start_time_offset == pytest.approx(0.5 - 2.0)
    stream.end_input()
    await asyncio.wait_for(stream.aclose(), 5.0)


@pytest.mark.asyncio
async def test_a_flush_the_old_connection_never_answered_is_asked_again():
    from livekit.plugins.vartaloop import STT

    one, two = _ScriptedWS(), _ScriptedWS()
    stt = STT(language="hi", base_url="ws://localhost:8090", http_session=_ScriptedSession(one, two))
    stream = stt.stream(conn_options=APIConnectOptions(max_retry=2, retry_interval=0.05, timeout=5.0))
    stream.push_frame(_numbered(0, 50))  # 20 ms pieces: 10 ms are still in the plugin's buffer
    stream.push_frame(_numbered(50, 15))
    stream.flush()
    await asyncio.sleep(0.05)
    assert {"type": "finalize"} in one.sent_text
    one.drop()
    await asyncio.sleep(0.3)
    got = [int.from_bytes(two.audio[k: k + 2], "little") for k in range(0, len(two.audio), 2 * RATE // 1000)]
    assert got == list(range(65))  # every sample again, the buffered ones too
    assert two.sent_text == [{"type": "finalize"}]
    two.say(_final("हाँ", 0, 60, from_finalize=True))
    await _collect(stream, {stt_base.SpeechEventType.FINAL_TRANSCRIPT})
    assert stream._flushing is False
    stream.end_input()
    await asyncio.wait_for(stream.aclose(), 5.0)


@pytest.mark.asyncio
async def test_usage_is_reported():
    from livekit.plugins.vartaloop import STT

    ws = _ScriptedWS()
    stt = STT(language="hi", base_url="ws://localhost:8090", http_session=_ScriptedSession(ws))
    stream = stt.stream(conn_options=APIConnectOptions(max_retry=0, timeout=5.0))
    stream.push_frame(_numbered(0, 1000))
    stream.end_input()
    used = []

    async def read():
        async for e in stream:
            if e.type == stt_base.SpeechEventType.RECOGNITION_USAGE:
                used.append(e.recognition_usage.audio_duration)

    await asyncio.wait_for(read(), 5.0)
    assert sum(used) == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_recognize_sends_the_whole_recording():
    from aiohttp import web

    from livekit.plugins.vartaloop import STT

    seen: dict = {}

    async def post(req: web.Request) -> web.Response:
        seen.update(query=dict(req.query), type=req.content_type, key=req.headers.get("x-api-key"), body=await req.read())
        if req.query["language"] == "xx":
            return web.json_response({"error": "busy"}, status=429)
        return web.json_response(_final("पूरा वाक्य", 0, 900))

    app = web.Application()
    app.router.add_post("/v1/stt", post)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    async with aiohttp.ClientSession() as ses:
        stt = STT(language="hi", base_url=f"ws://127.0.0.1:{port}", api_key="k", http_session=ses)
        ev = await stt.recognize([_numbered(0, 500), _numbered(500, 500)])
        assert ev.type == stt_base.SpeechEventType.FINAL_TRANSCRIPT
        assert ev.alternatives[0].text == "पूरा वाक्य" and len(ev.alternatives[0].words) == 2
        assert seen["query"] == {"language": "hi", "script": "native"} and seen["type"] == "audio/wav" and seen["key"] == "k"
        assert seen["body"][:4] == b"RIFF" and len(seen["body"]) >= 32000
        with pytest.raises(APIStatusError) as e:
            await stt.recognize([_numbered(0, 100)], language="xx", conn_options=APIConnectOptions(max_retry=0, timeout=5.0))
        assert e.value.status_code == 429
    await runner.cleanup()

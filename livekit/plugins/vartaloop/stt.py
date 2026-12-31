# Copyright 2026 LiveKit, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Speech-to-text over the Vartaloop STT server (``vstt-server``).

The server speaks one WebSocket per call, ``WS /v1/stt/stream``: audio goes in as binary
frames (16-bit PCM mono, little-endian, at the stream's sample rate) and text comes back as
JSON — a ``partial`` after every 560 ms chunk and a ``final`` when the utterance is committed.

The server does **no** end-of-speech detection of its own: the client decides when a turn is
over and asks for the ``final``. In an ``AgentSession`` that decision is made by the VAD and the
turn detector, and the framework signals it by *flushing* the STT stream. This plugin sets
:attr:`STTCapabilities.manual_flush`, so the framework injects a flush at end-of-turn; the flush
becomes a ``{"type":"finalize"}`` on the wire, the server replies with the ``final``, and this
plugin emits ``FINAL_TRANSCRIPT`` — which is exactly what the session is waiting for before it
runs the LLM. One socket serves the whole conversation: ``finalize`` resets the turn and leaves
it open for the next one.

The constructor mirrors ``deepgram.STT`` so the two are drop-in alternatives in ``agent.py``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import weakref
from dataclasses import dataclass
from urllib.parse import urlencode

import aiohttp

from livekit import rtc
from livekit.agents import (
    DEFAULT_API_CONNECT_OPTIONS,
    APIConnectionError,
    APIConnectOptions,
    APIStatusError,
    stt,
    utils,
)
from livekit.agents.types import NOT_GIVEN, NotGivenOr
from livekit.agents.utils import AudioBuffer, is_given

from .log import logger
from .version import __version__

#: Where ``vstt-server`` listens. It has no public endpoint yet (exposing it is a separate,
#: deliberate step), so this points at a local server or an SSH tunnel by default. Give the
#: server's origin (``ws://host:8090`` or ``http(s)://host``); the ``/v1/stt/stream`` path is
#: appended. ``http(s)`` is accepted and rewritten to ``ws(s)``.
DEFAULT_BASE_URL = os.environ.get("VARTALOOP_STT_URL", "ws://localhost:8090")

#: Optional API key. The server authenticates only when it was started with ``--api-keys``;
#: unset means local, unauthenticated use. Sent as the ``x-api-key`` header, never in the URL.
API_KEY_ENV = "VARTALOOP_STT_API_KEY"

STREAM_PATH = "/v1/stt/stream"
NUM_CHANNELS = 1
USER_AGENT = f"livekit-plugins-vartaloop/{__version__}"

#: Sample rates the server accepts. 16 kHz is its own default and the model's working rate;
#: the plugin resamples the room's audio to this rate before sending it.
SUPPORTED_SAMPLE_RATES = (8000, 16000, 24000)

#: ``script`` controls how the written transcript is rendered: ``native`` (Devanagari for Hindi),
#: ``deva`` (force Devanagari) or ``roman`` (Latin). ``expect`` biases how the next number is
#: written. Both pass straight through to the server's query string.
VSTTScripts = ("native", "roman", "deva")
VSTTExpect = ("free", "digits", "amount", "date", "time")


@dataclass
class _STTOptions:
    language: str
    script: str
    interim_results: bool
    sample_rate: int
    expect: str | None
    verbatim: bool
    base_url: str
    api_key: str | None

    def ws_url(self) -> str:
        """The full ``ws(s)://…/v1/stt/stream?…`` URL for one connection.

        The query carries the format the server should expect for the binary frames
        (``audio/l16;rate=<sample_rate>``) plus language, script and the number options.
        """
        base = self.base_url
        if base.startswith("https"):
            base = "wss" + base[len("https") :]
        elif base.startswith("http"):
            base = "ws" + base[len("http") :]
        base = base.rstrip("/")
        endpoint = base if base.endswith(STREAM_PATH) else base + STREAM_PATH

        params: dict[str, str] = {
            "language": self.language,
            "script": self.script,
            "format": f"audio/l16;rate={self.sample_rate}",
        }
        if self.expect:
            params["expect"] = self.expect
        if self.verbatim:
            params["verbatim"] = "true"
        # urlencode percent-encodes the ';' and '/' in the format value; the server url-decodes it.
        return f"{endpoint}?{urlencode(params)}"


class STT(stt.STT):
    def __init__(
        self,
        *,
        language: str = "hi",
        script: str = "native",
        interim_results: bool = True,
        sample_rate: int = 16000,
        expect: NotGivenOr[str] = NOT_GIVEN,
        verbatim: bool = False,
        base_url: NotGivenOr[str] = NOT_GIVEN,
        api_key: NotGivenOr[str] = NOT_GIVEN,
        http_session: aiohttp.ClientSession | None = None,
    ) -> None:
        """Create a new instance of Vartaloop STT.

        Args:
            language: Language of the speech: ``hi`` (Hindi / Hinglish, the default), ``en`` or
                ``auto``. Hindi transcribes Hinglish the way people write it, English words and all.
            script: How the transcript is written — ``native`` (Devanagari for Hindi, the server
                default), ``deva`` (always Devanagari) or ``roman`` (Latin).
            interim_results: Emit ``INTERIM_TRANSCRIPT`` as the server returns ``partial`` results,
                so the transcript panel and preemptive generation see the words as they are spoken.
                Defaults to True.
            sample_rate: Rate the audio is sent to the server at: 8000, 16000 (default) or 24000.
                Room audio is resampled to this rate before it is sent.
            expect: Bias the next number's written form: ``free`` (default), ``digits``, ``amount``,
                ``date`` or ``time``.
            verbatim: Keep numbers as spoken instead of normalising them. Defaults to False.
            base_url: The server's origin, ``ws://host:8090`` or ``http(s)://host`` (rewritten to
                ``ws(s)``); ``/v1/stt/stream`` is appended. Defaults to ``$VARTALOOP_STT_URL`` or
                ``ws://localhost:8090``. The server has no public endpoint yet — run it locally or
                tunnel to it.
            api_key: Sent as the ``x-api-key`` header. Read from ``$VARTALOOP_STT_API_KEY`` when not
                given; omit entirely for a server started without ``--api-keys``.
            http_session: An existing aiohttp session to use; the agents' shared session otherwise.
        """
        super().__init__(
            capabilities=stt.STTCapabilities(
                streaming=True,
                interim_results=interim_results,
                # The server has no endpointing of its own, so the framework (VAD + turn detector)
                # must drive the finalize. manual_flush makes it inject a flush at end-of-turn,
                # which this plugin turns into {"type":"finalize"}. Without it the turn never ends.
                manual_flush=True,
            )
        )
        if sample_rate not in SUPPORTED_SAMPLE_RATES:
            raise ValueError(
                f"sample_rate must be one of {SUPPORTED_SAMPLE_RATES}, got {sample_rate}"
            )
        if script not in VSTTScripts:
            raise ValueError(f"script must be one of {VSTTScripts}, got {script!r}")
        expect_val = expect if is_given(expect) else None
        if expect_val is not None and expect_val not in VSTTExpect:
            raise ValueError(f"expect must be one of {VSTTExpect}, got {expect_val!r}")

        self._opts = _STTOptions(
            language=language,
            script=script,
            interim_results=interim_results,
            sample_rate=sample_rate,
            expect=expect_val,
            verbatim=verbatim,
            base_url=(base_url if is_given(base_url) else DEFAULT_BASE_URL).rstrip("/"),
            api_key=(api_key if is_given(api_key) else os.environ.get(API_KEY_ENV)) or None,
        )
        self._session = http_session
        self._streams = weakref.WeakSet[SpeechStream]()

    @property
    def model(self) -> str:
        return "vstt"

    @property
    def provider(self) -> str:
        return "Vartaloop"

    def _ensure_session(self) -> aiohttp.ClientSession:
        if not self._session:
            self._session = utils.http_context.http_session()
        return self._session

    async def _recognize_impl(
        self,
        buffer: AudioBuffer,
        *,
        language: NotGivenOr[str] = NOT_GIVEN,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
    ) -> stt.SpeechEvent:
        # The server is built for streaming; it has no separate batch endpoint worth special
        # casing here, so one-shot recognition runs a short-lived stream to completion.
        raise NotImplementedError(
            "vartaloop.STT is streaming-only; use it in an AgentSession or call .stream()"
        )

    def stream(
        self,
        *,
        language: NotGivenOr[str] = NOT_GIVEN,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
    ) -> SpeechStream:
        opts = dataclasses.replace(self._opts)
        if is_given(language):
            opts.language = language
        stream = SpeechStream(
            stt=self,
            opts=opts,
            conn_options=conn_options,
            http_session=self._ensure_session(),
        )
        self._streams.add(stream)
        return stream

    def update_options(
        self,
        *,
        language: NotGivenOr[str] = NOT_GIVEN,
        script: NotGivenOr[str] = NOT_GIVEN,
        expect: NotGivenOr[str] = NOT_GIVEN,
        verbatim: NotGivenOr[bool] = NOT_GIVEN,
    ) -> None:
        """Change language / script / number options. Open streams reconnect to apply them."""
        if is_given(language):
            self._opts.language = language
        if is_given(script):
            if script not in VSTTScripts:
                raise ValueError(f"script must be one of {VSTTScripts}, got {script!r}")
            self._opts.script = script
        if is_given(expect):
            self._opts.expect = expect
        if is_given(verbatim):
            self._opts.verbatim = verbatim
        for s in self._streams:
            s.update_options(
                language=language, script=script, expect=expect, verbatim=verbatim
            )


class SpeechStream(stt.SpeechStream):
    _FINALIZE_MSG: str = json.dumps({"type": "finalize"})
    _END_MSG: str = json.dumps({"type": "end"})

    def __init__(
        self,
        *,
        stt: STT,
        opts: _STTOptions,
        conn_options: APIConnectOptions,
        http_session: aiohttp.ClientSession,
    ) -> None:
        super().__init__(stt=stt, conn_options=conn_options, sample_rate=opts.sample_rate)
        self._opts = opts
        self._session = http_session
        self._speaking = False
        self._reconnect_event = asyncio.Event()
        self._request_id = ""

    def update_options(
        self,
        *,
        language: NotGivenOr[str] = NOT_GIVEN,
        script: NotGivenOr[str] = NOT_GIVEN,
        expect: NotGivenOr[str] = NOT_GIVEN,
        verbatim: NotGivenOr[bool] = NOT_GIVEN,
    ) -> None:
        if is_given(language):
            self._opts.language = language
        if is_given(script):
            self._opts.script = script
        if is_given(expect):
            self._opts.expect = expect
        if is_given(verbatim):
            self._opts.verbatim = verbatim
        self._reconnect_event.set()

    async def _run(self) -> None:
        closing_ws = False

        @utils.log_exceptions(logger=logger)
        async def send_task(ws: aiohttp.ClientWebSocketResponse) -> None:
            nonlocal closing_ws
            # 50 ms frames keep latency low; the server buffers them into its own 560 ms chunks.
            samples_50ms = self._opts.sample_rate // 20
            audio_bstream = utils.audio.AudioByteStream(
                sample_rate=self._opts.sample_rate,
                num_channels=NUM_CHANNELS,
                samples_per_channel=samples_50ms,
            )
            has_ended = False
            try:
                async for data in self._input_ch:
                    frames: list[rtc.AudioFrame] = []
                    if isinstance(data, rtc.AudioFrame):
                        frames.extend(audio_bstream.write(data.data.tobytes()))
                    elif isinstance(data, self._FlushSentinel):
                        # end of a turn (VAD + turn detector): send what is buffered, then finalize.
                        frames.extend(audio_bstream.flush())
                        has_ended = True

                    for frame in frames:
                        await ws.send_bytes(frame.data.tobytes())

                    if has_ended:
                        await ws.send_str(self._FINALIZE_MSG)
                        has_ended = False

                # input_ch closed (end_input): tell the server we are done so it closes cleanly.
                closing_ws = True
                await ws.send_str(self._END_MSG)
            except (aiohttp.ClientError, ConnectionError) as e:
                if closing_ws or self._session.closed:
                    return
                raise APIConnectionError("vartaloop STT connection closed unexpectedly") from e

        @utils.log_exceptions(logger=logger)
        async def recv_task(ws: aiohttp.ClientWebSocketResponse) -> None:
            nonlocal closing_ws
            while True:
                msg = await ws.receive()
                if msg.type in (
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                ):
                    if closing_ws or self._session.closed:
                        return
                    raise APIStatusError(
                        message="vartaloop STT connection closed unexpectedly",
                        status_code=ws.close_code or -1,
                    )
                if msg.type == aiohttp.WSMsgType.ERROR:
                    if closing_ws or self._session.closed:
                        return
                    raise APIConnectionError("vartaloop STT connection lost") from ws.exception()
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except (ValueError, TypeError):
                    logger.warning("ignoring a non-JSON vartaloop STT message")
                    continue
                # A server {"type":"error"} raises APIStatusError in here; it must propagate to
                # _main_task (so the stream errors or reconnects), not be swallowed and hang.
                self._process_stream_event(data)

        ws: aiohttp.ClientWebSocketResponse | None = None
        while True:
            try:
                ws = await self._connect_ws()
                tasks = [
                    asyncio.create_task(send_task(ws)),
                    asyncio.create_task(recv_task(ws)),
                ]
                tasks_group = asyncio.gather(*tasks)
                wait_reconnect_task = asyncio.create_task(self._reconnect_event.wait())
                try:
                    done, _ = await asyncio.wait(
                        (tasks_group, wait_reconnect_task),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    # propagate exceptions from the send/recv tasks
                    for task in done:
                        if task != wait_reconnect_task:
                            task.result()
                    # a normal end (input closed) finishes the tasks, not the reconnect wait
                    if wait_reconnect_task not in done:
                        break
                    self._reconnect_event.clear()
                finally:
                    await utils.aio.gracefully_cancel(*tasks, wait_reconnect_task)
                    tasks_group.cancel()
                    tasks_group.exception()  # retrieve the gather exception, if any
            finally:
                if ws is not None:
                    await ws.close()

    async def _connect_ws(self) -> aiohttp.ClientWebSocketResponse:
        headers = {"User-Agent": USER_AGENT}
        if self._opts.api_key:
            headers["x-api-key"] = self._opts.api_key
        try:
            ws = await asyncio.wait_for(
                self._session.ws_connect(self._opts.ws_url(), headers=headers),
                self._conn_options.timeout,
            )
        except asyncio.TimeoutError:
            raise APIConnectionError("failed to connect to vartaloop STT") from None
        except aiohttp.ClientResponseError as e:
            raise APIStatusError(
                message=e.message, status_code=e.status, request_id=None, body=None
            ) from None
        except Exception as e:
            raise APIConnectionError(
                f"failed to connect to vartaloop STT ({type(e).__name__})"
            ) from None
        return ws

    def _process_stream_event(self, data: dict) -> None:
        msg_type = data.get("type")
        if msg_type == "ready":
            # {"type":"ready","sample_rate":16000,"chunk_ms":560,"kernel":…} — informational.
            self._mark_provider_progress()
            return
        if msg_type == "partial":
            text = data.get("text") or ""
            if not text:
                return
            self._mark_provider_progress()
            if not self._speaking:
                self._speaking = True
                self._event_ch.send_nowait(
                    stt.SpeechEvent(type=stt.SpeechEventType.START_OF_SPEECH)
                )
            self._event_ch.send_nowait(
                stt.SpeechEvent(
                    type=stt.SpeechEventType.INTERIM_TRANSCRIPT,
                    request_id=self._request_id,
                    alternatives=[
                        stt.SpeechData(language=self._opts.language, text=text)
                    ],
                )
            )
        elif msg_type == "final":
            text = data.get("text") or ""
            self._mark_provider_progress()
            self._event_ch.send_nowait(
                stt.SpeechEvent(
                    type=stt.SpeechEventType.FINAL_TRANSCRIPT,
                    request_id=self._request_id,
                    alternatives=[
                        stt.SpeechData(language=self._opts.language, text=text)
                    ],
                )
            )
            # The server commits a turn only when we ask (finalize); END_OF_SPEECH pairs with it.
            if self._speaking:
                self._speaking = False
                self._event_ch.send_nowait(
                    stt.SpeechEvent(type=stt.SpeechEventType.END_OF_SPEECH)
                )
        elif msg_type == "error":
            status = data.get("status", -1)
            message = data.get("error", "vartaloop STT error")
            code = int(status) if str(status).isdigit() else -1
            # 503 = no free stream slot: retryable so the framework reconnects.
            raise APIStatusError(message=str(message), status_code=code)
        else:
            logger.debug("ignoring unexpected vartaloop STT message: %s", msg_type)

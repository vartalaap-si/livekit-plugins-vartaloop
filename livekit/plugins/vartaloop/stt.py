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
JSON — a ``partial`` every time more has been understood and a ``final`` when an utterance is over.

The server listens for the end of speech itself: after ``endpointing_ms`` of silence the ``final``
is there, computed while the pause was still going on. An ``AgentSession`` can therefore start the
LLM on the complete sentence while its own VAD and turn detector are still making up their minds —
the same arrangement as with Deepgram. The framework's *flush* at the end of a turn is still
honoured (:attr:`STTCapabilities.manual_flush`): it becomes a ``{"type":"finalize"}``, which brings
whatever no ``final`` has carried yet, usually nothing. With ``endpointing_ms=0`` that flush is the
only thing that ends an utterance, as it was with older servers.

One socket serves the whole conversation. If it breaks, the stream reconnects and sends again the
audio no ``final`` has covered, so a restart of the server in mid-sentence costs no words.

``recognize()`` sends a whole recording to ``POST /v1/stt``. The constructor mirrors
``deepgram.STT`` so the two are drop-in alternatives in ``agent.py``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import time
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
    APITimeoutError,
    LanguageCode,
    stt,
    utils,
)
from livekit.agents.types import NOT_GIVEN, NotGivenOr
from livekit.agents.utils import AudioBuffer, is_given
from livekit.agents.voice.io import TimedString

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
RECOGNIZE_PATH = "/v1/stt"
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

#: Audio goes out in pieces this long. The server acts on every 32 ms, so longer pieces only add delay.
FRAME_MS = 20
#: The most audio kept to be sent again after a broken connection.
REPLAY_MAX_S = 30
#: How often a stream reports the audio it has sent (``RECOGNITION_USAGE``).
USAGE_EVERY_S = 5.0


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
    endpointing_ms: int = 0

    def headers(self) -> dict[str, str]:
        h = {"User-Agent": USER_AGENT}
        if self.api_key:
            h["x-api-key"] = self.api_key
        return h

    def recognize_url(self, language: str) -> str:
        """The ``http(s)://…/v1/stt?…`` URL for one whole recording."""
        base = self.base_url.removesuffix(STREAM_PATH)
        if base.startswith("ws"):
            base = "http" + base[len("ws") :]
        params = {"language": language, "script": self.script}
        if self.expect:
            params["expect"] = self.expect
        if self.verbatim:
            params["verbatim"] = "true"
        return f"{base.rstrip('/')}{RECOGNIZE_PATH}?{urlencode(params)}"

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
        if self.endpointing_ms:
            params["endpointing"] = str(self.endpointing_ms)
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
        endpointing_ms: int = 160,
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
            endpointing_ms: Silence after which the server ends an utterance and sends its
                ``final``. Defaults to 160. Shorter means a ``final`` at every breath; longer keeps
                sentences together and answers later. 0 leaves it to the framework's flush.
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
                aligned_transcript="word",
                # At the end of a turn the framework may ask for what is still open. The server
                # normally ended the utterance long before, and answers that nothing is.
                manual_flush=True,
            )
        )
        if sample_rate not in SUPPORTED_SAMPLE_RATES:
            raise ValueError(
                f"sample_rate must be one of {SUPPORTED_SAMPLE_RATES}, got {sample_rate}"
            )
        if script not in VSTTScripts:
            raise ValueError(f"script must be one of {VSTTScripts}, got {script!r}")
        if endpointing_ms < 0:
            raise ValueError(f"endpointing_ms must be 0 (off) or more, got {endpointing_ms}")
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
            endpointing_ms=endpointing_ms,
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
        lang = language if is_given(language) else self._opts.language
        wav = rtc.combine_audio_frames(buffer).to_wav_bytes()
        try:
            async with self._ensure_session().post(
                self._opts.recognize_url(lang),
                data=wav,
                headers={**self._opts.headers(), "Content-Type": "audio/wav"},
                timeout=aiohttp.ClientTimeout(total=30, sock_connect=conn_options.timeout),
            ) as res:
                body = await res.json(content_type=None)
                if res.status != 200:
                    raise APIStatusError(
                        message=str((body or {}).get("error", res.reason)),
                        status_code=res.status,
                        request_id=None,
                        body=body,
                    )
        except asyncio.TimeoutError:
            raise APITimeoutError() from None
        except (aiohttp.ClientError, ValueError) as e:
            raise APIConnectionError(f"vartaloop STT: {type(e).__name__}") from e
        return stt.SpeechEvent(
            type=stt.SpeechEventType.FINAL_TRANSCRIPT,
            alternatives=[_speech_data(lang, body, 0.0)],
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


def _speech_data(language: str, data: dict, offset: float) -> stt.SpeechData:
    """A ``partial`` or ``final`` of the server; ``offset`` turns its clock into the session's."""
    words = data.get("words") or []
    return stt.SpeechData(
        language=LanguageCode(language),
        text=data.get("text") or "",
        start_time=(words[0]["start_ms"] / 1000 + offset) if words else 0.0,
        end_time=(words[-1]["end_ms"] / 1000 + offset) if words else 0.0,
        confidence=data.get("confidence") or 0.0,
        words=[
            TimedString(
                text=w["word"],
                start_time=w["start_ms"] / 1000 + offset,
                end_time=w["end_ms"] / 1000 + offset,
                confidence=w.get("confidence", NOT_GIVEN),
                start_time_offset=offset,
            )
            for w in words
        ]
        or None,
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
        self._pieces = utils.audio.AudioByteStream(
            sample_rate=opts.sample_rate,
            num_channels=NUM_CHANNELS,
            samples_per_channel=opts.sample_rate * FRAME_MS // 1000,
        )
        # Audio no final has covered yet, to be sent again if the connection breaks.
        self._bytes_per_ms = opts.sample_rate * 2 // 1000
        self._open_audio = bytearray()
        self._open_from_ms = 0.0  # where it starts, on the connection's clock (0 = its first sample)
        self._connected_at_ms = 0.0  # the connection's first sample, on the framework's clock
        self._flushing = False  # a finalize the server has not answered yet
        self._unreported_s = 0.0
        self._reported_at = time.monotonic()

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
        # The framework's clock for this run starts at the next frame it hands over (see
        # RecognizeStream.start_time_offset); audio sent again was spoken before that.
        self._open_from_ms = 0.0
        self._connected_at_ms = -len(self._open_audio) / self._bytes_per_ms

        @utils.log_exceptions(logger=logger)
        async def send_task(ws: aiohttp.ClientWebSocketResponse) -> None:
            nonlocal closing_ws
            try:
                # what the previous connection left open
                if self._open_audio:
                    await ws.send_bytes(bytes(self._open_audio))
                if self._flushing:
                    await ws.send_str(self._FINALIZE_MSG)
                async for data in self._input_ch:
                    # Everything taken from the channel is remembered before the first await, so a
                    # connection that breaks here loses nothing.
                    flush = not isinstance(data, rtc.AudioFrame)
                    if isinstance(data, rtc.AudioFrame):
                        frames = self._pieces.write(data.data.tobytes())
                    else:
                        frames = self._pieces.flush()
                    pcm = b"".join(f.data.tobytes() for f in frames)
                    self._keep(pcm)
                    self._flushing = self._flushing or flush
                    if pcm:
                        await ws.send_bytes(pcm)
                        self._unreported_s += len(pcm) / self._bytes_per_ms / 1000
                    if flush:
                        await ws.send_str(self._FINALIZE_MSG)
                    if time.monotonic() - self._reported_at >= USAGE_EVERY_S:
                        self._report_usage()

                # input_ch closed (end_input): the server sends the last final and closes.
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
                # after a change of options: the new connection starts with the audio still open
                self._connected_at_ms += self._open_from_ms
                self._open_from_ms = 0.0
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
                self._report_usage()
                if ws is not None:
                    await ws.close()

    def _keep(self, pcm: bytes) -> None:
        """Remember audio until a final covers it (at most REPLAY_MAX_S of it)."""
        self._open_audio += pcm
        over = len(self._open_audio) - REPLAY_MAX_S * 1000 * self._bytes_per_ms
        if over > 0:
            self._forget(over)

    def _forget(self, n: int) -> None:
        n = min(len(self._open_audio), n - n % 2)
        del self._open_audio[:n]
        self._open_from_ms += n / self._bytes_per_ms

    def _report_usage(self) -> None:
        self._reported_at = time.monotonic()
        if self._unreported_s <= 0:
            return
        self._event_ch.send_nowait(
            stt.SpeechEvent(
                type=stt.SpeechEventType.RECOGNITION_USAGE,
                request_id=self._request_id,
                recognition_usage=stt.RecognitionUsage(audio_duration=self._unreported_s),
            )
        )
        self._unreported_s = 0.0

    async def _connect_ws(self) -> aiohttp.ClientWebSocketResponse:
        try:
            ws = await asyncio.wait_for(
                self._session.ws_connect(self._opts.ws_url(), headers=self._opts.headers()),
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

    def _start_speaking(self) -> None:
        if not self._speaking:
            self._speaking = True
            self._event_ch.send_nowait(stt.SpeechEvent(type=stt.SpeechEventType.START_OF_SPEECH))

    def _process_stream_event(self, data: dict) -> None:
        msg_type = data.get("type")
        offset = self.start_time_offset + self._connected_at_ms / 1000
        if msg_type == "ready":
            # {"type":"ready","sample_rate":16000,"endpointing":160,"kernel":…} — informational.
            self._mark_provider_progress()
        elif msg_type == "speech_started":
            self._mark_provider_progress()
            self._start_speaking()
        elif msg_type == "partial":
            if not data.get("text"):
                return
            self._mark_provider_progress()
            self._start_speaking()
            self._event_ch.send_nowait(
                stt.SpeechEvent(
                    type=stt.SpeechEventType.INTERIM_TRANSCRIPT,
                    request_id=self._request_id,
                    alternatives=[_speech_data(self._opts.language, data, offset)],
                )
            )
        elif msg_type == "final":
            self._mark_provider_progress()
            if data.get("end_ms") is not None:
                covered = (data["end_ms"] - self._open_from_ms) * self._bytes_per_ms
                if covered > 0:
                    self._forget(int(covered))
            else:  # an older server says nothing about where its text ends
                self._forget(len(self._open_audio))
            if data.get("from_finalize", True):
                self._flushing = False
            self._event_ch.send_nowait(
                stt.SpeechEvent(
                    type=stt.SpeechEventType.FINAL_TRANSCRIPT,
                    request_id=self._request_id,
                    alternatives=[_speech_data(self._opts.language, data, offset)],
                )
            )
            if self._speaking:
                self._speaking = False
                self._event_ch.send_nowait(stt.SpeechEvent(type=stt.SpeechEventType.END_OF_SPEECH))
        elif msg_type == "error":
            status = data.get("status", -1)
            message = data.get("error", "vartaloop STT error")
            code = int(status) if str(status).isdigit() else -1
            # 503 = no free stream slot: retryable so the framework reconnects.
            raise APIStatusError(message=str(message), status_code=code)
        else:
            logger.debug("ignoring unexpected vartaloop STT message: %s", msg_type)

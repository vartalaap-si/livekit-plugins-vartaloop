# livekit-plugins-vartaloop

[Vartaloop](https://vartaloop.ai) text-to-speech for [LiveKit Agents](https://docs.livekit.io/agents/): Hinglish and
Indian-language voices (model `narad`), streamed from the first 80 ms frame. This repository is the development home of
the plugin that ships in [livekit/agents](https://github.com/livekit/agents) as `livekit-plugins/livekit-plugins-vartaloop`.

```bash
pip install livekit-plugins-vartaloop
export VARTALOOP_API_KEY=vt_live_…        # from https://tts.vartaloop.ai
```

```python
from livekit.agents import AgentSession
from livekit.plugins import vartaloop

tts = vartaloop.TTS(voice="saanvi", expression="neutral", digits="auto")
tts.prewarm()                               # open the WebSocket before the first turn
session = AgentSession(stt=..., llm=..., tts=tts)
```

## How it streams

| path | transport | what happens |
|---|---|---|
| `tts.stream()` (what `AgentSession` uses) | one pooled `WS /v1/tts/stream` per agent, reopened every 5 min | text is cut into sentences as the LLM produces it; every sentence is sent at once as its own utterance; the server serves them in order and streams the PCM of each back, so sentence N+1 is synthesised while N plays |
| `tts.synthesize(text)` | `POST /v1/tts`, chunked | the body is forwarded chunk by chunk as it arrives |

Nothing buffers a whole utterance. The first frame of every utterance (80 ms, 3 840 bytes) goes to the emitter the moment
it lands; the emitter starts with a 20 ms frame. Output is 16-bit PCM, mono, 24 kHz.

## Options

Constructor arguments; every one of them is also a keyword of `tts.update_options(...)` and applies from the next
sentence without reconnecting.

| option | default | API field | notes |
|---|---|---|---|
| `voice` | `saanvi` | `voice` | any id from `GET /v1/voices` (`await tts.list_voices()`); the voice decides the language and the model. `hx_…` and `x_…` are the expressive voices (below) |
| `model` | `narad` | — | the model family; reported as `tts.model`, the server picks the model from the voice |
| `expression` | `neutral` | `style` | `neutral` sends nothing; `excited`, `sad`, `whisper` on the voices that carry them; on an expressive voice a mood tag (any of the 82 moods) |
| `digits` | `auto` | `digits` | `hi`, `mixed`, `en`, `auto` (Hinglish voices) |
| `speed` | voice's pace | `speed` | 0.5–2.0, pitch preserved |
| `temperature` | server 0.3 | `temperature` | 0–2 |
| `seed` | random | `seed` | reproducible audio |
| `postfx` | server on | `postfx` | the loudness / high-pass / limiter chain |
| `profile` | `default` | `profile` | `telephony` for 8 kHz mu-law delivery |
| `roman_hindi` | server `auto` | `roman_hindi` | `off` reads Latin words as written instead of as Roman Hindi |
| `raw` | `False` | `raw` | skip the normaliser |
| `api_key` | `$VARTALOOP_API_KEY` | `Authorization: Bearer` | never logged; handshake errors are redacted |
| `base_url` | `https://api.vartaloop.ai` | | |
| `tokenizer` | `tokenize.basic.SentenceTokenizer()` | | ends sentences on `.?!` and the Devanagari danda |

Errors: a `503` (every worker busy; the server adds `Retry-After`) and `5xx` are retryable and the framework retries per
its `APIConnectOptions`; `400` (bad text, voice, expression), `401`/`403` (key), `402` (credits) and `413` are not.

## Expressive voices

`hx_…` (Hinglish v5 Expressive, e.g. `hx_bela`) and `x_…` (English (US) Expressive, e.g. `x_becca`) take moods, sounds and pauses
as tags in the text: `<warm> … </warm>`, `<laughs>`, `<pause>`. Have the LLM write them. The plugin reopens a mood in every sentence
until its closing tag, never sends a tag on its own (the API refuses a message of only tags), and still speaks a sound after the
last sentence. On other voices the tags are removed. Through `stream()` first audio matches a direct WebSocket call (p50 ~70 ms
on `hx_bela`, ~62 ms on `x_becca` from India).

## Speech to text

The plugin also exports `vartaloop.STT`, a streaming recognizer that talks to a `vstt-server` (`WS /v1/stt/stream`):

```python
from livekit.plugins import vartaloop

# base_url defaults to $VARTALOOP_STT_URL or ws://localhost:8090; api_key to $VARTALOOP_STT_API_KEY
stt = vartaloop.STT(language="hi", interim_results=True)
session = AgentSession(stt=stt, llm=..., tts=...)
```

It streams 16 kHz PCM and emits interim transcripts, and finals with word times and confidence. `language="hi"` transcribes
Hindi and Hinglish. `stt.recognize(...)` sends a whole recording to `POST /v1/stt`.

The server ends an utterance itself after `endpointing_ms` of silence (160 by default) and has the final ready at that moment,
so the session's LLM can start on the complete sentence while the VAD and the turn detector are still deciding. The
framework's flush at the end of a turn still works (`manual_flush=True`) and brings whatever no final has carried yet. With
`endpointing_ms=0` only that flush ends an utterance; that is also how the plugin talks to servers older than this option.

If the connection breaks, the stream reconnects and sends again the audio no final has covered, so no words are lost. For a
server that stays away, put the recognizer in the framework's `stt.FallbackAdapter` with a second one behind it.

The `examples/livekit-voice-agent/` demo switches between this and Deepgram from the web page.

## Examples

- `examples/agent.py` — a room agent speaking Hinglish (`python examples/agent.py console`).
- `examples/say.py` — one sentence to a WAV file.

## Benchmark

`bench/bench.py` compares the plugin with raw REST and raw WebSocket calls to the same API from the same machine,
interleaved per iteration so network drift hits every path alike. From a Mac on a home connection to `api.vartaloop.ai`
(Mumbai), 2026-11-08, 8 iterations, warm prefill cache. TTFA is the time from the request to the first audio bytes
reaching the caller; E2E to the last byte.

| path | text | TTFA p50 ms | TTFA p95 ms | E2E p50 ms | audio s | plugin − raw TTFA p50 ms |
|---|---|---|---|---|---|---|
| rest/raw | 1s | 42.2 | 44.4 | 327 | 2.92 |  |
| rest/plugin | 1s | 44.4 | 50.8 | 350 | 3.17 | +2.1 |
| rest/raw | 3s | 46.1 | 47.9 | 1477 | 14.72 |  |
| rest/plugin | 3s | 46.9 | 50.3 | 1506 | 15.05 | +1.5 |
| ws/raw | 1s | 40.8 | 52.7 | 326 | 2.96 |  |
| ws/plugin | 1s | 44.3 | 54.4 | 328 | 2.96 | +3.2 |
| ws/raw | 3s | 40.5 | 46.9 | 1462 | 15.00 |  |
| ws/plugin | 3s | 45.5 | 56.9 | 1524 | 15.04 | +4.9 |

The plugin adds 1.5 to 5 ms of time-to-first-audio over the raw call on the same transport; the server's own first audio
arrives after 40 to 45 ms including the network. Nothing in the plugin buffers: the server's first 80 ms frame goes to
the emitter as it lands, and the emitter's first frame is 20 ms.

Sustained throughput, N streams in one process each speaking the 3-sentence text back to back for 20 s, pool warmed
(a plugin in production has its connections open before a burst):

| path | streams | utterances | audio s / wall s | RTF per stream | TTFA p50 ms | TTFA p95 ms |
|---|---|---|---|---|---|---|
| ws/raw | 8 | 34 | 23.0 | 0.337 | 66 | 74 |
| ws/plugin | 8 | 32 | 23.6 | 0.337 | 72 | 81 |
| ws/raw | 16 | 48 | 28.0 | 0.567 | 82 | 103 |
| ws/plugin | 16 | 48 | 28.4 | 0.560 | 93 | 116 |

Audio produced per wall second is the same through the plugin as raw; under load the plugin's TTFA sits 6 to 11 ms above
raw at p50 and 7 to 13 ms at p95, the cost of running 16 sentence tokenizers and emitters on one event loop. A first
run without the warm round showed p95 of 0.5 to 1.2 s on the plugin path: that was the connection pool opening N sockets
one at a time under its lock when all streams start cold, not buffering, and is why `prewarm()` exists.

Raw numbers: `bench/RESULTS.md`, `bench/RESULTS-throughput.md`, `bench/results*.json`.

## Development

The upstream layout is mirrored here (`livekit/plugins/vartaloop`, `tests/`). Lint and type-check as upstream does:

```bash
ruff format . && ruff check . && mypy livekit
pytest tests --plugin vartaloop     # inside the livekit/agents workspace
```

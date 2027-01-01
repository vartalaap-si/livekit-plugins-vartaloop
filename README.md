# Vartaloop plugins for LiveKit Agents

[Vartaloop](https://vartaloop.ai) speech-to-text and text-to-speech for [LiveKit Agents](https://docs.livekit.io/agents/),
in Python and Node.js: Hindi, Hinglish and English.

The plugins are developed here. Install them from this repository until they are part of LiveKit's own releases
([livekit/agents#8449](https://github.com/livekit/agents/pull/8449),
[livekit/agents-js#2958](https://github.com/livekit/agents-js/pull/2958)). The package and import names are the ones they
will have there. One thing is only here so far: the mood and sound [tags of the expressive voices](#expressive-voices).

## Install

Python 3.10 and livekit-agents 1.9.8, or newer:

```bash
pip install "livekit-plugins-vartaloop @ git+https://github.com/vartalaap-si/livekit-plugins-vartaloop@v1.9.8"
```

Node.js 22 and @livekit/agents 1.12.1, or newer:

```bash
npm install https://github.com/vartalaap-si/livekit-plugins-vartaloop/releases/download/v1.9.8/livekit-agents-plugin-vartaloop-1.12.2.tgz
```

Speech-to-text is in alpha and has keys of its own, opened one organisation at a time
([ask for access](https://vartaloop.ai/#contact)). The key for text-to-speech comes from https://tts.vartaloop.ai.

```bash
export VARTALOOP_API_KEY=…          # text-to-speech
export VARTALOOP_STT_API_KEY=…      # speech-to-text
```

## Use

```python
from livekit.agents import AgentSession
from livekit.plugins import vartaloop

session = AgentSession(
    stt=vartaloop.STT(language="hi"),
    llm=...,
    tts=vartaloop.TTS(voice="hx6_bela"),
)
```

```typescript
import { AgentSession } from '@livekit/agents';
import * as vartaloop from '@livekit/agents-plugin-vartaloop';

const session = new AgentSession({
  stt: new vartaloop.STT({ language: 'hi' }),
  llm,
  tts: new vartaloop.TTS({ voice: 'hx6_bela' }),
});
```

`examples/agent.py` and `js/examples/agent.ts` are complete agents (`python examples/agent.py console` talks to it through your
microphone), and `examples/say.py` writes one sentence to a WAV file.

The guides take you from the keys to an agent on the phone, with recipes for phone numbers, English and push to talk:
[Python](https://docs.vartaloop.ai/guides/livekit-python/), [Node.js](https://docs.vartaloop.ai/guides/livekit-node/).

Node.js has the same options in camelCase (`endpointing_ms` is `endpointingMs`), see [js/README.md](js/README.md).

## Speech-to-text

One WebSocket per conversation. Interim transcripts come back while the user speaks, and a final one at every pause, with
word times and confidence. `stt.recognize(...)` sends one recording of up to 2 minutes instead.

| option | default | |
|---|---|---|
| `language` | `hi` | `hi` for Hindi and Hinglish, English words included; `en` for English; `auto` for callers who may speak either |
| `script` | `native` | `native` writes Hindi in Devanagari and English in Latin letters; `roman` and `deva` write everything in one of them |
| `endpointing_ms` | `160` | the pause after which the final transcript is sent. At 160 ms it is there before the session's turn detection decides to answer. With `turn_detection="stt"` the same pause ends the turn: use a longer one, 500 or more. `0` is for [push to talk](#push-to-talk) |
| `expect` | `free` | `digits`, `amount`, `date` or `time` when that is what the agent has asked for; it decides how numbers are written |
| `verbatim` | `False` | keep numbers as words |
| `interim_results` | `True` | emit interim transcripts |
| `api_key` | `$VARTALOOP_STT_API_KEY`, else `$VARTALOOP_API_KEY` | never logged |
| `base_url` | `https://api.vartaloop.ai` | |

`stt.update_options(expect="digits")` applies at once, for the moment the agent asks for a phone number. A change of
`language`, `script`, `endpointing_ms` or `verbatim` opens a new connection, which takes over the utterance in progress.

Audio is sent frame by frame at the rate it comes in and is resampled on the server, so nothing waits in a resampler or a
buffer. If the connection breaks, the stream reconnects and sends again what no final transcript has covered, so no words
are lost. For a service that stays away, put the plugin in LiveKit's `stt.FallbackAdapter` with a second one behind it.

### Push to talk

When a button ends the turn, let nothing else end it. The whole turn then comes back as one transcript:

```python
session = AgentSession(
    stt=vartaloop.STT(language="hi", endpointing_ms=0),
    llm=...,
    tts=vartaloop.TTS(voice="hx6_bela"),
    turn_handling={"turn_detection": "manual", "endpointing": {"min_delay": 0}},
)
# the button goes down: session.interrupt(), session.clear_user_turn(), session.input.set_audio_enabled(True)
# the button comes up:  session.input.set_audio_enabled(False), session.commit_user_turn()
```

Without `min_delay: 0` LiveKit waits half a second after the button as well.

## Text-to-speech

`stream()`, which `AgentSession` uses, cuts the reply into sentences as the LLM writes it and sends each one at once over
one pooled WebSocket; the server speaks them in order, so the next sentence is made while the current one plays.
`synthesize(text)` is one `POST /v1/tts`. Every 80 ms piece of audio is passed on the moment it lands.

Every option is also a keyword of `tts.update_options(...)` and applies from the next sentence, without reconnecting
(`sample_rate` is fixed for the life of the TTS).

| option | default | |
|---|---|---|
| `voice` | `saanvi` | any id from `await tts.list_voices()`. The voice decides the language: Hinglish text to a Hinglish voice, English text to an English one. `hx6_…` and `x_…` are [expressive](#expressive-voices) |
| `expression` | `neutral` | `excited`, `sad` or `whisper` on the voices that carry them; on an expressive voice any mood |
| `digits` | `auto` | how a Hinglish voice reads digits: `hi`, `en`, `mixed` (codes in English, amounts in Hindi) or `auto` |
| `speed` | the voice's pace | 0.5 to 2.0, the pitch stays |
| `sample_rate` | `24000` | `16000` or `8000` are resampled on the server |
| `profile` | `default` | `telephony` shapes the sound for 8 kHz phone lines |
| `roman_hindi` | `auto` | `off` reads Latin words as written instead of as Hindi typed in Latin letters |
| `temperature`, `seed` | 0.3, random | sampling noise, and a fixed seed for the same audio every time |
| `postfx` | on | loudness, high-pass and limiter |
| `raw` | `False` | skip the text normaliser |
| `api_key` | `$VARTALOOP_API_KEY` | never logged |
| `base_url` | `https://api.vartaloop.ai` | |
| `tokenizer` | LiveKit's basic one | ends a sentence on `. ? !` and the danda `।` |
| `model` | `narad` | a name for metrics; the voice picks the model on the server |

When the user interrupts, the plugin drops its connection, which stops the server at once, and opens the next one in the
same moment, so the next reply does not wait for it.

A `503` (every worker busy), `408`, `429` and `5xx` are retried by LiveKit. `400` (text, voice or option), `401`/`403` (key),
`402` (credits) and `413` are not.

## Expressive voices

`hx6_…` (Hinglish v6, for example `hx6_bela` and `hx6_sahil`) and `x_…` (English (US), `x_becca` and `x_stanley`) take
direction in the text. Have the LLM write it:

```
<cheerful> Booking हो गई है! </cheerful> <chuckles> अब बस आना बाकी है।
```

A mood is a pair around words, a sound (`<laughs>`, `<sighs>`) or a pause (`<pause>`) is one tag. The guides list what each model
does well: [Hinglish v6](https://docs.vartaloop.ai/guides/expressive-hinglish-v6/) and
[English](https://docs.vartaloop.ai/guides/expressive-english/).

Each sentence is its own message to the server, so the plugin reopens a mood in every sentence until its closing tag, keeps
back a tag that the sentence cutter has left on its own and still speaks a sound after the last sentence. On the other voices
it removes the tags. `hx_…` is the earlier Hinglish v5; every `hx_<name>` is `hx6_<name>` in v6.

The transcript that LiveKit sends to your frontend is what the LLM wrote, tags included. `without_tags` leaves them out there:

```python
class Assistant(Agent):
    def transcription_node(self, text, model_settings):
        return vartaloop.without_tags(text)
```

```typescript
const assistant = Agent.create({
  instructions,
  transcriptionNode: (_ctx, text) => vartaloop.withoutTags(text),
});
```

## Latency

The plugins add nothing that can be told from chance. A final transcript comes 0.2 ms (Python) and 0.5 ms (Node.js) later than on
a raw WebSocket, and the first audio of a reply within 1.5 ms of the raw API's, both in the median.
[bench/README.md](bench/README.md) has the numbers and how they were measured.

## Development

```bash
pip install -e . pytest pytest-asyncio numpy ruff && pytest tests && ruff check && ruff format --check      # Python
cd js && npm install && npm test && npm run typecheck                                                       # Node.js
```

The layout is the one of LiveKit's repositories: `livekit/plugins/vartaloop` and `tests/` go to `livekit-plugins/livekit-plugins-vartaloop`
in livekit/agents, `js/` to `plugins/vartaloop` in livekit/agents-js.

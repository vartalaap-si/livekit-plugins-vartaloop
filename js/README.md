<!--
SPDX-FileCopyrightText: 2026 LiveKit, Inc.

SPDX-License-Identifier: Apache-2.0
-->

# Vartaloop plugin for LiveKit Agents, Node.js

[Vartaloop](https://vartaloop.ai) speech-to-text and text-to-speech for
[LiveKit Agents](https://docs.livekit.io/agents/): Hindi, Hinglish and English.

## Install

Node.js 22 and @livekit/agents 1.12.1, or newer:

```bash
npm install https://github.com/vartalaap-si/livekit-plugins-vartaloop/releases/download/v1.9.8/livekit-agents-plugin-vartaloop-1.12.2.tgz
```

Set `VARTALOOP_API_KEY` for text-to-speech. Speech-to-text is in alpha and has keys of its own: set that one as
`VARTALOOP_STT_API_KEY`.

## Use

```typescript
import { AgentSession } from '@livekit/agents';
import * as vartaloop from '@livekit/agents-plugin-vartaloop';

const session = new AgentSession({
  stt: new vartaloop.STT({ language: 'hi' }),
  llm,
  tts: new vartaloop.TTS({ voice: 'hx6_bela' }),
});
```

`examples/agent.ts` is a complete agent, and the [guide](https://docs.vartaloop.ai/guides/livekit-node/) takes you from the keys to
an agent on the phone.

## Speech-to-text

`stream()`, which `AgentSession` uses, keeps one WebSocket per conversation: interim transcripts come back while the user
speaks and a final one at every pause. `recognize()` sends one recording of up to 2 minutes.

| Option | Default | |
| --- | --- | --- |
| `language` | `'hi'` | `hi` for Hindi and Hinglish, `en` for English, `auto` for callers who may speak either |
| `script` | `'native'` | `native` writes Hindi in Devanagari and English in Latin letters, `roman` and `deva` write everything in one of them |
| `endpointingMs` | `160` | the pause after which the final transcript is sent. At 160 ms it is there before the session's turn detection decides to answer. With `turnDetection: 'stt'` the same pause ends the turn: use a longer one, 500 or more. With `turnDetection: 'manual'`, for push to talk, use `0`: the whole turn then comes back as one transcript when you commit it |
| `expect` | `'free'` | `digits`, `amount`, `date` or `time` when that is what the agent has asked for; it decides how numbers are written |
| `verbatim` | `false` | keep numbers as words |
| `interimResults` | `true` | emit interim transcripts |
| `apiKey` | `$VARTALOOP_STT_API_KEY`, else `$VARTALOOP_API_KEY` | |
| `baseUrl` | `'https://api.vartaloop.ai'` | |

`stt.updateOptions({ expect: 'digits' })` applies at once. A change of `language`, `script`, `endpointingMs` or `verbatim`
opens a new connection, which takes over the utterance in progress. If the connection breaks, the words that no final
transcript has covered yet are sent again on the next one.

## Text-to-speech

`stream()` cuts the reply into sentences as the LLM writes it and sends each one at once over a pooled WebSocket; the
server speaks them in order. `synthesize()` is one HTTP request. Every option can be changed with `tts.updateOptions(...)`
and applies from the next sentence, without reconnecting.

| Option | Default | |
| --- | --- | --- |
| `voice` | `'saanvi'` | the voice decides the language: Hinglish text to a Hinglish voice, English text to an English one. `hx6_…` and `x_…` are expressive |
| `expression` | `'neutral'` | `excited`, `sad` or `whisper` on the voices that carry them; on an expressive voice any mood |
| `digits` | `'auto'` | how a Hinglish voice reads digits: `hi`, `en`, `mixed` (codes in English, amounts in Hindi) or `auto` |
| `speed` | the voice's pace | 0.5 to 2.0, the pitch stays |
| `sampleRate` | `24000` | `16000` or `8000` are resampled on the server; fixed for the life of the TTS |
| `profile` | `'default'` | `telephony` shapes the sound for 8 kHz phone lines |
| `romanHindi` | `'auto'` | `off` reads Latin words as written instead of as Hindi typed in Latin letters |
| `temperature`, `seed` | 0.3, random | sampling noise, and a fixed seed for the same audio every time |
| `postfx` | on | loudness, high-pass and limiter |
| `raw` | `false` | skip the text normaliser |
| `apiKey` | `$VARTALOOP_API_KEY` | |
| `baseUrl` | `'https://api.vartaloop.ai'` | |
| `chunkTimeout` | `10000` | milliseconds to wait for the next message of a sentence before it is tried again on a new connection |
| `model` | `'narad'` | a name for metrics; the voice picks the model on the server |

The expressive voices take moods, sounds and pauses as tags in the text: `<cheerful> … </cheerful>`, `<chuckles>`, `<pause>`.
The [repository's README](https://github.com/vartalaap-si/livekit-plugins-vartaloop#expressive-voices) explains them.
`transcriptionNode: (_ctx, text) => vartaloop.withoutTags(text)` in the agent keeps them off the caller's screen.

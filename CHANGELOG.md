# Changelog

## 1.9.8 — unreleased (Node.js 1.12.2)

Needs `livekit-agents` 1.9.8 or `@livekit/agents` 1.12.1, or newer.

- **Speech-to-text, now in Node.js too.** `STT` talks to the public API (`https://api.vartaloop.ai`): Hindi, Hinglish and English, interim transcripts while the user speaks, a final one at every pause with word times, `expect` for the moment the agent asks for a number, `recognize()` for one recording. Audio is sent at the rate it comes in and is resampled on the server; before, a resampler on the client held finals back by up to 80 ms.
- **Hinglish v6 voices** (`hx6_…`) are expressive like `x_…`: moods, sounds and pauses as tags in the text. That holds for every `hx6_` voice, not only for the ones ending `_x` and `_x_en`.
- **No wait after an interruption.** The next connection is opened in the moment the old one is dropped. At 40 ms round trip the next reply starts after 44 ms instead of 170 ms.
- **16 and 8 kHz output** with `sample_rate` (`sampleRate`), resampled on the server.
- **Node.js: the first sound comes 18 ms earlier**, and more on a busy server. Audio is passed on in frames of 20 ms instead of 100, so it no longer waits for the server's third message.
- Node.js: a Hindi reply is spoken sentence by sentence. The danda (`।`) did not end a sentence there, so the whole reply waited for the LLM to finish.
- Node.js: the package builds on its own (`cd js && npm install && npm run build`).
- A sentence of punctuation alone (`...`) no longer fails the reply, and neither does one that the server breaks off in the middle: the next sentence follows.
- `without_tags` (`withoutTags`) keeps the tags of the expressive voices out of the transcript on the user's screen.
- Push to talk: with `endpointing_ms=0` (`endpointingMs: 0`) the whole turn comes back as one transcript when it is committed.
- `roman_hindi` (`romanHindi`): `auto` or `off`.
- 408 and 429 are retried like 5xx; the other 4xx still fail at once.

Changed in `STT`: `$VARTALOOP_STT_URL` and the default `ws://localhost:8090` are gone, pass `base_url` for another server. `sample_rate` is gone, it has nothing left to do. The key is `$VARTALOOP_STT_API_KEY`, else `$VARTALOOP_API_KEY`.

## 1.8.13 — 2026-11-21

- In step with the plugin in livekit/agents#8449 and livekit/agents-js#2958, now on `livekit-agents` 1.8.13 (Node: `@livekit/agents` 1.10.0).
- A server error that ends only its utterance fails the stream but keeps the pooled WebSocket, so the retry does not pay a new handshake; the socket is dropped when another sentence was already sent on it.

## 1.8.11 — 2026-11-07

- First release: `TTS` with `synthesize()` over `POST /v1/tts` and `stream()` over a pooled `WS /v1/tts/stream`, one utterance per sentence, `prewarm()`, `update_options()` for every server parameter.

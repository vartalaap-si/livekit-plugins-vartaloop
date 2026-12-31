# Changelog

## Unreleased

- New `STT`: a streaming speech-to-text recognizer for a `vstt-server` (`WS /v1/stt/stream`). Streams 16 kHz PCM and emits interim and final transcripts; the server does no endpointing, so it advertises `manual_flush=True` and the agent's VAD and turn detector drive finalize. Constructor mirrors the other plugins (`language`, `interim_results`, `sample_rate`, `base_url` / `$VARTALOOP_STT_URL`, `api_key` / `$VARTALOOP_STT_API_KEY`). Exported as `vartaloop.STT`.
- Expressive-voice detection now also covers the v6 "live" voices: `hx6_<name>_x` (Hindi) and `hx6_<name>_x_en` (English) take the same mood, pause and sound tags as the v5 `hx_…` / `x_…` voices; a plain `hx6_<name>` voice is non-expressive and has tags stripped.
- Expressive voices: `hx_…` (Hinglish v5 Expressive) and `x_…` (English (US) Expressive). Mood tags that span sentences are reopened in every sentence, a tag cut off on its own is never sent (the API refuses it), and a sound after the last sentence is still spoken. On these voices `expression` is sent as a mood tag (any of the 82 moods), never as `style`. Other voices have the tags removed instead of reading them aloud.
- New option `roman_hindi` (`romanHindi` in Node): `auto` or `off`.
- 408 and 429 responses are now retried, like 5xx; the other 4xx still fail at once (same change as in livekit/agents#8449 and livekit/agents-js#2958).

## 1.8.13 — 2026-11-21

- In step with the plugin in livekit/agents#8449 and livekit/agents-js#2958, now on `livekit-agents` 1.8.13 (Node: `@livekit/agents` 1.10.0).
- A server error that ends only its utterance fails the stream but keeps the pooled WebSocket, so the retry does not pay a new handshake; the socket is dropped when another sentence was already sent on it.

## 1.8.11 — 2026-11-07

- First release: `TTS` with `synthesize()` over `POST /v1/tts` and `stream()` over a pooled `WS /v1/tts/stream`, one utterance per sentence, `prewarm()`, `update_options()` for every server parameter.

# Latency

What the plugins add to the API, measured beside the API itself from the same machine.

## Speech-to-text

Every recording is streamed at the pace of speech, over a raw WebSocket and through the plugin at the same time, each at its
own moment inside the frame period. The server ran on the same machine, so that no network hides the difference. 20 recordings
of Hindi and Hinglish, 8 kHz, 20 ms frames. How much later than on the raw connection the final transcript comes:

| | median | 90th percentile |
|---|---|---|
| Python | +0.2 ms | +6.9 ms |
| Node.js | +0.5 ms | +10.6 ms |
| a second raw connection, for comparison | −0.1 to +0.3 ms | +6.7 ms |

Before 1.9.8 the Python plugin resampled on the client, which held the last words back: +82.5 ms in the 90th percentile.

## Text-to-speech

From the request to the first audio of one sentence, median, from a Mac on a home connection to `api.vartaloop.ai` (Mumbai),
2 January 2027:

| | raw API | plugin |
|---|---|---|
| Python, WebSocket | 57.9 ms | 59.0 ms |
| Python, HTTP | 52.7 ms | 52.5 ms |
| Node.js, WebSocket | 55.9 ms, and 57.3 ms on a second connection | 54.9 ms |

Before 1.9.8 the Node.js plugin passed audio on in frames of 100 ms and held one back: the first sound came 18 ms after the raw
API's, and later still on a busy server.

```bash
VARTALOOP_API_KEY=… python bench/bench.py --skip-throughput
cd js && npm run build && VARTALOOP_API_KEY=… node scripts/bench.mjs
```

**After an interruption** the next connection is already open: at 40 ms round trip the next reply starts after 44 ms. Opening it
only then, as before 1.9.8, took 170 ms.

**Many streams at once**, 8 and 16 in one process: [RESULTS-throughput.md](RESULTS-throughput.md), 8 November 2026. Audio per
second is the same through the plugin as without it. [RESULTS.md](RESULTS.md) is the first latency run, of the same day.

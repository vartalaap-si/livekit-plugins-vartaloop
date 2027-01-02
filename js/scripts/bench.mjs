// SPDX-FileCopyrightText: 2026 LiveKit, Inc.
//
// SPDX-License-Identifier: Apache-2.0
// Time to the first audio of one sentence: the raw WebSocket against the plugin. A connection stays with the server it
// was given, and servers differ by more than the plugin costs: so both get new connections again and again, and a second
// raw connection shows how much of a difference is chance.
//   npm run build && VARTALOOP_API_KEY=… node scripts/bench.mjs [connections] [sentences on each]
import { initializeLogger } from '@livekit/agents';
import { WebSocket } from 'ws';
import { TTS } from '../dist/index.js';

const TEXT = 'नमस्ते, आपका loan approve हो गया है।';
const BASE = process.env.VARTALOOP_BASE_URL ?? 'https://api.vartaloop.ai';
const [connections, sentences] = [Number(process.argv[2] ?? 8), Number(process.argv[3] ?? 3)];
initializeLogger({ pretty: false, level: 'warn' });

const openRaw = async () => {
  const ws = new WebSocket(`${BASE.replace('http', 'ws')}/v1/tts/stream`, {
    headers: { Authorization: `Bearer ${process.env.VARTALOOP_API_KEY}` },
  });
  await new Promise((resolve, reject) => ws.once('open', resolve).once('error', reject));
  const speak = () =>
    new Promise((resolve, reject) => {
      const start = performance.now();
      let first;
      const onMessage = (data, isBinary) => {
        if (isBinary) first ??= performance.now() - start;
        else {
          const event = JSON.parse(data.toString());
          if (event.type !== 'end' && event.type !== 'error') return;
          ws.off('message', onMessage);
          event.type === 'end' ? resolve(first) : reject(new Error(event.error));
        }
      };
      ws.on('message', onMessage);
      ws.send(JSON.stringify({ text: TEXT, voice: 'saanvi', format: 'pcm16', digits: 'auto' }));
    });
  return { speak, close: () => ws.close() };
};
const openPlugin = async () => {
  const tts = new TTS({ voice: 'saanvi' });
  const speak = async () => {
    const start = performance.now();
    const stream = tts.stream();
    stream.pushText(TEXT);
    stream.endInput();
    let first;
    for await (const event of stream) {
      if (typeof event !== 'symbol') first ??= performance.now() - start;
    }
    return first;
  };
  return { speak, close: () => tts.close() };
};

const times = { raw: [], 'raw again': [], plugin: [] };
for (let c = 0; c < connections; c++) {
  const clients = {
    raw: await openRaw(),
    'raw again': await openRaw(),
    plugin: await openPlugin(),
  };
  for (const client of Object.values(clients)) await client.speak(); // the first one pays for the connection
  for (let i = 0; i < sentences; i++) {
    for (const [name, client] of Object.entries(clients)) times[name].push(await client.speak());
  }
  for (const client of Object.values(clients)) await client.close();
}
const at = (values, q) =>
  values.sort((a, b) => a - b)[Math.round(q * (values.length - 1))].toFixed(1);
for (const [name, values] of Object.entries(times)) {
  console.log(
    `${name.padEnd(10)} first audio, median ${at(values, 0.5)} ms, p90 ${at(values, 0.9)} ms (${values.length})`,
  );
}
process.exit(0);

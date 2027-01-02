// SPDX-FileCopyrightText: 2026 LiveKit, Inc.
//
// SPDX-License-Identifier: Apache-2.0

/**
 * A voice agent that listens and speaks in Hinglish with Vartaloop.
 *
 *     npm install @livekit/agents dotenv tsx
 *     export VARTALOOP_API_KEY=...  VARTALOOP_STT_API_KEY=...
 *     export LIVEKIT_URL=...  LIVEKIT_API_KEY=...  LIVEKIT_API_SECRET=...
 *     npx tsx agent.ts dev
 *
 * The LLM comes from LiveKit Inference, so it needs no key of its own. Any other one works as well.
 */
import {
  Agent,
  AgentSession,
  type JobContext,
  ServerOptions,
  cli,
  defineAgent,
} from '@livekit/agents';
import * as vartaloop from '@livekit/agents-plugin-vartaloop';
import 'dotenv/config';
import { fileURLToPath } from 'node:url';

const INSTRUCTIONS = `
You are Bela, a friendly assistant on a phone call with a caller from India. Everything you write is spoken.
- Write natural Hinglish: Hindi in Devanagari, everyday English words in Latin letters.
- One or two short sentences at a time. No lists, no emojis, no markdown.
- Write numbers as digits: 4:30 बजे, ₹1,250, 98765 43210.
- You may direct your voice, at most once in a reply, with a mood around words,
  <cheerful> ... </cheerful>, <empathetic> ... </empathetic>, <soothing> ... </soothing>,
  or with one sound: <chuckles>, <sighs>. To hesitate, put three dots after a word.
`;

export default defineAgent({
  entry: async (ctx: JobContext) => {
    const assistant = Agent.create({
      instructions: INSTRUCTIONS,
      // the transcript on the caller's screen, without the tags
      transcriptionNode: (_ctx, text) => vartaloop.withoutTags(text),
    });

    const session = new AgentSession({
      stt: new vartaloop.STT({ language: 'hi' }),
      llm: 'openai/gpt-4.1-mini',
      tts: new vartaloop.TTS({ voice: 'hx6_bela' }),
    });
    await session.start({ agent: assistant, room: ctx.room });
    session.say(
      '<cheerful> नमस्ते! </cheerful> मैं बेला बोल रही हूँ, बताइए, मैं आपकी क्या help करूँ?',
    );
  },
});

cli.runApp(new ServerOptions({ agent: fileURLToPath(import.meta.url) }));

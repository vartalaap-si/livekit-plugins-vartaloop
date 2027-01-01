"""A voice agent that listens and speaks in Hinglish with Vartaloop.

    export VARTALOOP_API_KEY=...  VARTALOOP_STT_API_KEY=...
    export LIVEKIT_URL=...  LIVEKIT_API_KEY=...  LIVEKIT_API_SECRET=...
    python examples/agent.py console      # talk to it here, through your microphone
    python examples/agent.py dev          # connect it to your LiveKit project

The LLM comes from LiveKit Inference, so it needs no key of its own. Any other one works as well.
"""

import re

from dotenv import load_dotenv

from livekit.agents import Agent, AgentServer, AgentSession, JobContext, cli
from livekit.plugins import vartaloop

load_dotenv()
server = AgentServer()

INSTRUCTIONS = """
You are Bela, a friendly assistant on a phone call with a caller from India. Speak natural Hinglish:
Hindi in Devanagari, everyday English words in Latin letters. Short spoken sentences, no lists, no emojis.

You may direct your voice with tags, at most one per reply. A mood is a pair around words, in the middle
of the reply or around all of it: <cheerful> ... </cheerful>, <empathetic> ... </empathetic>,
<soothing> ... </soothing>. A sound is a single tag: <chuckles>, <sighs>.
"""


class Assistant(Agent):
    async def transcription_node(self, text, model_settings):
        """The transcript on the caller's screen, without the tags."""
        held = ""
        async for piece in text:
            held += piece
            # a tag may arrive in two pieces: wait for its end
            start = held.rfind("<")
            end = len(held) if start < 0 or ">" in held[start:] else start
            yield re.sub(r"</?[a-z]+> ?", "", held[:end])
            held = held[end:]
        yield held


@server.rtc_session()
async def entrypoint(ctx: JobContext) -> None:
    session: AgentSession = AgentSession(
        stt=vartaloop.STT(language="hi"),
        llm="openai/gpt-4.1-mini",
        tts=vartaloop.TTS(voice="hx6_bela"),
    )
    await session.start(room=ctx.room, agent=Assistant(instructions=INSTRUCTIONS))
    await session.say("<cheerful> नमस्ते! </cheerful> मैं बेला बोल रही हूँ, बताइए, मैं आपकी क्या help करूँ?")


if __name__ == "__main__":
    cli.run_app(server)

"""A voice agent that listens and speaks in Hinglish with Vartaloop.

    export VARTALOOP_API_KEY=...  VARTALOOP_STT_API_KEY=...
    export LIVEKIT_URL=...  LIVEKIT_API_KEY=...  LIVEKIT_API_SECRET=...
    python examples/agent.py console      # talk to it here, through your microphone
    python examples/agent.py dev          # connect it to your LiveKit project

The LLM comes from LiveKit Inference, so it needs no key of its own. Any other one works as well.
"""

from dotenv import load_dotenv

from livekit.agents import Agent, AgentServer, AgentSession, JobContext, cli
from livekit.plugins import vartaloop

load_dotenv()

INSTRUCTIONS = """
You are Bela, a friendly assistant on a phone call with a caller from India. Everything you write is spoken.
- Write natural Hinglish: Hindi in Devanagari, everyday English words in Latin letters.
- One or two short sentences at a time. No lists, no emojis, no markdown.
- Write numbers as digits: 4:30 बजे, ₹1,250, 98765 43210.
- You may direct your voice, at most once in a reply, with a mood around words,
  <cheerful> ... </cheerful>, <empathetic> ... </empathetic>, <soothing> ... </soothing>,
  or with one sound: <chuckles>, <sighs>. To hesitate, put three dots after a word.
"""


class Assistant(Agent):
    def __init__(self) -> None:
        super().__init__(instructions=INSTRUCTIONS)

    def transcription_node(self, text, model_settings):
        # the transcript on the caller's screen, without the tags
        return vartaloop.without_tags(text)


server = AgentServer()


@server.rtc_session()
async def entrypoint(ctx: JobContext) -> None:
    session: AgentSession = AgentSession(
        stt=vartaloop.STT(language="hi"),
        llm="openai/gpt-4.1-mini",
        tts=vartaloop.TTS(voice="hx6_bela"),
    )
    await session.start(room=ctx.room, agent=Assistant())
    await session.say("<cheerful> नमस्ते! </cheerful> मैं बेला बोल रही हूँ, बताइए, मैं आपकी क्या help करूँ?")


if __name__ == "__main__":
    cli.run_app(server)

"""Vartaloop voice agent for LiveKit: a worker you can talk to from the browser.

Pipeline, in the order a turn travels through it:

    microphone ─▶ Silero VAD ─▶ Deepgram STT ─▶ LLM (Claude or OpenAI) ─▶ Vartaloop TTS ─▶ speaker

* VAD (voice activity detection) decides when the user starts and stops speaking.
* Deepgram ``nova-3`` turns the speech into text (language set by ``DEEPGRAM_LANGUAGE``).
* The LLM writes the reply: Claude by default, OpenAI with ``LLM_PROVIDER=openai``.
* Vartaloop speaks it. Sentences are streamed to the API over one pooled WebSocket as the
  LLM produces them, so the first sentence plays while the rest is still being written.

Run it:

    cp .env.example .env            # fill in the keys
    python agent.py download-files  # one-off: fetch the VAD model weights
    python agent.py dev             # connect to the LiveKit server in LIVEKIT_URL
    python agent.py console         # or: talk to it with the local mic, no room needed

In ``dev`` mode the worker registers with the LiveKit server and is dispatched to every new
room automatically. Open the web client (see ``token_server.py``) to create a room and talk.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os

from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from livekit.agents import (
    APIConnectOptions,
    Agent,
    AgentServer,
    AgentSession,
    ConversationItemAddedEvent,
    EndpointingOptions,
    InterruptionOptions,
    JobContext,
    JobProcess,
    PreemptiveGenerationOptions,
    SessionConnectOptions,
    TurnHandlingOptions,
    cli,
    inference,
    llm,
    stt,
)
from livekit.plugins import anthropic, deepgram, openai, silero, vartaloop

# Read ``.env`` from the current directory. Keys never appear in this file or in logs.
load_dotenv()

logger = logging.getLogger("vartaloop-voice-agent")

# ---------------------------------------------------------------------------------------
# Configuration — every value comes from the environment so the same code runs unchanged
# on a laptop, in Docker, or on LiveKit Cloud. See ``.env.example`` for the full list.
# ---------------------------------------------------------------------------------------

#: Vartaloop voice. The default is an expressive Hinglish voice (``hx_…``) so the mood, sound and
#: pause tags the LLM writes (see SYSTEM_PROMPT) are performed instead of read out. ``hx_bela`` and
#: ``hx_sahil`` are Hinglish v5 Expressive. The v6 voices (``hx6_…``, expressive ``hx6_…_x``) sound
#: better still but are served only to an admin-owned-org key. Any id from ``GET /v1/voices`` works.
VOICE = os.getenv("VARTALOOP_VOICE", "hx_bela")

#: Speaking rate, 0.5–2.0, pitch preserved. 1.0 keeps the expressive voice's natural pacing.
SPEED = float(os.getenv("VARTALOOP_SPEED", "1.0"))

#: Vartaloop API base. The public API by default; a deployment that sits next to a Vartaloop
#: server can point this at it directly (same node or same network) and skip the public hop.
VARTALOOP_BASE_URL = os.getenv("VARTALOOP_BASE_URL", "https://api.vartaloop.ai")

#: Deepgram language code. ``hi`` (default) is the Hindi model and it transcribes Hinglish
#: the way people write it ("Mumbai के बारे में दो line में बताओ"), English sentences included.
#: Measured: nova-3's ``multi`` mode dropped a plain Hindi sentence outright, so it is not the
#: default. ``en`` or ``en-IN`` for English-only callers.
DEEPGRAM_LANGUAGE = os.getenv("DEEPGRAM_LANGUAGE", "hi")

#: Which STT transcribes the caller: ``deepgram`` (default) or ``vartaloop`` (our own
#: ``vstt-server``). The page picks it per session; this is the fallback when it sends nothing.
#: Deepgram is the default here because anybody can run this file with a Deepgram key.
STT_PROVIDER = os.getenv("STT_PROVIDER", "deepgram").lower()

#: Where the Vartaloop STT server listens: a local one by default, its address inside the network
#: when the agent runs next to it, or ``wss://api.vartaloop.ai`` with ``VARTALOOP_STT_API_KEY``.
#: The plugin appends ``/v1/stt/stream``. ``http(s)`` is rewritten to ``ws(s)``.
VARTALOOP_STT_URL = os.getenv("VARTALOOP_STT_URL", "ws://localhost:8090")

#: Language for the Vartaloop STT: ``hi`` (Hindi / Hinglish, default), ``en`` or ``auto``.
VARTALOOP_STT_LANGUAGE = os.getenv("VARTALOOP_STT_LANGUAGE", "hi")

#: Silence after which the Vartaloop STT ends an utterance and sends its final transcript. The LLM
#: starts on that transcript while the VAD and the turn detector are still deciding.
VARTALOOP_STT_ENDPOINTING_MS = int(os.getenv("VARTALOOP_STT_ENDPOINTING_MS", "160"))

#: The longest silence, in seconds, before the agent answers a caller who seems to go on. When the
#: turn detector hears a finished turn, the answer starts after 0.4 s of silence; when it expects
#: more, the agent waits this long. Measured on 927 recordings of real people: at 22 % of the ends
#: it expects more and nothing comes, so every fifth answer has this wait. With 1.5 in place of 3.0
#: the mean wait is 0.71 s, not 1.04, and the agent speaks into 2 more of 100 pauses (README).
TURN_MAX_WAIT_S = float(os.getenv("TURN_MAX_WAIT_S", "1.5"))

#: ``1``: when the chosen STT fails in the middle of a call, the other one takes over and the call
#: goes on (the first is tried again in the background). The page's latency panel names the STT that
#: really heard each turn. ``0`` (default): the chosen STT or nothing.
STT_FALLBACK = os.getenv("STT_FALLBACK", "0").lower() in ("1", "true", "yes")

#: Which LLM writes the replies: ``anthropic`` (Claude) or ``openai``. Both plugins stream
#: tokens, so the first sentence reaches Vartaloop before the reply is finished either way.
#: Speed matters more than depth in a spoken turn: every second the LLM takes is a second
#: of silence for the caller, so pick a fast model and keep the prompt short.
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "anthropic").lower()

#: Claude model for ``LLM_PROVIDER=anthropic``. ``claude-opus-5-5`` is the default: the best
#: answers, and with preemptive generation most of its extra time-to-first-token is hidden.
#: ``claude-haiku-5-5`` cuts measured time-to-first-token from 1.7–2.2 s to 1.0–1.5 s on the
#: same question (README, "Turn detection and latency") when speed matters more than depth.
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-opus-5-5")

#: OpenAI model for ``LLM_PROVIDER=openai``.
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

#: What the agent is. Short sentences and no lists: everything it writes is spoken aloud. On an
#: expressive voice (``hx_…`` / ``hx6_…_x``) the mood, sound and pause tags below are performed by
#: the voice; on a plain voice the plugin strips them, so the prompt works either way.
SYSTEM_PROMPT = os.getenv(
    "AGENT_INSTRUCTIONS",
    """You are a warm, natural Hinglish voice assistant speaking through an expressive Vartaloop voice. You are talking, not typing.

How you talk:
- Reply in one to three short, spoken sentences. Never use lists, markdown, emojis or URLs, and read numbers out as words.
- If the user speaks Hindi or Hinglish, reply in natural Hinglish — Hindi in Devanagari with the everyday English words people really mix in. Otherwise reply in English.
- Sound like a real person thinking out loud. Where it feels natural, open with a small filler or acknowledgement: "हम्म,", "अच्छा,", "देखिए,", "अरे,", "umm,", "right,". Don't force one every time.

Expressive tags — write them in your reply and the voice performs them:
- Mood: wrap a phrase to colour it, e.g. <warm> … </warm>. Useful moods: warm, calm, reassuring, cheerful, excited, curious, hesitant, apologetic, playful, empathetic, confident, serious. Always close every mood you open. Add <very> or <slightly> just before a mood to dial it: <very> <excited> … </excited>.
- Sounds, as a single tag at the moment they happen: <laughs>, <chuckles>, <sighs>, <breath>, <gasps>.
- Pauses: <pause> for a short beat, <longpause> for a longer one.
Use tags sparingly and naturally — a little mood on a phrase, an occasional <pause> or <laughs>. Do not tag every word, and never say a tag out loud.

Examples of the style (match the tagging, keep it this light):
User: Mera order abhi tak nahi aaya.
You: <reassuring> अरे, बिल्कुल देखती हूँ. </reassuring> <pause> आपका order kal shaam तक deliver हो जाएगा, tracking link मैंने SMS कर दिया है.
User: Yeh plan thoda mehenga lag raha hai.
You: <empathetic> हम्म, समझ सकती हूँ. </empathetic> देखिए, <calm> अगर आप yearly लेते हैं तो बीस परसेंट बच जाता है. </calm>
User: Tell me something fun.
You: <playful> Okay, here's a good one. </playful> <pause> Honey never really spoils — <chuckles> they found three-thousand-year-old honey that was still edible.""",
)

#: Explicit dispatch name. Empty (local default): the worker joins every new room on the
#: project. Set on a shared LiveKit project so it only joins rooms whose token asked for it
#: (the token server's ``AGENT_NAME`` must match).
AGENT_NAME = os.getenv("AGENT_NAME", "")

#: Fernet key shared with the token server. When a conversation was started with a caller's
#: own Vartaloop key (the portal's signed-in user), the key arrives encrypted in the job
#: metadata and the TTS of that conversation is metered against the caller's credits.
AGENT_SHARED_SECRET = os.getenv("AGENT_SHARED_SECRET", "")

#: Hard cap on one conversation, in seconds. 0 = unlimited (local development). On a public
#: demo URL this is what keeps a forgotten tab from running the STT and LLM meters all day.
MAX_SESSION_SECONDS = int(os.getenv("MAX_SESSION_SECONDS", "0"))

#: Spoken when the cap is reached, just before the room is closed.
GOODBYE = os.getenv(
    "AGENT_GOODBYE",
    "That is all the time I have for this demo. Thanks for talking to me, bye!",
)

#: Spoken as soon as the user joins, so they hear the voice before they say anything. The mood
#: tag is performed on an expressive voice and stripped on a plain one.
GREETING = os.getenv(
    "AGENT_GREETING",
    "<cheerful> नमस्ते! मैं आपकी Vartaloop assistant हूँ. </cheerful> "
    "<pause> कुछ भी पूछिए — Hindi, Hinglish या English, जो भी comfortable हो.",
)


# ---------------------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------------------

server = AgentServer()


def build_llm() -> anthropic.LLM | openai.LLM:
    """Pick the LLM from ``LLM_PROVIDER``. Keys come from the environment:
    ``ANTHROPIC_API_KEY`` or ``OPENAI_API_KEY``; neither is read here, the plugins do that.
    """
    if LLM_PROVIDER == "anthropic":
        # caching="ephemeral" caches the system prompt and history prefix on Anthropic's side,
        # trimming time-to-first-token on every turn after the first. max_tokens bounds a
        # runaway reply: a spoken answer should never need more than a few sentences.
        return anthropic.LLM(model=ANTHROPIC_MODEL, max_tokens=300, caching="ephemeral")
    if LLM_PROVIDER == "openai":
        return openai.LLM(model=OPENAI_MODEL)
    if LLM_PROVIDER == "sarvam":
        # Sarvam's chat API is OpenAI-compatible. The ``-conversations`` model answers
        # without a reasoning pass (measured 0.23 s for a one-line Hinglish reply).
        return openai.LLM(
            model=os.getenv("SARVAM_MODEL", "sarvam-105b-conversations"),
            base_url="https://api.sarvam.ai/v1",
            api_key=os.environ["SARVAM_API_KEY"],
        )
    raise SystemExit(
        f"LLM_PROVIDER must be 'anthropic', 'openai' or 'sarvam', got {LLM_PROVIDER!r}"
    )


def build_stt(provider: str) -> stt.STT:
    """Pick the STT from the page's choice (``deepgram`` or ``vartaloop``).

    Both stream interim transcripts and both end an utterance by themselves after a short pause, so
    the turn detector and preemptive generation have the complete sentence early: same session
    wiring, comparable numbers.
    """
    ours = vartaloop.STT(
        language=VARTALOOP_STT_LANGUAGE,
        base_url=VARTALOOP_STT_URL,
        interim_results=True,
        endpointing_ms=VARTALOOP_STT_ENDPOINTING_MS,
    )
    if provider == "vartaloop" and not STT_FALLBACK:
        return ours
    # interim_results + no_delay: Deepgram streams partial transcripts as the user speaks.
    # endpointing_ms is Deepgram's own silence trigger; kept short because the turn detector,
    # not Deepgram, decides the turn.
    theirs = deepgram.STT(
        model="nova-3",
        language=DEEPGRAM_LANGUAGE,
        interim_results=True,
        no_delay=True,
        endpointing_ms=25,
    )
    if not STT_FALLBACK:
        return theirs
    return stt.FallbackAdapter([ours, theirs] if provider == "vartaloop" else [theirs, ours])


def prewarm(proc: JobProcess) -> None:
    """Load the VAD model once per worker process.

    ``setup_fnc`` runs in the job process before any room is assigned, so the model load
    (a few hundred milliseconds) never lands inside a live call. The weights come from
    ``python agent.py download-files``.
    """
    # min_silence_duration is how long the VAD waits before calling "speech ended". 0.4 s is
    # a touch quicker than the default; the turn detector adds its own judgement on top.
    proc.userdata["vad"] = silero.VAD.load(min_silence_duration=0.4)


server.setup_fnc = prewarm


#: Output rates the page may pick (the API resamples the model's 24 kHz).
SAMPLE_RATES = (8000, 16000, 24000)


def session_settings(ctx: JobContext) -> dict:
    """Voice / sample rate / speed / STT the page chose, from the dispatch metadata (demo UI)."""
    out: dict = {"voice": VOICE, "sample_rate": 24000, "speed": SPEED, "stt": STT_PROVIDER}
    if not ctx.job.metadata:
        return out
    try:
        meta = json.loads(ctx.job.metadata)
    except ValueError:
        return out
    voice = meta.get("voice")
    if isinstance(voice, str) and 0 < len(voice) <= 40 and voice.replace("_", "").isalnum():
        out["voice"] = voice
    stt_choice = meta.get("stt")
    if isinstance(stt_choice, str) and stt_choice.lower() in ("deepgram", "vartaloop"):
        out["stt"] = stt_choice.lower()
    try:
        rate = int(meta.get("sample_rate", 24000))
        if rate in SAMPLE_RATES:
            out["sample_rate"] = rate
    except (TypeError, ValueError):
        pass
    try:
        speed = float(meta.get("speed", out["speed"]))
        if 0.5 <= speed <= 2.0:
            out["speed"] = speed
    except (TypeError, ValueError):
        pass
    return out


def caller_vartaloop_key(ctx: JobContext) -> str | None:
    """The caller's own Vartaloop key from the dispatch metadata, or None for the worker's key."""
    if not AGENT_SHARED_SECRET or not ctx.job.metadata:
        return None
    try:
        meta = json.loads(ctx.job.metadata)
        blob = meta.get("vartaloop_key")
        if not blob:
            return None
        return Fernet(AGENT_SHARED_SECRET.encode()).decrypt(blob.encode()).decode()
    except (ValueError, InvalidToken):
        logger.warning("dispatch metadata present but unreadable; using the worker's own key")
        return None


@server.rtc_session(agent_name=AGENT_NAME)
async def entrypoint(ctx: JobContext) -> None:
    """Called for every room the worker is dispatched to. One call == one conversation."""
    user_key = caller_vartaloop_key(ctx)
    chosen = session_settings(ctx)
    logger.info(
        "joining room %s with stt=%s voice=%s speed=%s sample_rate=%s byok=%s",
        ctx.room.name,
        chosen["stt"],
        chosen["voice"],
        chosen["speed"],
        chosen["sample_rate"],
        bool(user_key),
    )

    tts = vartaloop.TTS(
        api_key=user_key,  # None -> the plugin falls back to $VARTALOOP_API_KEY
        base_url=VARTALOOP_BASE_URL,
        voice=chosen["voice"],
        speed=chosen["speed"],
        sample_rate=chosen["sample_rate"],
        expression="neutral",  # "excited", "sad", "whisper" on voices that carry them
        digits="auto",  # Hinglish voices: how digits are read; English voices ignore it
    )
    # Open the WebSocket to api.vartaloop.ai now, so the greeting does not pay the
    # TLS + handshake cost. The pool keeps it open for the rest of the call.
    tts.prewarm()

    session = AgentSession(
        vad=ctx.proc.userdata["vad"],
        # Deepgram (default) or our own Vartaloop STT, chosen on the page. Both stream interim
        # transcripts for the turn detector and preemptive generation; see build_stt.
        stt=build_stt(chosen["stt"]),
        llm=build_llm(),
        tts=tts,
        turn_handling=TurnHandlingOptions(
            # A small model listens to the last seconds of sound and predicts whether the user
            # has finished (14 languages, Hindi and English among them). It does not read the
            # transcript, so it judges alike whichever STT is chosen. Far fewer cut-offs
            # mid-sentence than silence alone. Hosted on LiveKit Cloud; elsewhere the bundled
            # local model.
            turn_detection=inference.TurnDetector(local_fallback=True),
            # How long to wait after speech stops: min_delay when the detector is confident
            # the turn is over, max_delay when it thinks the user will continue.
            # Not "dynamic": that learns min_delay from the caller's pauses, and livekit-agents 1.8
            # takes a long silence between two turns for such a pause (out of it since 1.9.1,
            # livekit/agents#7750). In a real call one of about 9 s took every later answer from
            # 0.5 to 1.2 s.
            endpointing=EndpointingOptions(mode="fixed", min_delay=0.3, max_delay=TURN_MAX_WAIT_S),
            # Start the LLM on the interim transcript while the detector is still deciding.
            # A wrong guess is discarded; a right one hides most of the end-of-turn delay.
            preemptive_generation=PreemptiveGenerationOptions(enabled=True),
            # Barge-in: 0.4 s of speech interrupts the agent; a cough or "hmm" that turns out
            # not to be a turn resumes the reply instead of leaving silence.
            interruption=InterruptionOptions(
                mode="vad", min_duration=0.4, resume_false_interruption=True
            ),
        ),
        # The STT server restarts, or the line to it breaks: knock every half second for 30 s, so the
        # call goes on a moment after it is back. That is as long as the Vartaloop STT keeps what was
        # said meanwhile; it goes in then, and no word is lost. (LiveKit's own 3 tries end after 4 s.
        # Then it starts over with a new stream, without the words spoken before that.)
        conn_options=SessionConnectOptions(
            stt_conn_options=APIConnectOptions(max_retry=60, retry_interval=0.5)
        ),
    )

    # Per-turn latency. The numbers arrive split across two chat items: the USER message carries
    # transcription_delay (STT: end of speech -> transcript) and end_of_turn_delay; the ASSISTANT
    # message carries llm_node_ttft (first token), tts_node_ttfb (first audio byte) and e2e_latency
    # (speech stopped -> first audio out). We keep the user numbers, pair them with the assistant's,
    # log the lot, and forward a compact summary to the page on the ``vartaloop.metrics`` text topic
    # so the demo can draw a live latency panel. These are the agent's own (server-side) numbers;
    # the page times the browser round-trip for itself. transcription_delay is framework-timed, so
    # it is reported the same way whether the caller picked Deepgram or the Vartaloop STT.
    last_user_metrics: dict = {}

    def _ms(value: object) -> int | None:
        return round(value * 1000) if isinstance(value, (int, float)) else None

    @session.on("conversation_item_added")
    def _on_item(ev: ConversationItemAddedEvent) -> None:
        item = ev.item
        if not isinstance(item, llm.ChatMessage):
            return
        if item.role == "user":
            # Reset on every user turn so a typed turn (no STT) never shows a stale number.
            last_user_metrics.clear()
            if item.metrics:
                last_user_metrics.update(item.metrics)
            return
        if item.role != "assistant" or not item.metrics:
            return
        report = {
            k: round(v, 3) if isinstance(v, (int, float)) else v
            for k, v in {**last_user_metrics, **item.metrics}.items()
        }
        logger.info("turn metrics %s", report)
        llm_ttft = _ms(item.metrics.get("llm_node_ttft"))
        if llm_ttft is None:
            # A greeting or a say(): no LLM turn, so there is no round-trip worth showing.
            last_user_metrics.clear()
            return
        heard_by = last_user_metrics.get("stt_metadata") or {}
        payload = json.dumps(
            {
                "v": 1,
                # who really heard this turn: with STT_FALLBACK it may not be the chosen one
                "stt": str(heard_by.get("model_provider") or chosen["stt"]).lower(),
                "stt_ms": _ms(last_user_metrics.get("transcription_delay")),
                "eou_ms": _ms(last_user_metrics.get("end_of_turn_delay")),
                "llm_ms": llm_ttft,
                "tts_ms": _ms(item.metrics.get("tts_node_ttfb")),
                "e2e_ms": _ms(item.metrics.get("e2e_latency")),
            }
        )
        last_user_metrics.clear()

        async def _send() -> None:
            try:
                await ctx.room.local_participant.send_text(payload, topic="vartaloop.metrics")
            except Exception as exc:  # noqa: BLE001 — telemetry must never break a turn
                logger.debug("could not send latency metrics to the page: %s", exc)

        asyncio.create_task(_send())

    # ``session.start`` publishes the agent's audio track and, by default, streams both the
    # user's and the agent's transcripts to the room on the ``lk.transcription`` text-stream
    # topic. The web client listens there to draw the transcript panel.
    await session.start(
        room=ctx.room,
        agent=Agent(instructions=SYSTEM_PROMPT),
    )

    # Live voice switch from the page: a JSON message on the ``vartaloop.settings`` topic.
    # The sample rate is fixed for the session (the audio track is built at that rate);
    # the page reconnects to change it.
    def _on_settings(reader, participant_identity) -> None:  # type: ignore[no-untyped-def]
        async def apply() -> None:
            raw = await reader.read_all()
            try:
                msg = json.loads(raw)
            except ValueError:
                return
            voice = msg.get("voice")
            if isinstance(voice, str) and 0 < len(voice) <= 40 and voice.replace("_", "").isalnum():
                speed = msg.get("speed")
                if isinstance(speed, (int, float)) and 0.5 <= speed <= 2.0:
                    tts.update_options(voice=voice, speed=float(speed))
                else:
                    tts.update_options(voice=voice)
                logger.info("voice switched to %s (speed %s)", voice, speed)
                session.say(msg.get("say") or "Okay, voice badal gayi. Aapka order kal shaam tak deliver ho jayega, tracking ID SMS par bheji hai.")

        asyncio.create_task(apply())

    ctx.room.register_text_stream_handler("vartaloop.settings", _on_settings)

    # ``say`` speaks fixed text without consulting the LLM.
    await session.say(GREETING)

    if MAX_SESSION_SECONDS > 0:
        # Say goodbye and close the room when the cap is reached. Deleting the room
        # disconnects the browser too, so the page shows "Disconnected" rather than silence.
        async def end_when_time_is_up() -> None:
            await asyncio.sleep(MAX_SESSION_SECONDS)
            logger.info("session cap of %ss reached in %s", MAX_SESSION_SECONDS, ctx.room.name)
            await session.say(GOODBYE, allow_interruptions=False)
            await ctx.delete_room()

        asyncio.create_task(end_when_time_is_up())


if __name__ == "__main__":
    # Subcommands: ``dev`` (hot reload, verbose logs), ``start`` (production),
    # ``console`` (local mic and speaker), ``download-files`` (model weights).
    cli.run_app(server)

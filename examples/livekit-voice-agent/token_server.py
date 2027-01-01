"""Token server + static host for the web client.

A browser cannot hold the LiveKit API secret, so it asks this tiny server for a short-lived
room token instead. The server also serves ``web/`` so the whole demo is one URL locally.

    python token_server.py            # http://localhost:8080

Endpoints (all under ``ROUTE_PREFIX``, empty by default):

    GET /                 the web client (web/index.html)
    GET /token?room=R&identity=I
                          -> {"url": LIVEKIT_URL, "token": "<jwt>", "room": R, "identity": I}
                          ``room`` and ``identity`` are optional; random ones are made up.
    POST /stt-token       -> {"access_token": "…", "expires_in": 60, "url": "wss://…/v1/listen"}
                          for the speech-to-text page of the portal; see ``STT_TOKEN_TTL_SECONDS``.
    GET /healthz          -> {"ok": true}

The token lets the holder join one room, publish their microphone and subscribe to the
agent's audio, and expires after ``TOKEN_TTL_SECONDS``.

Built for a public URL as well as a laptop:

* ``ALLOWED_ORIGINS`` (comma-separated) turns on CORS for a page served from another host,
  e.g. the demo page on https://tts.vartaloop.ai asking https://api.vartaloop.ai for a token.
* ``TOKENS_PER_IP_PER_HOUR`` caps how many conversations one address can start, so a link
  passed around cannot run up the STT and LLM bills. The counter lives in memory: nothing
  here reads a file, a database or a cache on the request path.
* ``ROUTE_PREFIX`` mounts the routes under a path such as ``/integration/livekit`` when a
  load balancer forwards only that prefix to this service.

Nothing here is specific to Vartaloop: it is the standard LiveKit pattern, kept minimal.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from collections import defaultdict, deque
from datetime import timedelta
from pathlib import Path

import aiohttp
from aiohttp import web
from cryptography.fernet import Fernet
from dotenv import load_dotenv
from livekit import api

load_dotenv()

logger = logging.getLogger("token-server")

WEB_DIR = Path(__file__).parent / "web"

#: Where the browser connects. For ``livekit-server --dev`` this is ``ws://localhost:7880``.
#: The browser needs a URL it can reach from its own machine, which is why it is handed out
#: by the token endpoint rather than hard-coded in the page.
LIVEKIT_URL = os.getenv("LIVEKIT_URL", "ws://localhost:7880")
LIVEKIT_API_KEY = os.getenv("LIVEKIT_API_KEY")
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET")

HOST = os.getenv("TOKEN_SERVER_HOST", "127.0.0.1")
PORT = int(os.getenv("TOKEN_SERVER_PORT", "8080"))
ROUTE_PREFIX = os.getenv("ROUTE_PREFIX", "").rstrip("/")
TOKEN_TTL_SECONDS = int(os.getenv("TOKEN_TTL_SECONDS", "600"))

#: Origins allowed to call /token from a page on another host. Empty = same-origin only.
ALLOWED_ORIGINS = {o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()}

#: Per-address budget of new conversations. 0 disables the limit (local development).
TOKENS_PER_IP_PER_HOUR = int(os.getenv("TOKENS_PER_IP_PER_HOUR", "0"))

#: Set when the service sits behind a proxy or load balancer that adds X-Forwarded-For.
TRUST_X_FORWARDED_FOR = os.getenv("TRUST_X_FORWARDED_FOR", "false").lower() == "true"

#: Static files are served only when the page is hosted from here (local run). On a public
#: deployment the page usually lives on a CDN and this service only mints tokens.
SERVE_STATIC = os.getenv("SERVE_STATIC", "true").lower() == "true"

#: Explicit agent dispatch. Empty (local default): the worker auto-joins every new room.
#: Set to the worker's ``AGENT_NAME`` on a shared LiveKit project so only rooms created by
#: this token server get the agent, and so the token can carry per-session metadata to it.
AGENT_NAME = os.getenv("AGENT_NAME", "")

#: Bring-your-own-key mode. A caller may POST ``{"key": "<Vartaloop API key>"}``; the key is
#: checked against the Vartaloop API, then handed to the agent (encrypted) so the TTS of
#: that conversation is metered against the caller's own credits. The portal does this with
#: the short-lived playground key of the signed-in user. ``AGENT_SHARED_SECRET`` is a Fernet
#: key shared with the worker (``python -c "from cryptography.fernet import Fernet;
#: print(Fernet.generate_key().decode())"``). Required for BYOK; without it the body is refused.
AGENT_SHARED_SECRET = os.getenv("AGENT_SHARED_SECRET", "")
VARTALOOP_BASE_URL = os.getenv("VARTALOOP_BASE_URL", "https://api.vartaloop.ai")

#: A Vartaloop API key used only to list voices for the page's Voice dropdown (``GET /voices``
#: below proxies ``GET /v1/voices``). It sees exactly the voices that key may use, so an
#: admin-owned-org key also lists the v6 ``hx6_`` voices. Unset: the page falls back to its own
#: built-in voice list. This is never handed to the browser — only the resulting voice list is.
VARTALOOP_API_KEY = os.getenv("VARTALOOP_API_KEY", "")
#: Whether a token may be minted without a caller key (the worker then uses its own
#: ``VARTALOOP_API_KEY``). Off on the public deployment: every conversation must be metered.
ALLOW_ANONYMOUS = os.getenv("ALLOW_ANONYMOUS", "true").lower() == "true"

#: Admin-only mode (the portal's admin page). The caller must also send its portal sign-in
#: (``Authorization: Bearer <id token>``); the token server asks the portal API
#: (``GET /portal/v1/me``) whether that account is an admin and refuses anyone else.
REQUIRE_ADMIN = os.getenv("REQUIRE_ADMIN", "false").lower() == "true"

#: Speech to text in a browser (the portal's Speech to Text page, stt.vartaloop.ai). The page
#: speaks to the STT server itself, but it cannot hold a key, so ``POST /stt-token`` asks that
#: server for a token with the key kept here (``VARTALOOP_STT_URL`` and ``VARTALOOP_STT_API_KEY``,
#: the same two the agent uses) and hands out the token and the address to use it at. A token
#: opens connections for ``STT_TOKEN_TTL_SECONDS`` and ends by itself; the server limits how many
#: people with a token speak at the same time and for how long.
STT_URL = os.getenv("VARTALOOP_STT_URL", "")
STT_API_KEY = os.getenv("VARTALOOP_STT_API_KEY", "")
STT_PUBLIC_URL = os.getenv("STT_PUBLIC_URL", "wss://api.vartaloop.ai/v1/listen")
STT_TOKEN_TTL_SECONDS = int(os.getenv("STT_TOKEN_TTL_SECONDS", "60"))
STT_TOKENS_PER_IP_PER_HOUR = int(os.getenv("STT_TOKENS_PER_IP_PER_HOUR", "120"))
#: Who gets one: ``admin`` = admins of the portal only (the default, and what any other word
#: means), ``preview`` = the portal's preview accounts too, ``signed-in`` = every portal account.
#: There is no way without a portal sign-in.
STT_ACCESS = os.getenv("STT_ACCESS", "admin")

_fernet = Fernet(AGENT_SHARED_SECRET.encode()) if AGENT_SHARED_SECRET else None


# ---------------------------------------------------------------------------------------
# Rate limiting: a sliding one-hour window per client address, in memory
# ---------------------------------------------------------------------------------------

_recent_tokens: dict[str, deque[float]] = defaultdict(deque)
_recent_stt_tokens: dict[str, deque[float]] = defaultdict(deque)


def client_ip(request: web.Request) -> str:
    if TRUST_X_FORWARDED_FOR:
        hops = [
            h.strip() for h in request.headers.get("X-Forwarded-For", "").split(",") if h.strip()
        ]
        if hops:
            # Google's load balancer appends "<client>,<load balancer>" to whatever the caller
            # sent, so the client is the last but one; anything before it can be made up.
            return hops[-2] if len(hops) > 1 else hops[0]
    return request.remote or "unknown"


def over_limit(ip: str, budget: int | None = None, recent: dict | None = None) -> bool:
    """Record one token for ``ip`` and say whether it exceeded the hourly budget."""
    budget = TOKENS_PER_IP_PER_HOUR if budget is None else budget
    if budget <= 0:
        return False
    now = time.monotonic()
    window = (_recent_tokens if recent is None else recent)[ip]
    while window and now - window[0] > 3600:
        window.popleft()
    if len(window) >= budget:
        return True
    window.append(now)
    return False


# ---------------------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------------------


async def vartaloop_key_is_valid(key: str) -> bool:
    """One cheap authenticated call to the Vartaloop API; 401/403/402 mean "do not proceed"."""
    try:
        async with (
            aiohttp.ClientSession() as http,
            http.get(
                f"{VARTALOOP_BASE_URL}/v1/voices",
                headers={"x-api-key": key},
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp,
        ):
            return resp.status == 200
    except aiohttp.ClientError as exc:
        logger.warning("could not verify Vartaloop key: %s", exc)
        return False


async def portal_user(authorization: str) -> dict | None:
    """The portal account whose sign-in is in ``authorization``; None when it is not one."""
    if not authorization.startswith("Bearer ") or len(authorization) > 4096:
        return None
    try:
        async with (
            aiohttp.ClientSession() as http,
            http.get(
                f"{VARTALOOP_BASE_URL}/portal/v1/me",
                headers={"Authorization": authorization},
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp,
        ):
            if resp.status != 200:
                return None
            me = await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        logger.warning("could not check the caller's portal account: %s", exc)
        return None
    user = me.get("user") if isinstance(me, dict) else None
    return user if isinstance(user, dict) else None


def may_use_stt(user: dict) -> bool:
    """Whether ``STT_ACCESS`` lets this portal account speak to the speech-to-text server."""
    if user.get("admin") is True or STT_ACCESS == "signed-in":
        return True
    return STT_ACCESS == "preview" and user.get("preview") is True


async def caller_is_admin(authorization: str) -> bool:
    """Whether the portal sign-in in ``authorization`` belongs to a portal admin."""
    return ((await portal_user(authorization)) or {}).get("admin") is True


def mint_token(
    room: str, identity: str, user_key: str | None = None, settings: dict | None = None
) -> str:
    """Return a signed JWT that lets ``identity`` join ``room`` as a normal participant.

    With ``AGENT_NAME`` set the token also asks LiveKit to dispatch that agent into the room.
    ``user_key`` (BYOK) travels to the agent in the dispatch metadata, encrypted with the
    shared secret, so the browser that holds this JWT cannot read it back out.
    """
    grants = api.VideoGrants(
        room_join=True,
        room=room,
        can_publish=True,  # the user's microphone
        can_subscribe=True,  # the agent's voice
        can_publish_data=True,  # typed messages on the ``lk.chat`` topic
    )
    token = (
        api.AccessToken(LIVEKIT_API_KEY, LIVEKIT_API_SECRET)
        .with_identity(identity)
        .with_name(identity)
        .with_grants(grants)
        .with_ttl(timedelta(seconds=TOKEN_TTL_SECONDS))
    )
    if AGENT_NAME:
        metadata: dict = dict(settings or {})
        if user_key:
            assert _fernet is not None
            metadata["vartaloop_key"] = _fernet.encrypt(user_key.encode()).decode()
        token = token.with_room_config(
            api.RoomConfiguration(
                agents=[api.RoomAgentDispatch(agent_name=AGENT_NAME, metadata=json.dumps(metadata))]
            )
        )
    return token.to_jwt()


async def handle_token(request: web.Request) -> web.Response:
    ip = client_ip(request)
    if over_limit(ip):
        logger.warning("rate limit hit for %s", ip)
        raise web.HTTPTooManyRequests(
            text="Too many conversations from this address this hour; please try later."
        )

    # GET: query parameters. POST: a JSON body, which is also where a caller's own
    # Vartaloop key goes (never in the URL, so it never lands in access logs).
    body: dict = {}
    if request.method == "POST" and request.can_read_body:
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="body must be JSON") from None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="body must be a JSON object")
    params = {**request.query, **body}

    if REQUIRE_ADMIN and not await caller_is_admin(request.headers.get("Authorization", "")):
        raise web.HTTPForbidden(text="this agent is open to portal admins only")

    user_key = params.get("key")
    if user_key:
        if not isinstance(user_key, str) or len(user_key) > 200:
            raise web.HTTPBadRequest(text="key must be a short string")
        if _fernet is None:
            raise web.HTTPNotImplemented(text="bring-your-own-key is not enabled here")
        if not await vartaloop_key_is_valid(user_key):
            raise web.HTTPUnauthorized(text="that Vartaloop key was not accepted by the API")
    elif not ALLOW_ANONYMOUS:
        raise web.HTTPUnauthorized(text="a Vartaloop API key is required to start a conversation")

    # One room per visitor by default, so two people opening the page do not end up
    # talking to the same agent instance.
    room = params.get("room") or f"vartaloop-{secrets.token_hex(3)}"
    identity = params.get("identity") or f"user-{secrets.token_hex(3)}"

    # Keep the values the browser sent within sane bounds before they reach the JWT.
    if len(room) > 64 or len(identity) > 64:
        raise web.HTTPBadRequest(text="room and identity must be at most 64 characters")

    # Voice / sample rate / speed / STT picked on the page; the agent validates them again.
    settings = {k: params[k] for k in ("voice", "sample_rate", "speed", "stt") if k in params}
    if len(json.dumps(settings)) > 300:
        raise web.HTTPBadRequest(text="voice, sample_rate, speed and stt must be short values")
    jwt = mint_token(room, identity, user_key, settings)
    logger.info("token for identity=%s room=%s ip=%s byok=%s", identity, room, ip, bool(user_key))
    return web.json_response({"url": LIVEKIT_URL, "token": jwt, "room": room, "identity": identity})


async def handle_stt_token(request: web.Request) -> web.Response:
    """``POST /stt-token``: what the speech-to-text page needs to open its WebSocket."""
    if not STT_URL or not STT_API_KEY:
        raise web.HTTPServiceUnavailable(text="speech to text is not set up here")
    user = await portal_user(request.headers.get("Authorization", ""))
    if user is None:
        raise web.HTTPUnauthorized(text="sign in to the portal first")
    if not may_use_stt(user):
        raise web.HTTPForbidden(text="speech to text is in alpha and not open for this account")
    ip = client_ip(request)
    if over_limit(ip, STT_TOKENS_PER_IP_PER_HOUR, _recent_stt_tokens):
        logger.warning("speech-to-text rate limit hit for %s", ip)
        raise web.HTTPTooManyRequests(text="too many sessions from this address this hour")
    grant_url = STT_URL.replace("ws", "http", 1).rstrip("/") + "/v1/auth/grant"
    try:
        async with (
            aiohttp.ClientSession() as http,
            http.post(
                grant_url,
                headers={"x-api-key": STT_API_KEY},
                json={"ttl_seconds": STT_TOKEN_TTL_SECONDS},
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp,
        ):
            if resp.status != 200:
                logger.warning(
                    "the speech-to-text server answered %s to a token request", resp.status
                )
                raise web.HTTPBadGateway(text="the speech-to-text server gave no token")
            grant = await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        logger.warning("could not reach the speech-to-text server: %s", exc)
        raise web.HTTPBadGateway(text="the speech-to-text server is not reachable") from None
    logger.info("speech-to-text token for ip=%s admin=%s", ip, user.get("admin") is True)
    answer = {"access_token": grant["access_token"], "expires_in": grant["expires_in"]}
    return web.json_response(
        {**answer, "url": STT_PUBLIC_URL}, headers={"Cache-Control": "no-store"}
    )


async def handle_health(_: web.Request) -> web.Response:
    return web.json_response({"ok": True})


#: Voices are cached in memory so the page load does not hit the Vartaloop API every time.
_voices_cache: dict = {"at": 0.0, "voices": None}
VOICES_CACHE_TTL = 300.0


async def handle_voices(_: web.Request) -> web.Response:
    """``GET /voices`` -> ``{"voices": [...]}``: the voices the server's ``VARTALOOP_API_KEY`` may
    use, for the page's Voice dropdown. Returns an empty list (and the page uses its built-in list)
    when no key is set or the API cannot be reached, so the demo still works offline."""
    now = time.monotonic()
    if _voices_cache["voices"] and now - _voices_cache["at"] < VOICES_CACHE_TTL:
        return web.json_response({"voices": _voices_cache["voices"]})
    voices: list = []
    if VARTALOOP_API_KEY:
        try:
            async with (
                aiohttp.ClientSession() as http,
                http.get(
                    f"{VARTALOOP_BASE_URL}/v1/voices",
                    headers={"x-api-key": VARTALOOP_API_KEY},
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as resp,
            ):
                if resp.status == 200:
                    data = await resp.json()
                    if isinstance(data, dict) and isinstance(data.get("voices"), list):
                        voices = data["voices"]
                else:
                    logger.warning("GET /v1/voices replied %s", resp.status)
        except (aiohttp.ClientError, ValueError) as exc:
            logger.warning("could not fetch voices: %s", exc)
    # Only cache a non-empty result, so a transient failure is retried on the next request.
    if voices:
        _voices_cache["voices"] = voices
        _voices_cache["at"] = now
    return web.json_response({"voices": voices})


async def handle_index(_: web.Request) -> web.FileResponse:
    # no-store: a pinned SDK version in index.html must reach browsers on the next load.
    return web.FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-store"})


@web.middleware
async def cors_middleware(request: web.Request, handler):  # type: ignore[no-untyped-def]
    """Answer pre-flight requests and stamp CORS headers for allowed origins only."""
    origin = request.headers.get("Origin", "")
    allowed = origin in ALLOWED_ORIGINS
    if request.method == "OPTIONS":
        response = web.Response(status=204)
    else:
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            response = exc
    if allowed:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        response.headers["Vary"] = "Origin"
    if isinstance(response, web.HTTPException):
        raise response
    return response


def make_app() -> web.Application:
    app = web.Application(middlewares=[cors_middleware])
    app.router.add_get(f"{ROUTE_PREFIX}/healthz", handle_health)
    app.router.add_get(f"{ROUTE_PREFIX}/voices", handle_voices)
    app.router.add_get(f"{ROUTE_PREFIX}/token", handle_token)
    app.router.add_post(f"{ROUTE_PREFIX}/token", handle_token)
    app.router.add_post(f"{ROUTE_PREFIX}/stt-token", handle_stt_token)
    if SERVE_STATIC:
        app.router.add_get(f"{ROUTE_PREFIX}/", handle_index)
        # Everything else under the prefix is a static file from web/ (app.js, styles.css).
        app.router.add_static(f"{ROUTE_PREFIX}/", WEB_DIR, show_index=False)
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if not LIVEKIT_API_KEY or not LIVEKIT_API_SECRET:
        # Fail loudly at start-up instead of handing out tokens that no server will accept.
        raise SystemExit(
            "LIVEKIT_API_KEY and LIVEKIT_API_SECRET must be set (see .env.example). "
            "For a local `livekit-server --dev` they are `devkey` and `secret`."
        )
    logger.info(
        "serving on http://%s:%d prefix=%r static=%s origins=%s limit=%s/h (LiveKit at %s)",
        HOST,
        PORT,
        ROUTE_PREFIX,
        SERVE_STATIC,
        sorted(ALLOWED_ORIGINS) or "same-origin",
        TOKENS_PER_IP_PER_HOUR or "off",
        LIVEKIT_URL,
    )
    web.run_app(make_app(), host=HOST, port=PORT, print=None)


if __name__ == "__main__":
    main()

"""The demo's token service (``examples/livekit-voice-agent/token_server.py``): who gets a
speech-to-text token, and what the service sends on. A stand-in plays the portal API and the
speech-to-text server, so no network and no keys are needed.

    pytest -o asyncio_mode=auto tests/test_token_server.py
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytest.importorskip("dotenv")
pytest.importorskip("cryptography")
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

SCRIPT = Path(__file__).parents[1] / "examples/livekit-voice-agent/token_server.py"
ACCOUNTS = {"Bearer admin": {"admin": True}, "Bearer preview": {"preview": True}, "Bearer user": {}}


@pytest.fixture
async def service(monkeypatch):
    """→ (client of the service, its module, what the speech-to-text server was asked)"""
    asked: list = []

    async def me(request):
        user = ACCOUNTS.get(request.headers.get("Authorization", ""))
        return web.json_response({"user": user}) if user is not None else web.Response(status=401)

    async def grant(request):
        asked.append((request.headers.get("x-api-key"), await request.json()))
        if request.headers.get("x-api-key") != "stt-key":
            return web.Response(status=401)
        return web.json_response({"access_token": "vt_tmp_1", "expires_in": 60})

    other = web.Application()
    other.router.add_get("/portal/v1/me", me)
    other.router.add_post("/v1/auth/grant", grant)
    behind = TestServer(other)
    await behind.start_server()
    address = str(behind.make_url("")).rstrip("/")
    for name, value in {
        "VARTALOOP_BASE_URL": address,
        "VARTALOOP_STT_URL": address.replace("http", "ws", 1),
        "VARTALOOP_STT_API_KEY": "stt-key",
        "ROUTE_PREFIX": "/integration/livekit",
        "ALLOWED_ORIGINS": "https://tts.vartaloop.ai",
        "TRUST_X_FORWARDED_FOR": "true",
        "STT_TOKENS_PER_IP_PER_HOUR": "3",
        "SERVE_STATIC": "false",
    }.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("token_server_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    client = TestClient(TestServer(module.make_app()))
    await client.start_server()
    yield client, module, asked
    await client.close()
    await behind.close()


PATH = "/integration/livekit/stt-token"


async def test_an_admin_gets_a_token_and_the_address(service):
    client, _, asked = service
    resp = await client.post(PATH, headers={"Authorization": "Bearer admin"}, json={})
    assert resp.status == 200
    assert await resp.json() == {
        "access_token": "vt_tmp_1",
        "expires_in": 60,
        "url": "wss://api.vartaloop.ai/v1/listen",
    }
    assert resp.headers["Cache-Control"] == "no-store"
    assert asked == [("stt-key", {"ttl_seconds": 60})]


@pytest.mark.parametrize(
    "headers, status",
    [
        ({}, 401),
        ({"Authorization": "Bearer nobody"}, 401),
        ({"Authorization": "Bearer user"}, 403),
        ({"Authorization": "Bearer preview"}, 403),
    ],
)
async def test_nobody_else_does(service, headers, status):
    client, _, asked = service
    resp = await client.post(PATH, headers=headers, json={})
    assert resp.status == status
    assert asked == []


@pytest.mark.parametrize(
    "access, statuses",
    [
        ("admin", {"admin": 200, "preview": 403, "user": 403}),
        ("preview", {"admin": 200, "preview": 200, "user": 403}),
        ("signed-in", {"admin": 200, "preview": 200, "user": 200}),
        ("a typing mistake", {"admin": 200, "preview": 403, "user": 403}),
    ],
)
async def test_who_may_follows_the_setting(service, monkeypatch, access, statuses):
    client, module, _ = service
    monkeypatch.setattr(module, "STT_ACCESS", access)
    for who, status in statuses.items():
        resp = await client.post(PATH, headers={"Authorization": f"Bearer {who}"})
        assert (who, resp.status) == (who, status)


async def test_open_to_every_account_when_set_so(service, monkeypatch):
    client, module, _ = service
    monkeypatch.setattr(module, "STT_ACCESS", "signed-in")
    resp = await client.post(PATH, headers={"Authorization": "Bearer user"})
    assert resp.status == 200
    assert (await client.post(PATH)).status == 401


async def test_the_hourly_limit_counts_the_address_the_load_balancer_saw(service):
    client, _, _ = service

    async def ask(forwarded):
        headers = {"Authorization": "Bearer admin", "X-Forwarded-For": forwarded}
        return (await client.post(PATH, headers=headers)).status

    # the caller makes up a new first entry each time; the load balancer's own two come last
    assert [await ask(f"9.9.9.{i},1.2.3.4,10.0.0.1") for i in range(4)] == [200, 200, 200, 429]
    assert await ask("5.6.7.8,10.0.0.1") == 200


async def test_a_speech_server_that_refuses_or_is_away_gives_502(service, monkeypatch):
    client, module, _ = service
    monkeypatch.setattr(module, "STT_API_KEY", "wrong")
    assert (await client.post(PATH, headers={"Authorization": "Bearer admin"})).status == 502
    monkeypatch.setattr(module, "STT_URL", "ws://127.0.0.1:1")
    assert (await client.post(PATH, headers={"Authorization": "Bearer admin"})).status == 502
    monkeypatch.setattr(module, "STT_URL", "")
    assert (await client.post(PATH, headers={"Authorization": "Bearer admin"})).status == 503


async def test_a_page_on_another_allowed_address_may_ask(service):
    client, _, _ = service
    asks = {"Origin": "https://tts.vartaloop.ai", "Access-Control-Request-Method": "POST"}
    resp = await client.options(PATH, headers=asks)
    assert resp.status == 204
    assert resp.headers["Access-Control-Allow-Origin"] == "https://tts.vartaloop.ai"
    assert "Authorization" in resp.headers["Access-Control-Allow-Headers"]
    resp = await client.options(PATH, headers={**asks, "Origin": "https://example.com"})
    assert "Access-Control-Allow-Origin" not in resp.headers

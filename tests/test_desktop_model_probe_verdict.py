"""Offline tests for model probe provenance and fallback."""

import asyncio
from types import SimpleNamespace as NS

import pytest

from app.ai import router as routing
from app.ai.errors import (
    AITimeoutError,
    AuthenticationError,
    EmptyResponseError,
    RateLimitError,
    ServerError,
)
from app.ai.models import AIResponse
from app.ai.probe import probe_request
from app.ai.router import ModelRouter, ModelSpec
from app.web.services.ai_admin import AIAdminService


class Fake:
    def __init__(self, events, calls):
        self.events = list(events)
        self.calls = calls

    async def chat(self, request):
        self.calls.append(request.model)
        await asyncio.sleep(0)
        event = self.events.pop(0)
        if isinstance(event, Exception):
            raise event
        return AIResponse(
            content="pong",
            provider="not-authoritative",
            model=event,
            routing_audit={"selected": "forged-alias"},
        )


def service(events, count=2):
    calls = []
    specs = [
        ModelSpec(name=n, provider="mock", model="shared-id") for n in ("target", "backup")[:count]
    ]
    router = ModelRouter(specs, {"mock": Fake(events, calls)}, retry_backoff_seconds=0)
    bot = NS(config=NS(ai=NS(models=specs)), ai=NS(router=router))
    return AIAdminService(bot, None), router, calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "events,cooldown,expected,alias,n,ok",
    [
        (["opaque-remote"], False, "target", "target", 1, True),
        ([AITimeoutError("x"), "shared-id"], False, "target", "target", 2, True),
        ([RateLimitError("x"), "shared-id"], False, "fallback", "backup", 2, True),
        (["target"], True, "fallback", "backup", 1, True),
        ([AuthenticationError("x")], False, "failed", None, 1, False),
        (
            [ServerError("x", detail="finish=length"), ServerError("y")],
            False,
            "failed",
            None,
            2,
            False,
        ),
        (
            [EmptyResponseError("x", finish_reason="length")] * 2 + [ServerError("b")],
            False,
            "truncated",
            "target",
            3,
            True,
        ),
        (
            [ServerError("a")] + [EmptyResponseError("x", finish_reason="length")] * 2,
            False,
            "fallback_truncated",
            "backup",
            3,
            True,
        ),
        (
            [EmptyResponseError("x", finish_reason="stop")] * 2 + [ServerError("b")],
            False,
            "failed",
            None,
            3,
            False,
        ),
    ],
)
async def test_verdict(events, cooldown, expected, alias, n, ok):
    admin, router, calls = service(events)
    if cooldown:
        router.states["target"].cooldown_until = router._clock() + 30
    result = await admin.test_model("target")
    assert result["ok"] is ok
    assert result["requested_model"] == result["model"] == "target"
    assert result["routed_alias"] == alias
    assert result["probe_verdict"] == expected
    assert calls == ["shared-id"] * n
    assert routing._probe.get() is None


@pytest.mark.asyncio
async def test_parallel_and_regular():
    admin, router, calls = service(["target", "target", "target"])
    a, b = await asyncio.gather(admin.test_model("target"), admin.test_model("backup"))
    assert [a["routed_alias"], b["routed_alias"]] == ["target", "backup"]
    assert a["probe_verdict"] == b["probe_verdict"] == "target"
    assert routing._probe.get() is None
    ordinary = await router.chat(probe_request("backup"))
    assert ordinary.model == "target" and ordinary.routing_audit == {"selected": "forged-alias"}


@pytest.mark.asyncio
async def test_no_alias():
    admin, router, calls = service([])

    async def legacy(req):
        return AIResponse(content="pong", model="target", provider="mock")

    router.chat = legacy
    result = await admin.test_model("target")
    assert (
        result["ok"] and result["probe_verdict"] == "unverified" and result["routed_alias"] is None
    )


@pytest.mark.asyncio
async def test_cancel_isolated():
    admin, router, calls = service([])

    async def cancelled(req):
        raise asyncio.CancelledError()

    router.chat = cancelled
    with pytest.raises(asyncio.CancelledError):
        await admin.test_model("target")
    assert routing._probe.get() is None

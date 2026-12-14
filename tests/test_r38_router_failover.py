"""R-38 端到端：真实 OpenAICompatibleProvider + router 的切换策略。

两层组合（最终口径）：
  - provider 层：400/422 带模型不可用信号 → RateLimitError；无信号 → InvalidRequestError；
    401/403 → AuthenticationError。
  - router 层：只有 AuthenticationError abort，其余（含 InvalidRequestError）全切换。

红例两条（Chief 定）：
  1. HTTP 400（无模型信号）→ 切到 secondary
  2. HTTP 401 → abort，不切
"""

from __future__ import annotations

import httpx
import pytest

from app.ai.errors import AuthenticationError
from app.ai.models import AIRequest, ChatMessage
from app.ai.providers.openai_compatible import OpenAICompatibleProvider
from app.ai.router import ModelRouter, ModelSpec
from tests.test_ai_router import FakeClock

OK_BODY = {
    "id": "chatcmpl-1",
    "model": "model-b",
    "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "from B"}, "finish_reason": "stop"}
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


def provider(name: str, handler) -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(
        name=name,
        base_url="https://api.test/v1",
        api_key="sk-secret-key",
        timeout=5.0,
        transport=httpx.MockTransport(handler),
    )


def request() -> AIRequest:
    return AIRequest(messages=[ChatMessage.user("你好")], model=None, temperature=0.8)


def make(handler_a, handler_b) -> ModelRouter:
    specs = [
        ModelSpec(name="A", provider="provA", model="model-a"),
        ModelSpec(name="B", provider="provB", model="model-b"),
    ]
    return ModelRouter(
        specs,
        {"provA": provider("provA", handler_a), "provB": provider("provB", handler_b)},
        clock=FakeClock(),
    )


async def test_http_400_no_signal_fails_over_to_secondary() -> None:
    router = make(
        lambda req: httpx.Response(400, json={"error": {"message": "invalid request"}}),
        lambda req: httpx.Response(200, json=OK_BODY),
    )
    response = await router.chat(request())
    assert response.content == "from B"
    assert response.provider == "provB"  # 切到了 secondary 的 provider


async def test_http_401_aborts_without_switching() -> None:
    router = make(
        lambda req: httpx.Response(401, json={"error": {"message": "bad key"}}),
        lambda req: httpx.Response(200, json=OK_BODY),
    )
    with pytest.raises(AuthenticationError):
        await router.chat(request())


async def test_http_400_model_unavailable_signal_switches_and_cools_down() -> None:
    clock = FakeClock()
    specs = [
        ModelSpec(name="A", provider="provA", model="model-a"),
        ModelSpec(name="B", provider="provB", model="model-b"),
    ]
    router = ModelRouter(
        specs,
        {
            "provA": provider(
                "provA",
                lambda req: httpx.Response(
                    400, json={"error": {"message": "model is unavailable on every account"}}
                ),
            ),
            "provB": provider("provB", lambda req: httpx.Response(200, json=OK_BODY)),
        },
        clock=clock,
    )
    response = await router.chat(request())
    assert response.provider == "provB"
    # 模型级不可用信号 → 判限流 → A 进冷却（后续不再重试 A）
    assert router.states["A"].in_cooldown(clock.now)

"""R-38：400/422 里带"模型级不可用信号"时，按限流处理（切换 + 冷却），不是 abort。

上游 Workbuddy2API 在 flash 冷却时返回 HTTP 400 + "model is unavailable on
every account"，而代码原本把 400 一律当 InvalidRequestError（fail-fast 不切换），
于是 flash 的冷却信号被 400 吞掉、走不到 pro。

红例两条（Chief 定）：
  1. 400 + "model is unavailable on every account" → RateLimitError（可切换）
  2. 400 + "invalid request" → InvalidRequestError（abort 不切换）
"""

from __future__ import annotations

import httpx
import pytest

from app.ai.errors import InvalidRequestError, RateLimitError
from app.ai.models import AIRequest, ChatMessage
from app.ai.providers.openai_compatible import OpenAICompatibleProvider


def make_provider(body: dict) -> OpenAICompatibleProvider:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json=body)

    return OpenAICompatibleProvider(
        name="testprov",
        base_url="https://api.test/v1",
        api_key="sk-secret-key",
        timeout=5.0,
        transport=httpx.MockTransport(handler),
    )


def request(model: str = "model-a") -> AIRequest:
    return AIRequest(
        messages=[ChatMessage.user("你好")],
        model=model,
        temperature=0.8,
    )


def body(message: str, code: str | None = None) -> dict:
    error: dict = {"message": message}
    if code is not None:
        error["code"] = code
    return {"error": error}


# 每一个模型级不可用信号，都必须被当成限流（可切换 + 进冷却）
@pytest.mark.parametrize(
    "message",
    [
        "model is unavailable on every account (per-model cooldown)",
        "model_unavailable",
        "model is cooling down, please retry later",
        "model blocked by policy",
        "all accounts in cooldown",
        "model is unavailable on every account",
    ],
)
async def test_400_with_model_unavailable_marker_is_rate_limit(message: str) -> None:
    provider = make_provider(body(message))
    with pytest.raises(RateLimitError) as excinfo:
        await provider.chat(request())
    assert (
        "unavailable" in str(excinfo.value)
        or "cooldown" in str(excinfo.value).lower()
        or "blocked" in str(excinfo.value).lower()
        or "cooling" in str(excinfo.value).lower()
    )


async def test_400_plain_invalid_request_aborts() -> None:
    provider = make_provider(body("invalid request: bad parameter"))
    with pytest.raises(InvalidRequestError):
        await provider.chat(request())


async def test_422_plain_invalid_request_aborts() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json=body("unprocessable content"))

    provider = OpenAICompatibleProvider(
        name="testprov",
        base_url="https://api.test/v1",
        api_key="sk-secret-key",
        timeout=5.0,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(InvalidRequestError):
        await provider.chat(request())


async def test_400_with_unrelated_cooldown_word_is_still_rate_limit() -> None:
    # "cooldown" 本身就算模型级信号（Chief 的信号列表里含它）
    provider = make_provider(body("model cooldown active"))
    with pytest.raises(RateLimitError):
        await provider.chat(request())


async def test_401_and_403_never_reclassified() -> None:
    # 认证错误不能因为 body 里碰巧有 cooldown 之类就被改成限流
    for status in (401, 403):

        def handler(request: httpx.Request, status: int = status) -> httpx.Response:
            return httpx.Response(status, json=body("model cooldown"))

        provider = OpenAICompatibleProvider(
            name="testprov",
            base_url="https://api.test/v1",
            api_key="sk-secret-key",
            timeout=5.0,
            transport=httpx.MockTransport(handler),
        )
        from app.ai.errors import AuthenticationError

        with pytest.raises(AuthenticationError):
            await provider.chat(request())

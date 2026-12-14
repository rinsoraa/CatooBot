"""Strict OpenAI-compatible control plane and error policy for managed routing."""

from __future__ import annotations

import math

import httpx

from app.ai.errors import (
    AIConnectionError,
    AITimeoutError,
    AuthenticationError,
    InvalidRequestError,
    RateLimitError,
    SafetyRefusalError,
    ServerError,
    UnknownAIError,
)
from app.ai.providers.openai_compatible import OpenAICompatibleProvider


class ManagedOpenAIProvider(OpenAICompatibleProvider):
    def __init__(self, *, api_key: str, **kwargs) -> None:
        super().__init__(api_key=api_key, trust_env=False, log_response=False, **kwargs)
        self._credential = api_key

    async def list_models(self) -> list[str]:
        data = await self._control("GET", "/models")
        rows = data.get("data")
        if not isinstance(rows, list):
            raise UnknownAIError(self.name, "invalid model list")
        return list(
            dict.fromkeys(
                row["id"]
                for row in rows
                if isinstance(row, dict) and isinstance(row.get("id"), str)
            )
        )

    async def embed_vectors(self, model: str, texts: list[str]) -> tuple[list[list[float]], dict]:
        data = await self._control("POST", "/embeddings", model=model, input=texts)
        if data.get("model", model) != model:
            raise InvalidRequestError(self.name, "embedding model identity mismatch")
        try:
            rows = sorted(data["data"], key=lambda row: row["index"])
            if [row["index"] for row in rows] != list(range(len(texts))):
                raise ValueError
            vectors = [row["embedding"] for row in rows]
            if any(
                not isinstance(vector, list)
                or not vector
                or any(
                    type(value) not in (float, int) or not math.isfinite(value) for value in vector
                )
                for vector in vectors
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            raise UnknownAIError(self.name, "invalid embedding response") from None
        usage = data.get("usage")
        return vectors, usage if isinstance(usage, dict) else {}

    async def _control(self, method: str, path: str, **payload) -> dict:
        try:
            if payload:
                response = await self._client.request(method, path, json=payload)
            else:
                response = await self._client.request(method, path)
        except httpx.TimeoutException:
            raise AITimeoutError(self.name) from None
        except httpx.TransportError:
            raise AIConnectionError(self.name) from None
        if response.status_code != 200:
            raise self._http_error(response.status_code, str(payload.get("model", "")), response)
        data = self._object(response)
        if not isinstance(data, dict):
            raise UnknownAIError(self.name, "invalid response object")
        return data

    @staticmethod
    def _object(response: httpx.Response) -> dict | None:
        try:
            data = response.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _parse_success(self, model: str, response: httpx.Response):
        data = self._object(response)
        if data is None:
            raise UnknownAIError(self.name, "invalid response object")
        if data.get("error"):
            raise self._http_error(200, model, response)
        choices = data.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            first = choices[0]
            message = first.get("message")
            if first.get("finish_reason") in ("content_filter", "safety") or (
                isinstance(message, dict) and message.get("refusal")
            ):
                raise SafetyRefusalError("provider safety refusal")
        parsed = super()._parse_success(model, response)
        if self._credential in parsed.model:
            parsed.model = model
        return parsed

    def _http_error(self, status: int, model: str, response: httpx.Response) -> Exception:
        if status in (401, 403):
            return AuthenticationError(self.name)
        data = self._object(response) or {}
        error = data.get("error")
        code = (error.get("code") or error.get("type")) if isinstance(error, dict) else None
        detail = self._error_detail(response).lower()
        if any(
            marker in detail
            for marker in (
                "content_filter",
                "content filter",
                "content_policy",
                "safety",
                "moderation",
                "policy_violation",
            )
        ):
            return SafetyRefusalError("provider safety refusal")
        if status == 429 and (
            code in ("rate_limit_exceeded", "rate_limit", "too_many_requests")
            or not response.content
            and response.headers.get("Retry-After")
        ):
            return RateLimitError(self.name, model)
        if status in (502, 503, 504) and (
            not response.content
            or code
            in (
                "server_error",
                "service_unavailable",
                "bad_gateway",
                "gateway_timeout",
            )
        ):
            return ServerError(self.name, model, status)
        return InvalidRequestError(self.name, f"HTTP {status}")

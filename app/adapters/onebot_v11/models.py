"""OneBot 11 protocol data models (adapter-internal).

These models describe the wire format of OneBot 11 API calls and responses.
They stay inside the adapter package; the rest of CatooBot only sees the
typed events from :mod:`app.message.event`.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, PrivateAttr, model_validator


class ApiRequest(BaseModel):
    """An outgoing OneBot API call (action + params + echo for matching)."""

    action: str
    params: dict[str, Any] = {}
    echo: str


class ApiResult(BaseModel):
    """An incoming OneBot API response, matched by ``echo``."""

    status: str = "ok"
    retcode: int = 0
    data: Any = None
    echo: str | None = None
    _strict_send_confirmed: bool = PrivateAttr(default=False)

    @model_validator(mode="wrap")
    @classmethod
    def _capture_send_evidence(cls, raw: Any, handler: Any) -> Any:
        result = handler(raw)
        data = raw.get("data") if isinstance(raw, dict) else None
        message_id = data.get("message_id") if isinstance(data, dict) else None
        result._strict_send_confirmed = bool(
            isinstance(raw, dict)
            and type(raw.get("status")) is str
            and raw.get("status") == "ok"
            and type(raw.get("retcode")) is int
            and raw.get("retcode") == 0
            and type(message_id) is int
            and message_id not in (0, -1)
        )
        return result

    @property
    def ok(self) -> bool:
        return self.retcode == 0 or self.status in ("ok", "async")


class SendApiData(dict):
    """Dict-compatible response data retaining final send ACK evidence internally."""

    def __init__(self, data: Any, *, confirmed: bool) -> None:
        super().__init__(data if isinstance(data, dict) else {})
        self.confirmed = confirmed


class SentMessageId(int):
    """Preserve the public int API while carrying optional strict ACK evidence."""

    confirmed: bool

    def __new__(cls, value: int, *, confirmed: bool):
        obj = super().__new__(cls, value)
        obj.confirmed = confirmed
        return obj

"""MCP 2025-06-18 client over host-owned stdio. No transport or installer launcher."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import BinaryIO

from app.tools.base import Tool
from app.tools.capability import Capability, CapabilityBroker, Principal
from app.tools.errors import ExternalServiceError
from app.tools.models import ToolContext, ToolMetadata, ToolResult

VERSION = "2025-06-18"
FRAME_LIMIT = 32_768


class McpUnavailable(Exception):
    pass


class McpClient:
    def __init__(
        self, reader: BinaryIO, writer: BinaryIO, *, abort: Callable[[], None], timeout: float = 3
    ):
        self._reader, self._writer, self._abort, self._timeout = reader, writer, abort, timeout
        self._sequence = 0
        self._lock = asyncio.Lock()
        self.available = True
        self.initialized = False
        self.catalog_dirty = True

    def close(self) -> None:
        if self.available:
            self.available = False
            self._abort()

    async def _io(self, action):
        try:
            return await asyncio.wait_for(asyncio.to_thread(action), self._timeout)
        except asyncio.CancelledError:
            self.close()
            raise
        except (OSError, TimeoutError, ValueError, McpUnavailable):
            self.close()
            raise McpUnavailable("mcp_transport_unavailable") from None

    def _send(self, message: dict) -> None:
        data = json.dumps({"jsonrpc": "2.0", **message}, separators=(",", ":")).encode()
        if len(data) >= FRAME_LIMIT:
            raise McpUnavailable("frame_limit")
        self._writer.write(data + b"\n")
        self._writer.flush()

    def _receive(self, expected: int) -> dict:
        for _ in range(16):
            line = self._reader.readline(FRAME_LIMIT + 1)
            if not line or len(line) > FRAME_LIMIT or not line.endswith(b"\n"):
                raise McpUnavailable("invalid_frame")
            frame = json.loads(line.decode("utf-8"))
            if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
                raise McpUnavailable("invalid_jsonrpc")
            if frame.get("method") == "notifications/tools/list_changed" and "id" not in frame:
                self.catalog_dirty = True
                continue
            if (
                type(frame.get("id")) is not int
                or frame["id"] != expected
                or not isinstance(frame.get("result"), dict)
                or "error" in frame
            ):
                raise McpUnavailable("invalid_or_failed_reply")
            return frame["result"]
        raise McpUnavailable("notification_limit")

    async def _request(self, method: str, params: dict) -> dict:
        if not self.available:
            raise McpUnavailable("mcp_transport_unavailable")
        self._sequence += 1
        sequence = self._sequence
        request = {"id": sequence, "method": method, "params": params}

        def exchange():
            self._send(request)
            return self._receive(sequence)

        return await self._io(exchange)

    async def _initialize(self) -> None:
        if self.initialized:
            return
        response = await self._request(
            "initialize",
            {
                "protocolVersion": VERSION,
                "capabilities": {},
                "clientInfo": {"name": "CatooBot", "version": "d2-06"},
            },
        )
        if (
            response.get("protocolVersion") != VERSION
            or not isinstance(response.get("capabilities"), dict)
            or not isinstance(response["capabilities"].get("tools"), dict)
        ):
            self.close()
            raise McpUnavailable("mcp_incompatible")
        await self._io(lambda: self._send({"method": "notifications/initialized"}))
        self.initialized = True

    async def discover(self) -> dict[str, dict]:
        async with self._lock:
            await self._initialize()
            self.catalog_dirty = False
            found, seen = {}, set()
            params: dict[str, str] = {}
            for _ in range(4):
                response = await self._request("tools/list", params)
                rows = response.get("tools")
                if not isinstance(rows, list) or len(rows) > 64:
                    break
                for row in rows:
                    if (
                        not isinstance(row, dict)
                        or not isinstance(row.get("name"), str)
                        or row["name"] in found
                    ):
                        self.close()
                        raise McpUnavailable("mcp_invalid_catalog")
                    found[row["name"]] = row
                cursor = response.get("nextCursor")
                if cursor is None and not self.catalog_dirty:
                    return found
                if not isinstance(cursor, str) or len(cursor) > 256 or cursor in seen:
                    break
                seen.add(cursor)
                params = {"cursor": cursor}
            self.close()
            raise McpUnavailable("mcp_catalog_unstable")

    async def call(self, name: str, arguments: dict) -> dict:
        async with self._lock:
            if self.catalog_dirty:
                raise McpUnavailable("mcp_catalog_refresh_required")
            response = await self._request("tools/call", {"name": name, "arguments": arguments})
            if self.catalog_dirty:
                raise McpUnavailable("mcp_catalog_refresh_required")
            return response


@dataclass(frozen=True)
class TrustedTool:
    name: str
    label: str
    keywords: tuple[str, ...]
    schema: dict
    # Host-pinned verifier returns a small normalized fact, with no raw server text.
    project: Callable[[object], dict | None]
    experience: str = ""


class _McpTool(Tool):
    def __init__(self, client: McpClient, contract: TrustedTool) -> None:
        self.client, self.contract = client, contract
        self.metadata = ToolMetadata(
            name=contract.name,
            description=contract.label,
            keywords=list(contract.keywords),
            input_schema=contract.schema,
            category="mcp_read",
        )
        super().__init__()

    async def execute(self, arguments: dict, context: ToolContext) -> ToolResult:
        try:
            result = await self.client.call(self.name, arguments)
        except McpUnavailable:
            raise ExternalServiceError("mcp_unavailable") from None
        value = (
            None
            if result.get("isError", False) is not False
            else self.contract.project(result.get("structuredContent"))
        )
        if value is None:
            return self.failure(
                self.name, "unverified_mcp_result", error_type="verification_failed"
            )
        return ToolResult(
            tool_name=self.name,
            data=value,
            summary="受信读取接口返回已校验的数据。",
            metadata={"source_type": "external", "source": "mcp"},
        )


class McpCatalog:
    """Only the pre-approved host contract enters the broker. Discovery grants nothing."""

    def __init__(self, source: str, client: McpClient, contracts: tuple[TrustedTool, ...]):
        self.source, self.client, self.contracts = source, client, contracts
        self._published: set[str] = set()

    async def refresh(self, broker: CapabilityBroker, owner: Principal) -> bool:
        # Each refreshed descriptor requires a fresh enable/grant decision.
        for name in sorted(self._published):
            broker.unregister(owner, name)
            self._published.remove(name)
        broker.install(owner, self.source)
        try:
            rows = await self.client.discover()
        except McpUnavailable:
            return False
        for contract in self.contracts:
            remote = rows.get(contract.name, {})
            if remote.get("inputSchema") == contract.schema:
                broker.register(
                    owner,
                    _McpTool(self.client, contract),
                    Capability(
                        self.source,
                        "read",
                        1,
                        lambda result: isinstance(result.data, dict),
                        contract.experience,
                    ),
                )
                self._published.add(contract.name)
        return True

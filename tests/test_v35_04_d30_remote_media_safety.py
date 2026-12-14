"""D30（V35-04 批次 B）：远端媒体安全 —— 网络层 + 记忆层。

背景（今天盘查的实际缺口）：入站图片要下载才能做视觉理解，而下载曾是
``httpx(follow_redirects=True).get(url)``：不限协议、不拦内网/环回/链路本地/云元数据、
不限跳数、不限体积、不校验 content-type；同时远端图片会**直接写进持久记忆**。

本文件按 Chief 列出的行为逐条验，字母标号（A–F）是**我方对 Life 的 D30-A～D + 他的 E/F
的临时映射**，若 Life 的字母与此不同，只改标签、不改断言：

* **A** 协议：默认只允许 https；
* **B** 地址：私网/环回/链路本地/保留/未指定/云元数据，以及“域名解析到这些地址”一律拒；
* **C** 重定向：关闭自动跟随，逐跳复验（含 https→http 降级、跳数上限）；
* **D** 响应：体积上限（流式中止）与 content-type 允许列表；
* **E** 记忆：远端媒体默认**不写**持久记忆，缺 ``audience_scope`` 也拒；
* **F** 接线：``MediaRuntime`` 默认下载器必须走闸门，拒绝要具名。
"""

from __future__ import annotations

import logging
import types

import pytest

from app.media.memory_bridge import (
    REMOTE_REFUSAL_AUDIENCE_MISMATCH,
    REMOTE_REFUSAL_NO_AUDIENCE,
    REMOTE_REFUSAL_UNTRUSTED,
    memory_admission,
    record_image_memories,
)
from app.media.models import VisionResult
from app.media.net_guard import FetchPolicy, MediaFetchRejected, safe_fetch, validate_url

PUBLIC_IP = "93.184.216.34"


def _resolver_public(host: str, port: int) -> list[str]:
    return [PUBLIC_IP]


# ----------------------------------------------------------------- fakes


class FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        chunks: list[bytes] | None = None,
    ) -> None:
        self.status_code = status
        self.headers = dict(headers or {})
        self._body = body
        self._chunks = chunks

    @property
    def is_redirect(self) -> bool:
        return self.status_code in (301, 302, 303, 307, 308) and "location" in self.headers

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"status {self.status_code}")

    async def aiter_bytes(self):
        if self._chunks is not None:
            for chunk in self._chunks:
                yield chunk
            return
        yield self._body


class FakeStream:
    def __init__(self, response: FakeResponse) -> None:
        self._response = response

    async def __aenter__(self) -> FakeResponse:
        return self._response

    async def __aexit__(self, *exc) -> None:
        return None


class FakeClient:
    def __init__(self, responses: dict[str, FakeResponse]) -> None:
        self._responses = responses
        self.seen: list[str] = []

    def stream(self, method: str, url: str) -> FakeStream:
        self.seen.append(url)
        return FakeStream(self._responses[url])

    async def __aenter__(self) -> FakeClient:
        return self

    async def __aexit__(self, *exc) -> None:
        return None


def _fetch(url: str, responses: dict[str, FakeResponse], **policy_kwargs) -> tuple[bytes, str]:
    import asyncio

    policy = FetchPolicy(**policy_kwargs)
    return asyncio.run(
        safe_fetch(
            url,
            policy,
            client_factory=lambda: FakeClient(responses),
            resolver=_resolver_public,
        )
    )


# ----------------------------------------------------------------- A: scheme


class TestScheme:
    def test_http_rejected_by_default(self) -> None:
        with pytest.raises(MediaFetchRejected) as exc:
            validate_url("http://example.com/a.png", FetchPolicy(), resolver=_resolver_public)
        assert exc.value.reason == "scheme_not_allowed"

    def test_https_accepted(self) -> None:
        assert validate_url("https://example.com/a.png", FetchPolicy(), resolver=_resolver_public)

    def test_http_allowed_only_when_enabled(self) -> None:
        policy = FetchPolicy(allow_http=True)
        assert validate_url("http://example.com/a.png", policy, resolver=_resolver_public)

    @pytest.mark.parametrize(
        "url", ["file:///c:/x.png", "data:image/png;base64,AA", "ftp://x/y.png"]
    )
    def test_other_schemes_rejected(self, url: str) -> None:
        with pytest.raises(MediaFetchRejected) as exc:
            validate_url(url, FetchPolicy(), resolver=_resolver_public)
        assert exc.value.reason == "scheme_not_allowed"


# ----------------------------------------------------------------- B: address


class TestAddresses:
    @pytest.mark.parametrize(
        "url",
        [
            "https://192.168.1.10/a.png",  # 私网
            "https://127.0.0.1/a.png",  # 环回
            "https://169.254.169.254/latest/meta-data/",  # 云元数据
            "https://0.0.0.0/a.png",  # 未指定
            "https://224.0.0.1/a.png",  # 组播
            "https://[::1]/a.png",  # IPv6 环回
        ],
    )
    def test_blocked_literal_addresses(self, url: str) -> None:
        with pytest.raises(MediaFetchRejected) as exc:
            validate_url(url, FetchPolicy(), resolver=_resolver_public)
        assert exc.value.reason in ("address_blocked", "scheme_not_allowed")

    def test_localhost_name_blocked(self) -> None:
        with pytest.raises(MediaFetchRejected) as exc:
            validate_url("https://localhost/a.png", FetchPolicy(), resolver=_resolver_public)
        assert exc.value.reason == "host_blocked"

    def test_hostname_resolving_to_private_is_blocked(self) -> None:
        """攻击面：`https://evil.example/a.png` 解析到内网。"""
        with pytest.raises(MediaFetchRejected) as exc:
            validate_url(
                "https://evil.example/a.png",
                FetchPolicy(),
                resolver=lambda host, port: ["10.1.2.3"],
            )
        assert exc.value.reason == "address_blocked"

    def test_mixed_resolution_is_blocked(self) -> None:
        """一个域名同时解析到公网与私网时，整体拒绝（不允许靠连接顺序赌一次）。"""
        with pytest.raises(MediaFetchRejected) as exc:
            validate_url(
                "https://mixed.example/a.png",
                FetchPolicy(),
                resolver=lambda host, port: [PUBLIC_IP, "192.168.0.5"],
            )
        assert exc.value.reason == "address_blocked"

    def test_allowlist_is_enforced_when_set(self) -> None:
        policy = FetchPolicy(allowed_hosts=frozenset({"cdn.example"}))
        assert validate_url("https://cdn.example/a.png", policy, resolver=_resolver_public)
        with pytest.raises(MediaFetchRejected) as exc:
            validate_url("https://other.example/a.png", policy, resolver=_resolver_public)
        assert exc.value.reason == "host_not_allowlisted"


# ------------------------------------------------------------- C: redirects


class TestRedirects:
    def test_redirect_to_private_is_blocked(self) -> None:
        responses = {
            "https://public.example/a.png": FakeResponse(
                status=302, headers={"location": "https://192.168.0.9/a.png"}
            ),
        }
        with pytest.raises(MediaFetchRejected) as exc:
            _fetch("https://public.example/a.png", responses)
        assert exc.value.reason == "address_blocked"

    def test_https_downgrade_is_blocked(self) -> None:
        responses = {
            "https://public.example/a.png": FakeResponse(
                status=302, headers={"location": "http://public.example/a.png"}
            ),
        }
        with pytest.raises(MediaFetchRejected) as exc:
            _fetch("https://public.example/a.png", responses)
        assert exc.value.reason == "scheme_not_allowed"

    def test_too_many_hops_is_blocked(self) -> None:
        responses = {
            f"https://hop{i}.example/a.png": FakeResponse(
                status=302, headers={"location": f"https://hop{i + 1}.example/a.png"}
            )
            for i in range(5)
        }
        with pytest.raises(MediaFetchRejected) as exc:
            _fetch("https://hop0.example/a.png", responses, max_redirects=2)
        assert exc.value.reason == "too_many_redirects"

    def test_redirect_to_public_image_succeeds(self) -> None:
        responses = {
            "https://public.example/a.png": FakeResponse(
                status=302, headers={"location": "https://cdn.example/b.png"}
            ),
            "https://cdn.example/b.png": FakeResponse(
                headers={"content-type": "image/png"}, body=b"PNGDATA"
            ),
        }
        data, ctype = _fetch("https://public.example/a.png", responses)
        assert data == b"PNGDATA" and ctype.startswith("image/png")


# --------------------------------------------------------------- D: response


class TestResponseLimits:
    def test_content_type_not_allowed(self) -> None:
        responses = {
            "https://public.example/a.png": FakeResponse(
                headers={"content-type": "text/html"}, body=b"<html>"
            )
        }
        with pytest.raises(MediaFetchRejected) as exc:
            _fetch("https://public.example/a.png", responses)
        assert exc.value.reason == "content_type_not_allowed"

    def test_oversized_stream_aborts(self) -> None:
        responses = {
            "https://public.example/a.png": FakeResponse(
                headers={"content-type": "image/png"},
                chunks=[b"x" * 100, b"x" * 100, b"x" * 100],
            )
        }
        with pytest.raises(MediaFetchRejected) as exc:
            _fetch("https://public.example/a.png", responses, max_bytes=250)
        assert exc.value.reason == "too_large"


# ---------------------------------------------------------------- E: memory


class FakeManager:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def remember(self, scope, ref, content, **kwargs):
        self.calls.append({"scope": scope, "ref": ref, "content": content, **kwargs})
        return object()


def _item(source_type: str = "qq_image", url: str = "https://cdn.example/a.png"):
    return types.SimpleNamespace(
        media_type="image", source_type=source_type, url=url, sha256="a" * 64
    )


def _vision() -> VisionResult:
    return VisionResult(summary="一只在键盘上的猫", objects=["猫", "键盘"], confidence=0.8)


class TestMemoryGate:
    def test_admission_matrix(self) -> None:
        assert memory_admission(remote=False, trusted=False, audience_scope="") == (
            True,
            "local_media",
        )
        assert memory_admission(remote=True, trusted=False, audience_scope="group:1") == (
            False,
            REMOTE_REFUSAL_UNTRUSTED,
        )
        assert memory_admission(remote=True, trusted=True, audience_scope="") == (
            False,
            REMOTE_REFUSAL_NO_AUDIENCE,
        )
        assert memory_admission(remote=True, trusted=True, audience_scope="group:1") == (
            True,
            "trusted_remote_media",
        )

    async def test_remote_media_is_not_remembered_by_default(self, caplog) -> None:
        manager = FakeManager()
        with caplog.at_level(logging.INFO, logger="CatooBot.Media.Memory"):
            result = await record_image_memories(
                manager,
                scope="group",
                ref="123",
                entries=[(_item(), _vision())],
            )
        assert result is None and manager.calls == []
        assert any(REMOTE_REFUSAL_UNTRUSTED in record.getMessage() for record in caplog.records)

    async def test_trusted_without_audience_scope_is_refused(self, caplog) -> None:
        manager = FakeManager()
        with caplog.at_level(logging.INFO, logger="CatooBot.Media.Memory"):
            result = await record_image_memories(
                manager,
                scope="group",
                ref="123",
                entries=[(_item(), _vision())],
                trusted=True,
                audience_scope="",
            )
        assert result is None and manager.calls == []
        assert any(REMOTE_REFUSAL_NO_AUDIENCE in record.getMessage() for record in caplog.records)

    async def test_trusted_with_audience_writes_with_provenance(self) -> None:
        manager = FakeManager()
        await record_image_memories(
            manager,
            scope="group",
            ref="123",
            entries=[(_item(), _vision())],
            trusted=True,
            audience_scope="group:123",
        )
        assert len(manager.calls) == 1
        call = manager.calls[0]
        # 契约修正（2026-11-03）：不新造 ``source`` 枚举值——非法值会被 pydantic 拒绝、
        # 再被 outbox 当成暂时故障永久重放。远端身份改由 provenance 表达。
        assert call["source"] == "vision"
        assert call["provenance"]["audience_scope"] == "group:123"
        assert call["provenance"]["origin"] == "media_remote"

    async def test_mismatched_audience_is_refused_not_corrected(self, caplog) -> None:
        """受众与写入边界不一致是越界：不允许“顺手改写受众后照写”。"""
        manager = FakeManager()
        with caplog.at_level(logging.INFO, logger="CatooBot.Media.Memory"):
            result = await record_image_memories(
                manager,
                scope="user",
                ref="70001",
                entries=[(_item(), _vision())],
                user_id="70001",
                trusted=True,
                audience_scope="user:70002",
            )
        assert result is None and manager.calls == []
        assert any(
            REMOTE_REFUSAL_AUDIENCE_MISMATCH in record.getMessage() for record in caplog.records
        )

    async def test_local_media_is_unaffected(self) -> None:
        manager = FakeManager()
        await record_image_memories(
            manager,
            scope="user",
            ref="u1",
            entries=[(_item(source_type="", url=""), _vision())],
        )
        assert len(manager.calls) == 1
        assert manager.calls[0]["source"] == "vision"
        assert "audience_scope" not in manager.calls[0]["provenance"]


class TestPermanentRejectionIsNeverQueued:
    """A permanently invalid write must not sit in the replay queue forever."""

    async def test_invalid_source_is_rejected_before_the_outbox(self, tmp_path, caplog) -> None:
        from app.config.settings import DatabaseConfig, MemoryConfig
        from app.database.database import Database
        from app.memory.manager import MemoryManager
        from app.memory.outbox import Outbox, outbox_path_for

        url = f"sqlite:///{tmp_path / 'reject.db'}"
        db = Database(DatabaseConfig(url=url))
        await db.connect()
        outbox = Outbox(outbox_path_for(url))
        manager = MemoryManager(MemoryConfig(semantic={"enabled": False}), db, outbox=outbox)
        try:
            with (
                caplog.at_level(logging.ERROR, logger="CatooBot.Memory"),
                pytest.raises(ValueError),
            ):
                await manager.remember(
                    "user", "1", "synthetic invalid source", source="media_remote"
                )
            assert await outbox.pending_count() == 0, (
                "permanently invalid write was queued for replay"
            )
            assert any("not queued" in record.getMessage() for record in caplog.records), (
                "rejection must be named in the log"
            )
        finally:
            await db.close()


# ------------------------------------------------------------- F: wiring


class TestRuntimeWiring:
    def _config(self, **overrides):
        base = dict(
            enabled=True,
            vision_model="",
            sticker_dir="data/stickers",
            media_dir="data/media",
            expression_enabled=True,
            sticker_cooldown_seconds=60,
            max_stickers_per_turn=1,
            auto_collect=True,
            max_library_size=100,
            acquisition_model="",
            indexer_enabled=False,
            analysis_version="v1",
            background_vision_enabled=False,
            background_vision_max_per_hour=0,
            recognition_timeout_seconds=1.0,
            import_as_sticker=True,
            remote_fetch_enabled=True,
            allowed_hosts=[],
            allow_http=False,
            max_download_bytes=1024,
            allowed_content_types=["image/"],
            max_redirects=2,
            remote_media_memory_trusted=False,
        )
        base.update(overrides)
        return types.SimpleNamespace(**base)

    def test_policy_is_built_from_config(self) -> None:
        from app.media.runtime import MediaRuntime

        runtime = MediaRuntime(config=self._config(allowed_hosts=["cdn.example"], max_redirects=1))
        assert runtime.fetch_policy.allowed_hosts == frozenset({"cdn.example"})
        assert runtime.fetch_policy.max_redirects == 1
        assert runtime.fetch_policy.allow_http is False

    async def test_disabled_fetch_is_rejected_with_reason(self) -> None:
        from app.media.runtime import MediaRuntime

        runtime = MediaRuntime(config=self._config(remote_fetch_enabled=False))
        with pytest.raises(MediaFetchRejected) as exc:
            await runtime._guarded_fetcher("https://cdn.example/a.png")
        assert exc.value.reason == "remote_fetch_disabled"

    async def test_download_logs_the_rejection_reason(self, caplog) -> None:
        from app.media.net_guard import MediaFetchRejected as Rejected
        from app.media.runtime import MediaRuntime

        runtime = MediaRuntime(config=self._config())

        async def rejecting(url: str):
            raise Rejected("address_blocked", detail="169.254.169.254")

        runtime._fetch_file = rejecting  # type: ignore[assignment]
        with caplog.at_level(logging.WARNING, logger="CatooBot.Media"):
            assert await runtime._download("https://evil.example/a.png") is None
        assert any("address_blocked" in record.getMessage() for record in caplog.records)

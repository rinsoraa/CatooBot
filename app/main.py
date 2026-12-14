"""CatooBot application entry point: wires config, logging, adapter, core."""

from __future__ import annotations

import asyncio
import sys

from app.adapters.onebot_v11.server import OneBotV11Server
from app.config.settings import load_config
from app.core.bot import Bot
from app.utils import console
from app.utils.logger import get_logger, setup_logging
from app.utils.narrator import narrate

VERSION = "v2.0"
TITLE = "C a t o o B o t"
SUBTITLE = "Multimodal + Sticker Runtime"
DEVELOPER = "Rinsora"


def print_banner() -> None:
    """Startup artwork, including the developer signature."""
    for line in console.banner(
        TITLE, SUBTITLE, version=VERSION, author=DEVELOPER, width=54, accent="bright_cyan"
    ):
        print(line)
    print()


def _startup_manifest(log) -> tuple[str, int]:
    """自报本次运行的是哪份字节（V35-04 批次 B / 残余 R4）。

    失败**绝不能**拖停启动：拿不到 manifest 是一个值得记下来的事实，不是拒绝启动的理由。
    因此这里把异常降级成 ``unavailable`` 并留下栈，而不是往外抛。
    """
    try:
        from app.utils.manifest import app_manifest

        return app_manifest()
    except Exception:  # noqa: BLE001 - 自报失败不许拖停启动
        log.warning("[Manifest] app_manifest unavailable; startup continues", exc_info=True)
        from app.utils.manifest import MANIFEST_UNAVAILABLE

        return MANIFEST_UNAVAILABLE, 0


def _startup_source_manifest(log) -> tuple[str, int]:
    """Report app/** + plugins/** separately; never relabel app_manifest."""
    try:
        from app.utils.manifest import source_manifest

        return source_manifest()
    except Exception:  # noqa: BLE001 - observability must not prevent startup
        log.warning("[Manifest] source_manifest unavailable; startup continues", exc_info=True)
        from app.utils.manifest import MANIFEST_UNAVAILABLE

        return MANIFEST_UNAVAILABLE, 0


async def _record_manifest_state(bot: Bot, manifest: str, files: int) -> None:
    """把 manifest 写进 ``sandbox_state``（尽力而为，失败只告警）。

    库里留一份的意义：事后不必再猜“当时跑的是哪份字节”，也不用依赖日志文件是否还在。
    写入失败不影响运行——观测手段不该成为新的故障点。
    """
    sandbox = getattr(bot, "sandbox", None)
    store = getattr(sandbox, "store", None) if sandbox is not None else None
    if store is None:
        return
    await store.state_set("app_manifest", f"{manifest} files={files}")


async def run() -> int:
    config = load_config()
    setup_logging(
        config.logging.level,
        config.logging.log_dir,
        color=config.logging.color,
        narrate=config.logging.narrate,
        narrate_thinking=config.logging.narrate_thinking,
    )
    log = get_logger("CatooBot")
    story = narrate()

    print_banner()
    story.note("boot", console.paint(f"启动 {VERSION} · developer {DEVELOPER}", "bright_white"))
    story.boot_step(
        "配置已加载",
        detail=(
            f"debug={config.bot.debug}, log={config.logging.level}, "
            f"ai={'on' if config.ai.enabled else 'off'}, "
            f"tools={'on' if config.tools.enabled else 'off'}, "
            f"agent={'on' if config.agent.enabled else 'off'}, "
            f"sandbox={'on' if config.sandbox.enabled else 'off'}"
        ),
    )
    # 启动即自报字节（V35-04 批次 B）：这一行同时也是**每次运行的边界**——
    # 日志按它切段，M2 的 LIVE 统计只认当前段。没有它，“线上跑的是哪份 app/**”
    # 就只能靠事后外部复算，这正是 R4（生产字节不可复算）的由来。
    manifest_sha, manifest_files = _startup_manifest(log)
    source_sha, source_files = _startup_source_manifest(log)
    log.info(
        "Starting CatooBot %s (developer: %s) app_manifest=%s files=%s "
        "source_manifest=%s source_files=%s",
        VERSION,
        DEVELOPER,
        manifest_sha[:16],
        manifest_files,
        source_sha[:16],
        source_files,
    )

    adapter = OneBotV11Server(config.onebot)
    bot = Bot(config, adapter)
    adapter.set_event_handler(bot.handle_event)

    try:
        await bot.start()
    except OSError as exc:
        story.boot_step("OneBot 端口绑定失败", detail=str(exc), ok=False)
        log.error("Failed to bind WebSocket server on %s: %s", config.onebot.url, exc)
        return 1

    # 库里也留一份（best-effort）：观测手段不该成为新的故障点。
    try:
        await _record_manifest_state(bot, manifest_sha, manifest_files)
    except Exception:  # noqa: BLE001 - 写不进去只告警
        log.warning("[Manifest] could not persist app_manifest into sandbox_state", exc_info=True)

    await bot.print_ready_panel()
    await bot.lifecycle.wait_for_signal()
    await bot.shutdown()
    return 0


def main() -> int:
    try:
        return asyncio.run(run())
    except KeyboardInterrupt:
        # wait_for_signal usually handles this; this guards early exits.
        print()
        narrate().quiet("收到中断信号，正在收尾…")
        return 0


if __name__ == "__main__":
    sys.exit(main())

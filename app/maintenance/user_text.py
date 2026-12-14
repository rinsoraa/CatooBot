"""原因码 → 人话（D26）。

规则：**用户可见的位置不许出现裸原因码**。API 的 JSON envelope 里 ``reason`` 仍然保留
（它是机器码，前端与测试都依赖），但任何渲染给人看的地方都必须走这里。

为什么单独立一个映射表而不是散落在各路由里：散落的文案一定会漂，而“用户看到原因码”
这件事已经发生过一次（``offline_maintenance_required`` 被原样显示）。一处定义，
两处消费（Web 路由 + Web API），并由门禁断言“可见处不含裸码”。
"""

from __future__ import annotations

#: 原因码 → 人话。文案要求：说清**为什么不能点**、**正确做法是什么**、**数据会怎样**。
RESET_REASON_TEXT: dict[str, str] = {
    "offline_maintenance_required": (
        "清空角色数据只能在 Bot 停止后离线执行。在线状态下即使点了也不会清，"
        "页面上的按钮因此是灰的：这属于正常的保护，不是故障。"
    ),
    "ownership_or_runtime_closure_unresolved": (
        "当前库里有真实数据，而且无法确认没有其它写入者，所以拒绝清空。"
        "请先停掉 Bot，再用离线维护命令执行。"
    ),
    "confirmation_required": "这一步需要二次确认；没有确认就什么都不会做。",
    "sandbox_disabled": "沙盒能力当前是关闭的，没有可清空的角色数据。",
    "database_unavailable": "数据库不可用，无法判断该清什么，因此什么都没做。",
    "recovery_required": "上一次维护没有完整结束，需要先完成恢复，再考虑清空。",
    "transaction_contract_required": "数据库层不支持事务化维护，为安全起见拒绝执行。",
    "character_data_empty": "库里本来就没有角色数据，无需清空；下次启动会自动初始化新世界。",
}

#: 无论什么原因，都要告诉用户“正确做法”。这是给人看的下一步，不是错误码。
RESET_ACTION_HINT = (
    "正确做法：停止 Bot → 备份 data 目录（并记下备份的 sha256）→ 在项目根执行 "
    "`python -m app.maintenance.reset --offline-maintenance`（先 `--print-token` 取确认串）。"
)

DEFAULT_TEXT = "操作没有完成；原因未归类，请查看日志。"

#: 离线入口被拒时的**技术原因 + 手工路径**。只给运维/开发者看，不渲染到 UI。
REFUSAL_EXPLANATIONS: dict[str, str] = {
    "ownership_or_runtime_closure_unresolved": (
        "这六张表里有数据，而生命周期契约只对“列白名单内的表”执行清空："
        "topics / behavior_events / social_observations / reply_outcomes / "
        "shared_experiences / sandbox_state。它们非空时，`reset_character` 一律被拒"
        "（fail-closed，与是否在线无关）——所以这不是“忘传 allow 参数”的问题。\n"
        "D26 / Life §13.5 已把契约改成**整库文件级重置**：离线入口不再逐表删，而是"
        "备份并校验 sha256 后，把 catoobot.db / -wal / -shm 三件整体移到 reset-<时间戳>/，"
        "回滚就是把文件移回来；下次启动在空库上自动初始化新世界。"
    ),
}


def explain_refusal(reason: str) -> str:
    """被拒原因的技术解释（可为空串）。给命令行与日志用，不进用户可见文案。"""
    return REFUSAL_EXPLANATIONS.get(str(reason or "").strip(), "")


def user_text_for(reason: str) -> str:
    """把原因码翻译成人话；未归类的原因也给一句可读的兜底。"""
    key = str(reason or "").strip()
    return RESET_REASON_TEXT.get(key, DEFAULT_TEXT)


def reset_failure_payload(reason: str) -> dict[str, str]:
    """失败回执：机器码 + 人话 + 下一步。三个键都不含正文，可安全渲染。"""
    return {
        "reason": str(reason or ""),
        "user_readable": user_text_for(reason),
        "action_hint": RESET_ACTION_HINT,
    }

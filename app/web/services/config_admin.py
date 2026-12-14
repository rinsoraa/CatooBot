"""Config admin service: edit the runtime configuration from the WebUI.

Everything the WebUI writes goes to ``config/overrides.yaml`` (never to the
operator's commented ``config.yaml``), is validated by constructing a real
:class:`AppConfig`, and is then hot-applied where the runtime supports it.
Anything that cannot be applied live is reported back as "needs restart".
"""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from app.ai.errors import AIError
from app.config.overrides_io import (
    clear_overrides,
    identity_nodes_match,
    mutate_overrides_versioned,
    revert_overrides_fields,
)
from app.config.settings import (
    IDENTITY_BINDING_KEYS,
    OVERRIDES_PATH,
    AppConfig,
    CoreFriendBindingError,
    deep_merge,
    explicit_core_friends,
    read_overrides,
    replace_identity_bindings,
    validate_core_friend_binding,
)
from app.permissions.manager import PermissionManager

if TYPE_CHECKING:
    from app.core.bot import Bot

#: sections that need a process restart, with a human explanation
RESTART_FIELDS: dict[str, str] = {
    "onebot.host": "OneBot 监听地址（重启后生效）",
    "onebot.port": "OneBot 监听端口（重启后生效）",
    "onebot.path": "OneBot WebSocket 路径（重启后生效）",
    "database.url": "数据库地址（重启后生效）",
    "web.host": "WebUI 监听地址（重启后生效）",
    "web.port": "WebUI 监听端口（重启后生效）",
}

ENV_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")

#: 覆盖文件里的两个身份键（都是「一份名单」）。raw PUT 是**整份替换**，省略它们
#: 时不能当成"删掉"：覆盖文件里原本可能就写着主人，整份替换会把主人抹掉，而同一
#: 进程里内存还留着旧值——用户当场看不出异常，重启后才丢主人（QA link-s25 实证）。
_IDENTITY_NODE_KEYS = ("core_friend_identities", "core_friend_ids")


def raw_payload_keeping_identity(data: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """整份替换，但两个身份键**都没提到**时，把写前覆盖文件里的节点原样留着。

    显式写了其中一个或两个（哪怕写的是空）就按启动规则处理，不做保留——那样才是
    用户真的想改身份。保留的是**写前磁盘内容**，不是内存里的值（审计 G9373）。
    """
    payload = copy.deepcopy(data)
    block = payload.get("sandbox")
    given = block if isinstance(block, dict) else {}
    if any(key in given for key in _IDENTITY_NODE_KEYS):
        return payload
    raw_block = current.get("sandbox")
    current_block = raw_block if isinstance(raw_block, dict) else {}
    kept = {
        key: copy.deepcopy(current_block[key])
        for key in _IDENTITY_NODE_KEYS
        if key in current_block
    }
    if not kept:
        return payload
    if not isinstance(block, dict):
        block = {}
        payload["sandbox"] = block
    block.update(kept)
    return payload


class ConfigSnapshotError(RuntimeError):
    """保存前的快照没做成：**什么都不写**，直接拒（审计 G9214）。

    以前快照读身份表失败会被当成"空表"继续写盘，于是"写成了、但回滚不了"，
    等于拿一次无法补偿的写入换一次配置保存。
    """


class ConfigCompensationError(RuntimeError):
    """保存失败后补偿没能完整做完：明确报告，不冒充"已完整回滚"（审计 G9214）。

    原始异常挂在 ``__cause__`` 上；调用方据此知道磁盘/内存/身份表里可能有
    残留，且在被修好（或重启）之前不再改动主人身份。
    """


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    return str(value).strip() in ("1", "true", "True", "yes", "on")


def _as_int(value: Any, default: int) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _split_ids(raw: str) -> list[str]:
    parts = re.split(r"[,，、\s]+", str(raw or ""))
    return [part for part in (p.strip() for p in parts) if part.isdigit()]


def env_path() -> Path:
    return OVERRIDES_PATH.parent.parent / ".env"


async def plan_core_friend_rebind(
    before: Any, candidate: Any, sandbox: Any
) -> tuple[str, dict[str, Any] | None]:
    """换绑前置校验：返回 ``(拒绝原因, 换绑计划)``。

    空原因 + 空计划 = 不是换绑（普通保存照旧）；空原因 + 有计划 = 可以换；
    非空原因 = 拒。检查全部**只读**，失败时配置、内存与身份表都还是原值。

    计划里带上「本次到底会碰哪一位人物、旧值是什么、将要写成什么」——保存失败
    时只补偿这一位（审计 G9214：整表比对回滚会覆盖别人的并发修改）。
    """
    if sandbox is None:
        return "", None
    try:
        from app.sandbox.relations import decode_external_ids, person_id_for

        names = list(getattr(getattr(sandbox, "seed", None), "core_friend_names", []) or [])
        old_map = explicit_core_friends(before.sandbox, core_names=names)
        new_map = explicit_core_friends(candidate.sandbox, core_names=names)
    except Exception:  # noqa: BLE001 - 读配置失败就不动，但也不挡无关保存
        return "", None
    if len(new_map) != 1:
        return "", None
    new_qq, new_name = next(iter(new_map.items()))
    if new_name not in set(old_map.values()) or old_map.get(new_qq) == new_name:
        return "", None  # 不是"同一称呼换号"：交给正常初始化/普通保存
    old_qq = next((qq for qq, name in old_map.items() if name == new_name), "")
    database = getattr(getattr(sandbox, "store", None), "database", None)
    if database is None:
        return "主人换绑未执行：读身份表失败，请稍后重试", None
    try:
        rows = await database.fetchall(
            "SELECT person_id, external_ids, display_name FROM sandbox_persons"
        )
    except Exception:  # noqa: BLE001
        return "主人换绑未执行：读身份表失败，请稍后重试", None
    person_id = person_id_for(kind="bible", value=str(new_name))
    mine = next((r for r in rows if str(r["person_id"]) == person_id), None)
    if mine is None:
        return "主人换绑未执行：旧主人还没有身份记录", None
    handles = decode_external_ids(mine["external_ids"])
    if handles.get("qq") != str(old_qq) or handles.get("character_bible") != str(new_name):
        return "主人换绑未执行：现有身份记录与旧设置不一致，请先修好再换", None
    holders = [
        str(r["person_id"])
        for r in rows
        if decode_external_ids(r["external_ids"]).get("qq") == str(new_qq)
    ]
    if holders and holders != [person_id]:
        return "主人换绑未执行：这个号已经属于另一个人物", None
    plan = {
        "person_id": person_id,
        "display_name": str(new_name),
        "old_qq": str(old_qq),
        "new_qq": str(new_qq),
        "new_name": str(new_name),
        "old_external_ids": {"qq": str(old_qq), "character_bible": str(new_name)},
        "old_display_name": str(mine["display_name"] or ""),
        "new_external_ids": {"qq": str(new_qq), "character_bible": str(new_name)},
    }
    return "", plan


async def precheck_core_friend_rebind(before: Any, candidate: Any, sandbox: Any) -> str:
    """只要拒绝原因（兼容旧调用点）；需要补偿计划时用 :func:`plan_core_friend_rebind`。"""
    reason, _plan = await plan_core_friend_rebind(before, candidate, sandbox)
    return reason


class ConfigAdminService:
    def __init__(self, bot: Bot, *, overrides_path: Any = None) -> None:
        self.bot = bot
        self._log = logging.getLogger("CatooBot.Web.Config")
        #: last AI reload report, shown as a banner on the config page
        self.last_report: dict[str, Any] = {}
        #: 最近一次保存里「没被拒、但用户该知道」的身份提示（例如旧写法解析不出主人）
        self.last_identity_warning: dict[str, Any] | None = None
        #: 上次保存失败且补偿没做干净：在重启（或 reset）之前不再改主人身份
        self._compensation_blocked: dict[str, Any] | None = None
        #: 保存全程互斥（读文件 → 预检 → 写盘 → 热应用 → 补偿）：两个请求同时保存
        #: 会互相覆盖设置，也会让"快照之后"的窗口被另一请求插进来（审计 G9273）。
        self._save_lock = asyncio.Lock()
        #: 本次保存的换绑事务是否**确实提交**了——只有提交过才允许补偿身份行
        self._identity_committed = False
        #: override file to write (tests point this at a temp path)
        self.overrides_path = overrides_path or OVERRIDES_PATH

    @property
    def config(self) -> AppConfig:
        return self.bot.config

    # ------------------------------------------------------------------ read

    def overrides(self) -> dict[str, Any]:
        return read_overrides(self.overrides_path)

    def overrides_yaml(self) -> str:
        payload = self.overrides()
        if not payload:
            return ""
        return yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)

    def snapshot(self) -> dict[str, Any]:
        """Effective config for the forms (secrets are only ever named, never shown)."""
        cfg = self.config
        return {
            "bot": cfg.bot.model_dump(),
            "onebot": cfg.onebot.model_dump(),
            "logging": cfg.logging.model_dump(),
            "permissions": cfg.permissions.model_dump(),
            "memory": cfg.memory.model_dump(),
            "web": {"username": cfg.web.username, "host": cfg.web.host, "port": cfg.web.port},
            "ai": {
                "enabled": cfg.ai.enabled,
                "default_temperature": cfg.ai.default_temperature,
                "timeout": cfg.ai.timeout,
                "cooldown": cfg.ai.cooldown.model_dump(),
                "providers": {
                    name: {
                        "type": p.type,
                        "base_url": p.base_url,
                        "api_key_env": p.api_key_env,
                        "has_key": bool(p.api_key_env and os.environ.get(p.api_key_env)),
                    }
                    for name, p in cfg.ai.providers.items()
                },
                "models": [
                    {
                        "name": m.name,
                        "provider": m.provider,
                        "model": m.model,
                        "enabled": m.enabled,
                        "live": name_live(cfg, m.name),
                    }
                    for m in cfg.ai.models
                ],
            },
            "restart_required": sorted(RESTART_FIELDS),
        }

    # ---------------------------------------------------------------- secrets

    def read_env_keys(self) -> list[str]:
        """Environment variable names present in ``.env`` (values never returned)."""
        path = env_path()
        if not path.exists():
            return []
        keys: list[str] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            match = ENV_LINE.match(line)
            if match:
                keys.append(match.group(1))
        return keys

    def set_env_secret(self, name: str, value: str) -> bool:
        """Write ``NAME=value`` into ``.env`` and the live process environment."""
        name = (name or "").strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError("环境变量名不合法（只允许字母数字下划线，不能以数字开头）")
        if not value:
            return False
        # 走 env_store 的原子替换（temp + fsync + os.replace），并自动获得
        # 「测试不得写真实 .env」的隔离护栏；其余行原样保留。
        from app.config.env_store import write_env_secret as _write_env_secret

        _write_env_secret(name, value, path=env_path())
        os.environ[name] = value
        self._log.info("[Config] .env updated: %s (value hidden)", name)
        return True

    # --------------------------------------------------------------- writing

    def _validate(self, payload: dict[str, Any]) -> AppConfig:
        """Merge onto the current config and validate (raises on bad input)."""
        merged = self.config.model_dump()
        deep_merge(merged, payload)
        # 身份绑定是「一份名单」：写就是整节点替换，不能把旧主人留在里面。
        replace_identity_bindings(merged, payload)
        candidate = AppConfig.model_validate(merged)
        # 写盘之前就验「称呼对不对」：原来只在下次启动才拒绝，错名字会先被存进去。
        self._check_identity_binding(candidate, payload)
        return candidate

    def _check_identity_binding(self, candidate: AppConfig, payload: dict[str, Any]) -> None:
        """Refuse an identity binding the archive never declares — before the write.

        Two negatives, both refuse instead of guessing:

        * a name the archive does not declare (V35-02 G3), and
        * **no archive to check against at all** (sandbox off / archive declares no
          core friend). Saving there used to succeed, the running process took the
          mapping as-is so ``is_core_friend`` answered True, and the next startup's
          strict check then refused to boot — the operator had stored a
          configuration that cannot start (audit 2026-11-25 高危②). A *clearing*
          write has nothing to validate and is still allowed.

        One case is *not* refused but must not be silent: the legacy spelling
        (``core_friend_ids`` with bare numbers, no names) cannot resolve an owner
        without an archive, so the save is inert. That used to succeed silently
        (audit 2026-11-26 ⑤); now it leaves a warning in the PATCH response.
        """
        self.last_identity_warning = None
        sandbox_payload = payload.get("sandbox") if isinstance(payload, dict) else None
        if not isinstance(sandbox_payload, dict):
            return
        if not set(sandbox_payload) & set(IDENTITY_BINDING_KEYS):
            return
        sandbox = getattr(self.bot, "sandbox", None)
        names = getattr(getattr(sandbox, "seed", None), "core_friend_names", []) or []
        proposed = explicit_core_friends(candidate.sandbox, core_names=names)
        if not proposed:
            # 清空主人：没有要校验的绑定。但「只写了号、没写称呼」的旧写法是另一回事：
            # 它解析不出主人，这次保存等于白存——必须说一声，不能静默成功。
            legacy = sandbox_payload.get("core_friend_ids")
            identities = sandbox_payload.get("core_friend_identities")
            if legacy and not identities:
                self.last_identity_warning = {
                    "code": "identity.legacy_unchecked",
                    "message": (
                        "旧写法只写了 QQ 号、没写档案里的称呼：现在还认不出谁是主人，"
                        "这次保存不会立刻生效——只有档案里恰好只有一位核心好友时才会绑上。"
                        "建议回设置里用主人卡（号码 + 称呼）重新保存一次。"
                    ),
                }
            return
        if not names:
            raise CoreFriendBindingError(
                "无法校验核心好友绑定：当前没有可对照的人物档案（沙盒未启用，或档案"
                "没有声明核心好友）。这次保存已被拒绝，以免存进一个下次启动会被拒绝"
                "的配置（绑定值不写进日志）"
            )
        validate_core_friend_binding(candidate.sandbox, bible_core_names=names)

    async def _apply_snapshot(
        self, sandbox: Any, *, plan: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """保存前快照：内存配置、运行时绑定，以及**本次要碰的那一位**。

        与 `_rollback_apply` 成对使用。磁盘字节**不在这里读**（审计 G9303）：
        锁外读到的"写前版本"可能比真正写入时更旧，补偿就会把中途插进来的插件
        改动一起打回去。真正的写前/写后版本由 :func:`mutate_overrides_versioned`
        在文件锁内一次给出。
        """
        snapshot: dict[str, Any] = {
            "config": self.bot.config,
            "core_ids": dict(
                getattr(getattr(sandbox, "config", None), "core_friend_identities", {}) or {}
            ),
            "binding": getattr(self.bot, "core_friend_binding", None),
            "target": None,
        }
        if plan:
            snapshot["target"] = await self._snapshot_target(sandbox, plan)
        return snapshot

    async def _snapshot_target(self, sandbox: Any, plan: dict[str, Any]) -> dict[str, Any]:
        """只读本次换绑目标那一行：旧值、旧显示名、将要写成的值。"""
        from app.sandbox.relations import decode_external_ids

        database = getattr(getattr(sandbox, "store", None), "database", None)
        if database is None:
            raise ConfigSnapshotError("保存未执行：读身份表失败，请稍后重试")
        try:
            row = await database.fetchone(
                "SELECT person_id, display_name, external_ids FROM sandbox_persons"
                " WHERE person_id = ?",
                (plan["person_id"],),
            )
        except Exception as exc:  # noqa: BLE001 - 快照失败就不写
            raise ConfigSnapshotError("保存未执行：读身份表失败，请稍后重试") from exc
        if row is None:
            raise ConfigSnapshotError("保存未执行：旧主人的身份记录不存在，请稍后重试")
        current = decode_external_ids(row["external_ids"])
        if (
            current.get("qq") != plan["old_qq"]
            or current.get("character_bible") != plan["new_name"]
        ):
            raise ConfigSnapshotError("保存未执行：身份记录在保存前被改动，请重试")
        if str(row["display_name"] or "") != str(plan.get("old_display_name") or ""):
            raise ConfigSnapshotError("保存未执行：身份记录在保存前被改动，请重试")
        return {
            "person_id": str(plan["person_id"]),
            "display_name": str(row["display_name"] or ""),
            "external_ids_raw": row["external_ids"],
            "external_ids": dict(current),
            "written_external_ids": dict(plan["new_external_ids"]),
            "written_display_name": str(plan["display_name"] or ""),
        }

    async def _rollback_apply(self, snapshot: dict[str, Any], sandbox: Any) -> dict[str, Any]:
        """恢复磁盘、内存配置、运行时绑定，以及**只**本次换绑目标那一行。

        身份行不用"整表与快照比对"（那会把快照之后别人的并发修改一并打回，审计
        G9214）：只认本次这位人物，且写回前按**当前值仍是本次写入值**做一次原子
        条件更新。别人已经改过、或者已经不是我们写的那个值，就一律不动并如实报告
        ``complete=False``——宁可说"没回滚干净"，也不覆盖别人的写入。
        """
        report: dict[str, Any] = {"complete": True, "steps": {}, "conflicts": []}

        def mark_failed(step: str, detail: str) -> None:
            report["complete"] = False
            report["steps"][step] = detail

        info = snapshot.get("file")
        file_payload: dict[str, Any] | None = None
        if info is None:
            # 写盘本身没成功（write_overrides 是 temp+replace，失败即没落盘）
            report["steps"]["file"] = "not_written"
        else:
            try:
                outcome = revert_overrides_fields(
                    written=info["written"],
                    previous=info["previous"],
                    after_bytes=info["after_bytes"],
                    before_bytes=info["before_bytes"],
                    path=self.overrides_path,
                )
                report["steps"]["file"] = outcome.get("status")
                file_payload = outcome.get("payload")
                if outcome.get("kept"):
                    # 这些字段已被别人改成别的值：不撤、如实记下来
                    report["steps"]["file_kept"] = list(outcome.get("kept") or [])
                    self._log.warning(
                        "[Config] 回滚文件：%d 个字段已是他人写入，未撤销",
                        len(outcome.get("kept") or []),
                    )
                # 补偿后**读盘核对旧主人真的回来了**（审计 G9334）：文件里主人
                # 整块没了、或者仍指向新号，都算没复原——必须报不完整并锁住授权。
                if not identity_nodes_match(info["previous"], path=self.overrides_path):
                    mark_failed("owner_config", "not_restored")
                    self._log.error("[Config] 回滚文件：主人名单没有回到写前状态，标记为未完整复原")
            except Exception:  # noqa: BLE001 - 留痕并如实报告，不掩盖原始异常
                self._log.exception("[Config] 回滚文件失败")
                mark_failed("file", "restore_failed")
        # 磁盘被别人改过（逐字段撤销）时，内存必须跟着**补偿后的磁盘**走
        # （审计 G9303）：上一版这时仍把内存换成旧快照，磁盘是插件的新状态、
        # 内存是旧的，两个视图对不上。整份恢复时文件已回到写前内容，直接用快照。
        restored_from_file = False
        if file_payload is not None and str(report["steps"].get("file")) == "merged":
            try:
                from app.config.settings import load_config

                fresh = load_config(overrides_path=self.overrides_path)
                await self.apply(fresh, identity="skip")
                report["steps"]["config"] = "reloaded_from_file"
                restored_from_file = True
            except Exception:  # noqa: BLE001 - 退回快照，并报不完整
                self._log.exception("[Config] 回滚后再应用配置失败")
                mark_failed("config", "reload_failed")
        if not restored_from_file:
            try:
                old_config = snapshot.get("config")
                if not isinstance(old_config, AppConfig):
                    raise ValueError("missing runtime configuration snapshot")
                self.bot.config = old_config
                report["steps"].setdefault("config", "restored")
            except Exception:  # noqa: BLE001
                self._log.exception("[Config] 回滚内存配置失败")
                mark_failed("config", "restore_failed")
        if sandbox is not None:
            try:
                sandbox.config.core_friend_identities = dict(snapshot.get("core_ids") or {})
                report["steps"]["runtime_binding"] = "restored"
            except Exception:  # noqa: BLE001
                self._log.exception("[Config] 回滚运行时绑定失败")
                mark_failed("runtime_binding", "restore_failed")
        try:
            binding = snapshot.get("binding")
            if not isinstance(binding, dict):
                raise ValueError("missing identity binding snapshot")
            self.bot.core_friend_binding = binding
            report["steps"]["snapshot_binding"] = "restored"
        except Exception:  # noqa: BLE001
            self._log.exception("[Config] 回滚校验快照失败")
            mark_failed("snapshot_binding", "restore_failed")

        target = snapshot.get("target")
        if target and sandbox is not None:
            await self._rollback_target(target, sandbox, report, mark_failed)
        return report

    async def _rollback_target(
        self,
        target: dict[str, Any],
        sandbox: Any,
        report: dict[str, Any],
        mark_failed: Any,
    ) -> None:
        """把本次换绑写的那一行按原子条件比对写回旧值。"""
        from app.sandbox.relations import decode_external_ids

        committed = bool(getattr(self, "_identity_committed", False))
        person_id = str(target["person_id"])
        database = getattr(getattr(sandbox, "store", None), "database", None)
        if database is None:
            mark_failed("identity", "no_database")
            report["conflicts"].append("identity")
            return
        try:
            row = await database.fetchone(
                "SELECT person_id, display_name, external_ids FROM sandbox_persons"
                " WHERE person_id = ?",
                (person_id,),
            )
        except Exception:  # noqa: BLE001
            self._log.exception("[Config] 回滚身份表：读目标行失败")
            mark_failed("identity", "read_failed")
            report["conflicts"].append("identity")
            return
        if row is None:
            if not committed:
                report["steps"]["identity"] = "not_committed"
                return
            # 我们确实提交过，行却没了：无法复原，也绝不重造（等于撤销他人删除），
            # 如实报缺并锁住身份授权（审计 G9273）。
            mark_failed("identity", "row_missing")
            report["conflicts"].append("identity")
            self._log.warning("[Config] 回滚身份表：提交后目标行已不存在，未重造")
            return
        current = decode_external_ids(row["external_ids"])
        current_display = str(row["display_name"] or "")
        if not committed:
            # 本次换绑事务**没有提交**：这一行上无论是什么值都是别人写的，一律不碰
            # （审计 G9273：未提交时别人的同值写入也不得被撤销）。
            report["steps"]["identity"] = "not_committed"
            return
        if current == dict(target["external_ids"]) and current_display == str(
            target["display_name"]
        ):
            report["steps"]["identity"] = "unchanged"
            return  # 已经是旧值：不用动
        wanted = dict(target["written_external_ids"])
        if current != wanted or current_display != str(target["written_display_name"]):
            # 提交之后又被改成第三值：保留他人的值，但这次恢复确实不完整，
            # 必须报出来并锁住身份授权（审计 G9273）。
            mark_failed("identity", "external_change_after_commit")
            report["conflicts"].append("identity")
            self._log.warning("[Config] 回滚身份表：提交后已被改为第三值，保留并报告")
            return
        try:
            changed = await database.execute_rowcount(
                "UPDATE sandbox_persons SET external_ids = ?, display_name = ?"
                " WHERE person_id = ? AND external_ids = ? AND display_name = ?",
                (
                    target["external_ids_raw"],
                    target["display_name"],
                    person_id,
                    row["external_ids"],
                    row["display_name"],
                ),
            )
        except Exception:  # noqa: BLE001
            self._log.exception("[Config] 回滚身份表：写回失败")
            mark_failed("identity", "write_failed")
            report["conflicts"].append("identity")
            return
        if changed == 1:
            report["steps"]["identity"] = "restored"
            try:
                sandbox.relationships_dyn._cache.pop(person_id, None)  # noqa: SLF001
            except Exception:  # noqa: BLE001 - 缓存清理失败不影响行值
                pass
            return
        # 条件更新没命中：读到写之间又被改了。同样不覆盖、如实报告。
        mark_failed("identity", "cas_lost")
        report["conflicts"].append("identity")
        self._log.warning("[Config] 回滚身份表：条件更新未命中（并发修改），未覆盖")

    async def save(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Persist ``payload`` into overrides.yaml, then apply it live.

        整个流程（读文件 → 预检 → 写盘 → 热应用 → 补偿）在一把进程内锁里完成
        （审计 G9273）：另一个请求不会插进"快照之后、写入之前"的窗口，也不会
        被本请求的整份字节回滚抹掉。
        """
        async with self._save_lock:
            return await self._save_locked(payload)

    async def _save_locked(self, payload: dict[str, Any]) -> dict[str, Any]:
        candidate = self._validate(payload)  # raises before touching disk
        sandbox = getattr(self.bot, "sandbox", None)
        # 换绑预检必须在**写盘之前**（审计 G9172）：占号、旧归属不完整、查库失败，
        # 一律在动文件/内存/身份表之前拒掉，不留下"设置说 A、身份表是 B"的分裂。
        # 计划里说明"本次会碰哪一位人物"，失败时只补偿那一位（审计 G9214）。
        reason, plan = await plan_core_friend_rebind(self.config, candidate, sandbox)
        if reason:
            raise ValueError(reason)
        self._assert_compensation_clear(payload)
        # 取一次就清掉：这条提示只属于这次保存，不能被下一次无关的保存带出去。
        identity_warning = self.last_identity_warning
        self.last_identity_warning = None

        # Read + merge + write happen under the shared overrides lock: reading
        # outside it and locking only the write would still lose a concurrent
        # writer's keys (V35-08 D8).
        def _merged(current: dict[str, Any]) -> dict[str, Any]:
            merged = deep_merge(current, payload)
            replace_identity_bindings(merged, payload)
            return merged

        snapshot = await self._apply_snapshot(sandbox, plan=plan)
        self._identity_committed = False
        before_map = self._identity_map_from_disk()
        try:
            # 读、改、写、再读都在同一次文件锁里（审计 G9303）：写前版本不再可能
            # 比磁盘旧，补偿也不会把中途插进来的插件改动打回去。
            snapshot["file"] = mutate_overrides_versioned(_merged, path=self.overrides_path)
            notes = await self.apply(candidate, plan=plan)
            self._assert_disk_identity_intact(before_map, payload)
        except Exception as original:
            # 任何一步失败都只回滚**本次写过的东西**（磁盘字节 / 内存配置 /
            # 这一位人物的身份行 / 运行时绑定），然后把异常抛出去——不报成功、
            # 也不吞（审计 G9197/G9214/G9273）。
            await self._compensate(snapshot, sandbox, original)
        result: dict[str, Any] = {"notes": notes, "path": str(self.overrides_path)}
        if identity_warning:
            result["warnings"] = [identity_warning]
        return result

    async def reset(self) -> None:
        """Drop every WebUI override and reload from config.yaml."""
        async with self._save_lock:
            await self._reset_locked()

    async def _reset_locked(self) -> None:
        from app.config.settings import load_config

        # 「恢复默认」不是换绑入口（审计 G9145/G9273）：如果清掉覆盖会让主人
        # 绑定变人，先拒绝——否则身份表还停在旧主人，形成分裂。
        names = list(
            getattr(
                getattr(getattr(self.bot, "sandbox", None), "seed", None), "core_friend_names", []
            )
            or []
        )
        before_map = explicit_core_friends(self.config.sandbox, core_names=names)
        # 用一个不存在的覆盖路径读"只有 config.yaml"的配置，避免先删后比
        probe = Path(self.overrides_path).with_name("__no_overrides__.yaml")
        fresh_probe = load_config(overrides_path=probe)
        after_map = explicit_core_friends(fresh_probe.sandbox, core_names=names)
        if dict(before_map) != dict(after_map):
            raise ValueError("恢复默认会改变主人绑定：请先在设置里明确换绑，再恢复默认")
        # The unlink goes through the same lock as every other writer (D13);
        # otherwise "恢复默认" can erase a plugin's disabled list mid-write.
        clear_overrides(path=self.overrides_path)
        fresh = load_config(overrides_path=self.overrides_path)
        await self.apply(fresh)
        self._compensation_blocked = None
        self._log.info("[Config] overrides cleared, config.yaml restored")

    async def save_raw(self, text: str) -> dict[str, Any]:
        """Power-user path: replace the whole overrides file (validated first)."""
        async with self._save_lock:
            return await self._save_raw_locked(text)

    async def _save_raw_locked(self, text: str) -> dict[str, Any]:
        data = yaml.safe_load(text or "") or {}
        if not isinstance(data, dict):
            raise ValueError("YAML 顶层必须是键值映射")
        candidate = self._validate(data)
        sandbox = getattr(self.bot, "sandbox", None)
        reason, plan = await plan_core_friend_rebind(self.config, candidate, sandbox)
        if reason:
            raise ValueError(reason)
        self._assert_compensation_clear(data)
        # Whole-file replacement, deliberately *not* a deep merge (D14)。
        # 但两个身份键都省略时保留写前覆盖文件里的身份节点（审计 G9373）。
        snapshot = await self._apply_snapshot(sandbox, plan=plan)
        self._identity_committed = False
        before_map = self._identity_map_from_disk()
        try:
            snapshot["file"] = mutate_overrides_versioned(
                lambda current: raw_payload_keeping_identity(data, current),
                path=self.overrides_path,
            )
            notes = await self.apply(candidate, plan=plan)
            self._assert_disk_identity_intact(before_map, data)
        except Exception as original:
            await self._compensate(snapshot, sandbox, original)
        return {"notes": notes}

    def _identity_declared(self, payload: Any) -> bool:
        """这次保存有没有**明确写到**身份键（写了空也算明确）。"""
        block = payload.get("sandbox") if isinstance(payload, dict) else None
        return isinstance(block, dict) and bool(set(block) & set(IDENTITY_BINDING_KEYS))

    def _assert_disk_identity_intact(self, before_map: dict[str, str], payload: Any) -> None:
        """保存成功后核对：磁盘上重启认的主人不能**无故消失**（审计 G9373）。

        这是"同一进程看着一切正常、重启才发现主人没了"的兜底：磁盘读回来的有效
        主人从"有"变成"空"，而这次保存**并没有明确要清空身份**，说明这次写入把
        覆盖文件里的身份节点整块抹掉了——当场失败走补偿，不把问题留给下次启动。

        明确写了空映射（用户真的要清空）不受影响；基础配置与覆盖文件分离时，
        这里只比较磁盘自己的前后，不引入运行时快照做判据。
        """
        if not before_map:
            return
        if self._identity_declared(payload):
            return
        after_map = self._identity_map_from_disk()
        if after_map:
            return
        self._log.error("[Config] 保存后核对：磁盘上的主人被这次写入抹掉了，已撤销")
        raise RuntimeError(
            "保存未生效：这次写入会把重启后的主人设置弄丢，已撤销本次保存。请检查主人设置后重试"
        )

    def _identity_map_from_config(self, config: Any) -> dict[str, str]:
        names = list(
            getattr(
                getattr(getattr(self.bot, "sandbox", None), "seed", None), "core_friend_names", []
            )
            or []
        )
        try:
            return dict(explicit_core_friends(config.sandbox, core_names=names))
        except Exception:  # noqa: BLE001 - 读不出来就当作空映射参与比较
            return {}

    def _identity_map_from_disk(self) -> dict[str, str]:
        from app.config.settings import load_config

        fresh = load_config(overrides_path=self.overrides_path)
        return self._identity_map_from_config(fresh)

    async def _compensate(
        self, snapshot: dict[str, Any], sandbox: Any, original: BaseException
    ) -> None:
        """回滚本次改动；回滚不干净就明确报告并锁住主人身份（审计 G9214）。"""
        report = await self._rollback_apply(snapshot, sandbox)
        if report.get("complete"):
            raise original  # 原异常原样抛出，不额外包装
        self._compensation_blocked = {
            "at": time.time(),
            "steps": dict(report.get("steps") or {}),
            "conflicts": list(report.get("conflicts") or []),
        }
        self._log.error(
            "[Config] 保存失败且未能完整回滚：steps=%s conflicts=%s",
            report.get("steps"),
            report.get("conflicts"),
        )
        raise ConfigCompensationError(
            "保存失败，且磁盘、内存或身份表没能完整复原。请重启软件后核对再改；"
            "在此之前不会再改动主人身份。"
        ) from original

    def _assert_compensation_clear(self, payload: Any) -> None:
        """上次没回滚干净时，不许再授权改主人身份（其余保存不受影响）。"""
        if self._compensation_blocked is None:
            return
        sandbox_payload = payload.get("sandbox") if isinstance(payload, dict) else None
        if not (
            isinstance(sandbox_payload, dict) and set(sandbox_payload) & set(IDENTITY_BINDING_KEYS)
        ):
            return
        raise ValueError("上次保存没能完整回滚，主人身份处于未确认状态：请重启软件后再修改主人设置")

    # ----------------------------------------------------------- hot applying

    async def apply(
        self, config: AppConfig, *, plan: dict[str, Any] | None = None, identity: str = "allow"
    ) -> list[str]:
        """Push a validated config into the live runtime; return restart notes.

        ``plan`` 是本次保存的换绑计划（请求独有，审计 G9273）：只有带着它才允许
        改身份行；缺失或不符一律拒绝换绑，不再"跳过旧值检查"。
        ``identity="skip"`` 供补偿使用：补偿已自己处理身份行，这里只把其余子系统
        对齐到补偿后的配置（审计 G9303）。
        """
        before = self.config
        notes: list[str] = []
        self.last_report = {}
        self.bot.config = config

        await self._apply_ai(before, config, notes)
        self._apply_logging(before, config)
        self._apply_permissions(before, config)
        self._apply_memory(before, config)
        self._apply_behavior_settings(before, config)
        self._apply_character(before, config)
        await self._apply_web_identity(before, config)
        self._apply_core_friends()
        if identity != "skip":
            await self._rebind_core_friend(before, config, notes, plan=plan)
        for path, label in RESTART_FIELDS.items():
            if self._changed(before, config, path):
                notes.append(label)
        return notes

    async def _rebind_core_friend(
        self,
        before: AppConfig,
        config: AppConfig,
        notes: list[str],
        *,
        plan: dict[str, Any] | None = None,
    ) -> None:
        """**唯一**允许改写身份表的路径：设置里的明确换绑（审计 G9145）。

        启动与普通消息都不许改身份，否则"改坏的行"会被顺手修成合法身份。这里只处理
        一种情况：旧配置里的主人称呼没变、号换了（换了个人来当主人），且新号没有被
        别的人物占用——满足才把那位人物的 ``external_ids.qq`` 改成新号（``character_bible``
        不变），并留下 ``rebind`` 记录。任何一步不满足就什么都不改，只回一条说明。
        """
        sandbox = getattr(self.bot, "sandbox", None)
        if sandbox is None:
            return
        try:
            names = list(getattr(getattr(sandbox, "seed", None), "core_friend_names", []) or [])
            old_map = explicit_core_friends(before.sandbox, core_names=names)
            new_map = explicit_core_friends(config.sandbox, core_names=names)
        except Exception:  # noqa: BLE001 - 读配置失败就不动库
            return
        if len(new_map) != 1:
            return
        new_qq, new_name = next(iter(new_map.items()))
        old_values = set(old_map.values())
        if new_name not in old_values:
            return  # 不是"同一个称呼换号"，属于首次配置/新增，交给正常初始化
        if old_map.get(new_qq) == new_name:
            return  # 号没变
        # 用**档案称呼**算人物 id，而不是运行时解析器：解析器还停在旧映射上，
        # 新号此刻会被它解析成 person_qq_*，那就永远换不到档案人物头上。
        from app.sandbox.relations import person_id_for

        person_id = person_id_for(kind="bible", value=str(new_name))
        if not person_id:
            return
        # 只有**本次保存**的计划能授权换绑（审计 G9273）：计划缺失、或者说的不是
        # 这一个人物/这一个新号，就拒绝——绝不再出现"expected=None 跳过旧值检查"
        # 那种悄悄改写冲突行的路径。
        if not isinstance(plan, dict):
            raise RuntimeError("主人换绑未执行：这次保存没有换绑计划，请重新保存")
        if (
            str(plan.get("person_id")) != str(person_id)
            or str(plan.get("new_qq")) != str(new_qq)
            or str(plan.get("new_name")) != str(new_name)
        ):
            raise RuntimeError("主人换绑未执行：换绑计划与本次设置不一致，请重新保存")
        expected_ids = dict(plan.get("old_external_ids") or {})
        expected_display = str(plan.get("old_display_name") or "")
        status = await sandbox.relationships_dyn.rebind_person_atomic(
            person_id,
            expected_external_ids=expected_ids,
            expected_display_name=expected_display,
            new_external_ids={
                "qq": str(new_qq),
                "character_bible": str(new_name),
            },
            new_display_name=str(new_name),
        )
        if status == "missing":
            raise RuntimeError("主人换绑未完成：旧主人的身份记录已不存在")
        if status == "stale":
            raise RuntimeError("主人换绑未完成：身份记录在写入前被改动，请重试")
        if status == "taken":
            raise RuntimeError("主人换绑未完成：这个号已经属于另一个人物")
        if status != "ok":
            raise RuntimeError("主人换绑未完成：身份表写入未生效")
        # 事务提交成功才算"这次真的写了"——补偿据此决定敢不敢回滚身份行
        # （审计 G9273：未提交时别人的同值写入不得被撤销）。
        self._identity_committed = True
        # 热更新一致性（审计 G9172）：沙盒读的是它自己的 config 对象，校验快照也是
        # 启动时那份；换绑成功后两处都要跟着走，否则"设置里是新主人、运行时还认旧的"。
        try:
            sandbox.config.core_friend_identities = {str(new_qq): str(new_name)}
        except Exception as exc:  # noqa: BLE001 - 同步失败必须让整次保存失败
            raise RuntimeError("主人换绑未完成：运行时绑定同步失败") from exc
        try:
            from app.config.settings import validate_core_friend_binding

            names = list(getattr(getattr(sandbox, "seed", None), "core_friend_names", []) or [])
            self.bot.core_friend_binding = validate_core_friend_binding(
                config.sandbox, bible_core_names=names
            )
        except Exception as exc:  # noqa: BLE001 - 快照重建失败同样让整次保存失败
            raise RuntimeError("主人换绑未完成：校验快照同步失败") from exc
        notes.append("主人已换绑，旧账号的普通 QQ 记忆仍保留")

    def _apply_core_friends(self) -> None:
        """Re-push the live 「谁是主人」 bindings into the subsystems that cache ids.

        The resolver reads ``bot.config`` per call, but the legacy relationship
        stage table keeps its own id set (``set_core_friends``). Without this,
        saving an owner left the relationship stage on the boot snapshot while
        the resolver already answered with the new one — 关系页认得出、旧兜底认不出.
        In-memory only: no rows are rewritten and nobody is deleted.
        """
        refresh = getattr(self.bot, "refresh_core_friends", None)
        if callable(refresh):
            try:
                refresh()
            except Exception:  # noqa: BLE001 - identity wiring must not break a save
                self._log.exception("[Config] 核心好友名单刷新失败（保存本身已生效）")

    async def _apply_web_identity(self, before: AppConfig, config: AppConfig) -> None:
        """Renaming the WebUI account must rename the *database* user too.

        The legacy settings form did this (`web_form` → `web_auth.rename_user`);
        the new settings page writes `web.username` through the same override
        path, so without this the login account and the config would disagree
        after a rename (the YAML said the new name, the DB still had the old).
        """
        old = str(before.web.username or "").strip()
        new = str(config.web.username or "").strip()
        if not old or not new or old == new:
            return
        auth = getattr(self.bot, "web_auth", None)
        if auth is None:
            return
        try:
            await auth.rename_user(old, new)
        except Exception:  # noqa: BLE001 - a failed rename must not break the save
            self._log.exception("[Config] WebUI 账号改名失败：%s → %s", old, new)

    @staticmethod
    def _changed(before: AppConfig, after: AppConfig, dotted: str) -> bool:
        def read(cfg: AppConfig, path: str) -> Any:
            node: Any = cfg
            for part in path.split("."):
                node = getattr(node, part, None)
            return node

        return read(before, dotted) != read(after, dotted)

    async def _apply_ai(self, before: AppConfig, after: AppConfig, notes: list[str]) -> None:
        if before.ai.model_dump() == after.ai.model_dump():
            return
        try:
            report = await self.bot.ai.reconfigure(after.ai)
            self.last_report = report
            self._log.info("[Config] AI reloaded: %s", report)
            if not report["enabled"] and after.ai.enabled:
                notes.append(
                    "AI 已启用但没有可用模型：请检查 Provider 的 API Key 环境变量是否已设置"
                )
        except Exception as exc:  # noqa: BLE001 - a bad model list must not break chat
            self._log.exception("[Config] AI reconfigure failed")
            notes.append(f"AI 配置应用失败：{exc}")

    def _apply_logging(self, before: AppConfig, after: AppConfig) -> None:
        if before.logging.model_dump() == after.logging.model_dump():
            return
        from app.utils.logger import setup_logging

        setup_logging(
            after.logging.level,
            after.logging.log_dir,
            color=after.logging.color,
            narrate=after.logging.narrate,
            narrate_thinking=after.logging.narrate_thinking,
        )
        sandbox = getattr(self.bot, "sandbox", None)
        if sandbox is not None:
            sandbox.narrate_ticks = after.logging.narrate_world_ticks

    def _apply_permissions(self, before: AppConfig, after: AppConfig) -> None:
        if before.permissions.model_dump() == after.permissions.model_dump():
            return
        self.bot.permissions = PermissionManager(after.permissions)

    def _apply_memory(self, before: AppConfig, after: AppConfig) -> None:
        if before.memory.model_dump() == after.memory.model_dump():
            return
        manager = getattr(self.bot, "memory", None)
        if manager is not None:
            manager._config = after.memory  # noqa: SLF001 - documented hot swap
            retriever = getattr(manager, "retriever", None)
            if retriever is not None:
                retriever._config = after.memory.retrieval  # noqa: SLF001
                retriever.invalidate_cache()
        extractor = getattr(self.bot, "extractor", None)
        if extractor is not None:
            extractor.config = after.memory
        # The consolidator and its scheduler captured ``config.memory`` /
        # ``consolidation.schedule`` at construction; push the new values so a
        # WebUI edit to 巩固 cadence/thresholds takes effect without a restart.
        consolidator = getattr(self.bot, "consolidator", None)
        if consolidator is not None:
            consolidator._config = after.memory  # noqa: SLF001 - documented hot swap
        scheduler = getattr(self.bot, "consolidation_scheduler", None)
        if scheduler is not None:
            scheduler.apply_schedule(after.memory.consolidation.schedule)

    def _apply_behavior_settings(self, before: AppConfig, after: AppConfig) -> None:
        try:
            if before.behavior.model_dump() != after.behavior.model_dump():
                from app.web.services.behavior import BehaviorService

                BehaviorService(self.bot)._apply(after.behavior)  # noqa: SLF001
        except Exception:  # noqa: BLE001
            self._log.exception("[Config] behaviour hot-apply failed")

    def _apply_character(self, before: AppConfig, after: AppConfig) -> None:
        if before.character.timezone == after.character.timezone:
            return
        from app.behavior.presence import PresenceResolver

        self.bot.presence = PresenceResolver(after.character.timezone, after.behavior.schedule)
        components = (
            getattr(self.bot, "behavior", None),
            getattr(self.bot, "reply_timing", None),
            getattr(self.bot, "character", None),
        )
        for component in components:
            if component is not None and hasattr(component, "presence"):
                component.presence = self.bot.presence

    # -------------------------------------------------------------- AI forms

    def ai_form(self, form: dict[str, Any]) -> dict[str, Any]:
        """Build the ``ai`` section from the provider/model editor form."""
        providers: dict[str, Any] = {}
        existing = self.config.ai.providers
        for index in _indexes(form, "p_name_"):
            name = str(form.get(f"p_name_{index}", "")).strip()
            if not name or _as_bool(form.get(f"p_del_{index}")):
                continue
            providers[name] = {
                "type": str(form.get(f"p_type_{index}", "openai_compatible")).strip()
                or "openai_compatible",
                "base_url": str(form.get(f"p_base_{index}", "")).strip(),
                "api_key_env": str(form.get(f"p_env_{index}", "")).strip(),
            }
        new_name = str(form.get("p_new_name", "")).strip()
        if new_name:
            providers[new_name] = {
                "type": str(form.get("p_new_type", "openai_compatible")).strip()
                or "openai_compatible",
                "base_url": str(form.get("p_new_base", "")).strip(),
                "api_key_env": str(form.get("p_new_env", "")).strip(),
            }
        if not providers:
            providers = {name: p.model_dump() for name, p in existing.items()}

        models: list[dict[str, Any]] = []
        for index in _indexes(form, "m_name_"):
            name = str(form.get(f"m_name_{index}", "")).strip()
            if not name or _as_bool(form.get(f"m_del_{index}")):
                continue
            models.append(
                {
                    "name": name,
                    "provider": str(form.get(f"m_provider_{index}", "")).strip(),
                    "model": str(form.get(f"m_model_{index}", "")).strip(),
                    "enabled": not _as_bool(form.get(f"m_off_{index}")),
                }
            )
        new_model = str(form.get("m_new_name", "")).strip()
        if new_model:
            models.append(
                {
                    "name": new_model,
                    "provider": str(form.get("m_new_provider", "")).strip(),
                    "model": str(form.get("m_new_model", "")).strip() or new_model,
                    "enabled": True,
                }
            )
        if not models:
            models = [m.model_dump() for m in self.config.ai.models]

        return {
            "enabled": _as_bool(form.get("ai_enabled"), self.config.ai.enabled),
            "default_temperature": _as_float(
                form.get("ai_temperature"), self.config.ai.default_temperature
            ),
            "timeout": _as_float(form.get("ai_timeout"), self.config.ai.timeout),
            "cooldown": {
                "rate_limit_seconds": _as_float(
                    form.get("ai_rate_cooldown"), self.config.ai.cooldown.rate_limit_seconds
                ),
                "server_error_seconds": _as_float(
                    form.get("ai_server_cooldown"), self.config.ai.cooldown.server_error_seconds
                ),
            },
            "providers": providers,
            "models": models,
        }

    # ---------------------------------------------------------- other forms

    def basic_form(self, form: dict[str, Any]) -> dict[str, Any]:
        return {
            "bot": {
                "name": str(form.get("bot_name", self.config.bot.name)).strip()
                or self.config.bot.name,
                "debug": _as_bool(form.get("bot_debug"), self.config.bot.debug),
                "command_prefix": str(
                    form.get("command_prefix", self.config.bot.command_prefix)
                ).strip()
                or self.config.bot.command_prefix,
            },
            "logging": {
                "level": str(form.get("log_level", self.config.logging.level)).upper(),
                "log_dir": self.config.logging.log_dir,
                "color": _as_bool(form.get("log_color"), self.config.logging.color),
                "narrate": _as_bool(form.get("log_narrate"), self.config.logging.narrate),
                "narrate_world_ticks": _as_bool(
                    form.get("log_narrate_ticks"), self.config.logging.narrate_world_ticks
                ),
            },
            "permissions": {
                "superusers": _split_ids(str(form.get("superusers", "")))
                or list(self.config.permissions.superusers),
                "admins": _split_ids(str(form.get("admins", ""))),
            },
            "memory": {
                "enabled": _as_bool(form.get("memory_enabled"), self.config.memory.enabled),
                "extraction": {
                    "enabled": _as_bool(
                        form.get("memory_extraction"), self.config.memory.extraction.enabled
                    ),
                    "model": str(form.get("memory_extract_model", "") or "").strip(),
                    "timeout": _as_int(
                        form.get("memory_extract_timeout"),
                        int(self.config.memory.extraction.timeout),
                    ),
                },
            },
        }

    def onebot_form(self, form: dict[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "onebot": {
                "host": str(form.get("onebot_host", self.config.onebot.host)).strip(),
                "port": _as_int(form.get("onebot_port"), self.config.onebot.port),
                "path": str(form.get("onebot_path", self.config.onebot.path)).strip(),
                "api_timeout": _as_float(
                    form.get("onebot_api_timeout"), self.config.onebot.api_timeout
                ),
            }
        }
        token = str(form.get("onebot_token", "")).strip()
        if token:
            env_name = "CATOOBOT_ONEBOT_ACCESS_TOKEN"
            self.set_env_secret(env_name, token)
            payload["onebot"]["access_token"] = ""
        return payload

    async def web_form(self, form: dict[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "web": {
                "host": str(form.get("web_host", self.config.web.host)).strip(),
                "port": _as_int(form.get("web_port"), self.config.web.port),
            }
        }
        new_password = str(form.get("web_password", "")).strip()
        username = str(form.get("web_username", self.config.web.username)).strip()
        auth = self.bot.web_auth
        if auth is None and (new_password or (username and username != self.config.web.username)):
            raise ValueError("登录服务暂不可用")
        if new_password and auth is not None:
            if len(new_password) < 6:
                raise ValueError("新密码至少 6 位")
            await auth.set_password(username or self.config.web.username, new_password)
            payload["web"]["username"] = username or self.config.web.username
        elif auth is not None and username and username != self.config.web.username:
            await auth.rename_user(self.config.web.username, username)
            payload["web"]["username"] = username
        return payload

    # ----------------------------------------------------------- diagnostics

    async def test_provider(self, name: str) -> str:
        """Ping one provider through the router (uses the first model of it)."""
        router = self.bot.ai.router
        target = next(
            (state for state in router.states.values() if state.spec.provider == name), None
        )
        if target is None:
            return f"没有使用 provider「{name}」的模型"
        from app.ai.probe import probe_request, truncated_by_budget

        request = probe_request(target.spec.name)
        started = time.perf_counter()
        try:
            response = await self.bot.ai.chat(request)
        except AIError as exc:
            elapsed = (time.perf_counter() - started) * 1000
            if truncated_by_budget(exc):
                # 端点是活的，只是探测预算被推理占满（2026-10-05 复盘）
                return f"✅ {name} 连通正常（{elapsed:.0f}ms；探测预算被推理占满，未产出正文）"
            return f"❌ {name} 测试失败：{exc}"
        elapsed = (time.perf_counter() - started) * 1000
        return f"✅ {name} 正常（{elapsed:.0f}ms，模型 {response.model or target.spec.model}）"


def name_live(config: AppConfig, name: str) -> bool:
    """Whether a configured model made it into the live router (provider had a key)."""
    provider = next((m.provider for m in config.ai.models if m.name == name), "")
    entry = config.ai.providers.get(provider)
    if entry is None:
        return False
    return bool(entry.api_key_env and os.environ.get(entry.api_key_env))


def _indexes(form: dict[str, Any], prefix: str) -> list[int]:
    found: list[int] = []
    for key in form:
        if key.startswith(prefix):
            suffix = key[len(prefix) :]
            if suffix.isdigit():
                found.append(int(suffix))
    return sorted(found)

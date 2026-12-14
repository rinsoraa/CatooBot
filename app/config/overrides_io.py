"""Serialized read-modify-write access to the WebUI override file (V35-08 D8/D13).

``write_overrides`` replaces the whole file, and before V35-08 there were four
writers (config save / config save-raw / config reset's ``unlink`` / AI provider
removal) with no shared lock — a plugin enable/disable writing the same file
would silently drop a concurrent config-page change.

Every mutation now goes through :func:`mutate_overrides` (or
:func:`clear_overrides` for the reset path), so the *read* happens inside the
lock together with the *write*. Reading first and locking only around the write
would still lose updates.

The path parameter is not optional by accident: ``ConfigAdminService`` supports
injecting ``overrides_path`` (tests point it at a temp file), and a hard-coded
default here would make isolated runs write into the real install root (D14).
"""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.config.settings import OVERRIDES_PATH, read_overrides, write_overrides

#: One lock for every mutation of the override file (process-wide).
_OVERRIDES_LOCK = threading.Lock()


def mutate_overrides(
    mutate: Callable[[dict[str, Any]], dict[str, Any] | None],
    *,
    path: str | Path | None = None,
) -> dict[str, Any]:
    """Read → mutate → write under one lock; returns the payload that was written.

    ``mutate`` receives the freshly-read payload. When it returns ``None`` the
    payload it mutated in place is written back; returning a dict replaces it
    wholesale (``save_raw`` semantics: whole-file replacement, never a merge).
    """
    target = path
    with _OVERRIDES_LOCK:
        payload = read_overrides(target)
        result = mutate(payload)
        to_write = payload if result is None else result
        write_overrides(to_write, target)
        return to_write


def clear_overrides(*, path: str | Path | None = None) -> None:
    """Delete the override file under the same lock (config reset, D13)."""
    target = Path(path) if path is not None else OVERRIDES_PATH
    with _OVERRIDES_LOCK:
        target.unlink(missing_ok=True)


def mutate_overrides_versioned(
    mutate: Callable[[dict[str, Any]], dict[str, Any] | None],
    *,
    path: str | Path | None = None,
) -> dict[str, Any]:
    """锁内一次拿到**真正的写前 / 写后版本**（审计 G9303）。

    上一版的"写前旧字节"是在文件锁**外**读的：读完之后插件或另一个保存先写了，
    本函数再合并式写入——于是"写前版本"比磁盘旧，失败补偿会把插件刚存的东西
    一起打回去。现在读、改、写、再读全在同一把锁里完成，返回：

    * ``written``：实际写入的完整内容；
    * ``previous``：写入之前的完整内容（深拷贝，``mutate`` 会就地改）；
    * ``before_bytes`` / ``after_bytes``：写入前后的磁盘字节（不存在则 ``None``）。
    """
    target = Path(path) if path is not None else OVERRIDES_PATH
    with _OVERRIDES_LOCK:
        before_bytes = target.read_bytes() if target.exists() else None
        payload = read_overrides(target)
        previous = copy.deepcopy(payload)
        result = mutate(payload)
        to_write = payload if result is None else result
        write_overrides(to_write, target)
        after_bytes = target.read_bytes() if target.exists() else None
        return {
            "written": to_write,
            "previous": previous,
            "before_bytes": before_bytes,
            "after_bytes": after_bytes,
        }


#: 这些节点是**一份名单**，必须整体条件恢复（审计 G9334）：
#: 换绑是把整块映射替换掉——旧号的键被删、新号的键被加。若按"写后存在的叶子"
#: 逐键撤销，只会删掉新键，**旧键永远不会被写回来**（QA 实测旧主人配置丢失、
#: 重启后旧号又建出第二个人物）。整块比较才能同时覆盖新增、删除、空值差异。
_WHOLE_NODES: frozenset[tuple[str, ...]] = frozenset(
    {
        ("sandbox", "core_friend_identities"),
        ("sandbox", "core_friend_ids"),
    }
)


def _diff_units(
    before: Any, after: Any, prefix: tuple[str, ...] = ()
) -> list[tuple[tuple[str, ...], Any, Any]]:
    """写前/写后的**差异单元**：``(路径, 写前值, 写后值)``，缺失用 ``_MISSING``。

    取键的并集，所以"写前有、写后没有"的路径也会被算进来——这正是上一版丢掉
    旧主人键的漏洞。名单类节点整块作为一个单元，其余递归到叶子。
    """
    if prefix in _WHOLE_NODES:
        return [] if before == after else [(prefix, before, after)]
    if isinstance(before, dict) or isinstance(after, dict):
        left = before if isinstance(before, dict) else {}
        right = after if isinstance(after, dict) else {}
        units: list[tuple[tuple[str, ...], Any, Any]] = []
        for key in list(left) + [k for k in right if k not in left]:
            units.extend(
                _diff_units(left.get(key, _MISSING), right.get(key, _MISSING), prefix + (str(key),))
            )
        return units
    if before == after:
        return []
    return [(prefix, before, after)]


def _path_get(data: Any, path: tuple[str, ...]) -> Any:
    node = data
    for part in path:
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


def _path_set(data: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    node = data
    for part in path[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[path[-1]] = value


def _path_drop(data: dict[str, Any], path: tuple[str, ...]) -> None:
    parents: list[tuple[dict[str, Any], str]] = []
    node = data
    for part in path[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            return
        parents.append((node, part))
        node = child
    node.pop(path[-1], None)
    for parent, key in reversed(parents):
        child = parent.get(key)
        if isinstance(child, dict) and not child:
            parent.pop(key, None)


class _Missing:
    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - 只为调试可读
        return "<missing>"


_MISSING = _Missing()


def revert_overrides_fields(
    *,
    written: dict[str, Any],
    previous: dict[str, Any],
    after_bytes: bytes | None,
    before_bytes: bytes | None,
    path: str | Path | None = None,
) -> dict[str, Any]:
    """补偿覆盖文件：**只撤本次写过的字段**，别人的改动留着（审计 G9303）。

    两种情况：

    * 磁盘仍是本次写入的 ``after_bytes`` → 整份恢复（没有人插进来，最干净）；
    * 别人在这之后写过 → 逐字段条件撤销：只有"当前值仍等于本次写进去的值"的
      叶子才回退成写前值（写前没有就删掉），其余字段（插件的、另一个请求的）
      原样保留。这样"换绑失败"不会连坐插件开关，也不会把磁盘和内存拆开。

    返回 ``{"status": ..., "payload": <补偿后的完整内容>, "kept": [...], ...}``；
    ``status`` 是 ``restored``（整份）/ ``merged``（逐字段）/ ``failed``。
    """
    target = Path(path) if path is not None else OVERRIDES_PATH
    with _OVERRIDES_LOCK:
        current_bytes = target.read_bytes() if target.exists() else None
        if current_bytes == after_bytes:
            if before_bytes is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                temporary = target.with_suffix(".yaml.tmp")
                temporary.write_bytes(before_bytes)
                temporary.replace(target)
            return {"status": "restored", "payload": copy.deepcopy(previous), "kept": []}
        current = read_overrides(target)
        reverted = copy.deepcopy(current)
        kept: list[str] = []
        for field_path, old, new in _diff_units(previous, written):
            current_value = _path_get(current, field_path)
            if current_value != new:
                # 这个字段现在既不是我们写的值：别人改过，一律不碰
                kept.append(".".join(field_path) if field_path else "<root>")
                continue
            if old is _MISSING:
                _path_drop(reverted, field_path)
            else:
                _path_set(reverted, field_path, copy.deepcopy(old))
        write_overrides(reverted, target)
        return {"status": "merged", "payload": reverted, "kept": kept}


def identity_nodes_match(expected: dict[str, Any], *, path: str | Path | None = None) -> bool:
    """读盘核对：覆盖文件里的「主人名单」是否已回到 ``expected`` 的样子。

    补偿之后必须真的核对旧主人回来了（审计 G9334）：上一版"没报 409 也没锁"
    正是因为没人检查结果——文件里主人整块没了、内存 effective 变成 ``{}``，
    系统仍当作一切正常，重启后旧号就被当成陌生人重新建人物。

    **缺失、``{}``、``[]`` 是三种不同的状态，不能混同**（审计 G9373）：
    启动配置里「覆盖文件没有这个键」与「覆盖文件显式写了空映射」结果相反——
    前者沿用基础配置里的主人（A），后者才是"明确未绑定"。所以补偿后如果写前
    没有这个键、现在却留下一个空壳（``{}`` / ``[]``），基础配置里的主人会被
    静默丢掉，必须判为**未恢复**（409 + 锁），不能被当成"等价于没有"放行。
    """
    target = Path(path) if path is not None else OVERRIDES_PATH
    with _OVERRIDES_LOCK:
        current = read_overrides(target)
    for node in _WHOLE_NODES:
        want = _path_get(expected, node)
        got = _path_get(current, node)
        if want is _MISSING and got is _MISSING:
            continue  # 写前没有、现在也没有：一致（父节点剩空壳无所谓）
        if want is _MISSING or got is _MISSING:
            # 一侧缺失、另一侧存在（哪怕值是空 {} / []）：节点存在性变了
            return False
        if want != got:
            return False
    return True


__all__ = [
    "mutate_overrides",
    "clear_overrides",
    "mutate_overrides_versioned",
    "revert_overrides_fields",
    "identity_nodes_match",
    "_OVERRIDES_LOCK",
]

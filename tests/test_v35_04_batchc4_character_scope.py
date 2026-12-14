"""batch C.4：R-17 —— 她做过什么，自己得能想起来（app/memory/manager.py）。

Life 的实测：沙盒经历派生的记忆写在 `scope_key="character:<id>"`，而三条聊天检索路径
（peek / legacy / 群）**全部返回 0** —— 记下来了，聊天里一条也调不回来。

裁定（Life §12.8 + Chief 护栏）：`character:<id>` 不是第三种受众，是**角色本人**；
检索时作为基础 scope 合并，再逐条按归属过滤。**只有独自经历才允许全受众**：

* `provenance.person_id` 有值 → 只给那个人的私聊（群与第三人不许）；
* 没有 person_id，但 `actors` 里除她以外还有别人 → 严格交集（只给那些人的私聊，群不许），
  并计 `experience_audience_unresolved`；
* 上述旧充分条件已被 Chief 2026-11-04 撤回：缺元数据不是独自。
  以下无绑定/无运行时证明的旧夹具必须拒绝；可信正例迁至
  test_r18_snapshot_audience.py，由实际运行时生成并到真实 renderer 验证。
  这是安全契约收紧，不是为变绿放宽断言。
"""

from __future__ import annotations

from app.config.settings import DatabaseConfig, MemoryConfig
from app.database.database import Database
from app.memory.manager import MemoryManager
from app.memory.model import Memory

CHARACTER = "罐头@abc12345"
SCOPE_KEY = f"character:{CHARACTER}"


async def make_manager(tmp_path, *, name: str = "charscope.db"):
    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / name}"))
    await db.connect()
    return MemoryManager(MemoryConfig(semantic={"enabled": False}), db), db


async def add(db, *, content: str, provenance: dict) -> int:
    """用 repository 直接写一条 character scope 的记忆（不经过冲突裁决）。"""
    from app.memory.repository import MemoryRepository

    stored = await MemoryRepository(db).add(
        Memory(
            scope_key=SCOPE_KEY,
            character_id=CHARACTER,
            content=content,
            category="event",
            source="sandbox",
            provenance=provenance,
        )
    )
    return stored.id


async def retrieved(manager, session: str, query: str) -> list[str]:
    rows = await manager.retrieve_for_session(session, query, character_id=CHARACTER)
    return [row.content for row in rows]


async def test_missing_metadata_is_not_proven_solo(tmp_path) -> None:
    """① 缺 person/actors、无可信运行时证明 → 拒绝私聊和群。"""
    manager, db = await make_manager(tmp_path)
    try:
        await add(db, content="刚刚在扩建小城", provenance={})
        assert await retrieved(manager, "private:70001", "扩建小城") == []
        assert await retrieved(manager, "group:91001", "扩建小城") == []
    finally:
        await db.close()


async def test_shared_experience_is_bound_to_that_person(tmp_path) -> None:
    """② 与 A 共同经历 → 只给 A 的私聊；别的群和 B 的私聊都不许。"""
    manager, db = await make_manager(tmp_path)
    try:
        await add(
            db,
            content="和一个人一起打了游戏",
            provenance={"person_id": "person_a", "actors": ["person_a", CHARACTER]},
        )
        # 无可信身份绑定及来源证明，不能靠手填相同内部 id 放行。
        assert await retrieved(manager, "private:person_a", "打游戏") == []
        assert await retrieved(manager, "group:91001", "打游戏") == []
        assert await retrieved(manager, "private:person_b", "打游戏") == []
    finally:
        await db.close()


async def test_actors_without_person_id_fails_closed(tmp_path) -> None:
    """③ 有他人但没 person_id → **不得**全受众（护栏用例：先红过再绿）。"""
    manager, db = await make_manager(tmp_path)
    try:
        await add(
            db,
            content="在别人家里听说了某件事",
            provenance={"actors": ["person_a", CHARACTER]},  # 没给 person_id
        )
        assert await retrieved(manager, "group:91001", "听说了某件事") == [], (
            "没有 person_id 却进入了群聊——这就是跨受众泄漏"
        )
        assert await retrieved(manager, "private:person_b", "听说了某件事") == []
        # 任一 actor 命中不等于严格受众交集；缺完整证明仍拒绝。
        assert await retrieved(manager, "private:person_a", "听说了某件事") == []
        assert manager.conflict_counts.get("experience_audience_unresolved", 0) >= 1, (
            "fail-closed 必须留计数，否则说不清有多少条走了兜底"
        )
    finally:
        await db.close()


async def test_character_scope_rows_do_not_leak_into_other_audiences(tmp_path) -> None:
    """回归护栏：并集不能把 user:<别人> 的行带进来。"""
    manager, db = await make_manager(tmp_path)
    try:
        from app.memory.repository import MemoryRepository

        await MemoryRepository(db).add(
            Memory(scope_key="user:70001", content="别人的私聊内容", category="fact")
        )
        assert await retrieved(manager, "private:99999", "私聊内容") == []
    finally:
        await db.close()

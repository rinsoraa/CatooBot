"""V12 隐私红线：核心好友 QQ 号不得进入模型提示 / 日志文案。

判据（Chief 2026-11-24）：构造一次会走到出站路径的调用，检查推给模型的提示、
日志、任何对外文本里都不含核心好友的 QQ 号。**必须能判出失败**——所以本文件里
既有证明检测不是空转的自检，也有仍为红、尚未获批准的独立缺口。

两处修复，都是示例朋友单独批的例外：

1. ``app/character/context.py:270``（2026-11-25 批，1 行）
   ``user_name or f"用户{relationship.user_id}"`` → ``user_name or "对方"``
   效果：``user_name`` 为 ``None`` / 空串时，提示里不再出现「用户<QQ号>」。

2. ``plugins/chat/plugin.py``（2026-11-25 批）
   新增 ``nickname_for_prompt(nickname, user_id)``，并把喂给
   ``bot.character.respond`` 的 ``user_name`` 改成走它：**纯数字且等于本账号**
   时传 ``None``，回落到上面那个中性占位「对方」。
   为什么必须在这一层：QQ 账号的默认昵称就是号码，``Sender.display_name`` 的
   回落是 ``str(user_id)``，所以「没有真名」是以**号码本身**的形式传到这里的，
   上下文构造器的空值回落根本碰不到它。

仍是红的一条（**未获批准，不许顺手改**）：
``app/utils/logger.py:64`` 的 ``redact()`` 只遮凭据、不遮 QQ 号，
``router.py`` 的 ``user=%s`` 与 PromptTrace 的 ``audience_scope`` 原样进日志。

关于底稿代次（此前踩过）：``plugins/`` 不在 444 载荷里，而且开发树那份是
**11-09 老代**（1091 行、同一处代码在 704 行），现网跑的是 D2 代（1237 行起、
``user_name=turn.nickname`` 在 779 行）。本文件定位插件时**按内容找**那份带
``nickname_for_prompt`` 的源码，找不到就红，不允许静默地对着老代断言。
"""

from __future__ import annotations

import importlib.util
import os
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

import app
from app.character.context import CharacterContextBuilder
from app.character.persona import Persona
from app.character.relationship import Relationship
from app.character.state import CharacterState
from app.message.event import Sender
from app.utils.logger import redact

QQ = "91002"
QQ_RE = re.compile(r"(?<!\d)91002(?!\d)")
_HELPER = "def nickname_for_prompt("


def _build(user_name: str | None, qq: str = QQ) -> str:
    out = CharacterContextBuilder().build(
        Persona(),
        CharacterState(),
        Relationship(user_id=qq),
        [],
        [],
        "你好",
        user_name=user_name,
    )
    return out if isinstance(out, str) else str(out)


def _find_qq(text: str) -> list[str]:
    return QQ_RE.findall(text)


# ------------------------------------------------------------- 找对底稿代次
# 这一层是防「对着老代码断言」的：开发树 plugins/ 是 11-09 老代，现网是 D2 代。


def _candidate_plugin_files() -> list[Path]:
    repo = Path(__file__).resolve().parents[1]
    found: list[Path] = []
    override = os.environ.get("V12_CHAT_PLUGIN", "").strip()
    if override:
        found.append(Path(override))
    # 先认「app 是从哪棵树导入的」：插件与 app 同根，装好的树上必须先看安装根。
    # 少了这一条，在安装根上跑本用例会静默回落到 workcopy 去加载，看着全绿其实
    # 测的不是装好的那份——质量与发布 2026-11-25 装机复测时踩到的就是这个。
    app_root = Path(app.__file__).resolve().parents[1]
    found.append(app_root / "plugins" / "chat" / "plugin.py")
    found.append(repo / "plugins" / "chat" / "plugin.py")
    workcopies = repo / "workcopies"
    if workcopies.is_dir():
        found.extend(sorted(workcopies.glob("*/plugins/chat/plugin.py"), reverse=True))
    unique: list[Path] = []
    for path in found:
        if path.is_file() and path not in unique:
            unique.append(path)
    return unique


def _load_chat_plugin() -> ModuleType:
    searched: list[str] = []
    for path in _candidate_plugin_files():
        searched.append(str(path))
        try:
            source = path.read_text(encoding="utf-8")
        except OSError as exc:  # pragma: no cover - unreadable candidate
            searched[-1] = f"{path} (unreadable: {exc})"
            continue
        if _HELPER not in source:
            searched[-1] = f"{path} (no nickname_for_prompt — older generation)"
            continue
        spec = importlib.util.spec_from_file_location("_v12_chat_plugin_under_test", path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        try:
            spec.loader.exec_module(module)
        except ModuleNotFoundError as exc:  # pragma: no cover - generation mismatch
            pytest.fail(
                f"加载 {path} 失败：{exc}。该插件需要 D2 代的 app 树"
                "（含 app.conversation.contracts）；检查 PYTHONPATH 指向的是哪一棵。"
            )
        return module
    pytest.fail(
        "找不到带 nickname_for_prompt 的 chat 插件源码——本用例不允许对着老代断言。"
        "已查找：\n  " + "\n  ".join(searched or ["<none>"])
    )


@pytest.fixture(scope="module")
def nickname_for_prompt():
    return _load_chat_plugin().nickname_for_prompt


# --------------------------------------------------------------- 检测自检
# 没有这两条，后面所有「没找到」都不成立。


def test_detector_actually_catches_the_number() -> None:
    """注入一段确定的泄漏文本，检测器必须命中——证明用例不是空转。"""
    assert _find_qq("你与 用户91002 的关系") == [QQ]
    assert _find_qq("audience_scope=user:91002") == [QQ]


def test_detector_does_not_flag_neighbours() -> None:
    """边界：更长/更短的数字串不算命中，避免假阳性把结论搅浑。"""
    assert _find_qq("191002") == []
    assert _find_qq("910020") == []
    assert _find_qq("user:273143124") == []


# --------------------------------------------- 第一层：称呼到提示的规范化


def test_number_as_nickname_becomes_none(nickname_for_prompt) -> None:
    """**本层判据**：纯数字昵称等于本账号时，交给提示的称呼是 None。"""
    assert nickname_for_prompt(QQ, QQ) is None
    assert nickname_for_prompt(QQ, int(QQ)) is None, "user_id 是 int 时同样要判出"
    assert nickname_for_prompt(f"  {QQ}  ", QQ) is None, "前后空白不该绕过判定"


def test_none_and_empty_become_none(nickname_for_prompt) -> None:
    for empty in (None, "", "   "):
        assert nickname_for_prompt(empty, QQ) is None, f"nickname={empty!r}"


def test_real_nickname_is_kept(nickname_for_prompt) -> None:
    """反面对照：有真名时必须照原样传下去，不许变成一律不显示。"""
    assert nickname_for_prompt("示例朋友", QQ) == "示例朋友"
    assert nickname_for_prompt("小喵", QQ) == "小喵"


def test_other_numbers_are_not_private_data(nickname_for_prompt) -> None:
    """不是本账号的号码照原样保留——别人自己选的昵称不算核心好友隐私。"""
    assert nickname_for_prompt("191002", QQ) == "191002"
    assert nickname_for_prompt(QQ, "999999999") == QQ


# ------------------------------------------------- 第二层：提示正文不含号码


def test_prompt_with_display_name_has_no_qq(nickname_for_prompt) -> None:
    """正常路径：有称呼时，提示里不应出现 QQ 号。"""
    prompt = _build(nickname_for_prompt("示例朋友", QQ))
    assert prompt, "提示不能为空，否则这条断言没有意义"
    assert _find_qq(prompt) == [], f"有称呼时仍泄漏 QQ：{_find_qq(prompt)}"


def test_prompt_keeps_the_display_name(nickname_for_prompt) -> None:
    """反面对照：确实用了称呼，而不是把整段关系行删掉糊弄过去。"""
    prompt = _build(nickname_for_prompt("示例朋友", QQ))
    assert "示例朋友" in prompt
    assert "你与" in prompt and "的关系" in prompt


def test_prompt_with_empty_name_has_no_qq(nickname_for_prompt) -> None:
    """称呼为空串/NULL 时，提示里不得出现 QQ 号，并回落到「对方」。"""
    for empty in (None, ""):
        prompt = _build(nickname_for_prompt(empty, QQ))
        assert prompt, f"nickname={empty!r} 时提示为空，断言无意义"
        assert _find_qq(prompt) == [], f"nickname={empty!r} 时仍泄漏 QQ"
        assert "对方" in prompt, "应回落到中性占位「对方」，而不是留空"


def test_prompt_never_contains_qq_whatever_the_name(nickname_for_prompt) -> None:
    """**目标判据**（原 xfail(strict)，现已转真通过）。

    称呼维度全覆盖：没有称呼、空串、真名、**称呼本身就是号码**。四种输入都
    走真实那条缝（``nickname_for_prompt`` → 提示构造器），断言提示里不含号码。
    """
    for name in (None, "", "示例朋友", QQ):
        prompt = _build(nickname_for_prompt(name, QQ))
        assert prompt, f"nickname={name!r} 时提示为空，断言无意义"
        assert _find_qq(prompt) == [], f"nickname={name!r} 时泄漏"
    prompt = _build(nickname_for_prompt(QQ, QQ))
    assert "对方" in prompt, "号码被挡掉时应当回落到「对方」"


def test_plugin_actually_wires_the_guard_into_the_prompt_call() -> None:
    """接线断言：``bot.character.respond(...)`` 的 ``user_name`` 必须走守卫函数。

    没有这条，把调用点改回 ``turn.nickname or None`` 也不会有任何用例变红——
    守卫函数写得再对，没接上就等于没修。这里断的是源码接线，跑的是真文件。
    """
    module = _load_chat_plugin()
    source = Path(module.__file__).read_text(encoding="utf-8")
    assert "user_name=nickname_for_prompt(" in source, (
        "prompt 调用点没有走 nickname_for_prompt——守卫没接上"
    )
    assert "user_name=turn.nickname or None" not in source, "旧的直传写法还在——等于没修"


def test_guard_lives_in_the_plugin_not_in_the_builder(nickname_for_prompt) -> None:
    """钉住守护位置：构造器**信任调用方**，号码守卫只在插件这一层。

    这条不是「缺口还在」的抱怨，而是防止两件事：①有人以为 Core 里已加了守卫，
    于是把插件那层删掉；②有人在 Core 里再补一道守卫，却不知道这里已经有一道。
    任一侧变了，本用例都会红，提醒去同步另一侧与本文件的口径。
    """
    raw = _build(QQ)  # 绕过 nickname_for_prompt，直接把号码当称呼
    assert _find_qq(raw) == [QQ], (
        "构造器自己开始挡号码了？请同步 plugin.py 的 nickname_for_prompt 与本文口径"
    )


# ------------------------------------------------------ 仍未关闭的一条缺口


def test_sender_display_name_falls_back_to_qq() -> None:
    """缺口上游根因：没昵称没名片时，``display_name`` 直接就是 QQ 号。

    这正是「称呼本身就是号码」的来路；插件层已按号码挡掉，但**上游回落仍是
    ``str(user_id)``**（`users.nickname`、身份页显示都跟着它），改不改是另一个口径。
    """
    sender = Sender(user_id=int(QQ))
    assert sender.display_name == QQ, (
        f"Sender.display_name 回落预期为 QQ 号，实际 {sender.display_name!r}；"
        "若已改成中性占位，请同步更新本用例"
    )


def test_redact_does_not_mask_qq_number() -> None:
    """仍未关闭（日志层）：``redact()`` 只遮凭据，不遮 QQ 号。

    记录事实，不是期望：把 QQ 号写进日志的调用点（``router.py`` 的 ``user=%s``、
    PromptTrace 的 ``audience_scope``）不会被现有脱敏拦住。日志不出本机，
    要不要遮是单独的口径决定。
    """
    line = f"[CatooBot] Message user={QQ} message=你好"
    assert redact(line) == line, "redact() 开始遮 QQ 号了？请同步更新本用例，并核对其余日志调用点"

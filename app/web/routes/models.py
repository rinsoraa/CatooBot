"""Model router page + per-model override (Task 18).

Moved verbatim out of server.py; the route snapshot keeps the served
surface identical.
"""

from __future__ import annotations

from typing import Any

from aiohttp import web

from app.web.routes.base import WebContext, esc, layout


class ModelRoutes(WebContext):
    """Handlers for this domain."""

    async def _models_page(self, request: web.Request) -> web.Response:
        models = self._bot.ai.router.snapshot()
        providers = list(self._bot.ai._providers)
        config = self._bot.config
        # R-39：每个用途的当前绑定，供「用途概览」卡片展示（只读，不改任何配置）。
        vision = str(getattr(config.media, "vision_model", "") or "").strip()
        acquisition = str(getattr(config.media, "acquisition_model", "") or "").strip()
        extraction = str(getattr(config.memory.extraction, "model", "") or "").strip()
        decision = str(getattr(config.sandbox, "decision_model", "") or "").strip()
        conversation = str(getattr(config.sandbox, "conversation_model", "") or "").strip()
        social = str(getattr(config.social, "decision_model", "") or "").strip()
        planner = str(getattr(config.agent.planner, "model", "") or "").strip()
        evaluator = str(getattr(config.agent.evaluator, "model", "") or "").strip()
        emb = config.memory.semantic.embedding
        emb_provider = str(getattr(emb, "provider", "") or "").strip()
        emb_model = str(getattr(emb, "model", "") or "").strip()

        # 对话链：ai.models 顺序即故障转移优先级；第 0 个 primary，往后 fallback。
        chat_chain = [m.name for m in config.ai.models]
        role_rows = "".join(
            f'<tr><td>{esc(label)}</td><td class="muted">{esc(current)}</td><td class="muted">{esc(help_text)}</td></tr>'
            for label, current, help_text in (
                (
                    "对话主链（chat）",
                    " / ".join(chat_chain) or "未配置",
                    "列表顺序即故障转移优先级：越靠前越先用，失败自动切下一个，直到最后一个",
                ),
                (
                    "视觉（vision）",
                    vision or "—（用对话链第一个）",
                    "填 chat/extra 里已注册模型的 name；留空 = 用对话链第一个",
                ),
                (
                    "记忆抽取（extraction）",
                    extraction or "—（用对话链第一个）",
                    "把聊天沉淀成长记忆；填 chat/extra 里的 name；留空 = 用对话链第一个",
                ),
                (
                    "社交认知/续话判断（decision）",
                    decision or "—",
                    "内部快模型；填 chat/extra 里的 name（建议填非推理模型，留空走路由默认）",
                ),
                (
                    "回复钉住（conversation）",
                    conversation or "—",
                    "可选；填 chat/extra 里的 name，留空 = 路由默认",
                ),
                (
                    "社交决策（social）",
                    social or "—",
                    "填 chat/extra 里的 name，留空 = 路由默认",
                ),
                (
                    "任务规划（planner）",
                    planner or "—",
                    "填 chat/extra 里的 name，留空 = 路由默认",
                ),
                (
                    "结果评估（evaluator）",
                    evaluator or "—",
                    "填 chat/extra 里的 name；留空 = 用规则评估、不调模型",
                ),
                (
                    "表情收藏判断（acquisition）",
                    acquisition or "—",
                    "填 chat/extra 里的 name；留空 = 用规则 + 视觉",
                ),
                (
                    "语义向量（embedding）",
                    f"{emb_provider}/{emb_model}" if emb_model else "—（语义检索关闭）",
                    "独立 provider/model，不参与对话链；留空 = 语义检索关闭",
                ),
            )
        )

        def chain_label(i: int) -> str:
            if i == 0:
                return "primary"
            if i == 1:
                return "secondary"
            return "fallback"

        rows = "".join(
            f"""<tr><td>{esc(m["name"])} <span class="muted">({chain_label(i)})</span></td>
<td><details><summary class="muted">修改</summary>
<form method="post" action="/api/models/override">
<input type="hidden" name="name" value="{esc(m["name"])}">
<label>Provider</label><select name="provider">{"".join(f"<option>{esc(p)}</option>" for p in providers)}</select>
<label>Model ID</label><input name="model" value="{esc(m["model"])}">
<label>Priority</label><input name="priority" value="{i}">
<label>Enabled</label><select name="enabled"><option value="1">启用</option><option value="0">禁用</option></select>
<p><button class="btn btn-secondary btn-sm">应用（热更新）</button></p></form></details></td>
<td>{esc(m["provider"])}</td><td>{esc(m["model"])}</td><td>{"✓" if m["enabled"] else "✗"}</td>
<td>{"❄" if m["in_cooldown"] else ""}</td><td>{m["failure_count"]}</td><td class="muted">{esc(m["last_error"] or "")}</td></tr>"""
            for i, m in enumerate(models)
        )
        usage_rows = ""
        usage_recorder = getattr(self._bot, "ai_usage", None)
        if usage_recorder is not None:
            days = int(self._bot.config.ai.usage.retention_days)
            usage = await usage_recorder.summary(days=min(days, 7))
            usage_rows = (
                "".join(
                    f"""<tr><td>{esc(u["model"])}</td><td>{u["calls"]}</td>
<td>{u["failures"]}</td><td>{u["prompt_tokens"]:,}</td>
<td>{u["completion_tokens"]:,}</td><td>{u["avg_latency_ms"]:.0f} ms</td>
<td>{u["max_latency_ms"]:.0f} ms</td></tr>"""
                    for u in usage
                )
                or '<tr><td colspan="7" class="muted">还没有调用记录。</td></tr>'
            )
        body = f"""<div class="card"><h3>模型用途（每个模型干什么）</h3>
<table><tr><th>用途</th><th>当前绑定</th><th>配置语义</th></tr>
{role_rows}</table>
<p class="muted">配置方法：在 config 的 <code>models:</code> 段——<code>chat</code> 是列表（顺序即故障转移优先级）、
<code>extra</code> 是额外注册（供 vision/decision 等按 name 引用）、vision/extraction/decision/planner/evaluator/acquisition
是「填 chat/extra 里已注册模型的 name」的字符串、<code>embedding</code> 是独立 provider/model。
修改后到本页「修改」列热更新，或改 config.yaml 后重启。</p></div>
<div class="card"><h3>Model Router（修改立即生效，无需重启）</h3>
<table><tr><th>Name</th><th>Edit</th><th>Provider</th><th>Model</th><th>Enabled</th><th>Cooldown</th><th>Fails</th><th>Last Error</th></tr>
{rows or '<tr><td colspan="8" class="muted">No models.</td></tr>'}</table>
<p class="muted">Name 后的括号是对话链位置：primary 最先用，secondary 次之，fallback 继续备用；失败自动切下一个。</p></div>
<div class="card"><h3>用量（近 7 天，按模型）</h3>
<table><tr><th>模型</th><th>调用</th><th>失败</th><th>Prompt tokens</th><th>Completion tokens</th><th>平均耗时</th><th>最慢</th></tr>
{usage_rows}</table>
<p class="muted">每次模型调用一行（含失败与重试）；保留 {esc(self._bot.config.ai.usage.retention_days)} 天后自动清理。</p></div>"""
        return web.Response(
            text=layout(
                "模型", "/models", body, subtitle="模型用途、优先级、启用状态与故障转移情况"
            ),
            content_type="text/html",
        )

    async def _api_model_override(self, request: web.Request) -> web.Response:
        form = await request.post()
        changes: dict[str, Any] = {}
        if form.get("model"):
            changes["model"] = str(form["model"]).strip()
        if form.get("provider"):
            changes["provider"] = str(form["provider"]).strip()
        if form.get("enabled") is not None:
            changes["enabled"] = str(form["enabled"]) == "1"
        if form.get("priority"):
            try:
                changes["priority"] = int(str(form["priority"]))
            except ValueError:
                pass
        await self._admin.apply_model_override(str(form.get("name", "")), **changes)
        raise web.HTTPFound("/models")

    def register_models(self, app: web.Application) -> None:
        app.router.add_get("/models", self._models_page)
        app.router.add_post("/api/models/override", self._api_model_override)

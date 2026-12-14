# CatooBot

CatooBot 是一个从零自研的 QQ 虚拟角色运行时：QQ 用户面对的是一个拥有稳定人格、
长期记忆、情绪与关系状态、自己的作息与日常生活的**角色**；所有管理、配置、记忆维护
只通过 **WebUI 后台**完成，QQ 端没有任何命令。

它不依赖 NoneBot / NcatBot / MaiBot / AstrBot / Koishi 等任何现成 Bot 框架——
事件系统、消息模型、AI 调度、行为引擎、长期记忆、生活沙盒、WebUI 全部自己实现，
只通过 **OneBot 11 协议**与 QQ 侧对接，只通过 **OpenAI 兼容接口**与模型服务对接。

> developer: **Rinsora**

---

## 整体架构

```
QQ 客户端 ⇄ NapCat（QQ 接入层）
                │  OneBot 11 反向 WebSocket（NapCat 主动连入，CatooBot 是 Server）
                ▼
┌─────────────────────────── CatooBot Core ───────────────────────────┐
│  OneBot Adapter（解析/鉴权/API） → Event Bus → Plugins（唯一 QQ 入口）  │
│                                                                      │
│  Behavior Engine ── 决定「要不要说 / 何时说 / 说几条」                  │
│  Character Runtime ─ 决定「说什么」（人设 + 状态 + 关系 + 记忆 + 沙盒）  │
│  AI Engine / Router ─ 模型故障转移 + 冷却 + 多模态                     │
│  Response Planner / Delivery ─ 延迟、分段、表情附件、发送               │
│                                                                      │
│  Memory（语义长期记忆）  Sandbox（沙盒 + 后台生活）  Social（社交认知）   │
│  Media（视觉 + 表情包运行时）  Tools（工具运行时）  Agent（多步任务）     │
│                                                                      │
│  WebUI（唯一管理入口，http://127.0.0.1:8500）                          │
│  SQLite（版本化迁移，全部异步）                                        │
└──────────────────────────────────────────────────────────────────────┘
```

**职责边界**（写死在架构里的规则）：

- NapCat 只做 QQ 接入层；Core 不感知 NapCat，只认 OneBot 11 协议。
- OneBot JSON 不进业务代码：适配层把它解析成强类型 Event / Segment（pydantic）。
- AI 不住在 Message Handler 里：插件只做「触发 → 交给行为引擎/角色运行时 → 投递」。
- QQ 端零管理命令；一切管理（配置、记忆修正、群开关、沙盒状态、表情库……）在 WebUI。
- 敏感值（API Key / Token / 密码）只进 `.env`，永不进 YAML、永不进代码。
- 涉及「要不要参与群聊 / 要不要收藏表情」这类决策是**结构化规则与评分**，不是 `random() < p`。
- 角色的后台生活只存在于她自己的虚拟世界，不声称现实世界中可验证的行为；也从不保存思维链。

### 目录结构

```
CatooBot/
├── run.py                  # 启动入口：python run.py
├── pyproject.toml
├── .env.example            # 环境变量模板（复制为 .env 后填写）
├── config/
│   └── config.example.yaml # 配置模板（首次启动自动复制为 config.yaml）
├── app/
│   ├── adapters/onebot_v11/  # OneBot 11 适配层：WS Server、事件解析、API 客户端
│   ├── message/              # 强类型消息模型（text/at/image/face/mface/reply…）
│   ├── core/                 # Bot 聚合根、事件总线、路由、生命周期
│   ├── plugins/              # 插件系统基类与加载器
│   ├── commands/ permissions/# 命令系统与权限（QQ 端当前零命令）
│   ├── config/               # pydantic 配置模型 + YAML/.env/覆盖 合并加载
│   ├── database/             # SQLite + 版本化迁移
│   ├── ai/                   # Provider/模型路由/上下文（多模态 ChatMessage）
│   ├── behavior/             # 行为引擎：回复节奏、分段、作息、调度器
│   ├── character/            # 角色运行时：人设、状态、关系、prompt 组装、出站审查
│   ├── response/             # 回复计划/定时/分段/投递
│   ├── memory/               # 语义长期记忆：embedding、检索、巩固、抽取
│   ├── sandbox/              # 生活沙盒：实体/空间/需求/动作/决策/模式（唯一行为来源）
│   ├── social/               # 社交认知：观察、续话识别、参与策略、疲劳/注意
│   ├── media/                # 多模态：图片理解、表情库、收藏、表情决策
│   ├── tools/ agent/         # 工具运行时 / 多步 Agent
│   ├── web/                  # WebUI（aiohttp，服务端渲染，中英双语）
│   └── utils/                # 日志、CJK 宽度感知控制台、叙述器（narrator）
├── plugins/chat/             # 唯一的 QQ 侧插件：私聊/群聊触发入口
└── tests/                    # pytest 全量测试（含模拟 NapCat / 模拟 AI Provider）
```

---

## 环境要求

- **Python 3.12+**（Windows / Linux 均可）
- **NapCat**（作为 QQ 接入层；CatooBot 与 QQ 之间的一切都经它转发）
- 至少一个 **OpenAI 兼容**的模型服务（本地或云端均可）

## 安装

```bash
# 1. 克隆并进入目录
git clone <你的仓库地址> CatooBot
cd CatooBot

# 2. 创建虚拟环境并安装依赖（Windows 示例）
python -m venv .venv
.venv\Scripts\pip install -e .

# 3. 准备环境变量
copy .env.example .env      # 然后编辑 .env，填入各项 Key（见下方「配置」）

# 4. 准备配置文件
copy config\config.example.yaml config\config.yaml
# （跳过这步也行：首次启动会自动从 example 复制一份）
```

> 时区开箱即用：`tzdata` 已是项目依赖（`pyproject.toml`），随安装自动带上，
> `ZoneInfo('Asia/Shanghai')` 无需任何手工步骤。

### 依赖锁定与容器运行

依赖版本由 `uv.lock` 锁定，本地与 CI 使用同一份（`--frozen`：锁文件与
`pyproject.toml` 不一致时直接失败，不会静默重解析）：

```bash
uv sync --extra dev        # 运行时依赖 + 开发工具（ruff / mypy / pytest）
```

也可以整机进容器跑（密钥只经环境变量注入，绝不打进镜像）：

```bash
copy .env.example .env     # 先填好各项 Key
docker compose up -d --build
```

- 端口：**8080** OneBot 反向 WS（NapCat 连入）、**8500** WebUI。
- 挂载：`config/`、`data/`、`logs/` 都在宿主机上，容器可随时重建、升级。
- **容器内必须把 `onebot.host` 与 `web.host` 改成 `0.0.0.0`**：默认 `127.0.0.1`
  只允许容器内部连入，而 NapCat 与浏览器都在容器外（WebUI 配置页可改）。

### NapCat 侧配置

在 NapCat 的「网络配置 → WebSocket 客户端」新建一个连接：

| 项 | 值 |
|---|---|
| URL | `ws://127.0.0.1:8080/onebot/v11/ws` |
| Token | 与 `.env` 里的 `CATOOBOT_ONEBOT_ACCESS_TOKEN` 保持一致（两边都填才生效） |

CatooBot 是 WebSocket **Server**，启动后等待 NapCat 连入；NapCat 没启动时程序只会
等待，不会退出。断线重连、旧连接接管都是自动的。

## 使用

### 首次运行前构建 WebUI
 
传统 WebUI（`webui/`）与桌面界面（`webui_app/`）可分别构建。从源码启动 Core 后，
桌面界面入口为 `/app/`；构建界面不等于生成 Windows 安装包。

如需构建桌面界面，请使用 Node.js 22，按锁文件安装依赖：

```bash
cd webui_app
npm ci --no-audit --no-fund
npm run typecheck
npm run build
cd ..
```


公开仓库只保存前端源码，不提交生成的 `webui/dist/`。本地源码运行前，
请使用 Node.js 22 按锁文件构建一次（更新前端源码后也需重建）：

```bash
cd webui
npm ci --no-audit --no-fund
npm run build
cd ..
```

Docker 构建会使用独立的 Node.js 22 阶段自动编译 WebUI，
因此无需把本机 `dist/` 加入仓库。

```bash
python run.py
```

启动后控制台会打印初始化摘要（模型、角色、沙盒状态、后台任务）以及角色
「内心播报」——感知、判断、思考、碎碎念、沙盒心跳，全部只输出到终端与日志文件，
QQ 用户永远看不到。

- **QQ 侧**：私聊直接说话；群里 @ 她必回；她还会自己判断要不要接话（社交认知）。
  发送图片她会"看懂"，发送表情包她可能收藏并回敬一个。没有任何 `/` 管理命令。
- **WebUI**：浏览器打开 `http://127.0.0.1:8500`（账号密码见下方配置），
  是唯一管理入口：配置热编辑、记忆检索与修正、群聊参与开关、沙盒状态与回放、
  表情包库、工具与 Agent 运行记录、模型连通性测试等。
- **测试**：`pytest`（常规回归不需要真实 QQ 或付费模型）。

## 配置

优先级从高到低：`CATOOBOT_*` 环境变量 → `config/overrides.yaml`（WebUI 写入，
勿手工维护）→ `config/config.yaml` → 内置默认值。
**密钥只放 `.env`**（已被 gitignore），配置文件里只写"读哪个环境变量名"。

### `.env`（密钥与凭据）

```ini
# AI 模型 API Key：与 config.yaml 里 models.providers 的 api_key_env 对应
WORKBUDDY_API_KEY=
SILICONFLOW_API_KEY=
# 工具凭据（联网搜索）
TAVILY_API_KEY=
# 安全凭据
CATOOBOT_ONEBOT_ACCESS_TOKEN=    # 与 NapCat 一致
CATOOBOT_WEB_PASSWORD=           # WebUI 初始密码（首次启动建 admin 账号用）
```

### `config.yaml` —— 模型总表 `models:`（所有 AI 模型只在这里配）

```yaml
models:
  # 服务商：地址 + 读哪个环境变量的 Key
  providers:
    Workbuddy2API:
      type: openai_compatible
      base_url: "http://127.0.0.1:7864/v1"
      api_key_env: "WORKBUDDY_API_KEY"
  # 聊天模型，按顺序故障转移（429/5xx/超时 → 下一个）
  chat:
    - { name: primary,   provider: Workbuddy2API, model: "xxx" }
    - { name: secondary, provider: Workbuddy2API, model: "yyy" }
  # 额外模型（供下面的 vision 等按 name 引用）
  extra: []
  vision: ""            # 视觉模型（图片/表情分析）；留空用 chat 第一个
  embedding:            # 语义记忆的向量模型
    { provider: Workbuddy2API, model: "BAAI/bge-m3", dimensions: null, timeout: 10 }
  extraction: ""        # 记忆抽取
  decision: ""          # 社交认知快模型
  planner: ""           # Agent 规划
  evaluator: ""         # Agent 评估
  acquisition: ""       # 表情收藏判断
```

> **记忆抽取模型推荐**：`extraction` 留空会落到 `chat` 第一个（推理模型）。选哪个模型
> **以实测延迟为准**——推理模型可能"只思考不输出"（finish=length），但非推理小模型也不一定更快
> （实测 `cn:glm-5.3-flash` 抽取反而比 primary 更慢）。抽取超时默认已收紧到 12s
> （`memory.extraction.timeout`），模型页能看每次调用的耗时/失败。候选：在 `extra` 加
> `{ name: small, provider: Workbuddy2API, model: "cn:glm-5.3-flash" }` 再 `extraction: "small"`，
> 或指向任意 flash/lite 小 chat 模型。

> **决策模型（decision）推荐**：观察/续话判断默认也落到 `chat` 第一个推理模型上。实测
> `cn:minimax-m3`（`"fallback"`）**3.4s / 5 次全解析成功**，是三者里唯一又快又稳的；`small`
> （`cn:glm-5.3-flash`）26s 且 2/5 空响应；primary 推理模型 4/5 finish=length 空响应。
> 建议 `decision: "fallback"`。

> **输出预算（ai.max_tokens）推荐**：默认 `0` = 由平台决定（等于未生效）。推理模型可能把整段
> completion 花在思考上、正文为空（finish=length，看板的 `ai_empty_finish_length` 会计数）。
> 建议 `max_tokens: 2048` 起，给 reasoning 留出「完成话」的预算；路由的空响应故障转移只是兜底，
> 设这里才是根治。

其余配置段一览（每段都有中文注释，见 `config.example.yaml`）：

| 配置段 | 作用 |
|---|---|
| `bot` / `onebot` / `logging` / `database` | 名称、命令前缀、反向 WS 监听、日志（含内心播报开关）、SQLite |
| `permissions` | 超级管理员 QQ 号 |
| `ai` | 总开关、System Prompt、超时温度、上下文长度、模型冷却 |
| `models` | 全部 AI 模型的唯一入口：chat / vision / embedding / decision / planner / evaluator |
| `character` | 人设初始值（正式内容建议在 WebUI /character 填写） |
| `memory` | 混合检索权重、语义开关、巩固、保留策略 |
| `behavior` | 回复延迟模型、消息分段、作息（睡眠/DND/夜间）、群参与兜底、主动聊天门控 |
| `web` | WebUI 开关、地址端口、管理员账号 |
| `tools` | 工具开关、决策模式（json/native）、预算与限流、单工具覆盖 |
| `agent` | 自主等级、任务类别、硬预算（步数/调用/时长）、取消暂停短语 |
| `sandbox` | 生活沙盒：心跳节拍、实体/空间/需求/决策、快照与回放、人物档案同步、角色重置 |
| `conversation` | 回合合并与去抖、生成中断、静默判定阈值 |
| `continuity` | 未闭环话题、共同经历、互动画像、情绪惯性 |
| `social` | 观察批次、续话窗口、参与上限与冷却、结构化决策阈值、注意/疲劳、回复效果回流（`feedback_retention_days`） |
| `expression` | 口癖学习：从群消息学短句式并按群注入（`enabled` 默认关、门槛/隔离/预算、白名单） |
| `media` | 视觉开关、表情库目录、表情使用冷却、自动收藏、启动索引器 |

### WebUI 覆盖机制

在 WebUI「配置」页保存的修改会写入 `config/overrides.yaml` 并即时热加载；
`config.yaml` 永远不会被程序改写。删除 `overrides.yaml` 即可完整回退到
`config.yaml` 的状态。

## 设计上值得一提的行为边界

- **回复节奏拟人**：延迟是区间 + 抖动 + 状态因子（忙/睡/夜间/亲密），不是固定值；
  「先看看时间……再说结果」这类时序内容会自动拆成两条消息，中间隔真实的打字间隔。
- **历史有时效**：过期的聊天记录进入 prompt 前会被打上 `[今天凌晨4点]` 式的时间标记，
  出站内容会剥掉模型模仿输出的标记——她不会在晚上八点接着凌晨四点的"晚安"聊。
- **图片 ≠ 表情包**：普通图片永远只做视觉理解；只有 QQ 原生表情 / mface /
  带表情元数据的图片 / 手动导入目录里的文件才算表情资产。
- **失败如实说**：工具查不到就说查不到，语义检索不可用自动降级关键词，
  视觉不可用明确告知——绝不编造。
- **抽取不能静默**：每次记忆抽取都留下 `[Memory.Extract] saved=x/y reason=…` 一行；
  连续零入库会在 `/memory/health` 顶上亮红条，而不是悄悄什么都不记。

## 许可 · 使用条款 · 隐私与 AI 声明

- **代码**：[Apache-2.0](LICENSE) © 2026 Rinsora。可自由使用、修改、分发。
- **角色内容**（人设 / Bible / 表情资产 / 角色数据）**不在代码授权范围内**，保留所有权利：
  欢迎自用，也欢迎替换成你自己的角色，但不能把它当作内容资产再分发——见 [NOTICE](NOTICE)。
- **使用条款、隐私说明、AI 声明**：[EULA.md](EULA.md)。要点：
  - 数据全部在**你自己**的机器上（`data/`、`logs/`），本项目**没有遥测**、不上报任何统计；
    但对话内容与图片会发送到**你配置的**模型服务商，其处理方式取决于该服务商。
  - 所有回复由大模型生成，可能出错、过时或冒犯；角色是虚构的，
    不构成医疗/法律/财务/心理等任何专业建议，也不保证数据不丢失（请自行备份）。
  - 部署者负责遵守 QQ 平台规则与当地法律；在群内启用主动发言、记忆、视觉前请自行评估并告知成员。
  - 导出功能（`app.sandbox.transfer`）不包含任何密钥，也不包含 QQ 用户/群/消息等平台数据。
- 开发历史、任务书与设计记录仅供本地维护，不包含在公开候选中。
  （代码与文档里的 `§NNN` 引用指向 v2.0 规格，入口见索引页）

### 运维命令

```bash
python scripts/backup_db.py                 # 在线快照：VACUUM INTO + integrity_check + 逐表行数核对
python scripts/migrate_db.py --db <file>    # 迁移演练/应用：先副本预演，再对真库执行
python -m app.sandbox.transfer export       # 导出角色数据（单文件 JSON，不含密钥/平台数据）
python -m app.sandbox.transfer inspect <f>  # 离线校验导出包：格式、内容哈希、逐表计数
```

> 对运行中的 SQLite（WAL 模式）**不要**用文件复制做备份——请用 `backup_db.py`。

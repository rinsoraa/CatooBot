/** `/api/v1` 真实响应的形状（只写页面用到的字段，其余保持宽松）。 */

export interface Paged<T> {
  items: T[]
  total?: number | null
  count?: number | null
  limit?: number | null
  offset?: number | null
  next_cursor?: string | null
}

// ------------------------------------------------------------------ 世界

export interface WorldAction {
  name?: string | null
  definition_id?: string | null
  progress?: number | null
  started_at?: number | null
  planned_end_at?: number | null
  space_id?: string | null
}

export interface NeedRow {
  key: string
  level: number
  band: string
  /**
   * 服务端给的显示名。`/world.needs_full[]` 才有（由角色种子提供，能带专属说法，
   * 例如「想着没做完的装修」）；`/world.needs` 那两组只有 key。**注意**：服务端
   * 取不到标签时会原样回 key，所以 `label === key` 等于没有标签，界面要自己兜底。
   */
  label?: string
  growth?: number
  critical?: boolean
  pressing?: boolean
}

export interface WorldData {
  enabled?: boolean
  phase?: string | null
  location?: string | null
  action?: WorldAction | null
  modes?: string[]
  needs?: { critical?: NeedRow[]; pressing?: NeedRow[]; bands?: Record<string, string> }
  /** `/world` 追加块：全部需求，**带 label**（`needs` 那两组不带）。 */
  needs_full?: NeedRow[]
  session?: { active?: boolean; person_id?: string | null }
  interrupted?: boolean
  [key: string]: unknown
}

export interface CharacterState {
  mood?: string
  energy?: number
  activity?: string
  current_focus?: string
  location?: string
  social_state?: string
  schedule_state?: string
  current_goal?: string
  current_project?: string
  reason?: string
  updated_at?: number
  [key: string]: unknown
}

export interface ActivityEpisode {
  episode_id: string
  activity_type?: string
  activity_name?: string
  status?: string
  location?: string
  source?: string
  started_at?: number
  planned_end_at?: number
  ended_at?: number
  social_state?: string
  tags?: string[]
  [key: string]: unknown
}

export interface ActivityView {
  enabled: boolean
  character_id?: string
  degraded?: string
  current: ActivityEpisode | null
  recent: ActivityEpisode[]
  [key: string]: unknown
}

export interface Scheduler {
  running: boolean
  interval_seconds: number | null
  ticks: number | null
  catchups: number | null
  last_tick_at: number | null
  last_report?: Record<string, unknown> | null
}

export interface RuntimeData {
  scheduler: Scheduler
  watchdog?: { last_lag_ms?: number | null; max_lag_ms?: number | null; lag_events?: number | null }
  database?: { connected?: boolean; size_bytes?: number | null }
  hub?: { subscribers?: number | null; published?: number | null; dropped?: number | null; queue_size?: number | null }
  process?: {
    app_version?: string
    python?: string
    started_at?: number | null
    uptime_seconds?: number | null
    [key: string]: unknown
  }
  onebot?: Record<string, unknown>
  /**
   * 「主人 = 核心好友」这份绑定**只在没经过档案校验时**才有这个键
   * （`app/web/services/read_model.py:326-330`）。没有这个键 = 已校验或没有绑定。
   */
  core_friend?: CoreFriendBlock
}

/**
 * 绑定的只读投影（`app/web/services/runtime_snapshot.py:58-78`）。
 *
 * 四态：`verified`（校验过）/ `unverified_no_archive`（沙盒没开或档案没声明，
 * 绑定被原样保留）/ `unbound`（没有绑定）/ `unknown`（读不到）。
 * 不带号码与称呼，只有状态与原因。
 */
export interface CoreFriendBlock {
  bound: number
  verified: boolean | null
  state: 'verified' | 'unverified_no_archive' | 'unbound' | 'unknown' | string
  reason: string
}

/** 第一方私聊（软件内）的一条消息；与 QQ 那边的记录不是同一段。 */
export interface FirstPartyMessage {
  id: string
  role: 'user' | 'assistant' | string
  content: string
  created_at: number | null
}

/** `GET /api/v1/chat/first-party/messages` 的回包。 */
export interface FirstPartyThread {
  person_id: string
  session_id: string
  channel: string
  messages: FirstPartyMessage[]
}

/** `POST /api/v1/chat/first-party/messages` 的回包。 */
export interface FirstPartyReceipt {
  person_id: string
  session_id: string
  channel: string
  turn_id: string
  reply: string
  silent: boolean
  /**
   * 沉默的结构性原因码，只有 `silent` 为真时才有内容，成功回复时是空串。
   *
   * V10（`frozen-8e22ef99`）才加上这个键；装的是更早的 Core 时整个键都不存在，
   * 所以这里可选——**读不到就照旧说「这一轮没接上话」**，不猜原因（`undefined` 不是错误）。
   * 码只用来选文案，不上屏（`app/conversation/first_party.py:70-75` 的六个值）。
   */
  silent_reason?: string
  /**
   * 这一条带了什么、认没认出来。纯文字时后端也给这个键（`kind` 为空串）。
   * 旧 Core（V10 及以前）没有它，所以可选。
   *
   * **这个键只描述「用户发的这条」**——她回的那张表情走 `reply_attachment`，两者不许混。
   */
  attachment?: FirstPartyAttachment
  /**
   * 她这一轮回了哪张表情（V11 起）：`null`，或 `{"kind":"sticker","sticker_id":…}`。
   *
   * 那个 id 是**服务端从库里验过存在**的（模型的候选之外一律丢弃），所以它比「正文里看到
   * 一个标记」更硬：页面据此在回执上留 `data-reply-sticker` 给验收用。刷新后仍以 content
   * 里的标记为准——`reply_attachment` 只是这一次回包的即时说法。
   */
  reply_attachment?: { kind: string; sticker_id: string } | null
}

/**
 * `POST /api/v1/chat/first-party/clear` 的回包。
 *
 * 前端**不传**会话标识：服务端按当前主人自己算出这一段（`first_party.py:199-221`），
 * 回包只给条数，不给正文。
 */
export interface FirstPartyClearReceipt {
  person_id: string
  session_id: string
  cleared: boolean
  removed: number
}


export interface OverviewData {
  qq?: {
    online?: boolean
    self_id?: string | number | null
    messages_received?: number | null
    users?: number | null
    groups?: number | null
    sessions?: number | null
    last_event_at?: number | null
  }
  ai?: { enabled?: boolean; current_model?: string | null; models_ok?: number; models_total?: number; status?: string }
  world?: WorldData
  runtime?: RuntimeData
  counts?: { memories?: number | null; experiences?: number | null; goals_open?: number | null; commitments_open?: number | null }
}

// ------------------------------------------------------- 设备读数（壳侧只读）

/**
 * `host_metrics` 回包：CPU / 内存 / 磁盘 / 进程 / 连接 / 运行时长。
 *
 * 约定：取不到的字段是 `null`，不推断；页面**不得**把 `null` 画成 0。
 * `cpu.job_percent` 首个样本一定是 `null`（差分要有基线），页面写「正在采样」。
 */
export interface HostMetrics {
  source?: string
  collected_at?: string
  cpu?: { job_percent?: number | null; cores?: number | null }
  memory?: {
    job_bytes?: number | null
    shell_bytes?: number | null
    app_bytes?: number | null
    system_total_bytes?: number | null
    percent?: number | null
  }
  disk?: {
    volume?: string | null
    total_bytes?: number | null
    free_bytes?: number | null
    percent_used?: number | null
    data_bytes?: number | null
  }
  process?: {
    owned?: number | null
    core_pid?: number | null
    napcat_pid?: number | null
    shell_pid?: number | null
  }
  network?: { tcp_connections?: number | null; listening_ports?: number[] | null }
  uptime?: { shell_seconds?: number | null; core_seconds?: number | null; napcat_seconds?: number | null }
  note?: string
}

// ------------------------------------------------------- 沙盒（提案 / 技能）

/** `GET /api/v1/world/proposals` 的一行（`proposal_service.to_view`，只读）。 */
export interface WorldProposalRow {
  proposal_id: string
  source: string
  objective: string
  intent_id?: string
  initiator?: string
  target?: {
    status?: string
    player_name?: string
    server_id?: string
    uuid_suffix?: string
    reason?: string
  }
  required_capabilities?: string[]
  capability_gaps?: { capability_id?: string; gap?: string; reason?: string }[]
  feasibility?: string
  risk_summary?: Record<string, unknown>
  status: string
  reason?: string
  created_at?: number
  expires_at?: number
  updated_at?: number
  terminal?: boolean
}

/** 提案视图恒带 `execution_layer: "NONE"`——**没有**任何执行/批准入口。 */
export interface WorldProposalsView {
  enabled: boolean
  execution_layer?: string
  proposals: WorldProposalRow[]
  open?: number
  created_total?: number
  merged_total?: number
  minecraft_online?: boolean
  degraded_reason?: string
}

/** `GET /api/v1/world/skills` 的一行（`skill_service.view`，只读观测）。 */
export interface SkillRow {
  skill_id: string
  name: string
  status: string
  objective_pattern?: string
  server_id?: string
  schema_version?: number
  version?: number
  steps?: string[]
  max_risk?: string
  success_count?: number
  failure_count?: number
  ambiguous_count?: number
  last_learned_at?: number
  last_verified_at?: number
  last_used_at?: number
  reason?: string
}

export interface SkillsView {
  enabled: boolean
  degraded?: boolean
  reason?: string
  counts?: Record<string, number>
  skills: SkillRow[]
  evidence?: Record<string, unknown>[]
  stats?: Record<string, unknown>
}

// ------------------------------------------------------- 口癖 / 表情库

/** `GET /api/v1/expressions` 的一行（`media_api._expression_item`）。 */
export interface ExpressionRow {
  pattern_id: number | null
  pattern: string
  kind: string
  status: string
  group_id: string
  scope_key: string
  occurrences: number
  speakers: number
  use_count: number
  first_seen: number | null
  last_seen: number | null
}

export interface ExpressionsView {
  items: ExpressionRow[]
  stats?: Record<string, number>
}

/**
 * `GET /api/v1/stickers` 的一行（`media_api._sticker_item`）。
 *
 * `preview_url` 曾经恒为 null（没有预览路由）；2026-12-12 起后端给了真路由
 * `GET /api/v1/stickers/{id}/image`，这里就是它的同源相对路径，可以直接绑 `<img :src>`。
 * 记录在、文件却丢了的时候接口回 404，图片会 `error`——调用方要画占位，不画破图。
 */
export interface StickerRow {
  sticker_id: number | null
  file?: string | null
  file_name: string
  /**
   * 显示名（后端起的中文短名，像「小猫说你好」）。**还没上线**时这个键不存在——
   * 不存在就退回文件名，不拿假名字充数。
   */
  display_name?: string
  /**
   * 识图描述（库里 `visual_summary`）。当前列表接口还没往外给，等后端加上就有；
   * 没有这个键时详情面板不显示「描述」这一栏，也不写「暂无描述」骗人。
   */
  description?: string
  /**
   * 适合的场合：新列 `usage_scenes`，闭集 id
   * `comfort/smooth/thanks/praise/tease/coax/reply/vent`，第一个是主用途。
   *
   * **不要把 `scene_tags` 或 `intent_tags` 当成这个键**：`scene_tags` 是画面里的物理场景
   * （「室内」「街道」，自由文本），`intent_tags` 是她说话的意图闭集；三列合起来显示会把
   * 画面场景当用途，等于给人看一行假信息。空数组等于没标注，整行不出现。
   */
  usage_scenes?: string[]
  /** 后端若直接给中文标签（`安慰/缓和/…`）就优先用它，界面不猜词。 */
  usage_labels?: string[]
  preview_url: string | null
  emotion: string
  emotion_tags: string[]
  intent: string
  intent_tags: string[]
  status: string | null
  origin: string | null
  origin_user: string
  usage_count: number
  last_used_at?: number | null
  created_at?: number | null
  safety_status: string | null
  valid: boolean
}

/**
 * 原话里一个链接的读取结果（`attachment.links` 的一项，`app/media/link_reader.py:284` 产出）。
 *
 * `state`：`read` 读到了 / `refused` 不许读（读取没开、名单为空）/ `failed` 读了但失败。
 * `reason_text` 是服务端给的安全中文（`HUMAN_REASONS`）；界面**只用它**，
 * 没有就用自己的通用话，绝不拿 `reason` 码或 `url` 上屏（QA-S10-LINK-01）。
 */
export interface FirstPartyLinkInfo {
  state: 'read' | 'refused' | 'failed' | '' | string
  /** 服务端给的中文说明；缺失时界面兜底 */
  reason_text?: string
  /** 机器码，只在数据里，界面不显示 */
  reason?: string
  /** 截断后的网址，界面不显示（用户原话里本来就有） */
  url?: string
  title?: string
  chars?: number
}

/**
 * 这一条带了什么、认没认出来（`POST /chat/first-party/messages` 的 `attachment`）。
 *
 * `reason` 是只读原因码，成功时为空串；界面按它说人话，**不笼统讲「没识别」**：
 * `sticker_unknown` / `vision_unavailable` / `vision_failed` / `vision_empty` /
 * `ffmpeg_unavailable` / `frame_extract_failed` / `unsupported_type`。
 */
export interface FirstPartyAttachment {
  kind: 'sticker' | 'image' | 'video' | 'file' | '' | string
  sticker_id: string
  recognized: boolean
  reason: string
  file_name: string
  file_size: number
  /** 原话里带的链接读成了什么样；没有链接时是空数组或不给 */
  links?: FirstPartyLinkInfo[]
}

export interface StickersView {
  items: StickerRow[]
  total?: number | null
  count?: number | null
  limit?: number
  offset?: number
}

// ------------------------------------------------------- 设置（配置登记表）

/** `/api/v1/config/schema` 的一行：登记表投影，不是**值**。 */
export interface ConfigSchemaItem {
  key: string
  label: string
  description?: string
  type: string
  area: string
  level: string
  default?: unknown
  choices?: string[]
  hot_reload?: boolean
  restart_required?: boolean
  sensitive?: boolean
  hidden?: boolean
  usage_status?: string
  section?: string
  section_label?: string
}

export interface ConfigSchemaView {
  items: ConfigSchemaItem[]
  areas: string[]
  levels: string[]
  usage_status: string[]
}

/** `/api/v1/config/effective` 的一行：**当前生效值** + 来源（`default`/`overrides`/`env`）。 */
export interface ConfigEffectiveRow {
  key: string
  label: string
  area: string
  level: string
  type: string
  value?: unknown
  source?: string
  sensitive?: boolean
  hot_reload?: boolean
  restart_required?: boolean
  usage_status?: string
  hidden?: boolean
}

/** `POST /api/v1/config`（PATCH 语义 `values`）的回包。 */
export interface ConfigSaveResult {
  applied?: string[]
  saved?: string[]
  hot?: string[]
  restart?: string[]
  warnings?: { code?: string; message?: string; keys?: string[] }[]
  effective?: ConfigEffectiveRow[]
}

export interface CredentialRow {
  domain: string
  ref: string
  /** 后端已脱敏；界面**不显示**它，只用 `configured`/`source` 判断 */
  masked?: string
  configured: boolean
  source: string
}

// ------------------------------------------------------------------ 社交

export interface SocialUser {
  person_id: string
  display_name: string
  qq?: string | null
  nickname?: string | null
  interaction_count?: number
  stage?: string | null
  notes?: string | null
  tags?: string[]
  last_seen?: number | null
  relationship?: {
    relation_type?: string
    trust?: number
    familiarity?: number
    closeness?: number
    social_comfort?: number
    interaction_count?: number
    last_interaction_at?: number | null
    [key: string]: unknown
  } | null
  open_commitments?: number
  recent_experience?: string | null
  spaces?: string[]
  [key: string]: unknown
}

export interface SocialGroup {
  group_id: string
  name?: string | null
  last_seen?: number | null
  participation_enabled?: number | boolean
  [key: string]: unknown
}

export interface SocialSession {
  person_id: string
  person_name?: string
  social_space_id?: string
  started_at?: number
  last_activity_at?: number
  turns?: number
  interrupted?: boolean
  [key: string]: unknown
}

export interface SocialSpace {
  space_id: string
  kind?: string
  qq_group_id?: string | null
  name?: string
  participants?: string[]
  character_presence?: unknown
  interest?: number
  [key: string]: unknown
}

export interface RelationshipRow {
  person_id: string
  display_name: string
  relation_type: string
  trust: number
  familiarity: number
  closeness: number
  social_comfort: number
  interaction_count: number
  last_interaction_at?: number | null
}

export interface CommitmentRow {
  commitment_id: string
  person_id: string
  person_name?: string
  kind: string
  status: string
  summary?: string | null
  target_activity?: string | null
  time_hint?: string | null
  due_at?: number | null
  created_at?: number | null
  [key: string]: unknown
}

export interface SocialSessionRow {
  session_id: string
  type: 'private' | 'group' | string
  messages: number
  last_at: number
}

export interface ChatMessage {
  id: number
  role: string
  sender_display_name?: string | null
  content: string
  created_at: number
}

export interface SocialOverview {
  enabled?: boolean
  groups?: Record<string, unknown>[]
  group_count?: number
  active_threads?: { group_id?: string; topic?: string; status?: string; [key: string]: unknown }[]
  stats?: Record<string, unknown>
  [key: string]: unknown
}

export interface SocialUserDetail {
  person: SocialUser
  relationship?: SocialUser['relationship']
  commitments?: CommitmentRow[]
  experiences?: Record<string, unknown>[] | null
  memories?: Record<string, unknown>[] | null
  spaces?: string[]
}

// ------------------------------------------------------------------ 档案

export interface PersonaShape {
  name?: string
  aliases?: string[]
  age?: number | string
  gender?: string
  height?: number | string
  appearance?: string
  birthday?: string
  [key: string]: unknown
}

export interface CharacterPayload {
  persona: PersonaShape | null
  state: CharacterState | null
  source?: 'config' | 'database' | string | null
}

export interface BibleStatus {
  path: string
  relative_path: string
  exists: boolean
  bytes: number
  sha256: string
  mtime: number
  compiled_version: string
  compile_error: string
  running_version: string
  reset_on_bible_change: boolean
  backup_dir: string
  world_reset_warning: string
  version_changed_since_start?: boolean
  world_reset_required?: boolean
}

export interface BibleValidation {
  ok: boolean
  path: string
  bytes: number
  sha256: string
  compiled_version: string
  running_version: string
  error: string
  version_changed_since_start: boolean
  world_reset_required: boolean
  world_reset_warning: string
  backup_dir: string
}

export interface BibleApplyResult {
  applied: boolean
  path: string
  backup_path: string
  backup_sha256: string
  old_version: string
  new_version: string
  version_changed: boolean
  persona_name: string
  world_reset_required: boolean
  world_reset_warning: string
  note: string
}

// ------------------------------------------------------------------ 记忆

export interface MemoryRow {
  memory_id: number
  content: string
  summary: string
  layer: string
  category: string
  scope_key: string
  status: string
  importance: number
  confidence: number
  created_at: number | null
  updated_at: number | null
  provenance?: Record<string, unknown>
  score?: number
  [key: string]: unknown
}

export interface MemoryPage {
  items: MemoryRow[]
  total?: number | null
  count?: number | null
  limit?: number
  offset?: number
  next_cursor?: string | null
  mode?: string
  semantic_available?: boolean | null
  error?: string | null
}

export interface MemoryHealth {
  enabled?: boolean
  total?: number | null
  active?: number | null
  archived?: number | null
  embedded?: number | null
  embedding_coverage?: number | null
  semantic_enabled?: boolean
  [key: string]: unknown
}

export interface MemoryDetail {
  memory: MemoryRow
  relations?: Record<string, unknown>[]
  supersedes?: Record<string, unknown>[]
}

// ------------------------------------------------------------------ 模型

export interface AiStatus {
  status: 'ready' | 'degraded' | 'unavailable' | 'not_configured' | string
  enabled: boolean
  configured: boolean
  checks?: {
    has_provider?: boolean
    has_credential?: boolean
    has_model?: boolean
    chat_bound?: boolean
  }
  providers?: { total?: number; with_key?: number; missing_key?: string[] }
  models?: { total?: number; enabled?: number; disabled?: number; usable?: number; cooldown?: number }
  chat_model?: string
  fallback_chain?: string[]
  errors?: { rate_limited?: number; server_errors?: number }
  cooldown_models?: { name: string; cooldown_until: number; remaining_seconds: number }[]
}

export interface AiModel {
  name: string
  provider: string
  model: string
  enabled: boolean
  order: number
  roles?: string[]
  live?: boolean
  in_cooldown?: boolean
  cooldown_remaining_seconds?: number
  failure_count?: number
  last_error?: string | null
  usage?: {
    calls?: number
    failures?: number
    prompt_tokens?: number
    completion_tokens?: number
    avg_latency_ms?: number
    max_latency_ms?: number
  }
}

export interface AiRole {
  role: string
  key?: string
  model: string
  source?: string
  restart_required?: boolean
}

export interface AiUsageRow {
  key: string
  calls: number
  failures: number
  rate_limited?: number
  server_errors?: number
  tokens: number
  avg_latency_ms?: number
  max_latency_ms?: number
}

export interface AiProvider {
  name: string
  type: string
  base_url: string
  api_key_env: string
  has_key: boolean
  models?: string[]
  restart_required?: boolean
}

export interface ToolRow {
  name: string
  enabled?: boolean
  description?: string
  category?: string
  /** 提供该工具的插件 id；非插件内置工具是字面量 "system"（V35-08 片 1） */
  plugin?: string
  /** 该工具所属能力是否被冻结（由后端 `frozen_reason()` 单一口径给） */
  frozen?: boolean
  frozen_reason?: string | null
  [key: string]: unknown
}

/** `GET /api/v1/plugins` 的一行（五正交维度 + 展示字段，V35-08 片 1 §lifecycle._row）。 */
export interface PluginRow {
  id: string
  name: string
  version: string
  api_version: string
  capabilities: string[]
  author?: string | null
  description?: string | null
  installed: boolean
  enabled: boolean
  loaded: boolean
  frozen: boolean
  frozen_reason: string | null
  bundled: boolean
  /** 能否卸载（等价 bundled === false，但语义归后端；V35-08 片 1b） */
  uninstallable?: boolean
  dir?: string | null
  /** 用户数据位置（相对安装根）；目录此刻可能还不存在 → 只说"位置" */
  data_dir?: string | null
  /** 可回退的旧版本；null = 没有备份，undefined = 旧核没有这个字段 */
  backup_version?: string | null
  /** 进程内真正在跑的那份代码的版本；没有实例时必须是 null（不变式 1） */
  loaded_version?: string | null
  /** fresh / stale / never_loaded（后端枚举，界面只读不推） */
  code_state?: string
  /** 落盘代码 ≠ 进程内代码（代码身份指纹判定，不是版本比较） */
  pending_restart?: boolean
  /** 磁盘版本 vs 本进程 import 进来那份代码的版本；null = 没有可比对象（D30） */
  version_changed?: boolean | null
  loaded_at?: number | null
  tool_count: number
  tool_count_enabled: number
  dependencies?: { id: string; version: string; satisfied: boolean }[]
  failure_count?: number
  /** `{code, message}`；message 是原始异常文本，界面**只渲染 code** */
  error?: { code?: string; message?: string } | null
}

/** `POST /plugins/preview` 的回包（installer.preview） */
export interface PluginPreview {
  action: 'installed' | 'updated'
  id: string
  name: string
  version: string
  api_version: string
  capabilities: string[]
  dependencies: { id: string; version: string; satisfied: boolean }[]
  /** 命中保留命名空间 / 随包不可变：为真时**不许**进确认框 */
  blocked?: { code?: string; message?: string } | null
  source_sha256: string
  dir?: string | null
  installed_version?: string | null
}

/** `POST /plugins/import` 的回包（installer._commit_install / _commit_update） */
export interface PluginImportResult {
  action: 'installed' | 'updated'
  id: string
  name?: string
  version?: string
  from_version?: string
  to_version?: string
  dir?: string
  enabled?: boolean
  loaded?: boolean
  uninstallable?: boolean
  source_sha256?: string
}

/** `POST /plugins/{id}/rollback` 与 `/uninstall` 的回包 */
export interface PluginMutationResult {
  id?: string
  action?: string
  version?: string
  from_version?: string
  to_version?: string
  moved_by?: string
  data_dir_kept?: boolean
  enabled?: boolean
  loaded?: boolean
}

export interface PluginListPayload {
  items: PluginRow[]
  stats?: Record<string, number>
}


export interface ToolListPayload {
  items: ToolRow[]
  policy?: Record<string, unknown>
  stats?: Record<string, unknown>
}

export interface TestResult {
  ok: boolean
  routed_alias?: string | null
  probe_verdict?: 'target' | 'fallback' | 'truncated' | 'fallback_truncated' | 'failed' | 'unverified'
  model: string
  requested_model?: string
  provider_model?: string
  provider?: string
  latency_ms: number
  http_status?: number | null
  error_type?: string
  message?: string
  response?: string
}

// ------------------------------------------------------------------ 日志

export interface LogLine {
  ts?: number | null
  time?: string
  level?: string
  logger?: string
  channel?: string | null
  message: string
}

export interface LogTail {
  items: LogLine[]
  file?: string
  truncated?: boolean
  parsed?: number
  total?: number
}

/**
 * NapCat 自己的运行日志（壳的只读命令 `napcat_log_tail` 回包）。
 *
 * 与上面的 `LogTail` 分开：那一份是 Core 写的日志、走 `/logs/tail`；
 * NapCat 是壳拉起的独立进程，日志在它自己的运行目录里，只有壳能读。
 * 字段一律按「可能缺」处理——壳没给就画空，不补造。
 */
export interface NapcatLogLine {
  ts?: string
  level?: string
  /** 壳优先给 `text`；也给 `message` 的壳同样认。 */
  text?: string
  message?: string
}

export interface NapcatLogTail {
  available?: boolean
  /** 读不到的原因码：`napcat_not_running` / `no_log_file` / `log_dir_unavailable`。 */
  reason?: string | null
  path?: string | null
  run_id?: string | null
  truncated?: boolean
  items?: NapcatLogLine[]
}

export interface LogChannel {
  key: string
  icon: string
  label: string
  accent: string
}

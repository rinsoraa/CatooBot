/**
 * NapCat 面板的状态适配层。
 *
 * 状态**只由壳驱动**，前端不猜：
 *   1. 壳注入的 `window.__CATOO_NAPCAT__`（可经 `catoo:napcat` 事件更新）——完整状态；
 *   2. Tauri IPC `napcat_probe`——有界连通性探测，只回布尔；
 *   3. 两者都没有 → unknown（浏览器里如实说明看不到）。
 *
 * 前端自己调用 NapCat 的时机只有一个：用户点「接入面板」之后按壳给的 loopback 地址挂 iframe。
 * 在此之前不建立任何连接，也不读 NapCat 的配置、不发登录请求。
 */

export type NapcatStatus = 'absent' | 'running' | 'connected' | 'blocked' | 'unknown'

export interface NapcatState {
  status: 'absent' | 'running' | 'connected'
  /** 面板地址（壳给的；未接入时仅作说明） */
  url: string
  /** 壳是否允许本页用 iframe 直接嵌；false 表示面板由壳的受限 webview 渲染 */
  embed: boolean
  detail: string
  /** 「点接入后多久算打不开」，默认 15s；壳可下调（1–60s 之间夹紧） */
  timeoutMs: number
}

const DEFAULT_TIMEOUT_MS = 15000

function clampTimeout(value: unknown): number {
  const ms = Number(value)
  if (!Number.isFinite(ms)) return DEFAULT_TIMEOUT_MS
  return Math.min(60000, Math.max(1000, Math.round(ms)))
}

/**
 * NapCat 自带 WebUI 的**出厂默认**地址：只在「壳没给 url」时当说明文字用。
 * 真实地址以壳从 `config/webui.json` 读到的 host/port 为准，界面不假设 6099 正在被监听。
 */
export const NAPCAT_DEFAULT_URL = 'http://127.0.0.1:6099'

const LOOPBACK = /^https?:\/\/127\.0\.0\.1(:\d+)?(\/|$)/i

export function isLoopbackUrl(url: string): boolean {
  return LOOPBACK.test(url)
}

function normalize(raw: unknown): NapcatState | null {
  if (!raw || typeof raw !== 'object') return null
  const value = raw as Record<string, unknown>
  const status = String(value.status ?? '')
  if (status !== 'absent' && status !== 'running' && status !== 'connected') return null
  const url = typeof value.url === 'string' && value.url ? value.url : NAPCAT_DEFAULT_URL
  return {
    status,
    url,
    embed: value.embed === true,
    detail: typeof value.detail === 'string' ? value.detail : '',
    timeoutMs: clampTimeout(value.timeout_ms),
  }
}

interface TauriBridge {
  invoke?: (command: string, args?: unknown) => Promise<unknown>
  core?: { invoke?: (command: string, args?: unknown) => Promise<unknown> }
}

function bridges(): TauriBridge[] {
  const host = window as unknown as { __TAURI__?: TauriBridge; __TAURI_INTERNALS__?: TauriBridge }
  return [host.__TAURI__, host.__TAURI_INTERNALS__].filter(Boolean) as TauriBridge[]
}

async function invoke<T>(command: string): Promise<T | undefined> {
  for (const bridge of bridges()) {
    const fn = bridge?.core?.invoke ?? bridge?.invoke
    if (typeof fn !== 'function') continue
    try {
      return (await fn(command)) as T
    } catch {
      // 命令不存在或壳没实现：继续用下一个来源，不把错误抛给用户
    }
  }
  return undefined
}

/** 壳注入的完整状态（优先）。 */
export function injectedNapcatState(): NapcatState | null {
  const host = window as unknown as { __CATOO_NAPCAT__?: unknown }
  return normalize(host.__CATOO_NAPCAT__)
}

/**
 * 有界探测：壳只做 TCP 连通性判断并返回 true/false。
 * 返回 null 表示「没有探测通道」（浏览器打开），调用方按 unknown 显示。
 */
export async function probeNapcat(): Promise<boolean | null> {
  const result = await invoke<unknown>('napcat_probe')
  if (typeof result === 'boolean') return result
  if (result && typeof result === 'object') {
    const value = (result as Record<string, unknown>).reachable
    if (typeof value === 'boolean') return value
  }
  return null
}

/** 请求壳把面板接入本窗口（壳用第二个受限 webview 覆盖挂载位）。 */
export function requestNapcatEmbed(url: string): void {
  window.dispatchEvent(new CustomEvent('catoo:napcat-connect', { detail: { url } }))
}

/**
 * 请壳**跳到 NapCat 的 WebUI**（2026-11-26 维护者改版：不再弹壳自己的二维码窗口）。
 *
 * 面板地址与令牌都留在壳里：前端不拼 URL、不读 `webui.json`、**不接 `url` 字段**。
 * 壳的回包里有 `url`（里面带令牌），这里**故意丢掉不存**——页面一旦留下这个串，
 * 复制、报错、埋点都可能把它带出去；需要地址的人点壳的「用浏览器打开」即可。
 *
 * 回包：`{ opened, reason, url, port }`；没在跑时 `opened=false` + `reason="napcat_not_running"`。
 */
export interface NapcatPanelReply {
  ok: boolean
  error: string
  /** 浏览器/提示是否真的打开了；旧壳没这字段 → null（不知道，别替它说） */
  opened: boolean | null
  /** 没打开的原因码（`napcat_not_running` 等），给界面分文案 */
  reason: string
}

export async function openNapcatPanel(): Promise<NapcatPanelReply> {
  const reply = await call<Record<string, unknown>>('open_napcat_panel')
  if (!reply.ok) return { ok: false, error: reply.error, opened: null, reason: '' }
  const raw = reply.value
  if (raw && typeof raw === 'object' && raw.ok === false) {
    const message = typeof raw.error === 'string' ? raw.error : ''
    return { ok: false, error: message || '桌面软件拒绝了这次「打开面板」的请求', opened: null, reason: '' }
  }
  const flags = raw && typeof raw === 'object' ? raw : {}
  // 新壳 `opened`、旧壳 `shown`；两个都没有就不表态。
  const opened =
    typeof flags.opened === 'boolean'
      ? flags.opened
      : typeof flags.shown === 'boolean'
        ? flags.shown
        : null
  return { ok: true, error: '', opened, reason: str(flags.reason) ?? '' }
}

/**
 * 请壳把 NapCat 的**服务面板**带出来。
 *
 * 壳侧契约（桌面宿主 2026-11-24 定稿）：启动 NapCat 成功后壳会自己弹一次面板；
 * 用户想「再看一次」就调这条。二维码只在壳里，页面拿不到图，所以这里只负责叫壳。
 * 命令缺失或被拒 → 返回可读原因，界面原样显示，绝不自己画一个假面板。
 */
export async function openServicePanel(): Promise<{ ok: boolean; error: string }> {
  const reply = await call<Record<string, unknown>>('open_service_panel')
  if (!reply.ok) return { ok: false, error: reply.error }
  const raw = reply.value
  if (raw && typeof raw === 'object' && raw.ok === false) {
    const message = typeof raw.error === 'string' ? raw.error : ''
    return { ok: false, error: message || '桌面软件拒绝了这次「打开面板」的请求' }
  }
  return { ok: true, error: '' }
}

/* ------------------------------------------------------------------ 清除登录凭证 */

/**
 * 清掉本机记住的登录凭证（换 Bot 账号 / 想重新扫码时用）。
 *
 * 壳侧 `napcat_clear_login`（无参）→ `{ cleared, reason, removed[] }`：
 * - NapCat 正在跑时**壳直接拒绝**（`reason=napcat_running`）：跑着删既不会把人踢下线、
 *   也可能删不掉被占用的文件，正确顺序是「先停 NapCat → 清凭证 → 再启动」；
 * - 没在跑时同时删两份（`embedded-login-v2.dpapi` 与 `native-v1.dpapi`）——
 *   **只删一份会被另一份回填**，所以壳侧是一次删两份、删完回读确认。
 *
 * 页面只负责确认与回显：`removed[]` 里的文件名属内部细节，正文不铺，
 * 收进折叠区；可见区只说「清掉了几份」和后果（下次启动要重新扫码）。
 */
export interface NapcatClearReply {
  ok: boolean
  error: string
  /** 壳是否真的清干净了；拿不到判定时 null（不替它说清好了） */
  cleared: boolean | null
  /** 被拒的原因码，最常见是 `napcat_running` */
  reason: string
  /** 实际删掉的文件名（内部明细，只进折叠区） */
  removed: string[]
}

export async function clearNapcatLogin(): Promise<NapcatClearReply> {
  const reply = await call<Record<string, unknown>>('napcat_clear_login')
  if (!reply.ok) return { ok: false, error: reply.error, cleared: null, reason: '', removed: [] }
  const raw = reply.value
  if (raw && typeof raw === 'object' && raw.ok === false) {
    const message = typeof raw.error === 'string' ? raw.error : ''
    return { ok: false, error: message || '桌面软件拒绝了这次「清除登录凭证」的请求', cleared: null, reason: '', removed: [] }
  }
  const flags = raw && typeof raw === 'object' ? raw : {}
  const list = Array.isArray(flags.removed)
    ? (flags.removed as unknown[]).filter((item): item is string => typeof item === 'string')
    : []
  return {
    ok: true,
    error: '',
    cleared: typeof flags.cleared === 'boolean' ? flags.cleared : null,
    reason: str(flags.reason) ?? '',
    removed: list,
  }
}

/** 壳推送状态更新（detail 与 `__CATOO_NAPCAT__` 同形）。 */
export function onNapcatPush(handler: (state: NapcatState) => void): () => void {
  const listener = (event: Event) => {
    const next = normalize((event as CustomEvent).detail)
    if (next) handler(next)
  }
  window.addEventListener('catoo:napcat', listener)
  return () => window.removeEventListener('catoo:napcat', listener)
}

export function napcatStatusLabel(status: NapcatStatus): string {
  switch (status) {
    case 'absent':
      return '未检测到 NapCat'
    case 'running':
      return '已运行，等待接入'
    case 'connected':
      return '已连接'
    case 'blocked':
      return '已运行，但面板打不开'
    default:
      return '状态未知'
  }
}

/* ------------------------------------------------------------------ 扫码登录 */

/** 壳只读 `<napcat 目录>\cache\qrcode.png`：单张上限 100KB，文件不在就 present:false。 */
export interface NapcatQrcode {
  present: boolean
  /** data:image/png;base64,…（present 为 false 时为空串） */
  src: string
  mtimeMs: number
  size: number
  /**
   * 登录阶段（新壳给，旧壳没有 → 空串）。**页面必须按它分文案**：
   * `not_running` / `unconfigured` / `external` / `starting` / `waiting_qr` /
   * `awaiting_confirmation` / `logged_in` / `qr_expired` / `login_failed`。
   * 只有 `waiting_qr` 会带图；其余 `present` 都是 false，**不是「还没生成」这一种情况**。
   */
  state: string
}

/**
 * 登录态有四种，**必须分开说**（维护者 2026-11-12 真机 bug）：
 *   online  —— 当前确实在线（壳能证明：OneBot 连着 / 本进程树的 6099 在听且登录文件是本次启动后写的）；
 *   last    —— **上次登录过**：只是 `config\napcat_<id>.json` 躺在那儿，不代表现在还在；
 *   out     —— 从没登录过 / 明确未登录；
 *   unknown —— 壳没给判定（旧包、浏览器）。
 *
 * 旧壳只回 `logged_in`，它其实只等于「那个配置文件存在」→ 一律按 `last` 处理，
 * 绝不当成 `online`（之前就是这么把「上次登录过」显示成「账号在线」的）。
 */
export type NapcatLoginMode = 'online' | 'last' | 'out' | 'unknown'

export interface NapcatLogin {
  mode: NapcatLoginMode
  /** 当前在线账号（只有 online 时有意义） */
  selfId: string | null
  /** 上次登录过的账号（last 时有意义） */
  lastSelfId: string | null
  /** 上次登录时间（epoch ms，0 表示壳没给） */
  lastLoginAtMs: number
  /** 判定依据：`onebot`（Core 侧连接）/ `config_file`（只看文件）/ 空 */
  basis: string
  /** 壳给的一句补充说明，可空 */
  detail: string
}

export interface NapcatCall<T> {
  ok: boolean
  value: T | null
  /** 壳没这条命令（旧包/浏览器）时的可读原因 */
  error: string
}

const QR_MAX_BYTES = 100 * 1024

async function call<T>(command: string): Promise<NapcatCall<T>> {
  let lastError = ''
  for (const bridge of bridges()) {
    const fn = bridge?.core?.invoke ?? bridge?.invoke
    if (typeof fn !== 'function') continue
    try {
      const value = (await fn(command)) as T
      return { ok: true, value, error: '' }
    } catch (error) {
      lastError = error instanceof Error ? error.message : String(error)
    }
  }
  return {
    ok: false,
    value: null,
    error: lastError || '桌面软件没有提供这个功能（浏览器里看不到）',
  }
}

function str(value: unknown): string | null {
  return typeof value === 'string' && value ? value : null
}

function num(value: unknown): number {
  const n = Number(value)
  return Number.isFinite(n) && n > 0 ? n : 0
}

/** 契约是 snake_case（Chief 2026-11-11 给的字段名）；camelCase 也认，避免一个名字就对不上。 */
function field(raw: Record<string, unknown>, snake: string): unknown {
  if (snake in raw) return raw[snake]
  const camel = snake.replace(/_([a-z])/g, (_, ch: string) => ch.toUpperCase())
  return camel in raw ? raw[camel] : undefined
}

/** 读一次登录二维码。命令缺失/回包不合契约 → ok:false + 人话原因，绝不编图。 */
export async function fetchQrcode(): Promise<NapcatCall<NapcatQrcode>> {
  const reply = await call<Record<string, unknown>>('napcat_qrcode')
  if (!reply.ok) return { ok: false, value: null, error: reply.error }
  const raw = reply.value
  if (!raw || typeof raw !== 'object') {
    return { ok: false, value: null, error: '没拿到二维码状态' }
  }
  const present = field(raw, 'present') === true
  const base64 = str(field(raw, 'png_base64')) ?? ''
  const size = num(field(raw, 'size'))
  const state = str(field(raw, 'state')) ?? ''
  if (!present || !base64) {
    return { ok: true, value: { present: false, src: '', mtimeMs: num(field(raw, 'mtime_ms')), size, state }, error: '' }
  }
  if (size > QR_MAX_BYTES || base64.length > QR_MAX_BYTES * 1.4) {
    return { ok: false, value: null, error: '二维码图片太大了（超过 100KB），软件没有读它' }
  }
  return {
    ok: true,
    value: { present: true, src: `data:image/png;base64,${base64}`, mtimeMs: num(field(raw, 'mtime_ms')), size, state },
    error: '',
  }
}

function pickLoginMode(raw: Record<string, unknown>): NapcatLoginMode {
  const declared = str(field(raw, 'state')) ?? str(field(raw, 'login_state'))
  if (declared === 'online' || declared === 'last_login' || declared === 'last') return declared === 'online' ? 'online' : 'last'
  if (declared === 'logged_out' || declared === 'out' || declared === 'offline') return 'out'
  if (declared === 'unknown') return 'unknown'
  // 旧壳：logged_in 只等于「配置文件存在」→ 只能说「上次登录过」
  const legacy = field(raw, 'logged_in')
  if (typeof legacy === 'boolean') return legacy ? 'last' : 'out'
  return 'unknown'
}

/**
 * 读一次登录状态。
 *
 * 契约（新壳）：`{ state: "online"|"last_login"|"logged_out"|"unknown", self_id, last_self_id,
 * last_login_at_ms, basis: "onebot"|"config_file", detail }`；字段名 camelCase 也认。
 * 旧壳只有 `{ logged_in, self_id }` → 按 `last` 显示，不冒充在线。
 */
export async function fetchLoginState(): Promise<NapcatCall<NapcatLogin>> {
  const reply = await call<Record<string, unknown>>('napcat_login_state')
  if (!reply.ok) return { ok: false, value: null, error: reply.error }
  const raw = reply.value
  if (!raw || typeof raw !== 'object') {
    return { ok: false, value: null, error: '没拿到登录状态' }
  }
  const mode = pickLoginMode(raw)
  const selfId = str(field(raw, 'self_id'))
  const lastSelfId = str(field(raw, 'last_self_id')) ?? (mode === 'last' ? selfId : null)
  return {
    ok: true,
    value: {
      mode,
      selfId: mode === 'online' ? selfId : null,
      lastSelfId,
      lastLoginAtMs: num(field(raw, 'last_login_at_ms')),
      basis: str(field(raw, 'basis')) ?? '',
      detail: str(field(raw, 'detail')) ?? '',
    },
    error: '',
  }
}

/** 上次登录时间的人话：「今天 02:41」/「11-11 23:20」；没有就空串。 */
export function loginAtLabel(ms: number): string {
  if (!ms) return ''
  const at = new Date(ms)
  if (Number.isNaN(at.getTime())) return ''
  const pad = (n: number) => String(n).padStart(2, '0')
  const time = `${pad(at.getHours())}:${pad(at.getMinutes())}`
  const now = new Date()
  const sameDay = at.getFullYear() === now.getFullYear() && at.getMonth() === now.getMonth() && at.getDate() === now.getDate()
  return sameDay ? time : `${pad(at.getMonth() + 1)}-${pad(at.getDate())} ${time}`
}


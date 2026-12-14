/**
 * 可选组件（按需下载）的页面侧适配层。
 *
 * 只调壳的两条命令：`component.status` / `component.install`（Chief 2026-12-12 定的分工）。
 * 组件本体、官方来源与 SHA-256、校验与解包全在壳侧，页面**不下载、不校验、不写盘**。
 *
 * 三条纪律：
 *   1. 有没有这功能只看壳的**能力声明**（`shell/caps.ts`）——WebView2 壳里桥恒在，
 *      壳没实现这两条命令时按「这版还不能装」处理，不先画按钮再报 `command_not_implemented`。
 *   2. 状态只认 `installed` / `missing` / `broken` 三个值，其余一律当「没装」；
 *      认不出就不猜成已装。
 *   3. 大小优先用壳回的真数字，壳没给才用固定文案（约 39 MB 下载 / 约 106 MB 磁盘）。
 *
 * 壳的实际回包（桌面宿主 2026-12-12 实测，与早先假设不同，按它对齐）：
 *   - `component.status` 解析出来是 `{ root_ready, items:[{id,label,state,version,
 *     download_bytes,disk_bytes,broken_reason,busy,progress}]}`——**没有外层 `ok`**，
 *     `ok` 在壳信封里，桥已经剥了，这里拿到的就是 `value`；
 *   - `component.install` **失败是 reject**（`reject(new Error("component.exists"))`），
 *     不是 resolve 成 `{ok:false,code}`——码在 `error.message` 里，只在内部用来挑文案，
 *     **不显示给用户**（Chief 2026-12-12）。
 */

import { hasWebView2Host, shellCaps, shellSupports } from './shell/caps'
import { invokeShell } from './shell/command'

export const COMPONENT_STATUS = 'component.status'
export const COMPONENT_INSTALL = 'component.install'

/** 壳侧组件 id（`imageio_ffmpeg` 就是给视频抽帧用的那个）。 */
export const VIDEO_FRAMES = 'imageio_ffmpeg'

/** 壳没给大小时的固定说法：这是实测过的下载与占用，不是估的。 */
export const FALLBACK_DOWNLOAD_TEXT = '约 39 MB'
export const FALLBACK_DISK_TEXT = '约 106 MB'

export type ComponentState = 'installed' | 'missing' | 'broken'

export interface OptionalComponent {
  id: string
  /** 给人看的名字；壳没给我就用本地那张小表，再没有就用 id */
  label: string
  state: ComponentState
  restoreBlocked: boolean
  version: string
  /** 下载包大小（字节）；壳没给就是 null */
  downloadBytes: number | null
  /** 装完占多大（字节）；壳没给就是 null */
  diskBytes: number | null
  /** 壳正在装它（可能是上一窗口发起的那一次） */
  busy: boolean
  /** 装到几成了（0~100）；壳没给进度就是 null */
  progressPercent: number | null
}

/** 本地名字表：壳只回 id 时页面也不至于把 `imageio_ffmpeg` 摆给普通用户。 */
const LABELS: Record<string, string> = {
  [VIDEO_FRAMES]: '视频抽帧',
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' ? (value as Record<string, unknown>) : null
}

function num(value: unknown): number | null {
  if (typeof value === 'number' && Number.isFinite(value) && value >= 0) return value
  if (typeof value === 'string' && value.trim()) {
    const parsed = Number(value)
    if (Number.isFinite(parsed) && parsed >= 0) return parsed
  }
  return null
}

function str(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

/**
 * 认一条组件行的状态。`state` 优先；没有就退回 `installed` / `valid` 两个布尔。
 * 三个值以外的一律 `missing`——宁可说「没装」，也不把不认识的状态画成已装。
 */
function readState(value: Record<string, unknown>): ComponentState {
  const raw = str(value.state).toLowerCase()
  if (raw === 'installed' || raw === 'ok' || raw === 'ready') return 'installed'
  if (raw === 'broken' || raw === 'invalid' || raw === 'corrupt' || raw === 'damaged') return 'broken'
  if (raw === 'missing' || raw === 'absent' || raw === 'not_installed') return 'missing'
  const installed = value.installed === true || value.present === true
  if (!installed) return 'missing'
  return value.valid === false ? 'broken' : 'installed'
}

function readItem(raw: unknown): OptionalComponent | null {
  const value = asRecord(raw)
  if (!value) return null
  const id = str(value.id) || str(value.name) || str(value.component)
  if (!id) return null
  return {
    id,
    label: str(value.label) || str(value.title) || LABELS[id] || id,
    state: readState(value),
    restoreBlocked: value.broken_reason === 'component.restore_failed',
    version: str(value.version),
    downloadBytes: num(value.download_bytes) ?? num(value.downloadBytes),
    diskBytes: num(value.disk_bytes) ?? num(value.diskBytes),
    busy: value.busy === true,
    progressPercent: readProgress(value.progress),
  }
}

/** 壳的进度是 `{downloaded_bytes, total_bytes}`；没在装就是 null。 */
function readProgress(raw: unknown): number | null {
  const value = asRecord(raw)
  if (!value) return null
  const done = num(value.downloaded_bytes) ?? num(value.downloadedBytes)
  const total = num(value.total_bytes) ?? num(value.totalBytes)
  if (done === null || total === null || total <= 0) return null
  return Math.max(0, Math.min(100, Math.round((done / total) * 100)))
}

/** 从回包里抽组件列表：认 `items` / `components` / 顶层数组三种形状。 */
function readItems(reply: unknown): OptionalComponent[] {
  let candidates: unknown[] = []
  if (Array.isArray(reply)) {
    candidates = reply
  } else {
    const value = asRecord(reply)
    if (value) {
      for (const key of ['items', 'components', 'list']) {
        const got = value[key]
        if (Array.isArray(got)) {
          candidates = got
          break
        }
      }
    }
  }
  const rows = candidates.map(readItem).filter((item): item is OptionalComponent => item !== null)
  // 壳给了好几条也照实列；但同一个 id 只留第一条，免得重复画。
  const seen = new Set<string>()
  return rows.filter((row) => (seen.has(row.id) ? false : (seen.add(row.id), true)))
}

/**
 * 页面能不能读状态 / 能不能装。分三档，因为「壳只声明了读、没声明装」是真实存在的中间态：
 *   - `full`：两条命令都声明了 → 显示状态 + 安装按钮；
 *   - `status`：只声明读 → 照实显示状态，但不画安装按钮；
 *   - `none`：一条都没声明（浏览器里也是这一档）→ 整块只说「还不能装」。
 */
export type ComponentSupport = 'full' | 'status' | 'none'

export function componentSupport(): ComponentSupport {
  const canRead = shellSupports(COMPONENT_STATUS)
  const canInstall = shellSupports(COMPONENT_INSTALL)
  if (canRead && canInstall) return 'full'
  if (canRead) return 'status'
  return 'none'
}

/**
 * 能力声明读完了没有：`shell/caps.ts` 是异步读的，声明还没到就下结论会闪一句
 * 「还不能装」。WebView2 壳里等声明；浏览器（没有 WebView2 宿主）立刻算「没有」。
 */
export function componentCapsReady(): boolean {
  return shellCaps() !== null || !hasWebView2Host()
}

export class ComponentCommandError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'ComponentCommandError'
  }
}

export interface ComponentStatus {
  /** 装组件的位置在不在（壳回 `root_ready`）。不在就装不了，页面照实说。 */
  rootReady: boolean
  items: OptionalComponent[]
}

/**
 * 读组件状态。壳回包是 `{ root_ready, items:[…] }`——**没有外层 `ok`**，`ok` 在壳信封里，
 * 桥已经剥掉了，这里拿到的是 `value`。命令不存在或壳拒绝 → 抛 `ComponentCommandError`。
 */
export async function readComponents(): Promise<ComponentStatus> {
  let reply: unknown
  try {
    reply = await invokeShell(COMPONENT_STATUS)
  } catch {
    throw new ComponentCommandError('桌面软件没给出组件状态。')
  }
  const value = asRecord(reply)
  return {
    // 没给这个字段就当「在」：不能因为少一个键就把整个入口判死。
    rootReady: value ? value.root_ready !== false : true,
    items: readItems(reply),
  }
}

export interface InstallOutcome {
  ok: boolean
  /** 失败码（成功为 null）；只在内部与机器核对用，**不上屏**（Chief 2026-12-12） */
  code: string | null
  version: string
  installedBytes: number | null
}

/**
 * 装组件。
 *
 * 壳的失败是**桥 reject**（`data.ok=false` 时 shim 直接 `reject(new Error(data.error))`），
 * 所以失败码在 `error.message` 里，不是 resolve 出来的 `{ok:false, code}`。
 * 这里统一收成结果对象，页面只要一句话与一个状态。
 */
export async function installComponent(id: string): Promise<InstallOutcome> {
  let reply: unknown
  try {
    // `id` / `component_id` 两个键都带上：壳按哪个读都拿得到同一个组件名。
    reply = await invokeShell(COMPONENT_INSTALL, { id, component_id: id })
  } catch (cause) {
    return { ok: false, code: codeOf(cause) ?? 'component.failed', version: '', installedBytes: null }
  }
  const value = asRecord(reply)
  if (!value) return { ok: true, code: null, version: '', installedBytes: null }
  return {
    ok: value.ok === false ? false : true,
    code: value.ok === false ? codeOf(reply) : null,
    version: str(value.version),
    installedBytes: num(value.installed_bytes) ?? num(value.installedBytes),
  }
}

/**
 * 从 reject 里取壳的失败码。
 *
 * 壳抛的是 `new Error("component.exists")`，码藏在 `message` 里（也兼容放在 `code` 上）；
 * 取不到就返回 null——页面只会说一句「没装成」，不会把壳的自由文本或异常原文贴到脸上。
 */
function codeOf(cause: unknown): string | null {
  const value = asRecord(cause)
  const raw = (value ? str(value.code) : '') || (cause instanceof Error ? cause.message : '')
  const match = /component\.[a-z_]+/i.exec(raw)
  return match ? match[0].toLowerCase() : null
}

/**
 * 装失败 / 装不上时的说法。只认已知的壳错误码，**可见文本里不出现码本身**（Chief 2026-12-12）；
 * 不认识的码统一说「原因没记下来，到后台日志看」，码留在 `data-component-error` 上给自动化核对。
 */
const INSTALL_COPY: Record<string, { text: string; tone: 'info' | 'error' }> = {
  'component.exists': { text: '已经装好了，没有重复安装。', tone: 'info' },
  'component.busy': { text: '另一个组件正在装，等它结束再试。', tone: 'error' },
  'component.unknown_id': { text: '认不出要装的是哪个组件，什么都没装。', tone: 'error' },
  'component.target_missing': { text: '找不到能装的位置，什么都没装。', tone: 'error' },
  'component.download_failed': { text: '没下下来（网络或来源出的问题），什么都没装。', tone: 'error' },
  'component.sha_mismatch': { text: '下到的包校验没过，没有安装。可以再试一次。', tone: 'error' },
  'component.restore_failed': { text: '组件没能恢复到原状，备份已保留。请查看「后台日志」，不要反复重装。', tone: 'error' },
  'component.write_failed': { text: '写文件失败，组件没装成（详见「后台日志」）。', tone: 'error' },
}

export interface InstallFailure {
  text: string
  tone: 'info' | 'error'
  /** 机器核对用的码，不显示给用户 */
  code: string | null
}

export function describeInstallFailure(code: string | null): InstallFailure {
  const known = code ? INSTALL_COPY[code] : undefined
  if (known) return { ...known, code }
  return {
    text: '没装成，原因没记下来（到「后台日志」看看）。',
    tone: 'error',
    code,
  }
}


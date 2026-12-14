/**
 * NapCat 运行日志（S8 改版）：后台日志页的「NapCat 日志」卡。
 *
 * 数据来自**壳自己**的只读命令 `napcat_log_tail`——不是 Core 的 `/logs/tail`。
 * NapCat 是壳拉起的独立进程，日志写在它自己的运行目录（`.desktop-state\<hash>\napcat-runs\…\logs`）
 * 与安装根 `logs` 里；页面在 WebView2 里没有文件系统，只有壳能读。
 *
 * 三条硬口径：
 *   1. 壳没声明这条命令就不画假卡：`canRead()` 为 false 时页面只说「这一版还不提供」；
 *   2. 读不到就是读不到：`reason` 原样分给人话（没启动 / 还没写出文件 / 目录取不到），**不补造空日志**；
 *   3. 只显示行文本与等级。番号、会话号、私聊正文一律不上屏：这里再做一层号码遮蔽，
 *      即使壳那边漏了，页面也不把它印出来（红线在两侧各拦一次）。
 */

import { ref } from 'vue'
import { invokeShell, hasShell } from '../shell/command'
import { shellSupports } from '../shell/caps'
import type { NapcatLogLine, NapcatLogTail } from '../types'

/** 一次要多少行：够看最近一段，又不至于把卡片撑满。 */
const TAIL_LINES = 300
export const POLL_INTERVAL_MS = 5000
/** 单行超过这个长度就截断：日志里偶尔会有整段 JSON，不往界面里倒。 */
const MAX_LINE_CHARS = 400

export interface NapcatLogRow {
  id: number
  ts: string
  level: string
  text: string
}

const rows = ref<NapcatLogRow[]>([])
const loading = ref(false)
const error = ref<string | null>(null)
/** 壳明确回「读不到」时的原因码（不是异常，是一种正常状态）。 */
const reason = ref<string | null>(null)
const logPath = ref<string | null>(null)
const truncated = ref(false)
const readAt = ref<number>(0)

let timer: number | undefined
let nextId = 0

/** 页面在桌面软件里（有桥）才谈得上读 NapCat 日志。 */
export function inDesktopShell(): boolean {
  return hasShell()
}

/** 壳有没有声明这条命令（没声明就不显示「刷新」，只说明这一版不提供）。 */
export function canReadNapcatLog(): boolean {
  return shellSupports('napcat_log_tail')
}

/**
 * 号码遮蔽：5 位以上连续数字一律隐去。
 *
 * 端口是 4 位、IP 每段 ≤3 位、时间日期都带分隔符，所以这条规则不会误伤
 * 6099、127.0.0.1、21:39:18、2026-11-25 这些有用的东西；而 QQ 号、群号、
 * 消息 ID 这类 5 位以上的数字串会被换成一句人话。
 */
export function scrubNumbers(source: string): string {
  return source.replace(/\d{5,}/g, '<号码已隐去>')
}

function clampLine(source: string): string {
  const text = source.trim()
  if (text.length <= MAX_LINE_CHARS) return text
  return `${text.slice(0, MAX_LINE_CHARS)}…（后面还有内容，已截断）`
}

function normalizeLevel(raw?: string): string {
  const value = String(raw ?? '').replace(/[[\]]/g, '').trim().toUpperCase()
  if (value.startsWith('ERROR') || value === 'ERR' || value === 'FATAL') return 'ERROR'
  if (value.startsWith('WARN')) return 'WARNING'
  if (value.startsWith('DEBUG') || value === 'TRACE') return 'DEBUG'
  if (value.startsWith('INFO')) return 'INFO'
  return value
}

/**
 * 从整行里认出「时间 + 等级」。
 *
 * 为什么页面自己认：NapCat 的日志行形状不受我们控制（`[2026-11-25 21:39:18] [info] xxx`
 * 这种最常见），壳那边可能只把整行字符串交过来。要是指望壳逐行拆好字段，
 * 它哪天少拆一个，界面就一片「—」。所以：壳给了就用壳的，没给就从行首自己认，
 * 认出来再把那截前缀从正文里剪掉，避免「时间 + 时间 + 正文」重复三遍。
 *
 * 顺序不固定（有时间在前、也有 `[info]` 在前），所以最多转两圈，各认一次。
 */
export function parseLine(raw: string): { ts: string; level: string; text: string } {
  let rest = String(raw ?? '').trim()
  let ts = ''
  let level = ''

  const timePattern = /^\[?\s*(?:\d{4}-\d{2}-\d{2}[ T])?(\d{2}:\d{2}:\d{2})(?:\.\d+)?\s*\]?\s*/
  const levelPattern = /^\[?\s*(error|warn|warning|info|debug|trace|fatal|err)\s*\]?\s*/i

  for (let pass = 0; pass < 2; pass += 1) {
    if (!ts) {
      const match = timePattern.exec(rest)
      if (match) {
        ts = match[1]
        rest = rest.slice(match[0].length)
        continue
      }
    }
    if (!level) {
      const match = levelPattern.exec(rest)
      if (match) {
        level = normalizeLevel(match[1])
        rest = rest.slice(match[0].length)
        continue
      }
    }
    break
  }

  return { ts, level, text: rest.trim() }
}

function toRow(line: NapcatLogLine): NapcatLogRow {
  const rawText = String(line?.text ?? line?.message ?? '')
  const parsed = parseLine(rawText)
  return {
    id: ++nextId,
    // 壳给的字段优先；没给就用从行首认出来的。两边都没有才留空（界面画「—」）。
    ts: String(line?.ts ?? '').trim() || parsed.ts,
    level: normalizeLevel(line?.level) || parsed.level,
    // 号码遮蔽与截断只做一次，放在最后。
    text: clampLine(scrubNumbers(parsed.text)),
  }
}

function explainFailure(cause: unknown): string {
  const raw = cause instanceof Error ? cause.message : String(cause ?? '')
  if (raw.includes('command_not_implemented') || raw.includes('napcat_log_unavailable')) {
    return '这一版软件还不提供 NapCat 的运行日志。'
  }
  if (raw.includes('没有回应')) {
    return '桌面软件没有回应，NapCat 日志暂时读不到。可以再试一次。'
  }
  return '暂时读不到 NapCat 的日志，可以再试一次。'
}

/** 壳说的「读不到」翻成人话；`null` 表示没有原因码（正常有内容）。 */
export function reasonText(code: string | null): string | null {
  // 三种完全不同的处境要分开说，用户要做的事不一样：
  //   1. 没启动 → 去启动；2. 启动了但盘上没有行 → 等一下或重启；
  //   3. 这次运行压根没往盘上写（受管实例曾 fileLog=false，只在控制台缓存里，壳读不到）
  //      → 等多久都不会来，必须重启。糊成一句「暂无日志」等于让人干等。
  switch (String(code ?? '').toLowerCase()) {
    case 'napcat_not_running':
      return 'NapCat 没有在运行。到「QQ 连接」页启动它，它跑起来之后这里就会有日志。'
    case 'no_log_file':
      return 'NapCat 在运行，但磁盘上还没有日志文件。过一会儿再读一次；如果它一直在跑、这里却一直是空的，多半是这次运行没有写日志，重启一次 NapCat 再看。'
    case 'log_dir_unavailable':
      return '找不到 NapCat 的运行目录，暂时读不到它的日志。'
    case 'file_log_disabled':
    case 'logging_disabled':
    case 'file_log_off':
    case 'log_disabled':
    case 'console_log_only':
      return '这次运行没有把日志写到磁盘上（只留在它自己的控制台缓存里），所以这里读不到。重启一次 NapCat 之后才会有。'
    default:
      // 认不出的原因码不编含义，也不假装「暂无」：照实说没读到。
      return code ? '这次没读到 NapCat 的日志。可以点「读一次」再试一次。' : null
  }
}

async function refresh(): Promise<void> {
  if (!canReadNapcatLog()) return
  loading.value = true
  try {
    const reply = await invokeShell<NapcatLogTail>('napcat_log_tail', { lines: String(TAIL_LINES) })
    const items = Array.isArray(reply?.items) ? reply.items : []
    rows.value = items.map(toRow).filter((row) => row.text.length > 0)
    reason.value = reply?.reason ? String(reply.reason) : null
    logPath.value = reply?.path ? String(reply.path) : null
    truncated.value = Boolean(reply?.truncated)
    error.value = null
    readAt.value = Date.now()
  } catch (cause) {
    error.value = explainFailure(cause)
  } finally {
    loading.value = false
  }
}

function startPolling(): void {
  if (!canReadNapcatLog()) return
  void refresh()
  window.clearInterval(timer)
  timer = window.setInterval(() => {
    // 窗口不可见时不轮询：NapCat 日志不是实时告警，没必要在后台反复要。
    if (typeof document !== 'undefined' && document.hidden) return
    void refresh()
  }, POLL_INTERVAL_MS)
}

function stopPolling(): void {
  window.clearInterval(timer)
  timer = undefined
}

export function useNapcatLog() {
  return {
    rows,
    loading,
    error,
    reason,
    logPath,
    truncated,
    readAt,
    canRead: canReadNapcatLog,
    inShell: inDesktopShell,
    refresh,
    startPolling,
    stopPolling,
  }
}

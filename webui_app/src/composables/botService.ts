/**
 * Bot 启停（设置页专用）：只读 `service_status` 的 `bot` 段 + 发 `service_control`。
 *
 * 与旧的 `serviceControl.ts` 分开：那一套是「壳面板同时管 Bot 与 NapCat」时代的形状，
 * S3 之后 Bot 只在设置页、NapCat 只在 QQ 连接页，两边只认各自那一段，避免互相串。
 *
 * 全部走能力声明（`shell/caps.ts`）：壳没声明就不渲染按钮，点也不会发出。
 *
 * 壳侧契约（桌面宿主 2026-11-24 定稿，真窗 26/26 验过）：
 *   service_control({ target: "bot"|"napcat", action: "start"|"stop", origin: "settings"|"qq" })
 *   - `bot` 必须配 `origin:"settings"`，`napcat` 必须配 `origin:"qq"`，配对错壳直接拒；
 *   - 成功回 `{ target, action, done: true, status: {…与 service_status 同形…} }`；
 *   - 失败回 `service_control_failed:<code>:<中文原因>`，`rejected` 后面那句可直接给用户看。
 *
 * 两条必须照着做的行为：
 *   1. 停/启 Bot 时壳会把页面整个换掉（本地占位页 → 回 /app/），旧文档被销毁，
 *      那条 invoke 的 promise **永远不会落定**。所以这里只等一小段宽限时间，
 *      结果一律以 `service_status` 轮询为准——绝不能把「没 resolve」当失败。
 *   2. NapCat 启动成功后壳自己把服务面板（带二维码）弹出来，页面这边不画码。
 */

import { computed, ref } from 'vue'
import { invokeShell } from '../shell/command'
import { shellSupports } from '../shell/caps'

export type BotState = 'offline' | 'starting' | 'ready' | 'stopping' | 'fault'

const BOT_STATES: readonly BotState[] = ['offline', 'starting', 'ready', 'stopping', 'fault']

const STATE_TEXT: Record<BotState, string> = {
  offline: '还没启动',
  starting: '正在启动',
  ready: '在运行',
  stopping: '正在停止',
  fault: '启动失败',
}

/** 等命令回包的宽限时间；到点没回就交给轮询，不当失败。 */
const INVOKE_GRACE_MS = 4000

interface ServiceStatusReply {
  bot?: { state?: string; reachable?: boolean; known?: boolean }
  napcat?: {
    state?: string
    account?: string | null
    last_error?: string | null
    process_alive?: boolean
  }
  note?: string
}

interface ServiceControlReply {
  target?: string
  action?: string
  done?: boolean
  status?: ServiceStatusReply
}

/**
 * 壳的失败码 → 人话。
 *
 * `rejected` 与 `wrong_origin` 后面那段中文是壳写好的用户可见原因，原样采用；
 * 其余码按码给固定说法，绝不把 `service_control_failed:…` 这种机器串摆到界面上。
 */
export function explainServiceFailure(cause: unknown): string {
  const raw = cause instanceof Error ? cause.message : ''
  const matched = /^service_control_failed:([a-z_]+)(?::([\s\S]*))?$/.exec(raw)
  if (!matched) return raw || '操作没有成功'
  const code = matched[1]
  const detail = (matched[2] ?? '').trim()
  if (detail && (code === 'rejected' || code === 'wrong_origin')) return detail
  switch (code) {
    case 'not_available':
      return '这一版桌面软件还没有提供启停控制。'
    case 'invalid_target':
    case 'invalid_action':
      return '这次启停请求不对，没法执行。'
    case 'cancelled':
      return '这次启动被取消了。'
    case 'failed':
      return '启停没有成功，具体原因看「后台日志」。'
    default:
      return detail || '操作没有成功'
  }
}

/** 发一条启停命令；只等宽限时间，超时就交给轮询。返回回包里的最新读数（可能没有）。 */
async function sendControl(
  target: 'bot' | 'napcat',
  action: 'start' | 'stop',
  origin: 'settings' | 'qq',
): Promise<ServiceStatusReply | null> {
  let graceTimer: number | undefined
  try {
    const grace = new Promise<null>((resolve) => {
      graceTimer = window.setTimeout(() => resolve(null), INVOKE_GRACE_MS)
    })
    const reply = (await Promise.race([
      invokeShell('service_control', { target, action, origin }),
      grace,
    ])) as ServiceControlReply | null
    return reply?.status ?? null
  } finally {
    window.clearTimeout(graceTimer)
  }
}

// ------------------------------------------------------------------- Bot
// 模块级单例：设置页里 Bot 卡只存在一份状态，切页回来接着用同一个读数。

const botState = ref<BotState | null>(null)
const reachable = ref<boolean | null>(null)
const note = ref('')
const busy = ref(false)
const error = ref<string | null>(null)
let timer: number | undefined

function applyBotStatus(status: ServiceStatusReply | null): void {
  if (!status?.bot) return
  const state = String(status.bot.state ?? '')
  botState.value = BOT_STATES.includes(state as BotState) ? (state as BotState) : null
  reachable.value = typeof status.bot.reachable === 'boolean' ? status.bot.reachable : null
  if (status.note !== undefined) note.value = String(status.note ?? '')
}

export function useBotService() {
  const canRead = () => shellSupports('service_status')
  const canControl = () => shellSupports('service_control')

  const label = computed(() => (botState.value ? STATE_TEXT[botState.value] : '未知'))
  const tone = computed(() => {
    if (botState.value === 'ready') return 'success'
    if (botState.value === 'fault') return 'danger'
    if (botState.value === 'starting' || botState.value === 'stopping') return 'warning'
    return 'muted'
  })

  async function refresh(): Promise<void> {
    if (!canRead()) return
    try {
      const reply = (await invokeShell('service_status')) as ServiceStatusReply
      applyBotStatus(reply)
      error.value = null
    } catch (cause) {
      error.value = cause instanceof Error ? cause.message : '读不到 Bot 状态'
    }
  }

  async function control(action: 'start' | 'stop'): Promise<void> {
    if (!canControl() || busy.value) return
    busy.value = true
    error.value = null
    try {
      // 停/启 Bot 会让页面被换掉：这里拿不到回包是正常的，不当失败。
      const status = await sendControl('bot', action, 'settings')
      if (status) applyBotStatus(status)
      else await refresh()
    } catch (cause) {
      error.value = explainServiceFailure(cause)
    } finally {
      busy.value = false
    }
  }

  function startPolling(): void {
    if (!canRead()) return
    void refresh()
    window.clearInterval(timer)
    timer = window.setInterval(() => void refresh(), 5000)
  }

  function stopPolling(): void {
    window.clearInterval(timer)
    timer = undefined
  }

  return {
    botState,
    reachable,
    note,
    busy,
    error,
    label,
    tone,
    canRead,
    canControl,
    refresh,
    control,
    startPolling,
    stopPolling,
  }
}

// ---------------------------------------------------------------- NapCat
// 壳给的 NapCat 状态是外壳进程的事实（`Stopped`/`Running` 这类），大小写不统一，这里归一。

const NAPCAT_TEXT: Record<string, string> = {
  stopped: '已停止',
  offline: '已停止',
  starting: '正在启动',
  running: '运行中',
  ready: '运行中',
  stopping: '正在停止',
  fault: '启动失败',
  failed: '启动失败',
}

const napcatRaw = ref('')
const napcatAccount = ref<string | null>(null)
const napcatLastError = ref<string | null>(null)
const napcatBusy = ref(false)
const napcatError = ref<string | null>(null)
let napcatTimer: number | undefined

function applyNapcatStatus(status: ServiceStatusReply | null): void {
  if (!status?.napcat) return
  napcatRaw.value = String(status.napcat.state ?? '')
  napcatAccount.value = status.napcat.account ?? null
  napcatLastError.value = status.napcat.last_error ?? null
}

/** NapCat 只在「QQ 连接」页管：与 Bot 分开一套，避免两边互相串。 */
export function useNapcatService() {
  const canRead = () => shellSupports('service_status')
  const canControl = () => shellSupports('service_control')

  const label = computed(() => {
    if (!napcatRaw.value) return '未知'
    return NAPCAT_TEXT[napcatRaw.value.toLowerCase()] ?? napcatRaw.value
  })
  const running = computed(() => ['running', 'ready'].includes(napcatRaw.value.toLowerCase()))
  const tone = computed(() => {
    if (running.value) return 'success'
    const state = napcatRaw.value.toLowerCase()
    if (state === 'fault' || state === 'failed') return 'danger'
    if (state === 'starting' || state === 'stopping') return 'warning'
    return 'muted'
  })

  async function refresh(): Promise<void> {
    if (!canRead()) return
    try {
      const reply = (await invokeShell('service_status')) as ServiceStatusReply
      applyNapcatStatus(reply)
      napcatError.value = null
    } catch (cause) {
      napcatError.value = cause instanceof Error ? cause.message : '读不到 NapCat 状态'
    }
  }

  async function control(action: 'start' | 'stop'): Promise<void> {
    if (!canControl() || napcatBusy.value) return
    napcatBusy.value = true
    napcatError.value = null
    try {
      const status = await sendControl('napcat', action, 'qq')
      if (status) applyNapcatStatus(status)
      else await refresh()
    } catch (cause) {
      napcatError.value = explainServiceFailure(cause)
    } finally {
      napcatBusy.value = false
    }
  }

  function startPolling(): void {
    if (!canRead()) return
    void refresh()
    window.clearInterval(napcatTimer)
    napcatTimer = window.setInterval(() => void refresh(), 5000)
  }

  function stopPolling(): void {
    window.clearInterval(napcatTimer)
    napcatTimer = undefined
  }

  return {
    napcatRaw,
    napcatAccount,
    napcatLastError,
    napcatBusy,
    napcatError,
    label,
    running,
    tone,
    canRead,
    canControl,
    refresh,
    control,
    startPolling,
    stopPolling,
  }
}

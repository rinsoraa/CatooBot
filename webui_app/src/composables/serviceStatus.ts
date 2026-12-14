/**
 * `service_status` 轮询 + 命令在途态。
 *
 * 规则（docs/specs/product/APP-SERVICE-CONTROL-PANEL-01.md §5.1）：
 *   - 每帧**整块覆盖**，不做增量合并；旧值只出现在「状态已更新：A → B」这一行。
 *   - 在途 1s / 稳定 5s / 窗口隐藏 15s；回到前台立刻补一次。
 *   - 连续 3 个周期拿不到新帧 → stalled，卡片显示「状态获取失败」并禁用按钮，
 *     绝不继续显示上一次的「运行中」。
 *   - 命令 fire-and-forget：点完只等 accepted，结果全靠轮询；被拒绝时把 code/message 摆出来。
 */

import { computed, onUnmounted, ref, shallowRef } from 'vue'
import {
  hasShellBridge,
  fetchServiceStatus,
  sendServiceCommand,
  stateView,
  ShellUnavailable,
  StatusInvalid,
  type CommandReply,
  type RunState,
  type ServiceCommand,
  type ServiceKey,
  type ServiceState,
  type ServiceStatus,
} from '../serviceControl'

const IN_FLIGHT_MS = 1000
const STABLE_MS = 5000
const HIDDEN_MS = 15000
const MAX_MISSES = 3
const DRIFT_VISIBLE_MS = 7000
/**
 * 命令发出后最多等多久还看不到状态变化（超出就如实说没等到）。
 * 按壳侧预算留 15 秒余量：Bot 80s spawn-to-ready、NapCat 120s（QQ 冷启动实测 ~59s）、
 * 停止 25s 优雅 + 5s 强停。
 */
const PENDING_CAP_MS: Record<ServiceCommand, number> = {
  bot_start: 95000,
  bot_stop: 45000,
  napcat_start: 135000,
  napcat_stop: 45000,
}

export interface DriftNote {
  key: ServiceKey
  text: string
  at: number
}

export interface PendingCommand {
  command: ServiceCommand
  key: ServiceKey
  baseState: RunState
  baseOwned: string
  at: number
}

function shortLabel(service: ServiceState): string {
  if (service.state === 'running') return service.owned === 'external' ? '运行中（外部）' : '运行中'
  if (service.state === 'starting') return '启动中'
  if (service.state === 'stopping') return '停止中'
  if (service.state === 'failed') return '启动失败'
  return '已停止'
}

function nowMs(): number {
  return Date.now()
}

export function useServiceStatus() {
  const available = ref(hasShellBridge())
  const status = shallowRef<ServiceStatus | null>(null)
  const error = ref<string | null>(null)
  const misses = ref(0)
  const receivedAt = ref<number | null>(null)
  const drift = ref<DriftNote | null>(null)
  const pending = ref<PendingCommand | null>(null)
  const reply = ref<{ tone: 'danger' | 'warning' | 'info'; text: string } | null>(null)
  const loading = ref(false)

  let timer: number | undefined
  let driftTimer: number | undefined
  let pendingTimer: number | undefined
  let disposed = false
  let inFlight = false

  const stalled = computed(() => misses.value >= MAX_MISSES)
  const inTransition = computed(() => {
    const s = status.value
    if (!s) return false
    return [s.bot.state, s.napcat.state].some((state) => state === 'starting' || state === 'stopping')
  })

  function schedule(): void {
    if (disposed) return
    window.clearTimeout(timer)
    let delay = STABLE_MS
    if (document.hidden) delay = HIDDEN_MS
    else if (pending.value || inTransition.value) delay = IN_FLIGHT_MS
    timer = window.setTimeout(() => void tick(), delay)
  }

  function noteDrift(previous: ServiceStatus, next: ServiceStatus): void {
    const pairs: { key: ServiceKey; before: ServiceState; after: ServiceState }[] = [
      { key: 'bot', before: previous.bot, after: next.bot },
      { key: 'napcat', before: previous.napcat, after: next.napcat },
    ]
    for (const { key, before, after } of pairs) {
      if (before.state === after.state && before.owned === after.owned) continue
      const text = `状态已更新：${shortLabel(before)} → ${shortLabel(after)}`
      drift.value = { key, text, at: nowMs() }
      window.clearTimeout(driftTimer)
      driftTimer = window.setTimeout(() => {
        drift.value = null
      }, DRIFT_VISIBLE_MS)
      return
    }
  }

  function clearPendingIfSettled(next: ServiceStatus): void {
    const target = pending.value
    if (!target) return
    const service = next[target.key]
    if (service.state !== target.baseState || service.owned !== target.baseOwned) {
      pending.value = null
      window.clearTimeout(pendingTimer)
    }
  }

  function applyFrame(next: ServiceStatus): void {
    if (status.value) noteDrift(status.value, next)
    clearPendingIfSettled(next)
    status.value = next
    misses.value = 0
    error.value = null
    receivedAt.value = nowMs()
  }

  async function tick(): Promise<void> {
    if (disposed || inFlight) return
    inFlight = true
    loading.value = status.value === null
    try {
      const next = await fetchServiceStatus()
      available.value = true
      applyFrame(next)
    } catch (cause) {
      misses.value += 1
      if (cause instanceof ShellUnavailable) {
        available.value = false
        error.value = cause.message
      } else if (cause instanceof StatusInvalid) {
        error.value = cause.message
      } else {
        error.value = cause instanceof Error ? cause.message : '读不到服务状态'
      }
    } finally {
      inFlight = false
      loading.value = false
      schedule()
    }
  }

  function markPending(command: ServiceCommand): void {
    const key: ServiceKey = command.startsWith('bot') ? 'bot' : 'napcat'
    const current = status.value?.[key]
    pending.value = {
      command,
      key,
      baseState: current?.state ?? 'stopped',
      baseOwned: current?.owned ?? 'none',
      at: nowMs(),
    }
    window.clearTimeout(pendingTimer)
    const cap = PENDING_CAP_MS[command] ?? 95000
    pendingTimer = window.setTimeout(() => {
      if (!pending.value) return
      pending.value = null
      reply.value = {
        tone: 'warning',
        text: `命令已经发出，但 ${Math.round(cap / 1000)} 秒内没看到状态变化；下面显示的是桌面壳回报的真实状态`,
      }
    }, cap)
  }

  async function run(command: ServiceCommand): Promise<CommandReply | null> {
    reply.value = null
    try {
      const result = await sendServiceCommand(command)
      if (result.accepted) {
        markPending(command)
        // 立刻补一帧，别等 1s
        void tick()
      } else {
        const code = result.code ?? 'unknown'
        reply.value = {
          tone: 'danger',
          text: result.message ? `${result.message}（${code}）` : `桌面壳拒绝了这条命令（${code}）`,
        }
        // 被拒也刷一帧：外部实例这类拒绝本身就带着状态真相
        void tick()
      }
      return result
    } catch (cause) {
      const text = cause instanceof Error ? cause.message : '命令没发出去'
      reply.value = { tone: 'danger', text: `${text}（没连上桌面壳）` }
      available.value = false
      return null
    }
  }

  function start(): void {
    disposed = false
    document.addEventListener('visibilitychange', onVisibility)
    void tick()
  }

  function onVisibility(): void {
    if (document.hidden) {
      schedule()
      return
    }
    window.clearTimeout(timer)
    void tick()
  }

  function refresh(): void {
    window.clearTimeout(timer)
    void tick()
  }

  function stop(): void {
    disposed = true
    window.clearTimeout(timer)
    window.clearTimeout(driftTimer)
    window.clearTimeout(pendingTimer)
    document.removeEventListener('visibilitychange', onVisibility)
  }

  onUnmounted(stop)

  const botView = computed(() => (status.value ? stateView(status.value.bot, stalled.value) : null))
  const napcatView = computed(() => (status.value ? stateView(status.value.napcat, stalled.value) : null))

  return {
    available,
    status,
    error,
    misses,
    stalled,
    receivedAt,
    drift,
    pending,
    reply,
    loading,
    inTransition,
    botView,
    napcatView,
    start,
    stop,
    refresh,
    run,
  }
}

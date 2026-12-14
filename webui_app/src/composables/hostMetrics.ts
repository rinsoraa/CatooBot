/**
 * 设备读数（S6）：CPU、内存、磁盘余量、进程数、连接数、运行时长。
 *
 * 数据来自**壳自己**的只读命令 `host_metrics`（作业对象 + 进程表 + 卷信息），
 * 不出网、不碰 Core；Core 的队列/待发/看门狗仍走 `/runtime`，两边不混。
 *
 * 三条硬口径（壳侧同样守）：
 *   1. 取不到就是 `null`，**不画成 0**；`cpu.job_percent` 首个样本为 `null` → 显示「正在采样」。
 *   2. `memory.app_bytes` 才是「壳 + 她」的合计，`job_bytes` 只是她那一半。
 *   3. `tcp_connections` 只有 IPv4，且没有字节数 → 只写「活动连接」这一个计数。
 */

import { ref } from 'vue'
import { invokeShell } from '../shell/command'
import { shellSupports } from '../shell/caps'
import type { HostMetrics } from '../types'

/** CPU 曲线窗口：3 秒一个点，40 点约两分钟。 */
export const SAMPLE_LIMIT = 40
export const POLL_INTERVAL_MS = 3000

const metrics = ref<HostMetrics | null>(null)
const error = ref<string | null>(null)
const loading = ref(false)
const samples = ref<number[]>([])
const sampledAt = ref<number>(0)

let timer: number | undefined

/** 壳有没有声明这条命令（没声明就不显示按钮、也不轮询）。 */
export function canReadHostMetrics(): boolean {
  return shellSupports('host_metrics')
}

function explainFailure(cause: unknown): string {
  const raw = cause instanceof Error ? cause.message : String(cause ?? '')
  if (raw.includes('host_metrics_unavailable') || raw.includes('command_not_implemented')) {
    return '这一版还没提供设备读数。'
  }
  if (raw.includes('没有回应')) {
    return '桌面软件没有回应，读数暂时取不到。可以再试一次。'
  }
  return '暂时读不到这台机器的读数，可以再试一次。'
}

async function refresh(): Promise<void> {
  if (!canReadHostMetrics()) return
  loading.value = true
  try {
    const reply = await invokeShell<HostMetrics>('host_metrics')
    metrics.value = reply ?? null
    error.value = reply ? null : '这一版还没提供设备读数。'
    sampledAt.value = Date.now()
    const cpu = reply?.cpu?.job_percent
    // null（首个样本没有基线）不入窗口：不拿 0 冒充「没占用」。
    if (typeof cpu === 'number' && Number.isFinite(cpu)) {
      samples.value = [...samples.value, cpu].slice(-SAMPLE_LIMIT)
    }
  } catch (cause) {
    error.value = explainFailure(cause)
  } finally {
    loading.value = false
  }
}

function startPolling(): void {
  if (!canReadHostMetrics()) return
  void refresh()
  window.clearInterval(timer)
  timer = window.setInterval(() => {
    // 窗口不可见时不轮询：设备读数不是实时告警，没必要在后台反复要。
    if (typeof document !== 'undefined' && document.hidden) return
    void refresh()
  }, POLL_INTERVAL_MS)
}

function stopPolling(): void {
  window.clearInterval(timer)
  timer = undefined
}

export function useHostMetrics() {
  return {
    metrics,
    error,
    loading,
    samples,
    sampledAt,
    canRead: canReadHostMetrics,
    refresh,
    startPolling,
    stopPolling,
  }
}

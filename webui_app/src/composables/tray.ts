/**
 * 托盘 / 后台运行的界面侧适配。
 *
 * 规矩：**壳没说自己有托盘，界面就不许说「关窗口会收进托盘」**——上一轮就是拿假话术
 * 糊过去的（「本轮不启动 NapCat」「挂载位留空」），这类文案一律要跟着真实能力走。
 *
 * 两个来源，都可缺：
 *   1. 壳注入 `window.__CATOO_TRAY__`（`{ available: true, close_to_tray: true, hint?: string }`），
 *      或直接注入 `true`；
 *   2. 命令 `tray_state` → 同形回包（壳没实现就当没有）。
 * 两者都没有 → `available=false`，界面上不出现任何托盘文案。
 */
import { reactive } from 'vue'

export interface TrayState {
  /** 壳真的提供了托盘 */
  available: boolean
  /** 点 × 是收进托盘（而不是退出） */
  closeToTray: boolean
  /** 壳给的补充说明（可空） */
  hint: string
}

export const tray = reactive<TrayState>({
  available: false,
  closeToTray: false,
  hint: '',
})

function normalize(raw: unknown): TrayState | null {
  if (raw === true) return { available: true, closeToTray: true, hint: '' }
  if (!raw || typeof raw !== 'object') return null
  const value = raw as Record<string, unknown>
  const available = value.available === true || value.enabled === true || value.tray === true
  if (!available) return null
  const close = value.close_to_tray ?? value.closeToTray
  return {
    available: true,
    closeToTray: close !== false,
    hint: typeof value.hint === 'string' ? value.hint : '',
  }
}

function apply(next: TrayState): void {
  tray.available = next.available
  tray.closeToTray = next.closeToTray
  tray.hint = next.hint
}

interface TauriBridge {
  invoke?: (command: string, args?: unknown) => Promise<unknown>
  core?: { invoke?: (command: string, args?: unknown) => Promise<unknown> }
}

function bridges(): TauriBridge[] {
  const host = window as unknown as { __TAURI__?: TauriBridge; __TAURI_INTERNALS__?: TauriBridge }
  return [host.__TAURI__, host.__TAURI_INTERNALS__].filter(Boolean) as TauriBridge[]
}

/** 读一次托盘能力；壳没有就保持 available=false（界面按「没有托盘」处理）。 */
export async function refreshTray(): Promise<void> {
  const host = window as unknown as { __CATOO_TRAY__?: unknown }
  const injected = normalize(host.__CATOO_TRAY__)
  if (injected) {
    apply(injected)
    return
  }
  for (const bridge of bridges()) {
    const fn = bridge?.core?.invoke ?? bridge?.invoke
    if (typeof fn !== 'function') continue
    try {
      const reply = await fn('tray_state')
      const raw = reply && typeof reply === 'object' && 'value' in (reply as Record<string, unknown>)
        ? (reply as Record<string, unknown>).value
        : reply
      const next = normalize(raw)
      if (next) {
        apply(next)
        return
      }
    } catch {
      // 命令不存在：不是错误，就是没有托盘能力
    }
  }
}

/** 一句话人话（壳没给 hint 时用）。 */
export function trayHint(): string {
  if (!tray.available) return ''
  if (tray.hint) return tray.hint
  return tray.closeToTray
    ? '点窗口右上角的 × 不会退出软件，会收进托盘继续跑；真要退出请右键托盘图标 →「退出」。'
    : '这个软件支持托盘：窗口关掉后可以从托盘图标把它叫回来。'
}

/**
 * 壳能力声明（capability declaration）——「桥声明支持才显示按钮」。
 *
 * 背景：桥在 WebView2 壳里被装成 Tauri 同形的 `invoke`（`shell/webview.ts`），
 * 所以「有没有 bridge」**不能**说明「壳实现了哪条命令」。早先按 bridge 存在与否渲染
 * 安装按钮，点下去就是 `command_not_implemented:pick_plugin_zip` —— 那是假按钮。
 *
 * 三种声明来源，任一命中即采信（都读不到 → 视为「没声明」，一律按不支持处理）：
 *   1. `window.__CATOO_CAPS__ = string[]`：壳在导航完成前注入；
 *   2. `desktop_status` 回包里的 `value.commands: string[]`：**既有命令**，壳只需多带一个字段；
 *   3. `desktop_capabilities` 命令回 `{ commands: string[] }`。
 *
 * 唯一的乐观例外：**真 Tauri 宿主**（不是我们装的 WebView2 桥）没有能力声明机制，
 * 保留旧行为按支持处理，免得把 Tauri 开发壳与浏览器的测试桩一起判死。
 */

import { ref } from 'vue'
import { existingInvoke } from './webview'

export type ShellCaps = ReadonlySet<string>

/** 能力集合变化时自增：组件把它放进 computed 依赖即可跟着重渲染。 */
export const capsVersion = ref(0)

let caps: ShellCaps | null = null
let loading: Promise<ShellCaps | null> | null = null

type InvokeFn = (command: string, args?: unknown) => Promise<unknown>

function bridge(): InvokeFn | null {
  return existingInvoke()
}

/** 真正的 WebView2 宿主（我们自己的桥也挂在 Tauri 同名全局上，所以只认 chrome.webview）。 */
export function hasWebView2Host(): boolean {
  const host = (window as unknown as { chrome?: { webview?: { postMessage?: unknown } } }).chrome
  return typeof host?.webview?.postMessage === 'function'
}

function readGlobal(): string[] | null {
  const value = (window as unknown as Record<string, unknown>).__CATOO_CAPS__
  if (!Array.isArray(value)) return null
  return value.filter((item): item is string => typeof item === 'string')
}

function readCommands(value: unknown): string[] | null {
  if (!value || typeof value !== 'object') return null
  const commands = (value as { commands?: unknown }).commands
  if (!Array.isArray(commands)) return null
  const list = commands.filter((item): item is string => typeof item === 'string')
  return list.length ? list : null
}

function commit(list: string[]): ShellCaps {
  caps = new Set(list)
  capsVersion.value += 1
  return caps
}

/** 读一次能力声明（幂等；失败不抛，保持「没声明」）。 */
export function loadShellCaps(): Promise<ShellCaps | null> {
  if (caps) return Promise.resolve(caps)
  if (loading) return loading
  const global = readGlobal()
  if (global && global.length) return Promise.resolve(commit(global))

  const invoke = bridge()
  if (!invoke) return Promise.resolve(null)

  loading = (async () => {
    for (const command of ['desktop_status', 'desktop_capabilities']) {
      try {
        const reply = await invoke(command)
        const list = readCommands(reply)
        if (list) return commit(list)
      } catch {
        // 命令不存在 / 壳拒绝 → 换下一个来源；都不行就是「没声明」。
      }
    }
    return null
  })().finally(() => {
    loading = null
  })
  return loading
}

export function shellCaps(): ShellCaps | null {
  return caps
}

/**
 * 壳是否声明支持某条命令。
 *
 * 没声明时只有「真 Tauri 宿主」放行；WebView2 壳一律按不支持处理——
 * 这样按钮不会先出现、点下去再报 `command_not_implemented`。
 */
export function shellSupports(command: string): boolean {
  if (caps) return caps.has(command)
  if (hasWebView2Host()) return false
  return bridge() !== null
}

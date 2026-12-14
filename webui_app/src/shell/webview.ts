/**
 * WebView2 壳桥（S3）。
 *
 * 为什么要有这一层：`/app/` 前端里所有「壳能力」都走 Tauri 的
 * `window.__TAURI_INTERNALS__.invoke(command, args?)`（6 个模块各自找这个桥）。
 * C#/WPF 壳用的是 WebView2，它没有 Tauri IPC，于是：
 *   免密登录、首启向导 7 个动作、托盘文案、服务启停、插件 zip 选择、打开 NapCat 面板
 *   全都会掉进 `ShellMissing`。
 *
 * 这里把 WebView2 的消息通道包成**同形**的 invoke，并挂到 `window.__TAURI_INTERNALS__`，
 * 调用方一行不改。没有 `chrome.webview`（浏览器 / Tauri）时**什么都不装**，
 * 保持原状：调用方照旧抛 `ShellMissing`，界面显示「壳未提供 xxx」，绝不编数据。
 *
 * 协议（与 C# 壳约定，字段固定，不另造）：
 *   页面 → 壳   { catoo:'invoke', id:string, command, args? }
 *   壳 → 页面   { catoo:'result', id, ok:true, value }
 *               { catoo:'result', id, ok:false, error:'人话原因' }
 *   壳 → 页面   { catoo:'push', name:'wizard'|'tray'|'napcat', value }
 *
 * **`id` 必须是字符串**：C# 侧用 `JsonElement.GetString()` 取 id，遇到 JSON 数字会抛
 * `InvalidOperationException`，回包就发不出来，页面会一直等在引导态。回包里的 id 字符串/数字都认。
 *
 * 壳侧只需：`CoreWebView2.WebMessageReceived` 收 JSON → 执行 → `PostWebMessageAsJson` 回同 id。
 * `push` 这一路替代 Tauri 的 `window.eval("__CATOO_*__ = …")` 注入：
 *   wizard → `window.__CATOO_WIZARD__` + 派发 `catoo:wizard`
 *   tray   → `window.__CATOO_TRAY__`
 *   napcat → `window.__CATOO_NAPCAT__` + 派发 `catoo:napcat`（与既有推送事件同形）
 */

export type InvokeFn = (command: string, args?: unknown) => Promise<unknown>

interface Envelope {
  catoo?: unknown
  id?: unknown
  command?: unknown
  ok?: unknown
  value?: unknown
  error?: unknown
  name?: unknown
}

interface WebViewHost {
  postMessage(message: unknown): void
  addEventListener(type: 'message', listener: (event: { data: unknown }) => void): void
}

const REQUEST = 'invoke'
const RESULT = 'result'
const PUSH = 'push'

/** 壳要是卡死在这里，界面必须能给出「没回应」而不是永远转圈。 */
const REPLY_TIMEOUT_MS = 10000

function webviewHost(): WebViewHost | null {
  const host = (window as unknown as { chrome?: { webview?: WebViewHost } }).chrome
  const view = host?.webview
  return view && typeof view.postMessage === 'function' && typeof view.addEventListener === 'function'
    ? view
    : null
}

/** 已经存在的 Tauri 桥（旧壳 / 浏览器插件 / 测试桩）——有就尊重它，不抢。 */
export function existingInvoke(): InvokeFn | null {
  const host = window as unknown as {
    __TAURI__?: { invoke?: unknown; core?: { invoke?: unknown } }
    __TAURI_INTERNALS__?: { invoke?: unknown; core?: { invoke?: unknown } }
  }
  for (const candidate of [host.__TAURI__, host.__TAURI_INTERNALS__]) {
    const invoke = candidate?.core?.invoke ?? candidate?.invoke
    if (typeof invoke === 'function') return (invoke as InvokeFn).bind(candidate)
  }
  return null
}

export function webViewBridgeAvailable(): boolean {
  return webviewHost() !== null
}

function safeParse(text: string): unknown {
  try {
    return JSON.parse(text)
  } catch {
    return null
  }
}

function applyPush(name: string, value: unknown): void {
  const host = window as unknown as Record<string, unknown>
  if (name === 'wizard') {
    host.__CATOO_WIZARD__ = value
    window.dispatchEvent(new CustomEvent('catoo:wizard', { detail: value }))
    return
  }
  if (name === 'tray') {
    host.__CATOO_TRAY__ = value
    return
  }
  if (name === 'napcat') {
    host.__CATOO_NAPCAT__ = value
    window.dispatchEvent(new CustomEvent('catoo:napcat', { detail: value }))
  }
}

let installed = false

/**
 * 装桥。幂等；没有 `chrome.webview` 时返回 false 且不改动任何全局。
 */
export function installWebViewBridge(): boolean {
  if (installed) return true
  if (existingInvoke()) {
    installed = true
    return true
  }
  const view = webviewHost()
  if (!view) return false

  const pending = new Map<
    string,
    { resolve: (value: unknown) => void; reject: (error: Error) => void; timer: number; command: string }
  >()
  let nextId = 1

  const settle = (id: string, ok: boolean, payload: unknown): void => {
    const entry = pending.get(id)
    if (!entry) return
    pending.delete(id)
    window.clearTimeout(entry.timer)
    if (ok) {
      entry.resolve(payload)
      return
    }
    const reason = typeof payload === 'string' && payload.trim() ? payload : `桌面软件没有受理这个动作（${entry.command}）`
    entry.reject(new Error(reason))
  }

  view.addEventListener('message', (event: { data: unknown }) => {
    const data = event?.data
    const envelope = (typeof data === 'string' ? safeParse(data) : data) as Envelope | null
    if (!envelope || typeof envelope !== 'object') return
    // 壳回的是字符串 id，但数字也要认：id 是相关键，不该因为类型把回包丢掉。
    if (envelope.catoo === RESULT && envelope.id !== undefined && envelope.id !== null) {
      const ok = envelope.ok === true
      settle(String(envelope.id), ok, ok ? envelope.value : envelope.error)
      return
    }
    if (envelope.catoo === PUSH && typeof envelope.name === 'string') {
      applyPush(envelope.name, envelope.value)
    }
  })

  const invoke: InvokeFn = (command, args) =>
    new Promise((resolve, reject) => {
      // id 用**字符串**发：C# 侧 `GetString()` 在 JSON 数字上会抛，回包就发不出来。
      const id = String(nextId++)
      const timer = window.setTimeout(() => {
        pending.delete(id)
        reject(new Error(`桌面软件没有回应（${command}）`))
      }, REPLY_TIMEOUT_MS)
      pending.set(id, { resolve, reject, timer, command })
      try {
        view.postMessage({ catoo: REQUEST, id, command, args })
      } catch (cause) {
        window.clearTimeout(timer)
        pending.delete(id)
        reject(cause instanceof Error ? cause : new Error(String(cause)))
      }
    })

  // 调用方读的是 `bridge.core?.invoke ?? bridge.invoke`，两种形状都给，免得挑壳。
  const bridge = { invoke, core: { invoke } }
  const host = window as unknown as { __TAURI_INTERNALS__?: unknown; __TAURI__?: unknown }
  if (!host.__TAURI_INTERNALS__) host.__TAURI_INTERNALS__ = bridge
  installed = true
  return true
}

// 入口处 import 一次就生效（main.ts / wizard/main.ts）。
installWebViewBridge()

/**
 * 壳命令的通用入口（S3 之后）——不绑定任何一条具体命令，只负责「有没有桥、发出去、拿到什么」。
 *
 * 桥有两种来源，挑一个可用的：
 *   1. Tauri：`window.__TAURI__` / `window.__TAURI_INTERNALS__`（浏览器测试桩、旧壳）；
 *   2. WebView2：`shell/webview.ts` 在入口处装好的同形桥（`chrome.webview.postMessage`）。
 *
 * 没有桥就抛 `ShellMissing`，调用方显示「壳未提供 xxx」或一句人话，**绝不假装成功**。
 */
import { ShellMissing } from '../setup'

interface TauriBridge {
  invoke?: (command: string, args?: unknown) => Promise<unknown>
  core?: { invoke?: (command: string, args?: unknown) => Promise<unknown> }
}

function bridge(): ((command: string, args?: unknown) => Promise<unknown>) | null {
  const host = window as unknown as { __TAURI__?: TauriBridge; __TAURI_INTERNALS__?: TauriBridge }
  for (const candidate of [host.__TAURI__, host.__TAURI_INTERNALS__]) {
    const invoke = candidate?.core?.invoke ?? candidate?.invoke
    if (typeof invoke === 'function') return invoke.bind(candidate)
  }
  return null
}

/** 壳有没有桥（在浏览器里打开时为 false）。 */
export function hasShell(): boolean {
  return bridge() !== null
}

export async function invokeShell<T = unknown>(command: string, args?: Record<string, unknown>): Promise<T> {
  const invoke = bridge()
  if (!invoke) throw new ShellMissing(command)
  try {
    return (await invoke(command, args)) as T
  } catch (cause) {
    throw new ShellMissing(command, cause instanceof Error ? cause.message : undefined)
  }
}

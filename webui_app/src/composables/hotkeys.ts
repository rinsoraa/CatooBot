/** 全局快捷键：数字键切屏、Ctrl/Cmd+K 聚焦搜索、R 刷新当前屏。 */

const REFRESH_EVENT = 'catoo:refresh'

export function requestRefresh(): void {
  window.dispatchEvent(new CustomEvent(REFRESH_EVENT))
}

export function onRefresh(handler: () => void): () => void {
  window.addEventListener(REFRESH_EVENT, handler)
  return () => window.removeEventListener(REFRESH_EVENT, handler)
}

/** 输入框里不抢键。 */
export function isTypingTarget(target: EventTarget | null): boolean {
  const element = target as HTMLElement | null
  if (!element) return false
  const tag = element.tagName
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || element.isContentEditable
}

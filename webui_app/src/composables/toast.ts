/** 一次性结果提示（错误不自动消失）。 */

import { reactive } from 'vue'

export interface ToastItem {
  id: number
  text: string
  tone: 'info' | 'error'
}

let nextId = 1

export const toasts = reactive<ToastItem[]>([])

export function toast(text: string, tone: 'info' | 'error' = 'info'): void {
  const item: ToastItem = { id: nextId++, text, tone }
  toasts.push(item)
  if (tone === 'info') {
    window.setTimeout(() => dismiss(item.id), 3000)
  }
}

export function dismiss(id: number): void {
  const index = toasts.findIndex((item) => item.id === id)
  if (index >= 0) toasts.splice(index, 1)
}

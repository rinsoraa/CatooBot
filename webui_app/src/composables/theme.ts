/** 主题：宅家（白天）/ 深夜（凌晨），用户手动切换，持久化在本地。 */

import { ref, watch } from 'vue'

export type ThemeName = 'home' | 'night'

const STORAGE_KEY = 'catoo.app.theme'

function initial(): ThemeName {
  const saved = localStorage.getItem(STORAGE_KEY)
  if (saved === 'home' || saved === 'night') return saved
  // 维护者（2026-11-23）：桌面软件默认「深夜」，不要跟系统亮色跑；只有他自己切过才用存下来的
  return 'night'
}

export const theme = ref<ThemeName>(initial())

function apply(value: ThemeName): void {
  document.documentElement.setAttribute('data-theme', value)
  localStorage.setItem(STORAGE_KEY, value)
}

apply(theme.value)
watch(theme, apply)

export function setTheme(value: ThemeName): void {
  theme.value = value
}

export function toggleTheme(): void {
  theme.value = theme.value === 'home' ? 'night' : 'home'
}

export function themeLabel(value: ThemeName): string {
  return value === 'home' ? '宅家（白天）' : '深夜（凌晨）'
}

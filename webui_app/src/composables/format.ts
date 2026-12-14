/** 展示格式化：只做「后端值 → 可读文本」，不产生新事实。 */

export function relativeTime(stamp?: number | null): string {
  if (!stamp) return '—'
  const seconds = Math.floor(Date.now() / 1000 - stamp)
  if (seconds < 0) return '刚刚'
  if (seconds < 60) return `${seconds} 秒前`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes} 分钟前`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours} 小时前`
  const days = Math.floor(hours / 24)
  if (days < 30) return `${days} 天前`
  return new Date(stamp * 1000).toLocaleDateString('zh-CN')
}

export function clockTime(stamp?: number | null): string {
  if (!stamp) return '—'
  return new Date(stamp * 1000).toLocaleTimeString('zh-CN', { hour12: false })
}

export function dateTime(stamp?: number | null): string {
  if (!stamp) return '—'
  return new Date(stamp * 1000).toLocaleString('zh-CN', { hour12: false })
}

export function duration(seconds?: number | null): string {
  if (seconds === null || seconds === undefined || Number.isNaN(seconds)) return '—'
  const total = Math.max(0, Math.floor(seconds))
  const hours = Math.floor(total / 3600)
  const minutes = Math.floor((total % 3600) / 60)
  if (hours > 0) return `${hours}h ${minutes}m`
  return `${minutes}m`
}

export function percent(value?: number | null): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '—'
  return `${Math.round(value * 100)}%`
}

export function bytes(size?: number | null): string {
  if (size === null || size === undefined || Number.isNaN(size)) return '—'
  if (size < 1024) return `${size} B`
  const units = ['KB', 'MB', 'GB', 'TB']
  let value = size / 1024
  let index = 0
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024
    index += 1
  }
  return `${value.toFixed(1)} ${units[index]}`
}

export function compactNumber(value?: number | null): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '—'
  if (Math.abs(value) < 1000) return String(value)
  if (Math.abs(value) < 1_000_000) return `${(value / 1000).toFixed(1)}k`
  return `${(value / 1_000_000).toFixed(1)}M`
}

export function shortSha(value?: string | null): string {
  if (!value) return '—'
  return value.slice(0, 8)
}

export function text(value?: string | null, fallback = '—'): string {
  if (value === null || value === undefined) return fallback
  const trimmed = String(value).trim()
  return trimmed ? trimmed : fallback
}

/**
 * QQ 号只露头尾（维护者 2026-12-12 定：主人号不直接打在界面上）。
 *
 * 用在**只读摘要**这类「让你确认是不是这个号」的地方；输入框不遮——那是唯一能改的地方，
 * 用户得看清自己填的是什么。非纯数字的值原样返回，不去改别人给的东西。
 */
export function maskQq(qq?: string | null): string {
  const value = String(qq ?? '').trim()
  if (!value) return '—'
  if (!/^\d+$/.test(value)) return value
  if (value.length <= 4) return '*'.repeat(value.length)
  const tail = value.length >= 7 ? value.slice(-3) : value.slice(-2)
  return `${value.slice(0, 3)}****${tail}`
}

/** 关系阶段的中文名；未知值原样显示（不猜）。 */
const STAGE_LABELS: Record<string, string> = {
  new: '陌生',
  stranger: '陌生',
  familiar: '熟悉',
  acquaintance: '认识',
  friend: '朋友',
  close: '亲近',
  core_friend: '核心好友',
}

export function stageLabel(stage?: string | null): string {
  const key = String(stage ?? '').trim()
  return STAGE_LABELS[key] ?? (key || '—')
}

/** 后端时间戳可能是秒或毫秒：只做展示，统一成秒。 */
export function toSeconds(stamp?: number | null): number | null {
  if (!stamp) return null
  return stamp > 1e12 ? stamp / 1000 : stamp
}

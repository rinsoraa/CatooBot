import { onMounted, onUnmounted, readonly, shallowRef } from 'vue'
import { api } from '../api/client'

const photo = shallowRef('')
let current = ''
let references = 0
let generation = 0
let work: AbortController | undefined
let refreshTimer: number | undefined
const EVERY = 5000

function clear(): void {
  if (photo.value) URL.revokeObjectURL(photo.value)
  photo.value = ''
  current = ''
}

function stop(): void {
  ++generation
  work?.abort()
  work = undefined
  clear()
}

async function refresh(): Promise<void> {
  if (work || !references || document.hidden) return
  const epoch = ++generation
  const request = new AbortController()
  work = request
  let pending = ''
  const timeout = window.setTimeout(() => {
    if (epoch === generation) stop()
  }, 4500)
  const active = () => epoch === generation && !request.signal.aborted && !document.hidden
  try {
    const stamp = await api.qqAvatarGeneration(request.signal)
    if (!active()) return
    if (stamp && stamp === current) return
    clear()
    if (!stamp) return
    const blob = await api.qqAvatar(stamp, request.signal)
    if (!active() || !blob) return
    pending = URL.createObjectURL(blob)
    const probe = new Image()
    probe.src = pending
    await probe.decode()
    if (!active() || !probe.naturalWidth || probe.naturalWidth > 512 || probe.naturalHeight > 512) return
    const verified = await api.qqAvatarGeneration(request.signal)
    if (!active() || stamp !== verified) return
    current = stamp
    photo.value = pending
    pending = ''
  } catch {
    if (active()) clear()
  } finally {
    if (pending) URL.revokeObjectURL(pending)
    window.clearTimeout(timeout)
    if (epoch === generation) work = undefined
  }
}

function visible(): void {
  if (document.hidden) stop()
  else void refresh()
}

export function useQQAvatar() {
  onMounted(() => {
    if (++references === 1) {
      document.addEventListener('visibilitychange', visible)
      window.addEventListener('pagehide', stop)
      window.addEventListener('pageshow', visible)
      window.addEventListener('focus', visible)
      refreshTimer = window.setInterval(visible, EVERY)
    }
    void refresh()
  })
  onUnmounted(() => {
    if (--references > 0) return
    stop()
    window.clearInterval(refreshTimer)
    document.removeEventListener('visibilitychange', visible)
    window.removeEventListener('pagehide', stop)
    window.removeEventListener('pageshow', visible)
    window.removeEventListener('focus', visible)
  })
  return readonly(photo)
}


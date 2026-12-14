/**
 * 登录状态（桌面壳免密 / 浏览器密码两条路）。
 *
 * 顺序很重要，2026-11-11 的真机缺口就是顺序错了：
 *   1. 先等本机 Core 真的回话（任何 HTTP 响应就算活着），**期间不向壳要口令**——
 *      壳的 `desktop_local_login` 是一次性的，Core 还没起来时把口令提前用掉，
 *      后面就只能掉到密码表单里，用户根本不知道密码。
 *   2. Core 活了，再向壳要一次性回环口令，`POST /api/v1/session` 自动登录。
 *   3. 壳不在这条链上（浏览器）或自动登录失败，才显示密码表单，**并且写清是哪一种原因**。
 *
 * 密码与 csrf 只在内存，不进 localStorage、不进 URL、不进 DOM。
 */

import { reactive } from 'vue'
import { api, ApiError, API_BASE } from './api/client'

interface SessionPayload {
  user: { name: string }
  csrf_token: string
  permissions?: { admin: boolean }
}

interface TauriBridge {
  invoke?: (command: string, args?: unknown) => Promise<unknown>
  core?: { invoke?: (command: string, args?: unknown) => Promise<unknown> }
}

export type AuthPhase = 'boot' | 'waking' | 'login' | 'ready'

const CORE_WAIT_MS = 20000
const PING_TIMEOUT_MS = 1500

export const auth = reactive({
  ready: false,
  phase: 'boot' as AuthPhase,
  authed: false,
  username: '',
  desktop: false,
  /** 桌面免密没成功的具体原因（给人看的一句话）。 */
  desktopReason: '',
  needPassword: false,
  error: '',
  busy: false,
})

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms))
}

function findInvoke(): ((command: string, args?: unknown) => Promise<unknown>) | null {
  const host = window as unknown as { __TAURI__?: TauriBridge; __TAURI_INTERNALS__?: TauriBridge }
  for (const bridge of [host.__TAURI__, host.__TAURI_INTERNALS__]) {
    const invoke = bridge?.core?.invoke ?? bridge?.invoke
    if (typeof invoke === 'function') return invoke.bind(bridge)
  }
  return null
}

/** Core 是否已经在回话：能拿到 4xx（含 401）就算活着；网络异常和 5xx 都算没准备好。 */
async function coreAlive(): Promise<boolean> {
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), PING_TIMEOUT_MS)
  try {
    const res = await fetch(`${API_BASE}/meta`, {
      method: 'GET',
      headers: { Accept: 'application/json' },
      credentials: 'include',
      cache: 'no-store',
      signal: controller.signal,
    })
    return res.status < 500
  } catch {
    return false
  } finally {
    window.clearTimeout(timer)
  }
}

/** 等 Core 起来（壳拉起 Core 后页面可能先到一步）。 */
export async function waitForCore(timeoutMs = CORE_WAIT_MS): Promise<boolean> {
  const deadline = Date.now() + timeoutMs
  let attempt = 0
  while (Date.now() < deadline) {
    if (await coreAlive()) return true
    attempt += 1
    await sleep(Math.min(2500, 300 + attempt * 300))
  }
  return false
}

const BRIDGE_REASON: Record<string, string> = {
  'no local login credential available': '桌面软件这次没有准备免密口令。',
  'local login credential already delivered':
    '免密口令已经用过一次（刷新过，或在另一个窗口用过），桌面软件不会给第二份。',
  'local login refused for a non-local origin':
    '自动登录只对主窗口开放，当前页面不在主窗口里。',
  'desktop_local_login is only available to the main window':
    '自动登录只对主窗口开放，当前不是主窗口。',
  'local login rearm budget exhausted':
    '这个窗口的免密重试次数已用完（每次打开窗口最多 3 次），请用安装目录里的密码进入。',
  'local login rearm refused for a non-local origin':
    '免密重试只对主窗口开放。',
  'desktop_local_login_rearm is only available to the main window':
    '免密重试只对主窗口开放。',
}

function bridgeReason(message: string): string {
  for (const [key, text] of Object.entries(BRIDGE_REASON)) {
    if (message.includes(key)) return text
  }
  return `桌面软件拒绝了自动登录（${message}）。`
}

/**
 * 让壳重新武装「一次性免密凭据」（ADR-DESKTOP-001）。
 *
 * 为什么需要它：`delivered` 只在壳开主窗口时重置，而 Core session TTL 是 12h。
 * 窗口连续跑过 12h，session 过期后自动登录必然失效——没有这一步，「重试自动登录」
 * 只会重复同一句拒绝。壳侧有硬上限（每次开窗最多 3 次）与同源守卫，这里不做任何放宽。
 */
async function rearmLocalLogin(): Promise<{ ok: boolean; reason: string }> {
  const invoke = findInvoke()
  if (!invoke) return { ok: false, reason: '这是浏览器直接打开的界面，没有桌面软件的通道。' }
  try {
    await invoke('desktop_local_login_rearm')
    return { ok: true, reason: '' }
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error)
    return { ok: false, reason: bridgeReason(message) }
  }
}

/** 壳下传的一次性凭据；拿不到就带一句人话原因。 */
async function desktopPassword(): Promise<{ password: string | null; reason: string }> {
  const invoke = findInvoke()
  if (!invoke) return { password: null, reason: '这是浏览器直接打开的界面，没有桌面软件的通道。' }
  try {
    const result = await invoke('desktop_local_login')
    if (typeof result === 'string' && result) return { password: result, reason: '' }
    const password = (result as { password?: unknown } | null)?.password
    if (typeof password === 'string' && password) return { password, reason: '' }
    return { password: null, reason: '桌面软件回了个空口令。' }
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error)
    return { password: null, reason: bridgeReason(message) }
  }
}

async function submit(password: string): Promise<void> {
  const payload = await api.post<SessionPayload>('/session', { username: 'admin', password })
  api.setCsrf(payload.csrf_token)
  auth.authed = true
  auth.username = payload.user?.name || 'admin'
  auth.needPassword = false
  auth.error = ''
}

function loginFailure(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 401) return '本机服务不认这次自动登录的口令（可能被改过，或者服务读的是另一份设置）。'
    if (error.status === 429) return '尝试过于频繁，稍等一下再试。'
    if (error.status === 0) return '登录时和本机服务断开了连接，请重试。'
    return `自动登录失败：${error.message}`
  }
  return error instanceof Error ? `自动登录失败：${error.message}` : '自动登录失败'
}

type DesktopOutcome = 'ok' | 'no-credential' | 'rejected'

/**
 * 一次「向壳要凭据 + 换 session」。
 *
 * `no-credential` = 根本没拿到口令（已被用掉 / 壳没准备 / 非同源），可以重新武装再试；
 * `rejected` = 拿到了口令但 Core 不收（401 等），此时凭据已消耗，也必须重新武装，
 * 否则下一次「重试自动登录」只会重复同一句拒绝。
 */
async function desktopAttempt(): Promise<DesktopOutcome> {
  const { password, reason } = await desktopPassword()
  if (!password) {
    auth.desktopReason = reason
    return 'no-credential'
  }
  try {
    await submit(password)
    auth.desktopReason = ''
    return 'ok'
  } catch (error) {
    auth.desktopReason = loginFailure(error)
    // 失败也重新武装（ADR-DESKTOP-001 §5 修法 3）；壳侧有「每次开窗最多 3 次」的硬上限。
    await rearmLocalLogin()
    return 'rejected'
  }
}

/** 读一次已有会话（刷新、再次打开时 Cookie 可能还在）。 */
async function existingSession(): Promise<boolean> {
  try {
    const session = await api.get<SessionPayload>('/session', { skipAuthHandler: true })
    api.setCsrf(session.csrf_token)
    auth.authed = true
    auth.username = session.user?.name || 'admin'
    auth.needPassword = false
    auth.error = ''
    return true
  } catch {
    return false
  }
}

/** 启动引导：等 Core → 壳免密 → 已有会话 → 密码表单（带原因）。 */
export async function bootstrap(): Promise<void> {
  auth.ready = false
  auth.phase = 'boot'
  api.onUnauthorized(() => {
    auth.authed = false
    auth.needPassword = true
    auth.phase = 'login'
    auth.error = '登录已过期，请重新进入'
  })

  const hasBridge = findInvoke() !== null
  auth.desktop = hasBridge

  auth.phase = 'waking'
  const alive = await waitForCore()
  if (!alive) {
    // 不把用户丢进「密码页」或「连接失败」：说清还在等 Core，并给重试。
    auth.authed = false
    auth.desktopReason = '等了 20 秒没等到本机服务回应。'
    auth.error = ''
    auth.phase = 'waking'
    auth.ready = true
    return
  }

  if (hasBridge) {
    const outcome = await desktopAttempt()
    if (outcome === 'ok') {
      auth.phase = 'ready'
      auth.ready = true
      return
    }
    // ADR-DESKTOP-001：凭据「已被用掉」才会走到这里（窗口跑过 12h、session 过期后被重载）。
    // 向壳申请重新武装一次再试——壳侧有同源守卫 + 每次开窗最多 3 次的硬上限。
    if (outcome === 'no-credential') {
      const rearm = await rearmLocalLogin()
      if (rearm.ok) {
        if ((await desktopAttempt()) === 'ok') {
          auth.phase = 'ready'
          auth.ready = true
          return
        }
      } else if (rearm.reason) {
        auth.desktopReason = rearm.reason
      }
    }
  }

  if (await existingSession()) {
    auth.phase = 'ready'
    auth.ready = true
    return
  }

  auth.authed = false
  auth.needPassword = true
  auth.phase = 'login'
  auth.error = hasBridge
    ? auth.desktopReason || '没能自动登录，请手动输入密码。'
    : '浏览器打开的界面没有免密通道，需要 WebUI 密码。'
  auth.ready = true
}

/** 「重试进入」：Core 刚起、或壳刚接好时用。 */
export async function retryBootstrap(): Promise<void> {
  await bootstrap()
}

export async function login(password: string): Promise<boolean> {
  auth.busy = true
  auth.error = ''
  try {
    await submit(password)
    auth.phase = 'ready'
    return true
  } catch (error) {
    auth.error = error instanceof Error ? error.message : '进入失败'
    return false
  } finally {
    auth.busy = false
  }
}

export async function logout(): Promise<void> {
  try {
    await api.del('/session')
  } catch {
    // 会话已经失效也一样要回到登录页
  }
  api.clearCsrf()
  auth.authed = false
  auth.needPassword = true
  auth.phase = 'login'
  auth.error = ''
}

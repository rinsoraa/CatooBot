/**
 * 服务控制面：壳侧 `service_status` + 五个命令的**唯一**接入层。
 *
 * 契约来源：docs/specs/product/APP-SERVICE-CONTROL-SHELL-MODEL-01.md（壳侧权威）。
 * 这里只做三件事：把 IPC 喊出来、把回包按契约校验、把状态文案翻译成界面用的词。
 * 不做推断：state/owned/pid/port/login 全部照抄回包；读不到就报读不到，绝不填默认值。
 *
 * 命令是 fire-and-forget：`bot_start` 等只回 `{accepted}`，真正的启停在壳的后台 worker 里跑，
 * 界面靠轮询 `service_status` 看结果（见 composables/serviceStatus.ts）。
 */

import { shellSupports } from './shell/caps'

export type Owned = 'owned' | 'external' | 'none'
export type RunState = 'stopped' | 'starting' | 'running' | 'stopping' | 'failed'
export type ServiceKey = 'bot' | 'napcat'
export type ServiceCommand = 'bot_start' | 'bot_stop' | 'napcat_start' | 'napcat_stop'

export interface ServiceFault {
  code: string
  message: string
  /** 秒级时间戳；壳没给就是 null */
  at: number | null
}

export interface ServiceLogin {
  name: string | null
  self_id: string | null
}

export interface ServiceState {
  state: RunState
  owned: Owned
  pid: number | null
  port: number | null
  /** 进入当前状态的时刻（秒） */
  since: number | null
  /** 壳最近一次活体复核的时刻（秒）；「最近检测」就用它 */
  last_checked_at: number | null
  last_error: ServiceFault | null
  /** 只有 Bot 有；NapCat 恒 null */
  login: ServiceLogin | null
}

export interface ServiceStatus {
  bot: ServiceState
  napcat: ServiceState
  autostart_bot: boolean
  app_started_at: number | null
}

export interface CommandReply {
  accepted: boolean
  code: string | null
  message: string | null
}

/** 没有桌面壳（浏览器打开），或壳没注册这条命令。 */
export class ShellUnavailable extends Error {
  constructor(message = '桌面软件没有提供控制通道') {
    super(message)
    this.name = 'ShellUnavailable'
  }
}

/** 回包不符合契约：宁可报错，也不拿半截数据糊一个状态。 */
export class StatusInvalid extends Error {
  constructor(message = '读到的服务状态不完整') {
    super(message)
    this.name = 'StatusInvalid'
  }
}

interface TauriBridge {
  invoke?: (command: string, args?: unknown) => Promise<unknown>
  core?: { invoke?: (command: string, args?: unknown) => Promise<unknown> }
}

function bridges(): TauriBridge[] {
  const host = window as unknown as { __TAURI__?: TauriBridge; __TAURI_INTERNALS__?: TauriBridge }
  return [host.__TAURI__, host.__TAURI_INTERNALS__].filter(Boolean) as TauriBridge[]
}

/**
 * 壳是否声明支持服务控制（`service_status`）。
 *
 * 同样只认能力声明：WebView2 壳的 bridge 一直在，但没实现 `service_status` 时
 * 轮询每轮都会拿到 `command_not_implemented`，界面就该直接说「这一版没有启停控制」。
 */
export function hasShellBridge(): boolean {
  return shellSupports('service_status')
}

async function invoke<T>(command: string): Promise<T> {
  for (const bridge of bridges()) {
    const fn = bridge.core?.invoke ?? bridge.invoke
    if (typeof fn !== 'function') continue
    try {
      return (await fn(command)) as T
    } catch (error) {
      throw new ShellUnavailable(error instanceof Error ? error.message : undefined)
    }
  }
  throw new ShellUnavailable()
}

function toNumber(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value)) return null
  return value
}

function toStamp(value: unknown): number | null {
  const n = toNumber(value)
  if (n === null || n <= 0) return null
  // 壳可能给秒也可能给毫秒：>1e11 一律按毫秒折算成秒
  return n > 1e11 ? Math.round(n / 1000) : Math.round(n)
}

function toStr(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null
}

function normalizeFault(raw: unknown): ServiceFault | null {
  if (!raw || typeof raw !== 'object') return null
  const value = raw as Record<string, unknown>
  const code = toStr(value.code)
  if (!code) return null
  return {
    code,
    message: toStr(value.message) ?? '',
    at: toStamp(value.at),
  }
}

function normalizeLogin(raw: unknown): ServiceLogin | null {
  if (!raw || typeof raw !== 'object') return null
  const value = raw as Record<string, unknown>
  return { name: toStr(value.name), self_id: toStr(value.self_id) }
}

function normalizeState(raw: unknown, key: ServiceKey): ServiceState {
  if (!raw || typeof raw !== 'object') throw new StatusInvalid(`${key} 少了内容`)
  const value = raw as Record<string, unknown>
  const state = String(value.state ?? '')
  if (!RUN_STATES.includes(state as RunState)) throw new StatusInvalid(`${key}.state 不认识：${state || '(空)'}`)
  const owned = String(value.owned ?? 'none')
  return {
    state: state as RunState,
    owned: (OWNED.includes(owned as Owned) ? owned : 'none') as Owned,
    pid: toNumber(value.pid),
    port: toNumber(value.port),
    since: toStamp(value.since),
    last_checked_at: toStamp(value.last_checked_at),
    last_error: normalizeFault(value.last_error),
    login: key === 'bot' ? normalizeLogin(value.login) : null,
  }
}

const RUN_STATES: readonly RunState[] = ['stopped', 'starting', 'running', 'stopping', 'failed']
const OWNED: readonly Owned[] = ['owned', 'external', 'none']

/** 严格解析一帧 `service_status`；不合契约就抛 StatusInvalid。 */
export function normalizeStatus(raw: unknown): ServiceStatus {
  if (!raw || typeof raw !== 'object') throw new StatusInvalid()
  const value = raw as Record<string, unknown>
  const status: ServiceStatus = {
    bot: normalizeState(value.bot, 'bot'),
    napcat: normalizeState(value.napcat, 'napcat'),
    autostart_bot: value.autostart_bot === true,
    app_started_at: toStamp(value.app_started_at),
  }
  if (status.bot.state === 'running' && status.bot.owned === 'owned' && status.bot.port === null) {
    // 运行中却没有端口：壳自己都还没定，界面不能当「运行正常」展示
    throw new StatusInvalid('在运行，但读不到它用的端口')
  }
  return status
}

export async function fetchServiceStatus(): Promise<ServiceStatus> {
  const raw = await invoke<unknown>('service_status')
  return normalizeStatus(raw)
}

/** 发一条启停命令。回包永远是 {accepted}，拒绝时带 code/message。 */
export async function sendServiceCommand(command: ServiceCommand): Promise<CommandReply> {
  const raw = await invoke<unknown>(command)
  if (!raw || typeof raw !== 'object') throw new ShellUnavailable(`${command} 没有回包`)
  const value = raw as Record<string, unknown>
  const accepted = value.accepted === true
  return { accepted, code: toStr(value.code), message: toStr(value.message) }
}

// ---------------------------------------------------------------- 展示词

export const SERVICE_TITLE: Record<ServiceKey, string> = {
  bot: 'Bot 核心',
  napcat: 'NapCat',
}

/** 卡片上一个按钮的可用性：禁用时必须能说出原因。 */
export interface CardAction {
  show: boolean
  enabled: boolean
  reason: string
  label: string
}

export type Tone = 'success' | 'warning' | 'danger' | 'muted' | 'honey'

export interface StateView {
  label: string
  tone: Tone
  breathing: boolean
}

export function stateView(service: ServiceState, stalled: boolean): StateView {
  if (stalled) return { label: '状态获取失败', tone: 'muted', breathing: false }
  switch (service.state) {
    case 'stopped':
      return { label: '已停止', tone: 'muted', breathing: false }
    case 'starting':
      return { label: '启动中…', tone: 'honey', breathing: true }
    case 'stopping':
      return { label: '停止中…', tone: 'honey', breathing: true }
    case 'failed':
      return { label: '启动失败', tone: 'danger', breathing: false }
    default:
      return service.owned === 'external'
        ? { label: '运行中（不是本应用启动的，只读）', tone: 'warning', breathing: false }
        : { label: '运行中（应用启动）', tone: 'success', breathing: true }
  }
}

/** Bot 卡的 QQ 账号行：只用号，不显示、不编造昵称。 */
export function loginLine(service: ServiceState): string {
  if (service.state !== 'running') return '未连接 QQ（Bot 没在跑）'
  if (service.owned === 'external') return '账号未知（不是本应用启动的，不读取）'
  if (!service.login) return '账号不可用（未提供）'
  if (service.login.self_id) return `QQ 已登录：${service.login.self_id}`
  return '未连接 QQ（NapCat 未就绪）'
}

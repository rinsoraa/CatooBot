/**
 * 首启向导的壳接口（七个命令，字段名照 Chief 2026-11-11 的契约，不另改）：
 *
 *   setup_status()                    → {initialized, qq_exe_path, napcat_mode, napcat_custom_path, autostart_bot, root}
 *   probe_qq_exe()                    → {ok, path|null, source:"registry"|null}
 *   pick_qq_exe()                     → {ok, path|null}
 *   pick_napcat_dir()                 → {ok, path|null}
 *   validate_napcat_dir(path)         → {ok, missing: string[]}
 *   autostart_set(enabled)            → {ok, autostart_bot}
 *   setup_complete(payload)           → {ok}
 *
 * 另有契约外的 `quit_app()` → {ok}：只读/兜底页的「退出」用它让壳优雅退出
 * （`window.close()` 在 Tauri/wry 里关不掉进程，真窗口实测见 W-2）。
 *
 * 前端**没有任何文件系统权限**：拿到的路径只来自系统选择框或壳的探测结果。
 * 任何命令没注册/被 ACL 拒 → 抛 ShellMissing，界面显示「壳未提供 xxx」并禁用该动作，绝不编数据。
 */

import { reactive } from 'vue'

export type NapcatMode = 'builtin' | 'custom'

export interface SetupStatus {
  initialized: boolean
  qq_exe_path: string | null
  napcat_mode: NapcatMode
  napcat_custom_path: string | null
  autostart_bot: boolean
  root: string
}

export interface ProbeReply {
  ok: boolean
  path: string | null
  source: 'registry' | null
}

export interface PickReply {
  ok: boolean
  path: string | null
}

export interface ValidateReply {
  ok: boolean
  missing: string[]
}

export interface AutostartReply {
  ok: boolean
  autostart_bot: boolean
}

export interface CompletePayload {
  qq_exe_path: string
  napcat_mode: NapcatMode
  napcat_custom_path: string | null
  autostart_bot: boolean
}

export const SETUP_COMMANDS = {
  status: 'setup_status',
  probeQq: 'probe_qq_exe',
  pickQq: 'pick_qq_exe',
  pickNapcat: 'pick_napcat_dir',
  validateNapcat: 'validate_napcat_dir',
  autostart: 'autostart_set',
  complete: 'setup_complete',
  quit: 'quit_app',
} as const

export const COMMAND_LABEL: Record<string, string> = {
  setup_status: '读取初始化状态',
  probe_qq_exe: '自动找 QQ',
  pick_qq_exe: '选择 QQ 程序',
  pick_napcat_dir: '选择 NapCat 目录',
  validate_napcat_dir: '检查 NapCat 目录',
  autostart_set: '保存自动启动开关',
  setup_complete: '写入并完成',
  quit_app: '关闭软件',
}

/** 命令不存在 / 被拒 / 没连上壳。 */
export class ShellMissing extends Error {
  command: string

  constructor(command: string, message?: string) {
    super(message || `桌面软件没有提供 ${command}`)
    this.name = 'ShellMissing'
    this.command = command
  }
}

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

async function call<T>(command: string, args?: Record<string, unknown>): Promise<T> {
  const invoke = bridge()
  if (!invoke) throw new ShellMissing(command)
  try {
    return (await invoke(command, args)) as T
  } catch (cause) {
    throw new ShellMissing(command, cause instanceof Error ? cause.message : undefined)
  }
}

function str(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null
}

export async function fetchSetupStatus(): Promise<SetupStatus> {
  const raw = await call<Record<string, unknown>>(SETUP_COMMANDS.status)
  if (!raw || typeof raw !== 'object') throw new ShellMissing(SETUP_COMMANDS.status, '回包为空')
  const mode = raw.napcat_mode === 'custom' ? 'custom' : 'builtin'
  return {
    initialized: raw.initialized === true,
    qq_exe_path: str(raw.qq_exe_path),
    napcat_mode: mode,
    napcat_custom_path: str(raw.napcat_custom_path),
    autostart_bot: raw.autostart_bot !== false,
    root: str(raw.root) ?? '',
  }
}

export async function probeQq(): Promise<ProbeReply> {
  const raw = await call<Record<string, unknown>>(SETUP_COMMANDS.probeQq)
  return {
    ok: raw?.ok === true,
    path: str(raw?.path),
    source: raw?.source === 'registry' ? 'registry' : null,
  }
}

export async function pickQq(): Promise<PickReply> {
  const raw = await call<Record<string, unknown>>(SETUP_COMMANDS.pickQq)
  return { ok: raw?.ok === true, path: str(raw?.path) }
}

export async function pickNapcatDir(): Promise<PickReply> {
  const raw = await call<Record<string, unknown>>(SETUP_COMMANDS.pickNapcat)
  return { ok: raw?.ok === true, path: str(raw?.path) }
}

export async function validateNapcatDir(path: string): Promise<ValidateReply> {
  const raw = await call<Record<string, unknown>>(SETUP_COMMANDS.validateNapcat, { path })
  const missing = Array.isArray(raw?.missing) ? (raw.missing as unknown[]).map(String) : []
  return { ok: raw?.ok === true, missing }
}

export async function setAutostart(enabled: boolean): Promise<AutostartReply> {
  const raw = await call<Record<string, unknown>>(SETUP_COMMANDS.autostart, { enabled })
  return { ok: raw?.ok === true, autostart_bot: raw?.autostart_bot === true }
}

export async function completeSetup(payload: CompletePayload): Promise<boolean> {
  const raw = await call<Record<string, unknown>>(SETUP_COMMANDS.complete, { payload })
  return raw?.ok === true
}

/**
 * 关掉软件。**契约外的一条**：真窗口实测 `window.close()` 在 Tauri/wry 里只把 WebView 收掉、
 * 留下一个空白窗口、进程不退（W-2），所以关窗必须由壳做（`quit_app` → 优雅停机 + exit）。
 * 壳没提供这条命令时抛 ShellMissing，调用方退回 `window.close()` —— 不比现状更差。
 */
export async function quitApp(): Promise<boolean> {
  const raw = await call<Record<string, unknown>>(SETUP_COMMANDS.quit)
  return raw?.ok !== false
}

/** 界面对「初始化状态」的单一来源；拿不到壳就按已初始化处理，避免把浏览器用户锁在向导里。 */
export const setup = reactive({
  ready: false,
  available: true,
  initialized: true,
  qq_exe_path: null as string | null,
  napcat_mode: 'builtin' as NapcatMode,
  napcat_custom_path: null as string | null,
  autostart_bot: true,
  root: '',
  error: '',
})

export async function loadSetup(): Promise<void> {
  setup.ready = false
  try {
    const status = await fetchSetupStatus()
    setup.available = true
    setup.initialized = status.initialized
    setup.qq_exe_path = status.qq_exe_path
    setup.napcat_mode = status.napcat_mode
    setup.napcat_custom_path = status.napcat_custom_path
    setup.autostart_bot = status.autostart_bot
    setup.root = status.root
    setup.error = ''
  } catch (cause) {
    // 壳没有这条命令（旧壳/浏览器）：不当成「未初始化」，否则会把用户关进一个什么都点不动的向导
    setup.available = false
    setup.initialized = true
    setup.error = cause instanceof ShellMissing ? cause.message : '读不到初始化状态'
  } finally {
    setup.ready = true
  }
}

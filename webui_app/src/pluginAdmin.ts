/**
 * 插件管理（V35-08 片 1b）的前端适配层。
 *
 * 三条硬规矩，全都来自「界面不猜」：
 *   1. 文件不由页面上传：路径**只**来自壳命令 `pick_plugin_zip`（ACL 已声明）。
 *      没有壳（浏览器）→ 安装/更新按钮**不渲染**，不是禁用。
 *   2. 错误码只做映射，不吞、不自造；后端 `message` 是自由文本，**不上屏**。
 *   3. `pending_restart` / `version_changed` / `code_state` **只读后端**，
 *      界面不比较 `version` 与 `loaded_version`（QA 有静态门禁）。
 *
 * 后端两条会直接影响交互的硬约束（读源码得到，不是猜）：
 *   - `installer._require_disabled()`：**更新 / 回退 / 卸载都要求插件先停用**，
 *     否则 400 `plugin.must_disable_first`。所以三个动作都要先停用再执行。
 *   - `installer.uninstall()` 要求 `confirm === plugin_id`（字符串），
 *     不是布尔 → 卸载确认框必须让用户看见并接受这个 id。
 */

import { api, ApiError } from './api/client'
import { shellSupports } from './shell/caps'
import type {
  PluginImportResult,
  PluginMutationResult,
  PluginPreview,
} from './types'

/** 壳命令名（`desktop/src-tauri/src/main.rs` 已注册 + `permissions/desktop.toml` 已授权）。 */
export const PICK_PLUGIN_ZIP = 'pick_plugin_zip'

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

/**
 * 当前是否真的能打开文件选择器：决定安装/更新按钮**渲染与否**（不是 disabled）。
 *
 * 只认壳的**能力声明**（`shell/caps.ts`），不认「有没有 bridge」——WebView2 壳里
 * bridge 恒在，但没实现 `pick_plugin_zip` 时点下去只会得到 `command_not_implemented`。
 */
export function hasShellPicker(): boolean {
  return shellSupports(PICK_PLUGIN_ZIP)
}

export class ShellMissing extends Error {
  constructor(message = '这里没有文件选择器（浏览器直接打开时没有）') {
    super(message)
    this.name = 'ShellMissing'
  }
}

/**
 * 打开壳的系统文件选择框。取消 = 返回 null（不是错误）。
 *
 * 回包形状（桌面壳实测，`AppWebView.cs`）：`{path: string|null, cancelled: boolean}`。
 * 早先这里只认 `{ok:true, path}`，于是**真实选中的路径会被当成取消**——两种形状都接，
 * 且以 `cancelled` 为先后判定，避免旧壳/新壳任一形式静默丢结果。
 */
export async function pickPluginZip(): Promise<string | null> {
  const invoke = bridge()
  if (!invoke) throw new ShellMissing()
  let reply: unknown
  try {
    reply = await invoke(PICK_PLUGIN_ZIP)
  } catch (cause) {
    throw new ShellMissing(cause instanceof Error ? cause.message : undefined)
  }
  if (!reply || typeof reply !== 'object') throw new ShellMissing('没有拿到选择结果')
  const value = reply as Record<string, unknown>
  if (value.cancelled === true) return null
  // 旧形状：ok===false 表示没选；新形状没有 ok 字段，缺省视为「有结果」。
  if (value.ok === false) return null
  const path = typeof value.path === 'string' ? value.path.trim() : ''
  return path || null
}

// ------------------------------------------------------------------ HTTP

/** 预检：只解析不落盘。失败就停在原地（§3 四段流程的第 2 段）。 */
export function previewPlugin(path: string): Promise<PluginPreview> {
  return api.post<PluginPreview>('/plugins/preview', { path })
}

/**
 * 导入 = 安装 + 更新（D9「导入即更新」）。
 * `expectedSha256` 用预检回包的值，后端会比对：源被换过就 409 `plugin.source_changed`。
 */
export function importPlugin(
  path: string,
  expectedSha256: string,
  confirm = false,
): Promise<PluginImportResult> {
  return api.post<PluginImportResult>('/plugins/import', {
    path,
    expected_sha256: expectedSha256,
    confirm,
  })
}

export function rollbackPlugin(
  pluginId: string,
  version: string | null,
  confirm = false,
): Promise<PluginMutationResult> {
  const body: Record<string, unknown> = { confirm }
  if (version) body.version = version
  return api.post<PluginMutationResult>(`/plugins/${encodeURIComponent(pluginId)}/rollback`, body)
}

/** 卸载：`confirm` 必须是插件 id 字符串（后端逐字比对），不是布尔。 */
export function uninstallPlugin(pluginId: string): Promise<PluginMutationResult> {
  return api.post<PluginMutationResult>(`/plugins/${encodeURIComponent(pluginId)}/uninstall`, {
    confirm: pluginId,
  })
}

/** 停用：更新/回退/卸载的前置动作。`confirm` 用于「有在途回合」的情形。 */
export function disablePlugin(pluginId: string, confirm = true): Promise<unknown> {
  return api.post(`/plugins/${encodeURIComponent(pluginId)}/disable`, { confirm })
}

// ------------------------------------------------------------- 错误码 → 文案

/**
 * 只认后端码，**不用后端 message**（D31：message 里仍可能有异常原文；
 * 即便后端已脱敏，界面这一层也不该把自由文本直接贴上来）。
 * 不认识的码 → 通用话 + 原样保留码（可见即可诊断）。
 */
const COPY: Record<string, string> = {
  'plugin.must_disable_first': '这个插件还在启用中，需要先停用才能更新/回退/卸载。',
  'plugin.busy': '另一个插件操作正在进行，请等它结束再试。',
  'plugin.import_in_progress': '已经有一个导入在进行，请等它结束再试。',
  'plugin.in_flight': '插件正在处理一个回合，等它说完再试（不会丢消息）。',
  'plugin.no_backup': '这个插件没有可回退的备份版本。',
  'plugin.source_changed': '所选文件在预检之后被改动过，请重新选择并预检。',
  'plugin.backup_exists': '已存在同版本的旧备份，覆盖它需要再次确认。',
  'plugin.confirm_required': '这个操作需要显式确认。',
  'plugin.uninstall_bundled': '随包插件不能卸载（升级会带回来），只能停用。',
  'plugin.bundled_immutable': '随包插件不能更新或卸载，只能停用。',
  'plugin.reserved_id': '这个包用的名字是随软件自带插件保留的，不能安装。',
  'plugin.manifest_invalid': '这个包的说明信息不完整，不像是能用的插件包。',
  'plugin.zip_invalid': '这不是有效的插件压缩包（结构或 zip 格式不对）。',
  'plugin.archive_invalid': '这不是有效的插件压缩包（结构或 zip 格式不对）。',
  'plugin.source_too_large': '这个包超过大小上限。',
  'plugin.too_large': '这个包超过大小上限。',
  'plugin.dependency_missing': '缺少依赖的插件，先装依赖再装它。',
  'plugin.id_conflict': '这个插件跟已装的重名了，装不进去。',
  'plugin.version_conflict': '版本冲突：这个包和已安装版本的关系不被允许。',
  'plugin.update_downgrade': '新包版本低于已安装版本，请改用回退。',
  'plugin.path_invalid': '所选路径不可用（必须是不含符号链接的绝对路径）。',
  'plugin.not_found': '找不到这个插件。',
  'plugin.persist_failed': '写入启用清单失败，操作已回滚。',
  'plugin.install_failed': '写入插件目录失败，安装目录未改动（详见「后台日志」）。',
  'plugin.update_failed': '替换插件目录失败，旧版本仍在（详见「后台日志」）。',
  'plugin.rollback_failed': '回退失败，安装目录未改动（详见「后台日志」）。',
  'plugin.release_failed': '停用旧版本失败，插件仍在运行（详见「后台日志」）。',
  'plugin.restart_required': '这个插件的新版本换了内容，必须重启软件才能启用。',
  'plugin.load_failed': '插件加载失败。',
  'plugin.preview_failed': '预检失败，没有安装任何东西。',
}

export interface PluginActionError {
  /** 后端错误码（没有就是 null） */
  code: string | null
  /** 界面自己的中文说明（**不含后端 message**） */
  text: string
  /** HTTP 状态，便于区分 4xx 业务失败与连接失败 */
  status: number | null
}

export function describePluginError(cause: unknown): PluginActionError {
  if (cause instanceof ApiError) {
    const code = cause.code || null
    const known = code ? COPY[code] : undefined
    return {
      code,
      text: known ?? (code ? `操作未成功（${code}）` : '操作未成功'),
      status: cause.status,
    }
  }
  if (cause instanceof ShellMissing) {
    return { code: null, text: cause.message, status: null }
  }
  return { code: null, text: '操作没成功（原因没给，到「后台日志」看看）', status: null }
}

/**
 * 只有码、没有 HTTP 错误对象时（例如 `preview.blocked.code`）用它取文案。
 * 不认识的码 → 通用话 + 原样保留码。
 */
export function copyForCode(code: string): string {
  const known = COPY[code]
  return known ?? `这个包不能安装（${code}）`
}

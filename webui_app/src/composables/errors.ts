/**
 * 读失败的「人话」：可见区只留一句，机器原文收进折叠的「技术细节」。
 *
 * 与设置页保存失败（V12-DEF-11）同一口径：后端 `message` 可能是 HTTP 原文、
 * 内部字段名或错误链接，这类东西一律不上屏；用户想追原因再展开看。
 *
 * 写操作（改设置、启停、归档表情这类）用的是 toast，撑不开折叠区，所以
 * 那里只上「一句人话」，机器原文只留一行到控制台——`reportWriteFailure` 统一这条口径。
 */

import { ApiError } from '../api/client'
import { toast } from './toast'

export interface ExplainedError {
  /** 可见区那一句。 */
  text: string
  /** 折叠区里的机器原文；为空则不显示折叠。 */
  detail: string
}

export interface ErrorFacts {
  message?: string | null
  code?: string | null
  status?: number | null
}

/** 把一次读失败拆成「一句人话」+「机器原文」。 */
export function explainReadError(facts: ErrorFacts): ExplainedError {
  const status = typeof facts.status === 'number' ? facts.status : null
  const code = (facts.code ?? '').trim()
  const message = (facts.message ?? '').trim()

  const detail = [status && status > 0 ? `HTTP ${status}` : '', code, message]
    .filter((line) => line && line.trim())
    .join('\n')

  return { text: humanForRead(status, code), detail }
}

function humanForRead(status: number | null, code: string): string {
  if (status === 0 || code === 'network.error') {
    return '连不上 CatooBot，可能它正在重启。等几秒再点「再试一次」。'
  }
  if (status === 401) return '登录状态过期了，关掉软件重新打开就能恢复。'
  if (status === 403) return '现在没有权限看这部分内容。'
  if (status === 404) return '要找的内容不在了，可能已经被删掉。'
  if (status === 409) return '数据刚在别处被改过，点「再试一次」刷新一下。'
  if (status === 429) return '读取太频繁了，稍等一会儿再试。'
  if (status !== null && status >= 500) {
    return '罐头这边读数据时出错了，可以再试一次；一直不行就到「后台日志」看原因。'
  }
  if (code === 'validation.failed') return '刚才的条件不合法，换个条件再试。'
  return '这次没读出来，可以点「再试一次」；一直不行就到「后台日志」看原因。'
}

/** 写操作失败（改设置、静音群、清空上下文这类）的可见一句话。 */
export function humanForWrite(code: string, status: number | null): string {
  if (status === 0 || code === 'network.error') {
    return '连不上 CatooBot，可能它正在重启。等几秒再试一次。'
  }
  if (status === 401) return '登录状态过期了，关掉软件重新打开再试。'
  if (status === 403) return '现在没有权限改这个。'
  if (status === 404) return '要改的东西不在了，可能已经被删掉。刷新一下再看看。'
  if (status === 409) return '别处刚改过这条，刷新一下再改。'
  if (status === 429) return '操作太频繁了，稍等一会儿再试。'
  if (code === 'validation.failed') return '填的值不合法，这次没有保存。'
  if (status !== null && status >= 500) {
    return '罐头这边没有处理成功，可以再试一次；一直不行就到「后台日志」看原因。'
  }
  return '这次没有改成功，可以再试一次；一直不行就到「后台日志」看原因。'
}

/** 一次写失败的拆分：`text` 给可见区，`detail` 只给控制台。 */
export interface WriteFailure {
  text: string
  detail: string
}

/**
 * 把写失败拆成「一句人话」+「机器原文」。
 *
 * `fallback` 是这一处的场景话（比如「这张表情没有改成功」），认不出错误码时用它；
 * 认得出状态码时按 `humanForWrite` 分档，避免十处各写一套。非 HTTP 错误（壳命令、
 * 网络异常）原文进 detail，不上面。
 */
export function explainWriteFailure(error: unknown, fallback: string): WriteFailure {
  if (!(error instanceof ApiError)) {
    const detail = error instanceof Error ? error.message : String(error ?? '')
    return { text: fallback, detail: detail.trim() }
  }
  const { detail } = explainReadError({
    message: error.message,
    code: error.code,
    status: error.status,
  })
  return { text: humanForWrite(error.code, error.status), detail }
}

/**
 * 写操作失败的统一上报：toast 上只放一句人话，机器原文进控制台。
 *
 * `tag` 是这个页面在控制台里的前缀（`chat`、`stickers`…），排障时好定位。
 */
export function reportWriteFailure(error: unknown, fallback: string, tag: string): void {
  const failure = explainWriteFailure(error, fallback)
  if (failure.detail) console.warn(`[${tag}] 操作失败：`, failure.detail)
  toast(failure.text, 'error')
}

/**
 * 软件内发消息失败的可见人话。
 *
 * 两种业务码要说人話而不是照搬错误码：不认识这个 QQ 号、她还没准备好接话。
 * 其余仍按状态码分档，机器原文只进 `detail`（页面上折叠显示）。
 */
export function explainChatSend(error: unknown): WriteFailure {
  const fallback = '这次没有发出去，可以再试一次；一直不行就到「后台日志」看原因。'
  const failure = explainWriteFailure(error, fallback)
  if (!(error instanceof ApiError)) return failure
  if (error.code === 'desktop.unknown_person') {
    return {
      text: '软件还不认识这个 QQ 号。先在「设置」里把你自己绑成核心好友，再回来说话。',
      detail: failure.detail,
    }
  }
  if (error.code === 'desktop.not_ready') {
    return { text: '她这会儿还没准备好接话，等一会儿再试。', detail: failure.detail }
  }
  if (error.status === 403) {
    return { text: '这次发送没被受理，刷新一下软件再试。', detail: failure.detail }
  }
  if (error.status === 404) {
    // 老版本 Core 没有这条入口：说清是「还没装上」，不是用户点错了。
    return { text: '这一版还没有软件内发送，等软件更新后再试。', detail: failure.detail }
  }
  return failure
}

/**
 * 新前端唯一的 HTTP 出口（与旧 `webui/src/api/client.ts` 独立实现，不互相引用）。
 *
 * 约定与后端一致：`{ok,data,meta}` / `{ok,error:{code,message,field,detail}}`；
 * 写操作带 `X-CSRF-Token`；同源 cookie 用 `credentials: 'include'`。
 * 页面不写 fetch、不写 CSRF、不自己拼错误文案。
 */

export const API_BASE = '/api/v1'

export class ApiError extends Error {
  readonly status: number
  readonly code: string
  readonly field?: string
  readonly detail?: unknown

  constructor(status: number, body: { code?: string; message?: string; field?: string; detail?: unknown }) {
    super(body.message || `请求失败（HTTP ${status}）`)
    this.name = 'ApiError'
    this.status = status
    this.code = body.code || 'internal.error'
    if (body.field !== undefined) this.field = body.field
    this.detail = body.detail
  }

  get isUnauthorized(): boolean {
    return this.status === 401
  }
}

export interface RequestOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'
  body?: unknown
  query?: Record<string, string | number | boolean | undefined | null>
  signal?: AbortSignal
  /** 401 时不触发全局登出（用于登录前探测会话）。 */
  skipAuthHandler?: boolean
}

const MUTATING = new Set(['POST', 'PUT', 'PATCH', 'DELETE'])

function buildUrl(path: string, query?: RequestOptions['query']): string {
  const url = path.startsWith('/') ? `${API_BASE}${path}` : `${API_BASE}/${path}`
  if (!query) return url
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null || value === '') continue
    search.set(key, String(value))
  }
  const encoded = search.toString()
  return encoded ? `${url}?${encoded}` : url
}

class ApiClient {
  private csrfToken = ''
  private unauthorizedHandler: (() => void) | null = null

  setCsrf(token: string): void {
    this.csrfToken = token
  }

  clearCsrf(): void {
    this.csrfToken = ''
  }

  onUnauthorized(handler: (() => void) | null): void {
    this.unauthorizedHandler = handler
  }


  async qqAvatarGeneration(signal: AbortSignal): Promise<string> {
    const response = await fetch(API_BASE + '/identity/qq-avatar', {
      method: 'HEAD', credentials: 'same-origin', mode: 'same-origin', redirect: 'error',
      cache: 'no-store', referrerPolicy: 'no-referrer', signal,
    })
    const stamp = response.headers.get('X-Avatar-Generation') ?? ''
    return response.status === 200 && /^[a-f0-9]{32}$/.test(stamp) ? stamp : ''
  }

  async qqAvatar(stamp: string, signal: AbortSignal): Promise<Blob | null> {
    const response = await fetch(API_BASE + '/identity/qq-avatar', {
      method: 'GET', credentials: 'same-origin', mode: 'same-origin', redirect: 'error',
      cache: 'no-store', referrerPolicy: 'no-referrer', signal,
      headers: { 'X-Avatar-Generation': stamp, Accept: 'image/jpeg, image/png' },
    })
    if (response.status !== 200 || response.headers.get('X-Avatar-Generation') !== stamp) return null
    const size = Number(response.headers.get('Content-Length') ?? '0')
    if (!Number.isInteger(size) || size < 32 || size > 262144) return null
    const blob = await response.blob()
    if (!['image/jpeg', 'image/png'].includes(blob.type) || blob.size !== size) return null
    return blob
  }
  async request<T>(path: string, options: RequestOptions = {}): Promise<T> {
    const method = options.method ?? 'GET'
    const headers: Record<string, string> = { Accept: 'application/json' }
    if (options.body !== undefined) headers['Content-Type'] = 'application/json'
    if (MUTATING.has(method) && this.csrfToken) headers['X-CSRF-Token'] = this.csrfToken

    let response: Response
    try {
      response = await fetch(buildUrl(path, options.query), {
        method,
        headers,
        credentials: 'include',
        body: options.body === undefined ? undefined : JSON.stringify(options.body),
        signal: options.signal,
      })
    } catch (error) {
      if (error instanceof DOMException && error.name === 'AbortError') throw error
      throw new ApiError(0, {
        code: 'network.error',
        message: '无法连接到 CatooBot 服务，请确认程序仍在运行',
        detail: error instanceof Error ? error.message : String(error),
      })
    }

    return this.settle<T>(response, options)
  }

  /**
   * 上传：`multipart/form-data`，其余与 JSON 请求同一套（CSRF 头、cookie、错误信封）。
   *
   * **不设 `Content-Type`**：边界的写法由浏览器自己生成，手写必然是错的。
   */
  async postForm<T>(path: string, form: FormData, options: RequestOptions = {}): Promise<T> {
    const headers: Record<string, string> = { Accept: 'application/json' }
    if (this.csrfToken) headers['X-CSRF-Token'] = this.csrfToken
    let response: Response
    try {
      response = await fetch(buildUrl(path, options.query), {
        method: 'POST',
        headers,
        credentials: 'include',
        body: form,
        signal: options.signal,
      })
    } catch (error) {
      if (error instanceof DOMException && error.name === 'AbortError') throw error
      throw new ApiError(0, {
        code: 'network.error',
        message: '无法连接到 CatooBot 服务，请确认程序仍在运行',
        detail: error instanceof Error ? error.message : String(error),
      })
    }
    return this.settle<T>(response, options)
  }

  private async settle<T>(response: Response, options: RequestOptions): Promise<T> {
    let payload: unknown = null
    const text = await response.text()
    if (text) {
      try {
        payload = JSON.parse(text)
      } catch {
        payload = null
      }
    }

    const failure = payload as { ok?: boolean; error?: { code?: string; message?: string; field?: string; detail?: unknown } } | null
    if (!response.ok || failure?.ok === false) {
      const body = failure?.error
        ? failure.error
        : { code: 'internal.error', message: `请求失败（HTTP ${response.status}）` }
      const error = new ApiError(response.status, body)
      if (error.isUnauthorized && !options.skipAuthHandler) this.unauthorizedHandler?.()
      throw error
    }

    if (payload === null) return undefined as T
    return (payload as { data: T }).data
  }

  get<T>(path: string, options: Omit<RequestOptions, 'method' | 'body'> = {}): Promise<T> {
    return this.request<T>(path, { ...options, method: 'GET' })
  }

  post<T>(path: string, body?: unknown, options: RequestOptions = {}): Promise<T> {
    return this.request<T>(path, { ...options, method: 'POST', body })
  }

  patch<T>(path: string, body?: unknown, options: RequestOptions = {}): Promise<T> {
    return this.request<T>(path, { ...options, method: 'PATCH', body })
  }

  put<T>(path: string, body?: unknown, options: RequestOptions = {}): Promise<T> {
    return this.request<T>(path, { ...options, method: 'PUT', body })
  }

  del<T>(path: string, options: RequestOptions = {}): Promise<T> {
    return this.request<T>(path, { ...options, method: 'DELETE' })
  }
}

export const api = new ApiClient()

/** 后端 message 优先：它就是给用户看的话。 */
export function errorMessage(error: unknown): string {
  if (error instanceof Error) return error.message
  return '发生未知错误'
}

export function errorCode(error: unknown): string | null {
  return error instanceof ApiError ? error.code : null
}

export function isNotFound(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404
}

export function isConflict(error: unknown): boolean {
  return error instanceof ApiError && error.status === 409
}

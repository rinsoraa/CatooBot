/**
 * 每个数据块一个 slice：自己的 loading / error / data，失败不拖垮整屏。
 * 「加载 / 空 / 错误」三态因此可以逐卡呈现，而不是全屏遮罩。
 */

import { ref, type Ref } from 'vue'
import { ApiError, errorMessage, errorCode } from '../api/client'

export interface Slice<T> {
  data: Ref<T | null>
  loading: Ref<boolean>
  error: Ref<string | null>
  code: Ref<string | null>
  status: Ref<number | null>
  load: () => Promise<void>
}

export function createSlice<T>(loader: (signal: AbortSignal) => Promise<T>, initial: T | null = null): Slice<T> {
  const data = ref(initial) as Ref<T | null>
  const loading = ref(false)
  const error = ref<string | null>(null)
  const code = ref<string | null>(null)
  const status = ref<number | null>(null)
  let controller: AbortController | null = null

  async function load(): Promise<void> {
    controller?.abort()
    controller = new AbortController()
    loading.value = true
    error.value = null
    code.value = null
    status.value = null
    try {
      data.value = await loader(controller.signal)
    } catch (cause) {
      if (cause instanceof DOMException && cause.name === 'AbortError') return
      error.value = errorMessage(cause)
      code.value = errorCode(cause)
      status.value = cause instanceof ApiError ? cause.status : null
    } finally {
      loading.value = false
    }
  }

  return { data, loading, error, code, status, load }
}

export function loadAll(slices: { load: () => Promise<void> }[]): Promise<unknown> {
  return Promise.allSettled(slices.map((slice) => slice.load()))
}

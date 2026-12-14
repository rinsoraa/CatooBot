/**
 * 登录态的单一来源（壳驱动）。
 *
 * 两个地方都要看这个状态：
 *   - 服务卡：NapCat 停着的时候也要说「上次登录：账号 X」，不能假装没有这回事；
 *   - 扫码块：在线就不再出码，不在线（含「上次登录过但当前不确定」）就要出码。
 * 所以放成一个模块级响应式单例，谁要谁读，取数只走 `refreshNapcatLogin()`。
 *
 * 不猜：壳没有 `napcat_login_state` → `available=false`，界面如实说明看不到。
 */
import { reactive } from 'vue'
import { fetchLoginState, loginAtLabel, type NapcatLogin } from '../napcat'

export const napcatLogin = reactive({
  /** 至少成功读过一次 */
  read: false,
  /** 壳有没有这条命令（浏览器 / 旧包为 false） */
  available: true,
  /** 读失败的原因（命令在但回包不合契约时） */
  error: '',
  value: null as NapcatLogin | null,
})

let inflight: Promise<void> | null = null

/** 读一次；并发调用合并成一次（2s 轮询 + 手动刷新不会互相打架）。 */
export async function refreshNapcatLogin(): Promise<void> {
  if (inflight) return inflight
  inflight = (async () => {
    try {
      const reply = await fetchLoginState()
      if (!reply.ok) {
        napcatLogin.available = false
        napcatLogin.error = reply.error
        return
      }
      napcatLogin.available = true
      napcatLogin.error = ''
      napcatLogin.value = reply.value
      napcatLogin.read = true
    } finally {
      inflight = null
    }
  })()
  return inflight
}

/** 「上次登录：账号 2934257196（今天 02:41）」；没有就空串。 */
export function lastLoginLabel(value: NapcatLogin | null): string {
  if (!value) return ''
  const id = value.lastSelfId ?? ''
  const at = loginAtLabel(value.lastLoginAtMs)
  if (!id) return ''
  return at ? `账号 ${id}（${at}）` : `账号 ${id}`
}

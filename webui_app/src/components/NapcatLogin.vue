<script setup lang="ts">
/**
 * NapCat 扫码登录块：应用内直接出二维码，扫完自动收起。
 *
 * 数据只来自壳的两条只读命令：
 *   `napcat_qrcode()`      → 读 `<napcat 目录>\cache\qrcode.png`
 *   `napcat_login_state()` → 登录态（见 napcat.ts 的四种 mode）
 * 界面不读 config、不碰 token、不自己连 NapCat；拿不到就说清为什么，绝不显示空框。
 *
 * **只在「确认在线」时收码**（维护者 2026-11-12 真机 bug：重开软件点启动 NapCat 直接显示
 * 「账号在线」、没有扫码步骤——因为旧判定只等于「配置文件存在」）。现在：
 *   online → 才显示「账号 X 在线」并且不要图；
 *   last   → 显示「上次登录过：账号 X」，**照样出码**，因为那个登录态不保证现在还在；
 *   out / unknown → 出码，并如实说不知道什么。
 *
 * 只在「本应用启动的 NapCat 正在运行」时挂载（外部实例不显示，避免显示别人的码）。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { fetchQrcode, openNapcatPanel, type NapcatQrcode } from '../napcat'
import { lastLoginLabel, napcatLogin, refreshNapcatLogin } from '../composables/napcatLogin'
import { clockTime } from '../composables/format'

const props = withDefaults(
  defineProps<{
    /** service_status 里已经读到的 QQ 号（壳没给就 null） */
    selfId?: string | null
    /** 轮询间隔，默认 2 秒 */
    intervalMs?: number
  }>(),
  { selfId: null, intervalMs: 2000 },
)

const qr = ref<NapcatQrcode | null>(null)
const problem = ref('')
const reading = ref(false)
const lastReadAt = ref(0)

let timer: number | undefined
let stopped = false

const login = computed(() => napcatLogin.value)
const mode = computed(() => login.value?.mode ?? 'unknown')
const online = computed(() => mode.value === 'online')
const onlineId = computed(() => login.value?.selfId ?? props.selfId ?? '')

const qrUpdated = computed(() => (qr.value?.mtimeMs ? clockTime(qr.value.mtimeMs / 1000) : ''))
const hasImage = computed(() => Boolean(qr.value?.present && qr.value.src))

/** 一句话说清当前登录态（在线时另有一段更细的来源说明）。 */
const stateLine = computed(() => {
  // 壳给的补充说明（例如「只存了加密记录，读不出账号名」）优先照说，别把不确定性藏起来。
  const detail = login.value?.detail ?? ''
  if (mode.value === 'last') {
    const label = lastLoginLabel(login.value)
    const base = label
      ? `上次登录过：${label}；那个登录态不保证现在还在。`
      : '上次登录过；那个登录态不保证现在还在。'
    return detail ? `${base} ${detail}` : base
  }
  if (mode.value === 'out') return '没登录过。用手机 QQ 扫下面的码。'
  if (mode.value === 'unknown') return '读不到现在的登录状态，只能靠二维码判断。'
  return ''
})

/** 在线时的判定来源：Core 的连接比「配置文件存在」硬。 */
const onlineBasis = computed(() => {
  const basis = login.value?.basis ?? ''
  if (basis === 'onebot') return '她的连接确认过'
  if (basis === 'config_file') return '按上次登录的记录判定'
  return ''
})

/**
 * 最坑的那条坑（2026-11-12 真机踩过）：手机 QQ 提示「登录成功」，软件里却一直不出「在线」。
 * 原因是 NapCat 登录成功了但没连上 Core（`onebot11_<self_id>.json` 里没有指向
 * Core OneBot 反向 WS 地址的 websocketClient；地址与端口由 Core 的有效配置决定，
 * 默认 `ws://127.0.0.1:8080/onebot/v11/ws`），于是 Core 的 `qq.online` 一直是 false。
 * 用户看不到这层，只会以为「我没扫上」，然后反复扫码（第二次必然提示二维码已失效）。
 */
const notConnectedHint = computed(() => {
  if (online.value) return ''
  if (mode.value === 'last') {
    return '手机 QQ 已经提示登录成功、这里却没变成「在线」？那多半是登录成功了但两边还没接上，不是你没扫上——别再重复扫码，那张码已经失效了。'
  }
  if (mode.value === 'unknown') {
    return '手机 QQ 已经提示登录成功、这里却读不到判定？可能是软件还没完全起来，或者两边还没接上（同样不是扫码失败）。'
  }
  return ''
})

async function read(): Promise<void> {
  if (reading.value || stopped) return
  reading.value = true
  try {
    await refreshNapcatLogin()
    lastReadAt.value = Math.floor(Date.now() / 1000)
    if (!napcatLogin.available) {
      problem.value = napcatLogin.error
      return
    }
    problem.value = ''
    if (online.value) {
      // 确认在线就不再要图，省掉每 2 秒读一次 PNG
      qr.value = null
      return
    }
    const code = await fetchQrcode()
    if (!code.ok) {
      problem.value = code.error
      return
    }
    qr.value = code.value
  } finally {
    reading.value = false
  }
}

function start(): void {
  stopped = false
  void read()
  timer = window.setInterval(() => {
    if (document.hidden) return
    void read()
  }, Math.max(500, props.intervalMs))
}

onMounted(start)
onUnmounted(() => {
  stopped = true
  window.clearInterval(timer)
})

async function manualRefresh(): Promise<void> {
  await read()
}

/**
 * 壳给的登录阶段（新壳有、旧壳没有）→ 一句人话。
 *
 * 壳只在 `waiting_qr` 时给图，其余阶段 `present:false`。**这九种不是同一种情况**：
 * 「还没生成」「已经扫了等确认」「码过期了」「登录失败」「在用别人的 NapCat」，
 * 对用户来说要做的事完全不同，糊成一句「二维码还没生成」就等于让他干等或反复扫废码。
 */
const QR_STATE_TEXT: Record<string, string> = {
  not_running: 'NapCat 没在运行。先点上面的「启动 NapCat」。',
  unconfigured: 'NapCat 还没配置好。先点上面的「启动 NapCat」把它跑起来。',
  external: '现在用的是你自己装的那份 NapCat，这里不显示它的登录码。',
  starting: 'NapCat 正在启动，待扫的码马上就会出来…',
  waiting_qr: '请用手机 QQ 扫码。',
  awaiting_confirmation: '已经扫到了，等手机上点确认。',
  logged_in: '已经登录，不用再扫码。',
  qr_expired: '这张码过期了。重新点一次上面的「启动 NapCat」换一张。',
  login_failed: '登录没成功。重新点一次上面的「启动 NapCat」再试。',
}

/** 给画面用的一句话：拿不到图时也要有原因（不写内部目录，说人话）。 */
const emptyReason = computed(() => {
  if (problem.value) return problem.value
  const state = qr.value?.state ?? ''
  if (state && QR_STATE_TEXT[state]) return QR_STATE_TEXT[state]
  // 旧壳没有 state：只能说「还没拿到」，不猜是哪一种
  return '还没拿到待扫的码：NapCat 可能刚启动、码还没生成。稍等一下，或者点「刷新二维码」。'
})

/** 双保险上钮：码可能只在 NapCat 自己的面板/终端里，这里直接把面板打开。 */
const openingPanel = ref(false)
const panelProblem = ref('')

async function openPanelForScan(): Promise<void> {
  if (openingPanel.value) return
  openingPanel.value = true
  panelProblem.value = ''
  try {
    const result = await openNapcatPanel()
    if (!result.ok) panelProblem.value = `打不开面板：${result.error}`
    else if (result.opened === false) {
      panelProblem.value =
        result.reason === 'napcat_not_running'
          ? 'NapCat 还没在运行，先点「启动 NapCat」。'
          : '面板没有打开，可以再试一次。'
    }
  } finally {
    openingPanel.value = false
  }
}
</script>

<template>
  <section class="login-block" data-test="napcat-login" :data-login-mode="mode">
    <p v-if="online" class="online" data-test="napcat-online">
      <span class="dot" aria-hidden="true" />
      账号 <span class="mono">{{ onlineId || '（号码未核实）' }}</span> 在线
      <span v-if="onlineBasis" class="caption faint">· {{ onlineBasis }}</span>
    </p>

    <template v-else>
      <p v-if="stateLine" class="state-line" :class="{ warn: mode === 'last' }" data-test="napcat-login-state">
        {{ stateLine }}
      </p>
      <p v-if="notConnectedHint" class="state-line warn note" data-test="napcat-not-connected-hint">
        {{ notConnectedHint }}
      </p>
      <div class="qr-row">
        <img
          v-if="hasImage"
          class="qr"
          :src="qr?.src"
          alt="NapCat 登录二维码"
          data-test="napcat-qrcode"
        />
        <div v-else class="qr-placeholder" data-test="napcat-qrcode-missing">
          <span class="caption">二维码还没生成</span>
        </div>

        <div class="qr-side">
          <p v-if="hasImage" class="caption">二维码更新于 {{ qrUpdated }} · 请用手机 QQ 扫码</p>
          <p v-else class="caption">{{ emptyReason }}</p>
          <p v-if="panelProblem" class="caption problem">{{ panelProblem }}</p>
          <div class="row">
            <button
              class="btn btn-primary btn-sm"
              data-test="napcat-qr-refresh"
              :disabled="reading"
              @click="manualRefresh"
            >
              {{ reading ? '正在读…' : '刷新二维码' }}
            </button>
            <button
              class="btn btn-secondary btn-sm"
              data-test="napcat-open-panel-for-scan"
              :disabled="openingPanel"
              @click="openPanelForScan"
            >
              {{ openingPanel ? '正在打开…' : '打开 NapCat 面板' }}
            </button>
          </div>
          <p class="caption faint">
            {{ hasImage ? '每 2 秒自动刷新；扫码成功后这里会变成「账号在线」。' : '码一生成就会显示在这里，不用去别处找。' }}
          </p>
        </div>
      </div>
    </template>
  </section>
</template>

<style scoped>
.login-block {
  border-top: 1px dashed var(--ct-border);
  padding-top: var(--ct-space-3);
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
}
.state-line {
  margin: 0;
  font-size: var(--ct-text-body-s);
  color: var(--ct-ink-muted);
}
.state-line.warn {
  color: var(--ct-warning-ink);
}
.state-line.note {
  padding: var(--ct-space-2) var(--ct-space-3);
  border-radius: var(--ct-radius-sm);
  background: var(--ct-warning-soft);
  border: 1px dashed var(--ct-border-strong);
  line-height: 1.55;
}
.qr-row {
  display: flex;
  gap: var(--ct-space-3);
  align-items: flex-start;
  flex-wrap: wrap;
}
.qr,
.qr-placeholder {
  width: 156px;
  height: 156px;
  border-radius: var(--ct-radius-xs);
  border: 1px solid var(--ct-border);
  background: var(--ct-surface-sunken);
  object-fit: contain;
  flex: 0 0 auto;
}
.qr-placeholder {
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--ct-space-2);
  text-align: center;
}
.qr-side {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
  min-width: 0;
  flex: 1 1 180px;
}
.qr-side p {
  margin: 0;
}
.problem {
  color: var(--ct-warning-ink);
}
.faint {
  color: var(--ct-ink-faint);
}
.online {
  display: flex;
  align-items: center;
  gap: var(--ct-space-2);
  margin: 0;
  flex-wrap: wrap;
  color: var(--ct-success-ink);
  font-size: var(--ct-text-body-s);
}
.dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--ct-success-ink);
}
.row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--ct-space-2);
}
</style>

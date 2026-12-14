<script setup lang="ts">
/**
 * QQ 连接：**两个真相源并排说，谁也不替谁圆场。**
 *
 * 1. 壳的只读命令 `qq_connection_state`（`MainWindow.AppMode.cs:177` 的投影）：
 *    core / napcat / process_alive / child_pid / qq_session / account / onebot / onebot_probe /
 *    napcat_started_at / last_error。**登录/在线的判据是 `qq_session`（`LoggedIn`/`Online` 都算在线），
 *    不是「NapCat 进程在不在」。**
 * 2. Core 的 `/overview.qq.online`（→ `bot.is_connected` → `adapter.connected`）与 `self_id`：
 *    这才是链路真相（QQ聊天 2026-11-23 定位）。
 *
 * `runtime.onebot` 那段读的是 `bot.onebot_gateway`（Phase-13 沙箱外站网关，默认关闭、无 env 映射），
 * 本基线恒 `disabled`，**不能用它判 QQ 离线**——页面上照原样显示，但标清「本版本不适用」。
 *
 * 界面不自己探端口、不拼 URL、不显示 token。壳没有这条命令时退回 `napcat_probe` + `napcat_login_state`。
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import SectionCard from '../components/SectionCard.vue'
import StateBlock from '../components/StateBlock.vue'
import StatusDot from '../components/StatusDot.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import NapcatLoginBlock from '../components/NapcatLogin.vue'
import { api } from '../api/client'
import { createSlice } from '../composables/slice'
import { onRefresh } from '../composables/hotkeys'
import { useNapcatService } from '../composables/botService'
import { toast } from '../composables/toast'
import { compactNumber, relativeTime, text } from '../composables/format'
import {
  clearNapcatLogin,
  fetchLoginState,
  loginAtLabel,
  openNapcatPanel,
  openServicePanel,
  probeNapcat,
  type NapcatLogin,
} from '../napcat'
import { hasShell, invokeShell } from '../shell/command'
import { capsVersion, shellSupports } from '../shell/caps'
import type { CredentialRow, OverviewData, RuntimeData } from '../types'

/** 壳的 `qq_connection_state` 回包（只读投影，字段沿用壳的 snake_case）。 */
interface QqConnectionState {
  source?: string
  core?: string
  napcat?: string
  process_alive?: boolean | null
  child_pid?: number | null
  qq_session?: string
  account?: string | null
  onebot?: string
  onebot_probe?: string
  napcat_started_at?: string | null
  last_error?: string | null
  note?: string
}

const runtime = createSlice<RuntimeData>((signal) => api.get('/runtime', { signal }))
/**
 * Core 侧的**真相源**（QQ聊天 2026-11-23 定）：`/overview.qq.online` → `bot.is_connected` → `adapter.connected`，
 * `self_id` → `adapter.self_id`。`runtime.onebot` 那段读的是 `bot.onebot_gateway`（Phase-13 沙箱外站网关，
 * 默认关闭），在本基线恒 `disabled`，**不能用它判 QQ 离线**。
 */
const overview = createSlice<OverviewData>((signal) => api.get('/overview', { signal }))
const credentials = createSlice<{ items: CredentialRow[]; domains: string[] }>((signal) =>
  api.get('/credentials', { signal }),
)

const shellPresent = ref(hasShell())
/**
 * 右上角按钮：**跳 NapCat 的 WebUI**（维护者 2026-11-26 定），不再弹独立的扫码窗口。
 * 只认能力声明——壳没说能做就不画按钮，别给一个点了会报错的假入口。
 * 老壳只有 `open_service_panel` 的话仍然可用（那时按钮打开的就是旧面板）。
 */
const canOpenPanel = computed(() => {
  capsVersion.value // 依赖能力声明版本：壳声明到位后按钮自己出现
  return shellSupports('open_napcat_panel') || shellSupports('open_service_panel')
})
const panelOpensWebUi = computed(() => {
  capsVersion.value
  return shellSupports('open_napcat_panel')
})
/**
 * 二维码就地显示在「QQ 连接」页（同一天定的）：不再有单独的扫码窗口。
 * 壳得先声明 `napcat_qrcode`——那是「读它自己 cache 里的码」的只读命令；
 * 没这条命令就整块不出现，不画一个没有内容的空框。
 */
const canReadQr = computed(() => {
  capsVersion.value
  return shellSupports('napcat_qrcode')
})
const shellState = ref<QqConnectionState | null>(null)
const shellError = ref('')
const reachable = ref<boolean | null>(null)
const login = ref<NapcatLogin | null>(null)

const coreQq = computed(() => overview.data.value?.qq ?? null)
const coreOnline = computed(() => coreQq.value?.online === true)
const coreSelfId = computed(() => {
  const value = coreQq.value?.self_id
  return value === null || value === undefined ? '' : String(value)
})
const coreMessages = computed(() => coreQq.value?.messages_received ?? null)
const coreLastEvent = computed(() => coreQq.value?.last_event_at ?? null)

const onebot = computed(() => (runtime.data.value?.onebot ?? null) as Record<string, unknown> | null)
const onebotRows = computed(() => Object.entries(onebot.value ?? {}))
const tokenRow = computed(
  () => (credentials.data.value?.items ?? []).find((row) => row.domain === 'onebot') ?? null,
)

/** 壳的枚举名（ServiceState / QQ 会话态）→ 人话；不认识的枚举原样显示，不猜。 */
const STATE_LABELS: Record<string, string> = {
  Stopped: '没启动',
  Stopping: '正在停止',
  Starting: '正在启动',
  Running: '在跑',
  Ready: '就绪',
  Failed: '失败',
  Unconfigured: '没有配置',
  Unknown: '未知',
  Online: '在线',
  Offline: '离线',
  // Core 的 onebot 段用它自己的枚举
  disabled: '没启用',
  connecting: '连接中',
  reconnecting: '重连中',
  connected: '已连接',
  LoggedIn: '已登录',
  LoggedOut: '未登录',
  NotLoggedIn: '未登录',
}

function label(value?: string | null): string {
  const raw = String(value ?? '').trim()
  if (!raw) return '—'
  return STATE_LABELS[raw] ?? raw
}

/**
 * QQ 会话态是**唯一**的「登录/在线」判据（Chief 2026-11-23 20:28 定）。
 * 壳给的具体值是 `LoggedIn`，不是 `Online`；这里按集合判，别按单一字面量猜。
 * NapCat 进程在跑**不等于**已登录：进程在、会话 Offline 时才是「没在线」。
 */
const SESSION_ONLINE = new Set(['LoggedIn', 'Online'])
const SESSION_OFFLINE = new Set(['Offline', 'LoggedOut', 'NotLoggedIn', 'Stopped'])

const sessionState = computed(() => String(shellState.value?.qq_session ?? '').trim())
const online = computed(() => SESSION_ONLINE.has(sessionState.value))
const sessionKnown = computed(
  () => SESSION_ONLINE.has(sessionState.value) || SESSION_OFFLINE.has(sessionState.value),
)
const napcatAlive = computed(() => shellState.value?.process_alive === true)

const tone = computed(() => {
  if (!shellPresent.value) return 'muted'
  if (online.value) return 'success'
  if (napcatAlive.value) return 'warning'
  if (!sessionKnown.value) return 'muted'
  return 'danger'
})

const headline = computed(() => {
  if (!shellPresent.value) return '在浏览器里看不到桌面软件的连接状态'
  const state = shellState.value
  if (!state) return shellError.value || '桌面软件还没给连接状态'
  if (online.value) return `已登录${state.account ? ' · ' + state.account : ' · 号码未核实'}`
  // 会话没在线、但进程活着：这才是「NapCat 在跑，QQ 没在线」
  if (napcatAlive.value) return `NapCat 在跑，QQ ${label(sessionState.value)}`
  if (!sessionKnown.value) return `QQ 会话${sessionState.value ? '：' + sessionState.value : '状态未知'}`
  return `NapCat ${label(state.napcat)}`
})

/**
 * 两个真相源打架：壳说会话已登录，Core 的 `/overview.qq.online` 却说不在线。
 * 界面**不替它们挑边**，只把「哪边该信」说清楚（Core 侧 `online` 才是 `adapter.connected`），
 * 别让人把 `runtime.onebot` 的 `disabled` 当成 QQ 离线。
 */
const probeMismatch = computed(() => online.value && coreQq.value !== null && !coreOnline.value)

async function refreshShell(): Promise<void> {
  shellPresent.value = hasShell()
  shellState.value = null
  shellError.value = ''
  reachable.value = null
  login.value = null
  if (!shellPresent.value) return
  try {
    shellState.value = await invokeShell<QqConnectionState>('qq_connection_state')
    return
  } catch (error) {
    shellError.value = `桌面软件没有这条状态命令（${error instanceof Error ? error.message : '未知原因'}）；下面退回旧办法。`
  }
  // 老壳没有 qq_connection_state：退回有界探测 + 登录状态两条
  reachable.value = await probeNapcat()
  const state = await fetchLoginState()
  if (state.ok) login.value = state.value
  else if (state.error) shellError.value = state.error
}

/**
 * 右上角按钮：新壳直接跳 NapCat 的 WebUI（地址与令牌在壳弹出的本机提示框里，可复制/直接打开）；
 * 老壳没有那条命令时退回旧面板入口。
 */
async function openPanel(): Promise<void> {
  if (panelOpensWebUi.value) {
    const reply = await openNapcatPanel()
    if (!reply.ok) {
      toast(`没能打开 NapCat 的面板：${reply.error}`, 'error')
    } else if (reply.opened === false) {
      // 壳没开浏览器时有原因码：没启动是最常见的一种，说法要跟事实一致。
      toast(
        reply.reason === 'napcat_not_running'
          ? 'NapCat 还没启动。先点「启动 NapCat」，它跑起来之后面板才能打开'
          : '面板没有打开，可以再试一次；一直不行就到「后台日志」看原因',
        'error',
      )
    } else {
      toast('已经用浏览器打开 NapCat 的面板；地址里带着令牌，只在这台机器上用')
    }
    return
  }
  const reply = await openServicePanel()
  if (!reply.ok) toast(`没能打开 NapCat 面板：${reply.error}`, 'error')
  else toast('面板已经打开')
}

function refresh(): void {
  void runtime.load()
  void overview.load()
  void credentials.load()
  void refreshShell()
}

/** NapCat 的启停只在「QQ 连接」这一页；Bot 的启停在「设置」。 */
const napcat = useNapcatService()

/**
 * 什么时候把二维码块摆出来：壳能读码 + NapCat 正在跑（或正在启动）。
 *
 * 没启动时留一句「先启动它」，不出码——NapCat 没跑的时候磁盘上那张 `qrcode.png`
 * 是上一次留下的旧图，拿它当「待扫的码」会让人扫了一张废票。
 */
const showQrBlock = computed(() => {
  if (!canReadQr.value) return false
  return napcat.running.value || napcat.label.value === '正在启动'
})

/* ---------------------------------------------------------------- 清除登录凭证 */

/**
 * 换 Bot 账号 / 想重新扫码时用：清掉本机记住的那两份凭证。
 *
 * 壳侧在 NapCat 正在跑时**直接拒绝**（跑着删不会把人踢下线、也可能删不掉被占用的文件），
 * 所以正确顺序是「先停 NapCat → 清凭证 → 再启动」，那时才会真出码。这条写进确认框，不靠用户猜。
 */
const canClearLogin = computed(() => {
  capsVersion.value
  return shellSupports('napcat_clear_login')
})
/**
 * NapCat 在跑（或正在启动）时，页面上**根本不渲染「清除」这个动作**，只留一句「先停 NapCat」。
 *
 * 维护者 2026-11-26 真机：跑着的时候把按钮摆出来、点了再拦，会被当成「有这个东西可以点」误触。
 * 所以这里不靠「点下去被拒」（壳侧那条 `napcat_running` 拒绝仍然留着当第二层，防渲染与点击之间的竞态）。
 */
const napcatRunning = computed(
  () => napcat.running.value || napcat.label.value === '正在启动',
)
const clearOpen = ref(false)
const clearing = ref(false)
const clearError = ref('')
/** 清完的持久回显（toast 会消失，后果得留在页面上）。 */
const clearOutcome = ref<{ removed: string[] } | null>(null)

// 运行状态一变就把确认框收掉：不能在「它已经跑起来」之后还留着一个待确认的清除动作。
watch(napcatRunning, (running) => {
  if (running) clearOpen.value = false
})

function askClearLogin(): void {
  clearError.value = ''
  clearOpen.value = true
}

async function doClearLogin(): Promise<void> {
  if (clearing.value) return
  clearing.value = true
  clearError.value = ''
  try {
    const reply = await clearNapcatLogin()
    if (!reply.ok) {
      clearError.value = reply.error
      return
    }
    if (reply.reason === 'napcat_running') {
      clearError.value = 'NapCat 还在运行。先点「停止 NapCat」，停稳之后再清一次。'
      return
    }
    if (reply.cleared === false) {
      clearError.value = '凭证没有清掉，可以再试一次。'
      return
    }
    clearOpen.value = false
    clearOutcome.value = { removed: reply.removed }
    // 清完让状态重新读一遍：页面上「上次登录过」那类字样要跟着变。
    napcat.startPolling()
    void refreshShell()
  } catch (cause) {
    clearError.value = cause instanceof Error ? cause.message : '这次清除没有完成'
  } finally {
    clearing.value = false
  }
}

onMounted(() => {
  refresh()
  napcat.startPolling()
})
onUnmounted(() => napcat.stopPolling())
onRefresh(() => {
  refresh()
  napcat.startPolling()
})
</script>

<template>
  <div class="page">
    <PageHeader title="QQ 连接">
      <div class="row">
        <button v-if="canOpenPanel" class="btn btn-secondary" data-test="qq-open-panel" @click="openPanel">
          打开 NapCat 面板
        </button>
        <button class="btn btn-ghost" data-test="qq-refresh" @click="refresh">刷新</button>
      </div>
    </PageHeader>

    <SectionCard title="NapCat">
      <div class="row">
        <StatusDot
          :tone="napcat.tone.value"
          :breathing="napcat.label.value === '正在启动'"
          :label="napcat.label.value"
        />
        <span class="spacer" />
        <template v-if="napcat.canControl()">
          <button
            class="btn btn-primary btn-sm"
            data-test="qq-napcat-start"
            :disabled="napcat.napcatBusy.value || napcat.running.value || napcat.label.value === '正在启动'"
            @click="napcat.control('start')"
          >
            启动 NapCat
          </button>
          <button
            class="btn btn-secondary btn-sm"
            data-test="qq-napcat-stop"
            :disabled="napcat.napcatBusy.value || !napcat.running.value"
            @click="napcat.control('stop')"
          >
            停止 NapCat
          </button>
        </template>
        <span v-else class="caption">这一版桌面软件还没提供启停控制。</span>
      </div>
      <dl class="facts" style="margin-top: var(--ct-space-3)">
        <dt>登录账号</dt>
        <dd>{{ text(napcat.napcatAccount.value, '还没登录') }}</dd>
      </dl>
      <p v-if="!napcat.canRead()" class="caption">读不到 NapCat 现在的状态，所以这里不显示猜出来的结果。</p>
      <p v-if="napcat.napcatLastError.value" class="caption">最近一次错误：{{ napcat.napcatLastError.value }}</p>
      <p v-if="napcat.napcatError.value" class="caption">{{ napcat.napcatError.value }}</p>

      <!--
        二维码就地显示（维护者 2026-11-26）：点「启动 NapCat」之后，待扫的码直接出现在这一页，
        不再弹单独的扫码窗口。已登录就显示「账号 X 在线」，不出码。
      -->
      <div v-if="showQrBlock" data-test="qq-login-inline">
        <NapcatLoginBlock :self-id="napcat.napcatAccount.value" />
      </div>
      <p v-else-if="canReadQr && !napcat.running.value" class="caption" data-test="qq-login-hint">
        NapCat 没在运行。先点「启动 NapCat」，它起来之后这里会直接显示待扫的二维码。
      </p>

      <!-- 换 Bot 账号 / 想重新扫码：清掉本机记住的登录凭证。 -->
      <div v-if="canClearLogin" class="clear-login" data-test="qq-clear-login">
        <!-- 跑着的时候不渲染按钮，只说明该怎么做；避免「摆了按钮再拦」被当成可点。 -->
        <p v-if="napcatRunning" class="caption" data-test="qq-clear-login-blocked">
          NapCat 正在运行。要清除登录凭证，先点上面的「停止 NapCat」——停稳之后这里才会出现清除按钮。
        </p>
        <div v-else class="row-wrap">
          <button class="btn btn-secondary btn-sm" data-test="qq-clear-login-btn" @click="askClearLogin">
            清除登录凭证
          </button>
          <span class="caption">换 Bot 账号，或者想重新扫码时用。</span>
        </div>

        <p v-if="clearError" class="caption problem" role="alert" data-test="qq-clear-login-error">
          {{ clearError }}
        </p>

        <div v-if="clearOutcome" class="banner banner-info" role="status" data-test="qq-clear-login-done">
          <!--
            壳回的 removed[] 是**人话标签**（「本机登录记录」「旧版登录记录」），所以直接写在正文里，
            不塞进「技术细节」；空数组表示本来就没有可清的东西，不能说成「已清除」。
          -->
          <template v-if="clearOutcome.removed.length">
            已清除 {{ clearOutcome.removed.length }} 份登录凭证：{{ clearOutcome.removed.join('、') }}。
            下次启动 NapCat 会重新出码，需要用手机 QQ 扫一次。
          </template>
          <template v-else>
            本机本来就没有记住的登录凭证，这次没有可清的东西。下次启动 NapCat 会直接出码，
            用手机 QQ 扫一次即可。
          </template>
        </div>
      </div>
    </SectionCard>

    <ConfirmDialog
      :open="clearOpen"
      title="清除登录凭证"
      detail="会删掉本机记住的两份登录凭证（只删一份会被另一份回填，所以两份一起清）。清完下次启动 NapCat 必须重新用手机 QQ 扫码——换 Bot 账号测试就是走这条路。"
      confirm-label="清除"
      :busy="clearing"
      test="qq-clear-login-dialog"
      @confirm="doClearLogin"
      @cancel="clearOpen = false"
    />

    <SectionCard title="连接态">
      <div class="stack">
        <div class="row-wrap">
          <StatusDot :tone="tone" :breathing="online" :label="headline" />
        </div>

        <dl v-if="shellState" class="facts">
          <dt>账号</dt>
          <dd class="mono">{{ text(shellState.account, '号码未核实') }}</dd>
          <dt>收消息</dt>
          <dd>
            {{ coreMessages === null ? '—' : compactNumber(coreMessages) }}
            <span class="caption">· 最后一条 {{ relativeTime(coreLastEvent) }}</span>
          </dd>
        </dl>

        <details v-if="shellState" data-test="qq-tech-details">
          <summary class="caption">技术明细</summary>
          <dl class="facts" style="margin-top: var(--ct-space-2)">
            <dt>本机服务</dt>
            <dd>{{ label(shellState.core) }}</dd>
            <dt>NapCat</dt>
            <dd>{{ label(shellState.napcat) }}</dd>
            <dt>NapCat 进程</dt>
            <dd>
              {{ shellState.process_alive === true ? '在跑' : shellState.process_alive === false ? '不在' : '—' }}
              <span v-if="shellState.child_pid" class="caption mono">· pid {{ shellState.child_pid }}</span>
            </dd>
            <dt>QQ 会话</dt>
            <dd>{{ label(shellState.qq_session) }}</dd>
            <dt>OneBot</dt>
            <dd>
              {{ label(shellState.onebot) }}
              <span class="caption">· 令牌{{ shellState.onebot_probe === 'configured' ? '已配置' : '没配置' }}</span>
            </dd>
            <dt>NapCat 起于</dt>
            <dd class="caption">{{ text(shellState.napcat_started_at, '—') }}</dd>
            <dt>消息通道</dt>
            <dd>
              <span :class="coreQq === null ? 'chip chip-muted' : coreOnline ? 'chip chip-success' : 'chip chip-warning'">
                {{ coreQq === null ? '读不到' : coreOnline ? '在线' : '不在线' }}
              </span>
            </dd>
            <dt>通道账号</dt>
            <dd class="mono">{{ text(coreSelfId, '—') }}</dd>
            <dt>读数来源</dt>
            <dd class="caption">{{ text(shellState.source, '—') }}</dd>
          </dl>
        </details>

        <dl v-else-if="shellPresent" class="facts">
          <dt>端口可达</dt>
          <dd>{{ reachable === null ? '—' : reachable ? '是' : '否' }}</dd>
          <dt>登录状态</dt>
          <dd>
            {{
              login?.mode === 'online'
                ? `在线 · ${text(login.selfId, '号码未核实')}`
                : login?.mode === 'last'
                  ? `上次登录过 ${text(login.lastSelfId, '')}（不代表现在在线）`
                  : login?.mode === 'out'
                    ? '没登录'
                    : '未知'
            }}
          </dd>
          <dt>上次登录</dt>
          <dd class="caption">{{ loginAtLabel(login?.lastLoginAtMs ?? 0) || '—' }}</dd>
        </dl>

        <div v-if="shellError" class="banner banner-info">{{ shellError }}</div>
        <div v-if="probeMismatch" class="banner banner-warning" data-test="qq-probe-mismatch">
          两边读数不一致：桌面软件说 <b>QQ 会话 {{ label(sessionState) }}</b>（账号
          {{ text(shellState?.account, '未核实') }}），而 Bot 那边报告<b>没连上</b>。
          这种并列通常是刚连上、Bot 还没来得及更新，或者连上了但消息还没通——
          以「收消息」的数字有没有涨为准。
        </div>
        <div v-if="shellState?.last_error" class="banner banner-danger">
          最近一次错误：{{ shellState.last_error }}
        </div>
        <p v-if="shellState?.note" class="caption">{{ shellState.note }}</p>
      </div>
    </SectionCard>

    <div class="grid-2">
      <SectionCard title="高级诊断">
        <StateBlock
          :loading="runtime.loading.value"
          :error="runtime.error.value"
          :code="runtime.code.value"
          :empty="onebotRows.length === 0"
          empty-title="这里现在没有读数"
          empty-text="没有读数不代表 QQ 离线，看上面那张卡。"
          :rows="3"
          @retry="runtime.load()"
        >
          <details class="stack">
            <summary class="caption">旧版读数（不代表 QQ 离线）</summary>
            <div class="banner banner-info" style="margin-bottom: var(--ct-space-3)">
              旧版读数，和 QQ 连没连上无关。
            </div>
            <dl class="facts">
              <template v-for="item in onebotRows" :key="item[0]">
                <dt class="mono">{{ item[0] }}</dt>
                <dd>{{ typeof item[1] === 'number' ? compactNumber(item[1]) : text(String(item[1])) }}</dd>
              </template>
            </dl>
          </details>
        </StateBlock>
      </SectionCard>

      <SectionCard title="连接令牌">
        <StateBlock
          :loading="credentials.loading.value"
          :error="credentials.error.value"
          :code="credentials.code.value"
          :empty="tokenRow === null"
          empty-title="还没有连接令牌"
          empty-text="这里查不到令牌的登记记录。"
          :rows="2"
          @retry="credentials.load()"
        >
          <div class="row">
            <span class="caption">状态</span>
            <span :class="tokenRow?.configured ? 'chip chip-success' : 'chip chip-warning'">
              {{ tokenRow?.configured ? '已配置' : '没配置' }}
            </span>
          </div>
          <p class="caption" style="margin-top: var(--ct-space-2)">换了令牌要重启软件才生效。</p>
          <details style="margin-top: var(--ct-space-2)">
            <summary class="caption">技术明细</summary>
            <dl class="facts" style="margin-top: var(--ct-space-2)">
              <dt>变量</dt>
              <dd class="mono">{{ text(tokenRow?.ref) }}</dd>
              <dt>来源</dt>
              <dd class="caption">{{ text(tokenRow?.source) }}</dd>
            </dl>
          </details>
          <p class="caption" style="margin-top: var(--ct-space-3)">
            消息数在涨，才是真的连上了。
          </p>
        </StateBlock>
      </SectionCard>
    </div>
  </div>
</template>

<style scoped>
.facts {
  display: grid;
  grid-template-columns: 104px minmax(0, 1fr);
  gap: var(--ct-space-2) var(--ct-space-3);
  margin: 0;
  font-size: var(--ct-text-body-s);
}
.facts dt {
  color: var(--ct-ink-muted);
}
.facts dd {
  margin: 0;
  min-width: 0;
}
/* 清除登录凭证：和上面的二维码块分开一段，避免被当成「扫码」的一部分误点。 */
.clear-login {
  margin-top: var(--ct-space-3);
  padding-top: var(--ct-space-3);
  border-top: 1px dashed var(--ct-border);
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
}
.problem {
  color: var(--ct-warning-ink);
}
.napcat-path {
  margin-top: var(--ct-space-2);
}
.napcat-path > summary {
  cursor: pointer;
  color: var(--ct-ink-muted);
  user-select: none;
}
.napcat-path > pre {
  margin: var(--ct-space-2) 0 0;
  padding: var(--ct-space-2) var(--ct-space-3);
  background: var(--ct-surface-sunken);
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius-sm);
  white-space: pre-wrap;
  word-break: break-all;
  color: var(--ct-ink-muted);
}
</style>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import SectionCard from '../components/SectionCard.vue'
import StateBlock from '../components/StateBlock.vue'
import SelectMenu from '../components/SelectMenu.vue'
import StatusDot from '../components/StatusDot.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import { api, ApiError, errorCode, errorMessage } from '../api/client'
import { createSlice } from '../composables/slice'
import { onRefresh } from '../composables/hotkeys'
import { toast } from '../composables/toast'
import { explainReadError, reportWriteFailure } from '../composables/errors'
import { bytes, clockTime, compactNumber, dateTime, duration, text } from '../composables/format'
import { useNapcatLog, reasonText } from '../composables/napcatLog'
import { capsVersion } from '../shell/caps'
import type { LogChannel, LogTail, RuntimeData } from '../types'

const filters = reactive({ channel: '', level: '', q: '' })
const follow = ref(true)
const logBox = ref<HTMLElement | null>(null)

/**
 * NapCat 日志卡：只在桌面软件里出现（浏览器打开没有壳，读不到它的运行目录）。
 * 能力声明是异步读的，`capsVersion` 进依赖，壳回包后卡片自己会出来。
 */
const napcatLog = useNapcatLog()
const napcatCardVisible = computed(() => {
  void capsVersion.value
  return napcatLog.inShell()
})
const napcatReadable = computed(() => {
  void capsVersion.value
  return napcatLog.canRead()
})
/** 壳明确回「读不到」的原因（不是异常，是正常状态）。 */
const napcatReason = computed(() => reasonText(napcatLog.reason.value))
const napcatEmptyTitle = computed(() => {
  const code = String(napcatLog.reason.value ?? '').toLowerCase()
  if (code === 'napcat_not_running') return 'NapCat 没有在运行'
  // 「没写日志」和「还没写出来」不是一回事：前者等多久都不会有，必须重启。
  if (['file_log_disabled', 'logging_disabled', 'file_log_off', 'log_disabled', 'console_log_only'].includes(code)) {
    return '这次运行没写日志'
  }
  if (code === 'no_log_file') return '还没写出日志'
  return '还没有日志'
})

const runtime = createSlice<RuntimeData>((signal) => api.get('/runtime', { signal }))
const channels = createSlice<{ channels: LogChannel[] }>((signal) => api.get('/logs/channels', { signal }))

/** 频道是动态长列表、等级是固定 5 项，都走自定义下拉（原生展开列表改不了样式）。 */
const channelOptions = computed(() => [
  { value: '', label: '全部频道' },
  ...(channels.data.value?.channels ?? []).map((channel) => ({ value: channel.key, label: channel.label })),
])

const levelOptions = [
  { value: '', label: '全部等级' },
  { value: 'INFO', label: 'INFO' },
  { value: 'WARNING', label: 'WARNING' },
  { value: 'ERROR', label: 'ERROR' },
  { value: 'DEBUG', label: 'DEBUG' },
]
const logData = shallowRef<LogTail | null>(null)
const logLoading = ref(false)
const logError = ref<string | null>(null)
const logCode = ref<string | null>(null)
const logStatus = ref<number | null>(null)
const logRows = shallowRef<{ id: number; signature: string; row: LogTail['items'][number] }[]>([])
const pollDelay = 2000
const scrollTolerance = 1
let nextLogId = 0
let lastScrollTop = 0
let renderedQuery: string | null = null
let logTimer: number | undefined
let logRequest: AbortController | null = null

/** 日志读失败：可见区一句人话，机器原文收进折叠的技术细节。 */
const logExplained = computed(() =>
  explainReadError({ message: logError.value, code: logCode.value, status: logStatus.value }),
)

// The API has no record IDs: keep the overlapping suffix/prefix (including the
// order of identical rows) when the fixed-size window advances.
function reconcileRows(items: LogTail['items'], previous: typeof logRows.value): typeof logRows.value {
  const signatures = items.map(({ ts, time, level, logger, channel, message }) =>
    JSON.stringify([ts, time, level, logger, channel, message]),
  )
  let overlap = Math.min(previous.length, items.length)
  while (overlap > 0 && !signatures.slice(0, overlap).every(
    (signature, i) => signature === previous[previous.length - overlap + i].signature,
  )) overlap--
  return items.map((row, i) => ({
    id: i < overlap ? previous[previous.length - overlap + i].id : ++nextLogId,
    signature: signatures[i],
    row,
  }))
}

const runtimeData = computed(() => runtime.data.value)
const scheduler = computed(() => runtimeData.value?.scheduler)

/** 有没有在筛选：决定空状态说「没有匹配」还是「还没有日志」——两件事不能混。 */
const hasLogFilter = computed(() => Boolean(filters.channel || filters.level || filters.q))
const channelMap = computed(() => {
  const map = new Map<string, LogChannel>()
  for (const row of channels.data.value?.channels ?? []) map.set(row.key, row)
  return map
})

const maintenance = [
  { name: 'reload_persona', label: '重载人设' },
  { name: 'reload_plugins', label: '重载插件' },
  { name: 'reload_models', label: '重载模型' },
  { name: 'restore_model_overrides', label: '还原模型覆盖' },
]

const pending = ref<null | { kind: 'tick' } | { kind: 'maintenance'; name: string; label: string }>(null)
const busy = ref(false)

const dialogTitle = computed(() => {
  if (!pending.value) return ''
  if (pending.value.kind === 'tick') return '跑一次心跳？'
  return `${pending.value.label}？`
})

const dialogDetail = computed(() => {
  if (!pending.value) return ''
  if (pending.value.kind === 'tick') return '会立刻推进一次世界时间（真的会改变她的状态），只用于调试。'
  return '这会重新加载运行中的配置/模型，可能让正在进行的回复失败。只在你确认必要时使用。'
})

function setLogScroll(box: HTMLElement, top: number): void {
  box.scrollTop = top
  // Scroll events arrive later. Record the actual (clamped) target now.
  lastScrollTop = box.scrollTop
}

function observeLogScroll(): void {
  const box = logBox.value
  if (!box) return
  if (box.scrollTop < lastScrollTop - scrollTolerance) follow.value = false
  lastScrollTop = box.scrollTop
}

function onLogWheel(event: WheelEvent): void {
  if (event.deltaY < 0 && (logBox.value?.scrollTop ?? 0) > 0) follow.value = false
}

watch(follow, (enabled) => {
  const box = logBox.value
  if (enabled && box) setLogScroll(box, box.scrollHeight)
}, { flush: 'sync' })

async function loadLogs(): Promise<void> {
  if (logRequest) return
  window.clearTimeout(logTimer)
  const request = new AbortController()
  logRequest = request
  const query = { limit: 200, ...filters }
  const queryKey = JSON.stringify(query)
  logLoading.value = true
  try {
    const data = await api.get<LogTail>('/logs/tail', { query, signal: request.signal })
    if (request.signal.aborted) return

    const sameQuery = queryKey === renderedQuery
    // The API returns newest first; the log view puts new lines at the bottom.
    const next = reconcileRows([...data.items].reverse(), sameQuery ? logRows.value : [])
    const box = logBox.value
    let preserve: { id: string; offset: number } | undefined
    let previousTop = 0
    if (box) {
      observeLogScroll()
      previousTop = box.scrollTop
      if (!follow.value && sameQuery) {
        const top = box.getBoundingClientRect().top
        const surviving = new Set(next.map(({ id }) => String(id)))
        const anchor = Array.from(box.children).find((node) =>
          node instanceof HTMLElement && surviving.has(node.dataset.logId ?? '') &&
          node.getBoundingClientRect().bottom > top + scrollTolerance,
        ) as HTMLElement | undefined
        if (anchor?.dataset.logId) preserve = { id: anchor.dataset.logId, offset: anchor.getBoundingClientRect().top - top }
      }
    }

    renderedQuery = queryKey
    logRows.value = next
    logData.value = data
    logError.value = null
    logCode.value = null
    logStatus.value = null
    await nextTick()
    if (request.signal.aborted || !box || box !== logBox.value) return
    if (follow.value) {
      setLogScroll(box, box.scrollHeight)
    } else if (preserve) {
      const anchor = box.querySelector<HTMLElement>(`[data-log-id="${preserve.id}"]`)
      const top = anchor ? box.scrollTop + anchor.getBoundingClientRect().top - box.getBoundingClientRect().top - preserve.offset : previousTop
      setLogScroll(box, top)
    } else {
      setLogScroll(box, sameQuery ? previousTop : 0)
    }
  } catch (error) {
    if (!request.signal.aborted) {
      logError.value = errorMessage(error)
      logCode.value = errorCode(error)
      logStatus.value = error instanceof ApiError ? error.status : null
    }
  } finally {
    if (logRequest === request) {
      logRequest = null
      logLoading.value = false
      logTimer = window.setTimeout(() => void loadLogs(), pollDelay)
    }
  }
}

function refresh(): void {
  void runtime.load()
  void loadLogs()
  // 顶栏「刷新」也把 NapCat 那份读一次：同一个页面上的两块日志，别只刷一块。
  if (napcatReadable.value) void napcatLog.refresh()
}

function cancelLogRefresh(): void {
  window.clearTimeout(logTimer)
  const request = logRequest
  logRequest = null
  request?.abort()
}

watch(() => [filters.channel, filters.level, filters.q], () => {
  cancelLogRefresh()
  logTimer = window.setTimeout(() => void loadLogs(), 250)
}, { flush: 'sync' })
onBeforeUnmount(cancelLogRefresh)

async function runPending(): Promise<void> {
  const target = pending.value
  if (!target || busy.value) return
  busy.value = true
  try {
    if (target.kind === 'tick') {
      await api.post('/runtime/tick')
      toast('跑了一次心跳')
    } else {
      await api.post(`/runtime/actions/${encodeURIComponent(target.name)}`)
      toast(`${target.label} 已完成`)
    }
    refresh()
  } catch (error) {
    reportWriteFailure(error, '这个动作没有完成，可以再试一次；一直不行就到「后台日志」看原因。', 'console')
  } finally {
    busy.value = false
    pending.value = null
  }
}

function levelClass(level?: string): string {
  const normalized = String(level ?? '').toUpperCase()
  if (normalized.startsWith('ERROR')) return 'chip chip-danger'
  if (normalized.startsWith('WARN')) return 'chip chip-warning'
  if (normalized.startsWith('DEBUG')) return 'chip chip-muted'
  return 'chip chip-muted'
}

onMounted(() => {
  void runtime.load()
  void channels.load()
  void loadLogs()
  // NapCat 日志走壳的只读命令，不进 Core 的轮询；壳没声明时 startPolling 自己返回。
  napcatLog.startPolling()
})
onBeforeUnmount(napcatLog.stopPolling)
onRefresh(refresh)
</script>

<template>
  <div class="page">
    <PageHeader title="后台日志">
      <div class="row">
        <button class="btn btn-secondary" data-test="tick" @click="pending = { kind: 'tick' }">推进一小步</button>
        <button class="btn btn-secondary" data-test="refresh" @click="refresh">刷新</button>
      </div>
    </PageHeader>

        <SectionCard title="运行时">
      <StateBlock
        :loading="runtime.loading.value"
        :error="runtime.error.value"
        :code="runtime.code.value"
        :rows="3"
        @retry="runtime.load()"
      >
        <div class="grid-auto">
          <div class="stat">
            <div class="row">
              <span class="caption">调度器</span>
              <span class="spacer" />
              <StatusDot
                :tone="scheduler?.running ? 'success' : 'muted'"
                :breathing="Boolean(scheduler?.running)"
                :label="scheduler?.running ? '运行中' : '没在跑'"
              />
            </div>
            <span class="body-s">间隔 {{ scheduler?.interval_seconds ?? '—' }}s</span>
            <span class="caption">推进 {{ scheduler?.ticks ?? '—' }} 次 · 补跑 {{ scheduler?.catchups ?? '—' }}</span>
            <span class="caption">上次 {{ clockTime(scheduler?.last_tick_at) }}</span>
          </div>

          <div class="stat">
            <span class="caption">卡顿监测</span>
            <span class="body-s">最近 {{ runtimeData?.watchdog?.last_lag_ms ?? '—' }} ms</span>
            <span class="caption">
              最大 {{ runtimeData?.watchdog?.max_lag_ms ?? '—' }} ms · 卡顿 {{ runtimeData?.watchdog?.lag_events ?? '—' }} 次
            </span>
          </div>

          <div class="stat">
            <span class="caption">数据库</span>
            <StatusDot
              :tone="runtimeData?.database?.connected ? 'success' : 'danger'"
              :label="runtimeData?.database?.connected ? '已连接' : '未连接'"
            />
            <span class="caption">大小 {{ bytes(runtimeData?.database?.size_bytes) }}</span>
          </div>

          <div class="stat">
            <span class="caption">进程</span>
            <span class="body-s">{{ text(runtimeData?.process?.app_version) }}</span>
            <span class="caption">Python {{ text(runtimeData?.process?.python) }}</span>
            <span class="caption">已跑 {{ duration(runtimeData?.process?.uptime_seconds) }}</span>
          </div>

          <div class="stat">
            <span class="caption">内部通知</span>
            <span class="body-s">订阅 {{ runtimeData?.hub?.subscribers ?? '—' }}</span>
            <span class="caption">发布 {{ compactNumber(runtimeData?.hub?.published ?? null) }} · 丢弃 {{ runtimeData?.hub?.dropped ?? 0 }}</span>
          </div>

          <div class="stat">
            <span class="caption">网关</span>
            <span class="body-s">
              {{ runtimeData?.onebot ? Object.keys(runtimeData.onebot).length + ' 项' : '—' }}
            </span>
            <span class="caption">
              {{ runtimeData?.onebot ? Object.entries(runtimeData.onebot).slice(0, 3).map(([k, v]) => `${k}:${String(v)}`).join(' · ') : 'QQ 网关没启用或没有计数' }}
            </span>
          </div>
        </div>
      </StateBlock>
    </SectionCard>

    <div id="bot-log">
    <SectionCard title="Bot 日志">
      <template #actions>
        <div class="row-wrap">
          <label class="row caption">
            <span class="switch">
              <input v-model="follow" type="checkbox" data-test="log-follow" aria-label="跟随尾部" />
              <span />
            </span>
            跟随尾部
          </label>
          <SelectMenu
            :model-value="filters.channel"
            :options="channelOptions"
            aria-label="频道"
            test-id="log-channel"
            @update:model-value="(value) => (filters.channel = String(value))"
          />
          <SelectMenu
            :model-value="filters.level"
            :options="levelOptions"
            aria-label="等级"
            test-id="log-level"
            @update:model-value="(value) => (filters.level = String(value))"
          />
          <input
            v-model="filters.q"
            class="input"
            style="width: 160px"
            type="search"
            placeholder="搜索日志…"
            aria-label="搜索日志"
            data-test="log-search"
          />
          <button class="btn btn-ghost btn-sm" data-test="log-reload" @click="loadLogs">读一次</button>
        </div>
      </template>

      <div v-if="logData?.truncated" class="banner banner-warning" style="margin-bottom: var(--ct-space-2)">
        日志较多，这里只显示最近的一段。
      </div>

      <StateBlock
        v-if="!logRows.length"
        :loading="logLoading && !logData && !logError"
        :error="logError"
        :code="logCode"
        :status="logStatus"
        :empty="true"
        :empty-title="hasLogFilter ? '没有匹配的日志' : '还没有日志'"
        :empty-text="
          hasLogFilter
            ? '换个词，或者把频道和等级放开一点。'
            : 'Bot 跑起来之后这里才会写日志。'
        "
        :rows="8"
        @retry="loadLogs"
      />
      <div v-if="logError && logRows.length" class="banner banner-warning" role="status">
        日志刷新失败，仍显示上次读到的内容。{{ logExplained.text }}
        <details v-if="logExplained.detail">
          <summary class="caption">技术细节</summary>
          <pre
            class="mono caption"
            style="margin: var(--ct-space-2) 0 0; white-space: pre-wrap; word-break: break-word"
          >{{ logExplained.detail }}</pre>
        </details>
      </div>
      <div v-show="logRows.length" ref="logBox" class="log-box" tabindex="0" aria-label="日志内容"
        @scroll="observeLogScroll" @wheel.passive="onLogWheel">
          <div v-for="{ id, row } in logRows" :key="id" :data-log-id="id" class="log-line">
            <span class="mono log-time">{{ row.time ?? clockTime(row.ts) }}</span>
            <span :class="levelClass(row.level)">{{ text(row.level, '—') }}</span>
            <span v-if="row.channel" class="chip chip-muted">
              {{ channelMap.get(row.channel)?.label ?? row.channel }}
            </span>
            <span class="log-message">{{ row.message }}</span>
          </div>
      </div>
    </SectionCard>
    </div>

    <!--
      NapCat 日志：NapCat 是壳拉起的独立进程，日志在它自己的运行目录里。
      浏览器打开（没有壳）时这张卡整块不出现——没有读通道，画一张空卡就是骗人。
    -->
    <div v-if="napcatCardVisible" id="napcat-log">
    <SectionCard title="NapCat 日志">
      <template #actions>
        <div class="row-wrap">
          <span class="caption">
            {{ napcatLog.readAt.value ? `读到 ${clockTime(napcatLog.readAt.value)}` : '还没读过' }}
          </span>
          <button
            v-if="napcatReadable"
            class="btn btn-ghost btn-sm"
            data-test="napcat-log-refresh"
            :disabled="napcatLog.loading.value"
            @click="napcatLog.refresh()"
          >
            读一次
          </button>
        </div>
      </template>

      <div v-if="!napcatReadable" class="banner banner-info" role="status" data-test="napcat-log-unsupported">
        这一版软件还不提供 NapCat 的运行日志。
      </div>

      <template v-else>
        <div
          v-if="napcatLog.truncated.value"
          class="banner banner-warning"
          style="margin-bottom: var(--ct-space-2)"
        >
          NapCat 的日志较多，这里只显示最近的一段。
        </div>

        <StateBlock
          :loading="napcatLog.loading.value && !napcatLog.rows.value.length && !napcatLog.error.value"
          :error="napcatLog.error.value"
          :empty="!napcatLog.rows.value.length"
          :empty-title="napcatEmptyTitle"
          :empty-text="napcatReason ?? 'NapCat 启动后会把它运行时的输出写在这里。'"
          :rows="6"
          @retry="napcatLog.refresh()"
        >
          <div class="log-box" role="log" aria-label="NapCat 日志内容" data-test="napcat-log-box">
            <div v-for="row in napcatLog.rows.value" :key="row.id" class="log-line" data-test="napcat-log-row">
              <span class="mono log-time">{{ row.ts || '—' }}</span>
              <span :class="levelClass(row.level)">{{ row.level || '—' }}</span>
              <span class="log-message">{{ row.text }}</span>
            </div>
          </div>
        </StateBlock>

        <details v-if="napcatLog.reason.value" class="napcat-path">
          <summary class="caption">技术细节</summary>
          <pre class="mono caption">软件给出的原因码：{{ napcatLog.reason.value }}</pre>
        </details>

        <details v-if="napcatLog.logPath.value" class="napcat-path">
          <summary class="caption">日志文件位置</summary>
          <pre class="mono caption">{{ napcatLog.logPath.value }}</pre>
        </details>
      </template>
    </SectionCard>
    </div>

    <div class="grid-2">
      <SectionCard title="维护">
        <div class="row-wrap">
          <button
            v-for="action in maintenance"
            :key="action.name"
            class="btn btn-secondary"
            @click="pending = { kind: 'maintenance', name: action.name, label: action.label }"
          >
            {{ action.label }}
          </button>
        </div>
        <p class="caption" style="margin-top: var(--ct-space-3)">
          这里的维护动作只重载配置，不启停服务；要启停请到「设置」里的 Bot 卡。
        </p>
      </SectionCard>
    </div>

    
    <ConfirmDialog
      :open="pending !== null"
      :title="dialogTitle"
      :detail="dialogDetail"
      confirm-label="执行"
      :busy="busy"
      @confirm="runPending"
      @cancel="pending = null"
    />
  </div>
</template>

<style scoped>
.stat {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-1);
  padding: var(--ct-space-3);
  border-radius: var(--ct-radius-md);
  background: var(--ct-bg-soft);
  min-height: 108px;
}
.log-box {
  max-height: 420px;
  overflow-y: auto;
  overflow-anchor: none;
  background: var(--ct-surface-sunken);
  border-radius: var(--ct-radius-md);
  padding: var(--ct-space-2);
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.log-line {
  flex: none;
  display: flex;
  align-items: baseline;
  gap: var(--ct-space-2);
  font-size: var(--ct-text-body-s);
  line-height: 1.5;
}
.log-time {
  color: var(--ct-ink-faint);
  flex: none;
}
.log-message {
  flex: 1;
  min-width: 0;
  word-break: break-word;
}
/* 日志文件位置：默认收起，排查时才展开（普通用户不需要天天看路径）。 */
.napcat-path {
  margin-top: var(--ct-space-3);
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

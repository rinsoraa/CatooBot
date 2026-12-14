<script setup lang="ts">
/**
 * 本体与功能状态：她这台机器现在什么状态——设备占用、进程、数据库、调度器、模型、QQ 计数、世界。
 *
 * 数据三路，互不混：
 *   1. 设备读数（CPU/内存/磁盘/连接/运行时长）来自**壳**的 `host_metrics`，按能力声明门控；
 *   2. 她的运行态来自 `GET /api/v1/runtime/status`；
 *   3. 汇总投影来自 `GET /api/v1/overview`。
 *
 * 这里不启停任何东西：启停在壳的服务面板，重启/维护在「后台」。
 */
import { computed, onBeforeUnmount, onMounted, watch } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import SectionCard from '../components/SectionCard.vue'
import StateBlock from '../components/StateBlock.vue'
import StatusDot from '../components/StatusDot.vue'
import GaugeRing from '../components/GaugeRing.vue'
import Sparkline from '../components/Sparkline.vue'
import { api } from '../api/client'
import { createSlice } from '../composables/slice'
import { onRefresh } from '../composables/hotkeys'
import { useHostMetrics } from '../composables/hostMetrics'
import { capsVersion } from '../shell/caps'
import { bytes, clockTime, compactNumber, duration, relativeTime, text } from '../composables/format'
import type { OverviewData, RuntimeData } from '../types'

const overview = createSlice<OverviewData>((signal) => api.get('/overview', { signal }))
const runtime = createSlice<RuntimeData>((signal) => api.get('/runtime/status', { signal }))

const data = computed(() => overview.data.value)
const runtimeData = computed(() => runtime.data.value ?? data.value?.runtime ?? null)
const qq = computed(() => data.value?.qq ?? null)
const ai = computed(() => data.value?.ai ?? null)
const counts = computed(() => data.value?.counts ?? null)
const world = computed(() => data.value?.world ?? null)
const process = computed(() => runtimeData.value?.process ?? null)

// ------------------------------------------------- 设备读数（壳侧只读，S6）

const host = useHostMetrics()

/** 能力声明变了就重新门控：壳升级后页面自己跟上，不用重开。 */
const deviceAvailable = computed(() => {
  void capsVersion.value
  return host.canRead()
})

const device = computed(() => host.metrics.value)
const memory = computed(() => device.value?.memory ?? null)
const disk = computed(() => device.value?.disk ?? null)
const processInfo = computed(() => device.value?.process ?? null)
const network = computed(() => device.value?.network ?? null)
const uptime = computed(() => device.value?.uptime ?? null)

/** 非 Windows 上 CPU、进程数、连接数会一起是 null：三条同时空才判「此平台不采集」。 */
const platformUnsupported = computed(() => {
  const value = device.value
  if (!value) return false
  return (
    (value.cpu?.job_percent ?? null) === null &&
    (value.process?.owned ?? null) === null &&
    (value.network?.tcp_connections ?? null) === null
  )
})

function fixedPercent(value?: number | null): string {
  return typeof value === 'number' && Number.isFinite(value) ? `${value.toFixed(1)}%` : '—'
}

const cpuPercent = computed(() => device.value?.cpu?.job_percent ?? null)
const cpuText = computed(() => {
  if (platformUnsupported.value) return '此平台不采集'
  // 首个样本没有基线：写「正在采样」，不拿 0 冒充「没占用」。
  if (cpuPercent.value === null) return '正在采样'
  return fixedPercent(cpuPercent.value)
})
const cpuTone = computed(() => {
  const value = cpuPercent.value
  if (value === null) return 'muted' as const
  if (value >= 85) return 'danger' as const
  if (value >= 60) return 'warning' as const
  return 'honey' as const
})
const cpuCaption = computed(() => {
  if (!host.samples.value.length) return '只算她的后台进程；第二个采样点之后才有曲线。'
  const peak = Math.max(...host.samples.value)
  return `只算她的后台进程，不含窗口本身 · 本窗口峰值 ${peak.toFixed(1)}%`
})

const memoryPercent = computed(() => memory.value?.percent ?? null)
const memoryTone = computed(() => {
  const value = memoryPercent.value
  if (value === null) return 'muted' as const
  if (value >= 85) return 'danger' as const
  if (value >= 60) return 'warning' as const
  return 'honey' as const
})
const memoryCaption = computed(() => {
  const app = memory.value?.app_bytes ?? null
  const total = memory.value?.system_total_bytes ?? null
  if (app === null) return platformUnsupported.value ? '此平台不采集' : '暂时取不到'
  return `她 + 软件共 ${bytes(app)} / 整机 ${bytes(total)}`
})

const diskPercent = computed(() => disk.value?.percent_used ?? null)
const diskTone = computed(() => {
  const value = diskPercent.value
  if (value === null) return 'muted' as const
  if (value >= 95) return 'danger' as const
  if (value >= 85) return 'warning' as const
  return 'honey' as const
})
const diskLabel = computed(() => (disk.value?.volume ? `${disk.value.volume} 盘已用` : '安装盘已用'))
/** 同一个原始值只显示一个精度：可见区写整数，原始值放括号里。 */
const diskPercentText = computed(() => (diskPercent.value === null ? '—' : `${Math.round(diskPercent.value)}%`))
const diskRawText = computed(() => fixedPercent(diskPercent.value))
const diskCaption = computed(() => {
  const free = disk.value?.free_bytes ?? null
  const total = disk.value?.total_bytes ?? null
  if (free === null && total === null) return platformUnsupported.value ? '此平台不采集' : '暂时取不到'
  const raw = diskPercent.value === null ? '' : `（原始 ${diskRawText.value}）`
  return `剩 ${bytes(free)} / 共 ${bytes(total)}${raw}`
})

/** 内存构成：她占软件的多少（分母是软件自己的合计，整机占比只写在文字里）。 */
const memoryJobShare = computed(() => {
  const job = memory.value?.job_bytes ?? null
  const app = memory.value?.app_bytes ?? null
  if (!job || !app) return 0
  return Math.min(100, (job / app) * 100)
})
const diskBarPercent = computed(() => Math.min(100, diskPercent.value ?? 0))
const dataShareText = computed(() => {
  const data = disk.value?.data_bytes ?? null
  const total = disk.value?.total_bytes ?? null
  if (data === null) return platformUnsupported.value ? '此平台不采集' : '暂时取不到'
  if (!total) return bytes(data)
  return `${bytes(data)}（占整盘 ${((data / total) * 100).toFixed(1)}%）`
})

const ownedText = computed(() => {
  const owned = processInfo.value?.owned ?? null
  if (owned !== null) return `${owned} 个`
  return platformUnsupported.value ? '此平台不采集' : '暂时取不到'
})
const connectionText = computed(() => {
  const value = network.value?.tcp_connections ?? null
  if (value !== null) return `${value} 个`
  return platformUnsupported.value ? '此平台不采集' : '暂时取不到'
})
const portsText = computed(() => {
  const ports = network.value?.listening_ports ?? []
  return ports.length ? ports.map((port) => String(port)).join('、') : '—'
})
const coreUptime = computed(() => uptime.value?.core_seconds ?? null)
const shellUptime = computed(() => uptime.value?.shell_seconds ?? null)
const sampledText = computed(() => (host.sampledAt.value ? clockTime(host.sampledAt.value / 1000) : ''))

/** 不到一分钟时 `duration()` 会显示「0m」，这里给秒。 */
function uptimeText(seconds?: number | null): string {
  if (seconds === null || seconds === undefined || Number.isNaN(seconds)) {
    return platformUnsupported.value ? '此平台不采集' : '—'
  }
  if (seconds < 60) return `${Math.round(seconds)} 秒`
  return duration(seconds)
}

/** 软件内存里除她之外的那一半（窗口与相关进程）。 */
const memoryShellBytes = computed(() => {
  const app = memory.value?.app_bytes ?? null
  const job = memory.value?.job_bytes ?? null
  if (app === null || job === null) return null
  return Math.max(0, app - job)
})

const pidsText = computed(() => {
  const core = processInfo.value?.core_pid ?? null
  const shell = processInfo.value?.shell_pid ?? null
  if (core === null && shell === null) return platformUnsupported.value ? '此平台不采集' : '—'
  return `${core ?? '—'} / ${shell ?? '—'}`
})

const aiTone = computed(() => {
  const status = String(ai.value?.status ?? '')
  if (status === 'ready') return 'success'
  if (status === 'degraded' || status === 'not_configured') return 'warning'
  if (status === 'unavailable') return 'danger'
  return 'muted'
})

function refresh(): void {
  void overview.load()
  void runtime.load()
  void host.refresh()
}

onMounted(refresh)
onRefresh(refresh)
onBeforeUnmount(() => host.stopPolling())

/**
 * 能力声明是启动后异步加载的：挂载那一刻可能还没读到，所以**跟着声明变化**启停轮询，
 * 不能只在 onMounted 里判一次——否则声明晚到就会永远停在「读取中」。
 */
watch(
  deviceAvailable,
  (available) => {
    if (available) host.startPolling()
    else host.stopPolling()
  },
  { immediate: true },
)
</script>

<template>
  <div class="page">
    <PageHeader title="本体与功能状态">
      <button class="btn btn-ghost" data-test="self-refresh" @click="refresh">刷新</button>
    </PageHeader>

    <!-- 设备读数：环形（内存/磁盘）+ 曲线（CPU）+ 进度条（构成/已用）+ 计数。 -->
    <SectionCard title="这台机器">
      <template #actions>
        <span v-if="sampledText" class="caption">采于 {{ sampledText }}</span>
      </template>

      <!-- 这一版还没提供设备读数：明确说，不画 0，也不假装在读。 -->
      <div v-if="!deviceAvailable" class="device-empty" data-test="device-unavailable">
        <div class="state-title">这一版还没提供设备读数</div>
        <p class="body-s muted">
          装上带设备读数的版本后，这里会显示这台机器的内存、磁盘、CPU 和连接情况。
        </p>
      </div>

      <!-- 壳命令失败：一句人话 + 重试，不套 HTTP 那套解释（这里没有状态码）。 -->
      <div v-else-if="host.error.value" class="device-empty" data-test="device-error" role="alert">
        <div class="state-title">这里没读出来</div>
        <p class="body-s muted">{{ host.error.value }}</p>
        <button class="btn btn-secondary btn-sm" data-test="device-retry" @click="host.refresh()">再试一次</button>
      </div>

      <div v-else-if="!device" class="device-skeleton" aria-busy="true" aria-live="polite">
        <div v-for="row in 3" :key="row" class="skeleton skeleton-line" :class="row === 2 ? 'w-70' : ''" />
      </div>

      <div v-else>
        <div class="device-top">
          <div class="device-rings">
            <GaugeRing
              data-test="device-ring-memory"
              :value="memoryPercent"
              label="内存占用"
              :tone="memoryTone"
              :caption="memoryCaption"
            />
            <GaugeRing
              data-test="device-ring-disk"
              :value="diskPercent"
              :label="diskLabel"
              :tone="diskTone"
              :caption="diskCaption"
            />
          </div>

          <div class="device-cpu">
            <div class="row">
              <span class="caption">CPU 占用</span>
              <span class="spacer" />
              <span class="body-s device-value" data-test="device-cpu-value">{{ cpuText }}</span>
            </div>
            <Sparkline
              data-test="device-cpu-spark"
              :points="host.samples.value"
              :tone="cpuTone"
              :height="76"
              label="CPU 占用曲线"
            />
            <span class="caption">{{ cpuCaption }}</span>
          </div>
        </div>

        <div class="device-bars">
          <div class="device-bar" data-test="device-bar-memory">
            <div class="row">
              <span class="caption">软件内存构成</span>
              <span class="spacer" />
              <span class="caption">共 {{ bytes(memory?.app_bytes) }}</span>
            </div>
            <div class="bar-track">
              <div class="bar-fill">
                <div class="bar-split" :style="{ width: `${memoryJobShare}%` }" />
              </div>
            </div>
            <span class="caption">
              深色是她 {{ bytes(memory?.job_bytes) }}，浅色是软件窗口 {{ bytes(memoryShellBytes) }} · 合计占整机
              {{ fixedPercent(memoryPercent) }}
            </span>
          </div>

          <div class="device-bar" data-test="device-bar-disk">
            <div class="row">
              <span class="caption">{{ diskLabel }}</span>
              <span class="spacer" />
              <span class="caption">
                {{ diskPercentText }}<template v-if="diskPercent !== null">（原始 {{ diskRawText }}）</template>
              </span>
            </div>
            <div class="bar-track">
              <div class="bar-fill bar-fill-warm" :style="{ width: `${diskBarPercent}%` }" />
            </div>
            <span class="caption">她的数据 {{ dataShareText }}</span>
          </div>
        </div>

        <div class="grid-auto device-stats">
          <div class="stat">
            <span class="caption">进程</span>
            <span class="title-m" data-test="device-process-count">{{ ownedText }}</span>
            <span class="caption">她自己、软件窗口和相关后台进程</span>
          </div>
          <div class="stat" data-test="device-network">
            <span class="caption">活动连接（IPv4）</span>
            <span class="title-m">{{ connectionText }}</span>
          </div>
          <div class="stat">
            <span class="caption">她已运行</span>
            <span class="title-m">{{ uptimeText(coreUptime) }}</span>
            <span class="caption">这一次启动到现在</span>
          </div>
          <div class="stat">
            <span class="caption">软件已运行</span>
            <span class="title-m">{{ uptimeText(shellUptime) }}</span>
            <span class="caption">含托盘常驻的时间</span>
          </div>
        </div>

        <details class="device-more" data-test="device-more">
          <summary class="caption">更多信息</summary>
          <dl class="facts">
            <dt>进程号</dt>
            <dd class="mono">{{ pidsText }}</dd>
            <dt>监听端口</dt>
            <dd class="mono">{{ portsText }}</dd>
            <dt>采样</dt>
            <dd>{{ sampledText || '—' }} · 每 3 秒一次</dd>
          </dl>
        </details>
      </div>
    </SectionCard>

    <SectionCard title="本体">
      <StateBlock
        :loading="overview.loading.value && runtime.loading.value"
        :error="overview.error.value ?? runtime.error.value"
        :code="overview.code.value ?? runtime.code.value"
        :rows="4"
        @retry="refresh"
      >
        <div class="grid-auto">
          <div class="stat">
            <div class="row">
              <span class="caption">进程</span>
              <span class="spacer" />
              <StatusDot :tone="process?.started_at ? 'success' : 'muted'" :label="process?.started_at ? '在跑' : '—'" />
            </div>
            <span class="body-s">{{ text(process?.app_version) }}</span>
            <span class="caption">Python {{ text(process?.python) }}</span>
            <span class="caption">
              启动于 {{ clockTime(process?.started_at) }} · 已跑 {{ duration(process?.uptime_seconds) }}
            </span>
          </div>

          <div class="stat">
            <div class="row">
              <span class="caption">数据库</span>
              <span class="spacer" />
              <StatusDot
                :tone="runtimeData?.database?.connected ? 'success' : 'danger'"
                :label="runtimeData?.database?.connected ? '已连接' : '未连接'"
              />
            </div>
            <span class="body-s">{{ bytes(runtimeData?.database?.size_bytes) }}</span>
            <span class="caption"></span>
          </div>

          <div class="stat">
            <div class="row">
              <span class="caption">调度器</span>
              <span class="spacer" />
              <StatusDot
                :tone="runtimeData?.scheduler?.running ? 'success' : 'muted'"
                :breathing="Boolean(runtimeData?.scheduler?.running)"
                :label="runtimeData?.scheduler?.running ? '运行中' : '没在跑'"
              />
            </div>
            <span class="body-s">间隔 {{ runtimeData?.scheduler?.interval_seconds ?? '—' }}s</span>
            <span class="caption">
              推进 {{ compactNumber(runtimeData?.scheduler?.ticks) }} 次 · 补跑
              {{ compactNumber(runtimeData?.scheduler?.catchups) }}
            </span>
            <span class="caption">上次 {{ clockTime(runtimeData?.scheduler?.last_tick_at) }}</span>
          </div>

          <div class="stat">
            <div class="row">
              <span class="caption">模型</span>
              <span class="spacer" />
              <StatusDot :tone="aiTone" :label="text(ai?.status, '未知')" />
            </div>
            <span class="body-s mono">{{ text(ai?.current_model, '没有绑定模型') }}</span>
            <span class="caption">可用 {{ ai?.models_ok ?? '—' }} / {{ ai?.models_total ?? '—' }} 个</span>
          </div>

          <div class="stat">
            <div class="row">
              <span class="caption">卡顿监测</span>
              <span class="spacer" />
            </div>
            <span class="body-s">最近 {{ runtimeData?.watchdog?.last_lag_ms ?? '—' }} ms</span>
            <span class="caption">
              最大 {{ runtimeData?.watchdog?.max_lag_ms ?? '—' }} ms · 卡顿
              {{ runtimeData?.watchdog?.lag_events ?? '—' }} 次
            </span>
          </div>

          <div class="stat">
            <div class="row">
              <span class="caption">内部通知</span>
              <span class="spacer" />
            </div>
            <span class="body-s">订阅 {{ runtimeData?.hub?.subscribers ?? '—' }}</span>
            <span class="caption">
              发布 {{ compactNumber(runtimeData?.hub?.published) }} · 丢弃
              {{ runtimeData?.hub?.dropped ?? 0 }} · 队列 {{ runtimeData?.hub?.queue_size ?? '—' }}
            </span>
          </div>
        </div>
      </StateBlock>
    </SectionCard>

    <div class="grid-2">
      <SectionCard title="她的世界">
        <StateBlock
          :loading="overview.loading.value"
          :error="overview.error.value"
          :code="overview.code.value"
          :empty="world?.enabled === false"
          empty-title="沙盒没启用"
          empty-text="关掉沙盒时她不会推进生活。"
          :rows="3"
          @retry="overview.load()"
        >
          <dl class="facts">
            <dt>状态</dt>
            <dd>{{ text(world?.phase) }}</dd>
            <dt>地点</dt>
            <dd>{{ text(world?.location) }}</dd>
            <dt>在做</dt>
            <dd>{{ text(world?.action?.name ?? world?.action?.definition_id) }}</dd>
            <dt>被打断</dt>
            <dd>{{ world?.interrupted ? '是' : '没有' }}</dd>
            <dt>会话</dt>
            <dd>{{ world?.session?.active ? '有人正在说话' : '没有进行中的会话' }}</dd>
          </dl>
        </StateBlock>
      </SectionCard>

      <SectionCard title="QQ 计数">
        <StateBlock
          :loading="overview.loading.value"
          :error="overview.error.value"
          :code="overview.code.value"
          :empty="qq === null"
          empty-title="没有 QQ 统计"
          empty-text="请在「QQ 连接」查看连接情况。"
          :rows="3"
          @retry="overview.load()"
        >
          <dl class="facts">
            <dt>在线</dt>
            <dd>{{ qq?.online ? '是' : '否' }}</dd>
            <dt>账号</dt>
            <dd class="mono">{{ text(qq?.self_id === null || qq?.self_id === undefined ? null : String(qq.self_id)) }}</dd>
            <dt>收消息</dt>
            <dd>{{ compactNumber(qq?.messages_received) }}</dd>
            <dt>人 / 群</dt>
            <dd>{{ qq?.users ?? '—' }} / {{ qq?.groups ?? '—' }}</dd>
            <dt>最后事件</dt>
            <dd>{{ relativeTime(qq?.last_event_at) }}</dd>
          </dl>
        </StateBlock>
      </SectionCard>
    </div>

    <SectionCard title="她攒下的东西">
      <StateBlock
        :loading="overview.loading.value"
        :error="overview.error.value"
        :code="overview.code.value"
        :empty="counts === null"
        empty-title="没有计数"
        empty-text="暂时读不到统计。"
        :rows="2"
        @retry="overview.load()"
      >
        <div class="grid-auto">
          <div class="stat">
            <span class="caption">记忆</span>
            <span class="title-m">{{ compactNumber(counts?.memories) }}</span>
          </div>
          <div class="stat">
            <span class="caption">经历</span>
            <span class="title-m">{{ compactNumber(counts?.experiences) }}</span>
          </div>
          <div class="stat">
            <span class="caption">未完成目标</span>
            <span class="title-m">{{ compactNumber(counts?.goals_open) }}</span>
          </div>
          <div class="stat">
            <span class="caption">未兑现承诺</span>
            <span class="title-m">{{ compactNumber(counts?.commitments_open) }}</span>
          </div>
        </div>
      </StateBlock>
    </SectionCard>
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
  min-height: 96px;
}
.facts {
  display: grid;
  grid-template-columns: 88px minmax(0, 1fr);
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

/* ---------- 设备读数 ---------- */

.device-empty {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-1);
  padding: var(--ct-space-4);
  border-radius: var(--ct-radius-md);
  background: var(--ct-bg-soft);
}

.device-skeleton {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
}

.device-top {
  display: grid;
  grid-template-columns: minmax(0, 340px) minmax(0, 1fr);
  gap: var(--ct-space-4);
  align-items: center;
}

@media (max-width: 760px) {
  .device-top {
    grid-template-columns: minmax(0, 1fr);
  }
}

.device-rings {
  display: flex;
  gap: var(--ct-space-3);
  justify-content: center;
  flex-wrap: wrap;
}

.device-cpu {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
  min-width: 0;
}

.device-value {
  font-variant-numeric: tabular-nums;
  font-weight: 600;
}

.device-bars {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: var(--ct-space-4);
  margin-top: var(--ct-space-4);
}

.device-bar {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
}

.bar-track {
  position: relative;
  height: 10px;
  border-radius: var(--ct-radius-pill);
  background: var(--ct-surface-sunken);
  overflow: hidden;
}

.bar-fill {
  height: 100%;
  border-radius: inherit;
  background: var(--ct-caramel);
  transition: width var(--ct-dur) var(--ct-ease);
}

.bar-split {
  height: 100%;
  background: var(--ct-honey-strong);
}

.bar-fill-warm {
  background: var(--ct-gradient-pudding);
}

.device-stats {
  margin-top: var(--ct-space-4);
}

.device-more {
  margin-top: var(--ct-space-4);
}

.device-more > summary {
  cursor: pointer;
  color: var(--ct-ink-muted);
  user-select: none;
}
</style>

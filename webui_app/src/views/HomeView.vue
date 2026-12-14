<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import SectionCard from '../components/SectionCard.vue'
import StateBlock from '../components/StateBlock.vue'
import StatusDot from '../components/StatusDot.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import { api } from '../api/client'
import { createSlice, loadAll } from '../composables/slice'
import { onRefresh } from '../composables/hotkeys'
import { toast } from '../composables/toast'
import { reportWriteFailure } from '../composables/errors'
import { clockTime, compactNumber, relativeTime, text } from '../composables/format'
import type {
  ActivityView,
  CharacterState,
  NeedRow,
  OverviewData,
  RuntimeData,
  SocialSession,
  WorldData,
} from '../types'

const overview = createSlice<OverviewData>((signal) => api.get('/overview', { signal }))
const world = createSlice<WorldData>((signal) => api.get('/world', { signal }))
const state = createSlice<CharacterState>((signal) => api.get('/character/state', { signal }))
const activity = createSlice<ActivityView>((signal) => api.get('/world/activity', { query: { limit: 5 }, signal }))
const runtime = createSlice<RuntimeData>((signal) => api.get('/runtime/status', { signal }))
const sessions = createSlice<{ active: boolean; items: SocialSession[] }>((signal) =>
  api.get('/social/sessions', { signal }),
)

const slices = [overview, world, state, activity, runtime, sessions]

const modeLabels: Record<string, string> = {
  home: '宅家',
  outdoor: '外出',
  deep_night: '深夜',
  gaming: '游戏',
  online_social: '网络社交',
}

/**
 * 需求标签的兜底表（只在服务端没给 label 时用）。
 *
 * 键必须跟后端 `app/sandbox/needs.py` 的通用标签表对齐——这张表以前写的是
 * hunger/energy/fatigue/social/fun/cleanliness/mood/bladder，其中 **fatigue/fun/cleanliness/
 * mood/bladder 在后端根本不存在**，而真实存在的 thirst/sleepiness/hygiene/social_need/
 * entertainment/pet_care/household_maintenance/work_need/project_progress 一个都没有，
 * 于是 `project_progress` 这类键会原样显示成英文戳在界面上。
 * 真正的标签优先用服务端 `needs_full[].label`（能带角色专属说法），这张表只是兜底。
 */
const needLabels: Record<string, string> = {
  hunger: '饥饿',
  thirst: '口渴',
  sleepiness: '困了',
  energy: '精力',
  hygiene: '该洗澡了',
  social_need: '想找人聊',
  entertainment: '想找点乐子',
  pet_care: '该管宠物了',
  household_maintenance: '家里该收拾',
  work_need: '有活拖着',
  project_progress: '没做完的事',
}

function needLabel(need: NeedRow): string {
  const served = String(need.label ?? '').trim()
  // 服务端取不到标签时会原样回 key，那等于没有标签，不能直接上屏。
  if (served && served !== need.key) return served
  return needLabels[need.key] ?? served ?? need.key
}

function modeLabel(mode: string): string {
  return modeLabels[mode] ?? mode
}

/** 需求档位（后端 band() 的四个值）翻成人话——原来直接印 calm/soft/strong/critical。 */
const bandLabels: Record<string, string> = {
  calm: '平稳',
  soft: '有点',
  strong: '明显',
  critical: '很强烈',
}

function bandLabel(band?: string | null): string {
  const key = String(band ?? '')
  return bandLabels[key] ?? (key || '—')
}

const worldData = computed(() => world.data.value)
const stateData = computed(() => state.data.value)
const activityData = computed(() => activity.data.value)
const runtimeData = computed(() => runtime.data.value)
const sessionsData = computed(() => sessions.data.value)

const running = computed(() => Boolean(runtimeData.value?.scheduler?.running))
const paused = computed(() => String(worldData.value?.phase ?? '') === 'paused')

const statusLabels: Record<string, string> = {
  active: '进行中',
  running: '进行中',
  ended: '已结束',
  completed: '已完成',
  interrupted: '被打断',
}

const phaseLabels: Record<string, string> = {
  running: '运行中',
  paused: '已暂停',
  stopped: '已停止',
  init: '初始化',
}

function statusLabel(status?: string | null): string {
  const key = String(status ?? '')
  return statusLabels[key] ?? (key || '—')
}

function phaseLabel(phase?: string | null): string {
  const key = String(phase ?? '')
  return phaseLabels[key] ?? (key || '—')
}

/** 只按本地时钟给一句时段问候，仅影响文案，不切主题。 */
const timeGreeting = computed(() => {
  const hour = new Date().getHours()
  if (hour < 5) return '凌晨了'
  if (hour < 11) return '早上'
  if (hour < 18) return '白天'
  return '晚上'
})

const heroTitle = computed(() => {
  const location = worldData.value?.location
  return location ? `她现在在${location}` : '她现在在家'
})

const heroAction = computed(() => {
  const action = worldData.value?.action
  if (!action?.name) return '没在做什么，大概在发呆'
  return `正在${action.name}`
})

const progress = computed(() => {
  const value = worldData.value?.action?.progress
  if (value === null || value === undefined) return null
  return Math.min(1, Math.max(0, Number(value)))
})

const remaining = computed(() => {
  const end = worldData.value?.action?.planned_end_at
  if (!end) return ''
  const minutes = Math.round((end - Date.now() / 1000) / 60)
  if (minutes <= 0) return '快结束了'
  if (minutes > 24 * 60) return ''
  return `还剩 ${minutes} 分钟`
})

const modes = computed(() => (worldData.value?.modes ?? []).slice(0, 3))

const needsRows = computed<NeedRow[]>(() => {
  // 优先用 needs_full：它带 label（含角色专属说法），而 needs.critical/pressing 只有 key。
  const full = worldData.value?.needs_full
  if (Array.isArray(full) && full.length > 0) {
    const pressing = full.filter((row) => row.critical === true || row.pressing === true)
    return [...pressing].sort((a, b) => Number(b.level ?? 0) - Number(a.level ?? 0)).slice(0, 3)
  }
  // 老 Core 或沙盒没开时退回那两组（不带 label，靠兜底表）
  const needs = worldData.value?.needs
  const rows = [...(needs?.critical ?? []), ...(needs?.pressing ?? [])]
  const seen = new Set<string>()
  return rows.filter((row) => (seen.has(row.key) ? false : (seen.add(row.key), true))).slice(0, 3)
})

const sessionRow = computed(() => {
  if (sessionsData.value?.active && sessionsData.value.items.length > 0) return sessionsData.value.items[0]
  return null
})

const activityRows = computed(() => {
  const data = activityData.value
  if (!data) return []
  const rows = data.current ? [data.current, ...(data.recent ?? [])] : (data.recent ?? [])
  return rows.slice(0, 5)
})

const counts = computed(() => overview.data.value?.counts ?? {})
const qqOnline = computed(() => Boolean(overview.data.value?.qq?.online))

type ActionKind = 'pause' | 'resume' | 'tick'
const pendingAction = ref<ActionKind | null>(null)
const busy = ref(false)

const dialogText = computed(() => {
  if (pendingAction.value === 'pause') {
    return '暂停后她不会继续生活，直到你点继续。\n（只影响世界时间推进，不改任何数据。）'
  }
  if (pendingAction.value === 'resume') {
    return '继续后她会重新开始生活，世界时间会接着往前走。'
  }
  if (pendingAction.value === 'tick') {
    return '会立刻推进一次世界时间（真的会改变她的状态），只用于调试。'
  }
  return ''
})

const dialogTitle = computed(() => {
  if (pendingAction.value === 'pause') return '暂停世界？'
  if (pendingAction.value === 'resume') return '继续世界？'
  return '跑一次心跳？'
})

function refresh(): void {
  void loadAll(slices)
}

async function runPending(): Promise<void> {
  const action = pendingAction.value
  if (!action || busy.value) return
  busy.value = true
  try {
    if (action === 'tick') {
      const result = await api.post<{ minutes?: number; ticks?: number }>('/runtime/tick')
      toast(`跑了一次心跳${result?.minutes ? `，推进 ${result.minutes} 分钟` : ''}`)
    } else {
      await api.post(`/world/control/${action}`)
      toast(action === 'pause' ? '世界已暂停' : '世界已继续')
    }
    refresh()
  } catch (error) {
    reportWriteFailure(error, '世界的状态没有改成功，可以再试一次。', 'home')
  } finally {
    busy.value = false
    pendingAction.value = null
  }
}

onMounted(refresh)
onRefresh(() => refresh())
</script>

<template>
  <div class="page">
    <PageHeader title="罐头在干嘛">
      <button class="btn btn-secondary" data-test="refresh" @click="refresh">刷新</button>
    </PageHeader>

    <div class="two-col">
      <div class="stack" style="gap: var(--ct-card-gap)">
        <section class="hero paw-watermark">
          <StateBlock
            :loading="world.loading.value"
            :error="world.error.value"
            :code="world.code.value"
            :empty="world.data.value?.enabled === false"
            empty-title="沙盒没打开"
            empty-text="她现在没有生活线。这不是出错，是这个世界没在跑。"
            :rows="4"
            @retry="world.load()"
          >
            <div class="row">
              <span class="caption">{{ timeGreeting }} · {{ paused ? '世界已暂停' : '她的房间' }}</span>
              <span class="spacer" />
              <StatusDot
                :tone="running ? 'success' : 'muted'"
                :breathing="running"
                :label="running ? '生活进行中' : '生活未推进'"
              />
            </div>

            <h2 class="title-l" style="margin-top: var(--ct-space-3)">{{ heroTitle }}</h2>
            <p class="muted">{{ heroAction }}</p>

            <div v-if="progress !== null" class="stack" style="gap: var(--ct-space-1); margin-top: var(--ct-space-3)">
              <div class="bar"><div class="bar-fill" :style="{ width: `${Math.round(progress * 100)}%` }" /></div>
              <span class="caption">{{ remaining || '进行中' }}</span>
            </div>

            <div class="row-wrap" style="margin-top: var(--ct-space-4)">
              <span v-for="mode in modes" :key="mode" class="chip">{{ modeLabel(mode) }}</span>
              <span class="chip chip-muted">阶段 {{ phaseLabel(world.data.value?.phase) }}</span>
            </div>
          </StateBlock>
        </section>

        <SectionCard title="最近的活动">
          <StateBlock
            :loading="activity.loading.value"
            :error="activity.error.value"
            :code="activity.code.value"
            :empty="!activityRows.length"
            :empty-title="activity.data.value && activity.data.value.enabled === false ? '活动记录没开' : '还没有活动记录'"
            :empty-text="activity.data.value && activity.data.value.enabled === false ? '生活活动暂不记录。' : '等她动起来，这里会出现。'"
            @retry="activity.load()"
          >
            <table class="table">
              <thead>
                <tr><th>时间</th><th>活动</th><th>地点</th><th>状态</th><th>来源</th></tr>
              </thead>
              <tbody>
                <tr v-for="row in activityRows" :key="row.episode_id">
                  <td class="mono">{{ clockTime(row.started_at) }}</td>
                  <td>{{ text(row.activity_name ?? row.activity_type) }}</td>
                  <td class="muted">{{ text(row.location) }}</td>
                  <td><span class="chip chip-muted">{{ statusLabel(row.status) }}</span></td>
                  <td class="caption">{{ text(row.source) }}</td>
                </tr>
              </tbody>
            </table>
          </StateBlock>
        </SectionCard>

        <SectionCard title="操作">
          <div class="row-wrap">
            <button
              v-if="!paused"
              class="btn btn-secondary"
              data-test="pause-world"
              @click="pendingAction = 'pause'"
            >
              暂停世界
            </button>
            <button v-else class="btn btn-primary" data-test="resume-world" @click="pendingAction = 'resume'">
              继续世界
            </button>
            <button class="btn btn-secondary" data-test="tick" @click="pendingAction = 'tick'">
              推进一小步
            </button>
          </div>
        </SectionCard>
      </div>

      <div class="stack" style="gap: var(--ct-card-gap)">
        <SectionCard title="她现在的状态">
          <StateBlock
            :loading="state.loading.value"
            :error="state.error.value"
            :code="state.code.value"
            :empty="!stateData || Object.keys(stateData).length === 0"
            empty-title="读不到角色状态"
            empty-text="暂时读不到她的状态。"
            :rows="3"
            @retry="state.load()"
          >
            <dl class="facts">
              <dt>心情</dt>
              <dd>{{ text(stateData?.mood) }}</dd>
              <dt>精力</dt>
              <dd>
                <span class="row">
                  <span class="bar" style="flex: 1"><span
                    class="bar-fill"
                    :style="{ width: `${Math.round(Math.min(1, Math.max(0, Number(stateData?.energy ?? 0))) * 100)}%` }"
                  /></span>
                  <span class="num">{{ stateData?.energy ?? '—' }}</span>
                </span>
              </dd>
              <dt>正在</dt>
              <dd>{{ text(stateData?.activity) }}</dd>
              <dt>地点</dt>
              <dd>{{ text(stateData?.location) }}</dd>
              <dt>关注</dt>
              <dd>{{ text(stateData?.current_focus) }}</dd>
            </dl>
          </StateBlock>
        </SectionCard>

        <SectionCard title="需求">
          <StateBlock
            :loading="world.loading.value"
            :error="world.error.value"
            :code="world.code.value"
            :empty="!needsRows.length"
            empty-title="没有需要处理的"
            empty-text="她暂时没有紧迫的需求。"
            :rows="2"
            @retry="world.load()"
          >
            <div class="stack">
              <div v-for="need in needsRows" :key="need.key" class="row need-row">
                <!--
                  标签宽度必须能被内容撑开又被容器收住：原来写死 width:48px，
                  而 project_progress 这种键一个字也折不了行，文字就溢出到后面那条
                  进度条底下了（看起来像被进度条压住）。现在改成「不固定宽度 + 省略号」。
                -->
                <span class="body-s need-label" :title="needLabel(need)">{{ needLabel(need) }}</span>
                <span class="bar bar-sm" style="flex: 1; min-width: 0">
                  <span
                    class="bar-fill"
                    :style="{ width: `${Math.round(Math.min(1, Math.max(0, Number(need.level ?? 0))) * 100)}%` }"
                  />
                </span>
                <span class="caption">{{ bandLabel(need.band) }}</span>
              </div>
            </div>
          </StateBlock>
        </SectionCard>

        <SectionCard title="当前会话">
          <StateBlock
            :loading="sessions.loading.value"
            :error="sessions.error.value"
            :code="sessions.code.value"
            :empty="!sessionRow"
            empty-title="她此刻没在跟谁聊"
            empty-text="没有活跃的社交会话。"
            :rows="2"
            @retry="sessions.load()"
          >
            <div class="stack" style="gap: var(--ct-space-1)">
              <span class="title-m">和「{{ text(sessionRow?.person_name) }}」</span>
              <span class="caption">
                {{ sessionRow?.turns ?? 0 }} 轮 · 最近活动 {{ relativeTime(sessionRow?.last_activity_at) }}
              </span>
            </div>
          </StateBlock>
        </SectionCard>

        <SectionCard title="机器概览">
          <StateBlock
            :loading="overview.loading.value"
            :error="overview.error.value"
            :code="overview.code.value"
            :rows="3"
            @retry="overview.load()"
          >
            <dl class="facts">
              <dt>QQ</dt>
              <dd>
                <StatusDot :tone="qqOnline ? 'success' : 'muted'" :label="qqOnline ? '在线' : '离线'" />
              </dd>
              <dt>模型</dt>
              <dd>{{ text(overview.data.value?.ai?.current_model) }}</dd>
              <dt>记忆</dt>
              <dd class="num">{{ compactNumber(counts.memories ?? null) }}</dd>
              <dt>开放目标</dt>
              <dd class="num">{{ compactNumber(counts.goals_open ?? null) }}</dd>
            </dl>
          </StateBlock>
        </SectionCard>
      </div>
    </div>

    <ConfirmDialog
      :open="pendingAction !== null"
      :title="dialogTitle"
      :detail="dialogText"
      :busy="busy"
      confirm-label="确定"
      @confirm="runPending"
      @cancel="pendingAction = null"
    />
  </div>
</template>

<style scoped>
.facts {
  display: grid;
  grid-template-columns: 64px minmax(0, 1fr);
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
/*
 * 需求一行：标签 → 进度条 → 档位。
 * 标签不写死宽度（写死会让长标签溢出到进度条下面），只限制它最多占多少、超出用省略号；
 * 进度条自己 min-width:0，保证在任何容器宽度下都不被标签顶出去。
 */
.need-row {
  align-items: center;
  gap: var(--ct-space-2);
}
.need-label {
  flex: 0 1 auto;
  min-width: 0;
  max-width: 45%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>

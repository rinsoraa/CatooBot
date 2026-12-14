<script setup lang="ts">
/**
 * 生活沙盒：她此刻活在哪、在做什么、最近做了什么、下一步想做什么。
 *
 * 数据全部来自既有只读接口，界面不推算、不补零：
 *   /world（处境）· /world/activity（此刻 + 最近）· /world/proposals（提案）· /world/skills（技能）
 *
 * 只给两个**可逆**控制（暂停 / 继续）。`reset` / `reinitialize` 会清空角色数据，
 * 这一批不做——它们需要独立的确认流程，不该混在观测页里。
 */
import { computed, onMounted, ref } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import SectionCard from '../components/SectionCard.vue'
import StateBlock from '../components/StateBlock.vue'
import StatusDot from '../components/StatusDot.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import { api } from '../api/client'
import { createSlice } from '../composables/slice'
import { onRefresh } from '../composables/hotkeys'
import { toast } from '../composables/toast'
import { reportWriteFailure } from '../composables/errors'
import { clockTime, dateTime, relativeTime, text } from '../composables/format'
import type { ActivityView, SkillsView, WorldData, WorldProposalsView } from '../types'

const world = createSlice<WorldData>((signal) => api.get('/world', { signal }))
const activity = createSlice<ActivityView>((signal) => api.get('/world/activity', { signal }))
const proposals = createSlice<WorldProposalsView>((signal) => api.get('/world/proposals', { signal }))
const skills = createSlice<SkillsView>((signal) => api.get('/world/skills', { signal }))

const worldData = computed(() => world.data.value)
const currentActivity = computed(() => activity.data.value?.current ?? null)
const recentActivity = computed(() => (activity.data.value?.recent ?? []).slice(1))
const proposalRows = computed(() => proposals.data.value?.proposals ?? [])
const skillRows = computed(() => skills.data.value?.skills ?? [])

const needs = computed(() => {
  const data = worldData.value
  const critical = data?.needs?.critical ?? []
  const pressing = data?.needs?.pressing ?? []
  return [...critical, ...pressing]
})

/** 暂停 / 继续：可逆，仍要一次确认——别让她因为误点停在那儿。 */
const pending = ref<null | 'pause' | 'resume'>(null)
const busy = ref(false)

async function runControl(): Promise<void> {
  const action = pending.value
  if (!action || busy.value) return
  busy.value = true
  try {
    await api.post(`/world/control/${action}`)
    toast(action === 'pause' ? '已暂停她的世界' : '已继续她的世界')
    refresh()
  } catch (error) {
    reportWriteFailure(error, '世界没有切换成功，可以再试一次。', 'sandbox')
  } finally {
    busy.value = false
    pending.value = null
  }
}

function refresh(): void {
  void world.load()
  void activity.load()
  void proposals.load()
  void skills.load()
}

function statusChip(status?: string | null): string {
  const key = String(status ?? '')
  if (key === 'paused') return 'chip chip-warning'
  if (key === 'active' || key === 'running') return 'chip chip-success'
  if (key === 'rejected' || key === 'failed' || key === 'expired') return 'chip chip-muted'
  return 'chip chip-muted'
}

// 首屏与刷新走同一组加载，四张卡的时间点保持一致
onMounted(refresh)
onRefresh(refresh)
</script>

<template>
  <div class="page">
    <PageHeader title="生活">
      <div class="row">
        <button
          v-if="worldData?.phase !== 'paused'"
          class="btn btn-secondary"
          data-test="sandbox-pause"
          @click="pending = 'pause'"
        >
          暂停她的世界
        </button>
        <button v-else class="btn btn-secondary" data-test="sandbox-resume" @click="pending = 'resume'">
          继续她的世界
        </button>
        <button class="btn btn-ghost" data-test="sandbox-refresh" @click="refresh">刷新</button>
      </div>
    </PageHeader>

    <SectionCard title="她此刻的处境">
      <StateBlock
        :loading="world.loading.value"
        :error="world.error.value"
        :code="world.code.value"
        :empty="worldData?.enabled === false"
        empty-title="生活模拟未开启"
        empty-text="关闭生活模拟时，她的生活不会继续推进。"
        :rows="3"
        @retry="world.load()"
      >
        <div class="grid-auto">
          <div class="stat">
            <div class="row">
              <span class="caption">状态</span>
              <span class="spacer" />
              <StatusDot
                :tone="worldData?.phase === 'paused' ? 'warning' : 'success'"
                :label="text(worldData?.phase, '未知')"
              />
            </div>
            <span class="body-s">她在地点：{{ text(worldData?.location) }}</span>
            <span class="caption">
              {{ worldData?.interrupted ? '上一段被打断过' : '没有被打断的痕迹' }}
            </span>
          </div>

          <div class="stat">
            <span class="caption">正在做的事</span>
            <span class="body-s">{{ text(worldData?.action?.name ?? worldData?.action?.definition_id) }}</span>
            <span class="caption">
              进度 {{ worldData?.action?.progress === null || worldData?.action?.progress === undefined ? '—' : Math.round((worldData.action?.progress ?? 0) * 100) + '%' }}
            </span>
            <span class="caption">
              {{ clockTime(worldData?.action?.started_at) }} → {{ clockTime(worldData?.action?.planned_end_at) }}
            </span>
          </div>

          <div class="stat">
            <span class="caption">模式</span>
            <span class="body-s">{{ worldData?.modes?.length ? worldData.modes.join(' · ') : '—' }}</span>
            <span class="caption">{{ worldData?.session?.active ? '有人正在和她说话' : '没有进行中的会话' }}</span>
          </div>

          <div class="stat">
            <span class="caption">紧迫的需要</span>
            <span class="body-s">{{ needs.length ? needs.length + ' 项' : '没有触发' }}</span>
            <span v-for="need in needs.slice(0, 3)" :key="need.key" class="caption">
              {{ need.key }} · {{ Math.round(need.level) }}（{{ need.band }}）
            </span>
          </div>
        </div>
      </StateBlock>
    </SectionCard>

    <SectionCard title="此刻与最近">
      <StateBlock
        :loading="activity.loading.value"
        :error="activity.error.value"
        :code="activity.code.value"
        :empty="!currentActivity && recentActivity.length === 0"
        empty-title="还没记下任何活动"
        empty-text="她还没有进行中的活动，也没有历史活动记录。"
        :rows="4"
        @retry="activity.load()"
      >
        <div class="stack">
          <div v-if="currentActivity" class="highlight">
            <div class="row">
              <span class="chip chip-honey">进行中</span>
              <span class="body-s strong">{{ text(currentActivity.activity_name ?? currentActivity.activity_type) }}</span>
              <span class="spacer" />
              <span class="caption">{{ text(currentActivity.location, '地点未记') }}</span>
            </div>
            <span class="caption">
              {{ relativeTime(currentActivity.started_at) }}开始 ·
              {{ currentActivity.planned_end_at ? '计划到 ' + clockTime(currentActivity.planned_end_at) : '没有计划结束时间' }}
            </span>
            <span v-if="currentActivity.tags?.length" class="row-wrap">
              <span v-for="tag in currentActivity.tags" :key="tag" class="chip chip-muted">{{ tag }}</span>
            </span>
          </div>

          <table v-if="recentActivity.length" class="table">
            <thead>
              <tr>
                <th>活动</th>
                <th>地点</th>
                <th>状态</th>
                <th>开始</th>
                <th>结束</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in recentActivity" :key="row.episode_id">
                <td>{{ text(row.activity_name ?? row.activity_type) }}</td>
                <td>{{ text(row.location) }}</td>
                <td><span :class="statusChip(row.status)">{{ text(row.status) }}</span></td>
                <td class="caption">{{ clockTime(row.started_at) }}</td>
                <td class="caption">{{ clockTime(row.ended_at) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </StateBlock>
    </SectionCard>

    <div class="grid-2">
      <SectionCard title="她的提案">
        <StateBlock
          :loading="proposals.loading.value"
          :error="proposals.error.value"
          :code="proposals.code.value"
          :empty="proposalRows.length === 0"
          empty-title="没有提案"
          empty-text="她目前没有提案。"
          :rows="3"
          @retry="proposals.load()"
        >
          <div class="stack">
            <div class="banner banner-info">
              待处理
              {{ proposals.data.value?.open ?? 0 }} 份 · 累计创建
              {{ proposals.data.value?.created_total ?? 0 }} 份
            </div>
            <div v-for="row in proposalRows" :key="row.proposal_id" class="item">
              <div class="row-wrap">
                <span :class="statusChip(row.status)">{{ text(row.status) }}</span>
                <span class="body-s">{{ text(row.objective) }}</span>
              </div>
              <span class="caption">
                来源 {{ text(row.source) }} · 可行性 {{ text(row.feasibility) }} · 提出于
                {{ dateTime(row.created_at) }}
              </span>
              <span v-if="row.reason" class="caption">说明：{{ row.reason }}</span>
              <span v-if="row.required_capabilities?.length" class="caption">
                需要能力：{{ row.required_capabilities.join(' · ') }}
              </span>
              <span v-if="row.capability_gaps?.length" class="caption">
                缺：{{ row.capability_gaps.map((gap) => gap.capability_id).join(' · ') }}
              </span>
            </div>
          </div>
        </StateBlock>
      </SectionCard>

      <SectionCard title="她学会的技能">
        <StateBlock
          :loading="skills.loading.value"
          :error="skills.error.value"
          :code="skills.code.value"
          :empty="!skills.data.value?.enabled || skillRows.length === 0"
          empty-title="还没有技能记录"
          empty-text="她暂时没有技能记录。"
          :rows="3"
          @retry="skills.load()"
        >
          <div class="stack">
            <div v-if="skills.data.value?.degraded" class="banner banner-warning">
              部分技能暂不可用：{{ text(skills.data.value?.reason, '看「后台日志」能看到具体原因。') }}
            </div>
            <div v-for="row in skillRows" :key="row.skill_id" class="item">
              <div class="row-wrap">
                <span :class="statusChip(row.status)">{{ text(row.status) }}</span>
                <span class="body-s">{{ text(row.name) }}</span>
              </div>
              <span class="caption">
                成功 {{ row.success_count ?? 0 }} · 失败 {{ row.failure_count ?? 0 }} · 模糊
                {{ row.ambiguous_count ?? 0 }} · 风险 {{ text(row.max_risk) }}
              </span>
              <span v-if="row.steps?.length" class="caption">步骤：{{ row.steps.join(' → ') }}</span>
              <span v-if="row.reason" class="caption">说明：{{ row.reason }}</span>
              <span class="caption">最近学到 {{ relativeTime(row.last_learned_at) }}</span>
            </div>
          </div>
        </StateBlock>
      </SectionCard>
    </div>

    <ConfirmDialog
      :open="pending !== null"
      :title="pending === 'pause' ? '暂停她的世界？' : '继续她的世界？'"
      :detail="
        pending === 'pause'
          ? '暂停后她不再推进生活，直到你点继续。不会删除任何数据。'
          : '继续后，她会从当前时刻接着过自己的生活。'
      "
      :confirm-label="pending === 'pause' ? '暂停' : '继续'"
      :busy="busy"
      @confirm="runControl"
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
.highlight {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-1);
  padding: var(--ct-space-3);
  border-radius: var(--ct-radius-md);
  background: var(--ct-honey-soft);
}
.item {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-1);
  padding: var(--ct-space-3);
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius-md);
}
</style>

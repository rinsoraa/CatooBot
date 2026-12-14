<script setup lang="ts">
/**
 * 关系：她对外的社交对象与会话。
 *
 * 和「罐头档案」分工不同：档案是她自己（人设、口癖、状态），这里是对外的人、群、
 * 进行中的会话、答应过的事、待过的空间。
 *
 * 数据：`/social/overview`、`/social/sessions`、`/social/sessions/recent`、
 * `/social/commitments`、`/social/spaces`、`/social/users`、`/social/groups`。
 *
 * 本页只有**一处写操作**：群参与开关（`PATCH /social/groups/{id}`）。它原来躺在只读的「消息」页上，
 * 维护者 2026-11-26 定：群开关归这里——「和谁来往」本来就该在这一页说；只读页不许带能动的手。
 */
import { computed, onMounted, ref, watch } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import SectionCard from '../components/SectionCard.vue'
import StateBlock from '../components/StateBlock.vue'
import StatusDot from '../components/StatusDot.vue'
import { api } from '../api/client'
import { createSlice } from '../composables/slice'
import { onRefresh } from '../composables/hotkeys'
import { toast } from '../composables/toast'
import { reportWriteFailure } from '../composables/errors'
import { compactNumber, dateTime, relativeTime, stageLabel, text } from '../composables/format'
import type {
  CommitmentRow,
  Paged,
  SocialGroup,
  SocialOverview,
  SocialSession,
  SocialSessionRow,
  SocialSpace,
  SocialUser,
} from '../types'

const query = ref('')
const statusFilter = ref('')

const overview = createSlice<SocialOverview>((signal) => api.get('/social/overview', { signal }))
const sessions = createSlice<{ active: boolean; items: SocialSession[] }>((signal) =>
  api.get('/social/sessions', { signal }),
)
const recent = createSlice<Paged<SocialSessionRow>>((signal) =>
  api.get('/social/sessions/recent', { signal }),
)
const commitments = createSlice<{ items: CommitmentRow[]; count?: number }>((signal) =>
  api.get('/social/commitments', { query: { status: statusFilter.value || undefined }, signal }),
)
const spaces = createSlice<{ items: SocialSpace[]; map: Record<string, string> }>((signal) =>
  api.get('/social/spaces', { signal }),
)
const users = createSlice<Paged<SocialUser>>((signal) =>
  api.get('/social/users', { query: { limit: 50, q: query.value || undefined }, signal }),
)
const groups = createSlice<Paged<SocialGroup>>((signal) => api.get('/social/groups', { signal }))

const overviewData = computed(() => overview.data.value)
const activeSessions = computed(() => sessions.data.value?.items ?? [])
const recentSessions = computed(() => (recent.data.value?.items ?? []).slice(0, 12))
const commitmentRows = computed(() => commitments.data.value?.items ?? [])
const spaceRows = computed(() => spaces.data.value?.items ?? [])
const spaceMap = computed(() => spaces.data.value?.map ?? {})
const userRows = computed(() => users.data.value?.items ?? [])
const groupRows = computed(() => groups.data.value?.items ?? [])

// ------------------------------------------------- 人话称呼（不把会话标识摆给用户）

/** 群号 → 群名。 */
const groupNames = computed(() => {
  const map = new Map<string, string>()
  for (const row of groupRows.value) map.set(String(row.group_id), text(row.name, ''))
  return map
})

/** QQ 号 → 名字（列表受搜索词影响，搜不到时退回只显 QQ 号，不显原始会话串）。 */
const personNames = computed(() => {
  const map = new Map<string, string>()
  for (const row of userRows.value) {
    const qq = String(row.qq ?? '').trim()
    if (qq) map.set(qq, text(row.display_name, ''))
  }
  return map
})

/** 空间标识 → 空间名。 */
const spaceNames = computed(() => {
  const map = new Map<string, string>()
  for (const row of spaceRows.value) {
    const key = String(row.space_id ?? '').trim()
    if (key) map.set(key, text(row.name, ''))
  }
  return map
})

/**
 * 一段会话的人话称呼。
 *
 * 和聊天页同一套规则：群显群名、私聊显「名字 · QQ 号」，认不出就退回「群 <号>」/
 * 「QQ <号>」/「这段会话」——**永不把 `private:`、`group:` 这类内部写法摆出来**。
 */
function sessionLabel(sessionId?: string | null, type?: string): string {
  const raw = String(sessionId ?? '').trim()
  const kind = raw.startsWith('group:') ? 'group' : raw.startsWith('private:') ? 'private' : ''
  const actor = raw.replace(/^(group|private):/, '')
  if (kind === 'group') return groupNames.value.get(actor) || (actor ? `群 ${actor}` : '这个群')
  if (kind === 'private') {
    const name = personNames.value.get(actor) ?? ''
    return name ? `${name} · QQ ${actor}` : actor ? `QQ ${actor}` : '这个人'
  }
  return type === 'group' ? '一个群' : '一段私聊'
}

/** 空间的人话名称：查不到就说「这个空间」，不显原始标识。 */
function spaceLabel(spaceId?: string | null): string {
  const key = String(spaceId ?? '').trim()
  if (!key) return '还不知道在哪个空间'
  return spaceNames.value.get(key) || '这个空间'
}

const openCommitments = computed(
  () => commitmentRows.value.filter((row) => String(row.status) === 'open').length,
)

function relationshipOf(row: SocialUser) {
  return row.relationship ?? null
}

function score(value?: number | null): string {
  if (value === null || value === undefined) return '—'
  return String(Math.round(Number(value) * 100) / 100)
}

function refresh(): void {
  void overview.load()
  void sessions.load()
  void recent.load()
  void commitments.load()
  void spaces.load()
  void users.load()
  void groups.load()
}

let searchTimer: number | undefined
watch(query, () => {
  window.clearTimeout(searchTimer)
  searchTimer = window.setTimeout(() => void users.load(), 250)
})

watch(statusFilter, () => void commitments.load())

/**
 * 群参与开关：决定她在**真实群**里说不说话，所以它属于关系页，不属于只读的记录页。
 * 打开＝她会参与这个群；静音＝她在群里不再开口（历史记录都不动）。
 */
function participating(row: SocialGroup): boolean {
  return row.participation_enabled === 1 || row.participation_enabled === true
}

async function toggleParticipation(row: SocialGroup): Promise<void> {
  const enabled = !participating(row)
  try {
    await api.patch(`/social/groups/${encodeURIComponent(row.group_id)}`, { participation_enabled: enabled })
    toast(enabled ? '已打开该群的参与：她在这个群会说话' : '已静音该群：她在这个群不说话了')
    void groups.load()
  } catch (error) {
    reportWriteFailure(error, '这个群的设置没改成，可以再试一次；一直不行就到「后台日志」看原因。', 'relations')
  }
}

onMounted(refresh)
onRefresh(refresh)
</script>

<template>
  <div class="page">
    <PageHeader title="关系">
      <div class="row">
        <input
          v-model="query"
          class="input"
          style="width: 200px"
          type="search"
          placeholder="找人…"
          data-test="relations-search"
        />
        <button class="btn btn-ghost" data-test="relations-refresh" @click="refresh">刷新</button>
      </div>
    </PageHeader>

    <SectionCard title="对外概览">
      <StateBlock
        :loading="overview.loading.value"
        :error="overview.error.value"
        :code="overview.code.value"
        :empty="overviewData?.enabled === false"
        empty-title="社交功能未开启"
        empty-text="开启社交功能后可查看会话统计。"
        :rows="3"
        @retry="overview.load()"
      >
        <div class="grid-auto">
          <div class="stat">
            <span class="caption">群</span>
            <span class="title-m">{{ overviewData?.group_count ?? '—' }}</span>
            <span class="caption">进行中的话题 {{ overviewData?.active_threads?.length ?? 0 }} 个</span>
          </div>
          <div class="stat">
            <span class="caption">正在进行的会话</span>
            <span class="title-m">{{ activeSessions.length }}</span>
            <span class="caption">{{ sessions.data.value?.active ? '有人在说话' : '此刻没人说话' }}</span>
          </div>
          <div class="stat">
            <span class="caption">待兑现的承诺</span>
            <span class="title-m">{{ openCommitments }}</span>
            <span class="caption">列到 {{ commitmentRows.length }} 条</span>
          </div>
          <div class="stat">
            <span class="caption">待过的空间</span>
            <span class="title-m">{{ spaceRows.length }}</span>
            <span class="caption">私聊与群空间都算</span>
          </div>
        </div>
      </StateBlock>
    </SectionCard>

    <div class="grid-2">
      <SectionCard title="正在聊">
        <StateBlock
          :loading="sessions.loading.value"
          :error="sessions.error.value"
          :code="sessions.code.value"
          :empty="activeSessions.length === 0"
          empty-title="此刻没人跟她说话"
          empty-text="没有进行中的会话；新的私聊或群里被叫到时这里会出项。"
          :rows="3"
          @retry="sessions.load()"
        >
          <div class="stack">
            <div v-for="row in activeSessions" :key="row.person_id" class="item">
              <div class="row-wrap">
                <span class="body-s strong">{{ text(row.person_name ?? row.person_id) }}</span>
                <span class="chip chip-honey">{{ row.turns ?? 0 }} 轮</span>
                <span v-if="row.interrupted" class="chip chip-warning">被打断</span>
                <span class="spacer" />
                <span class="caption">{{ relativeTime(row.last_activity_at) }}</span>
              </div>
              <span class="caption">空间 {{ spaceLabel(row.social_space_id) }} · 开始于 {{ dateTime(row.started_at) }}</span>
            </div>
          </div>
        </StateBlock>
      </SectionCard>

      <SectionCard title="最近的会话">
        <StateBlock
          :loading="recent.loading.value"
          :error="recent.error.value"
          :code="recent.code.value"
          :empty="recentSessions.length === 0"
          empty-title="还没有会话记录"
          empty-text="她还没跟任何人聊过；也可能记录被清理过。"
          :rows="4"
          @retry="recent.load()"
        >
          <table class="table">
            <thead>
              <tr>
                <th>会话</th>
                <th>类型</th>
                <th>消息</th>
                <th>最后一条</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in recentSessions" :key="row.session_id">
                <td>{{ sessionLabel(row.session_id, row.type) }}</td>
                <td><span class="chip chip-muted">{{ row.type === 'group' ? '群' : '私聊' }}</span></td>
                <td class="num">{{ compactNumber(row.messages) }}</td>
                <td class="caption">{{ relativeTime(row.last_at) }}</td>
              </tr>
            </tbody>
          </table>
        </StateBlock>
      </SectionCard>
    </div>

    <SectionCard title="她答应过的事">
      <template #actions>
        <div class="segmented" role="group" aria-label="承诺状态">
          <button :class="{ active: statusFilter === '' }" @click="statusFilter = ''">全部</button>
          <button :class="{ active: statusFilter === 'open' }" @click="statusFilter = 'open'">待兑现</button>
          <button :class="{ active: statusFilter === 'done' }" @click="statusFilter = 'done'">已完成</button>
          <button :class="{ active: statusFilter === 'cancelled' }" @click="statusFilter = 'cancelled'">已取消</button>
        </div>
      </template>
      <StateBlock
        :loading="commitments.loading.value"
        :error="commitments.error.value"
        :code="commitments.code.value"
        :empty="commitmentRows.length === 0"
        empty-title="没有承诺"
        empty-text="她近期没答应谁做什么。"
        :rows="3"
        @retry="commitments.load()"
      >
        <table class="table">
          <thead>
            <tr>
              <th>答应谁</th>
              <th>内容</th>
              <th>状态</th>
              <th>期限</th>
              <th>提出</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in commitmentRows" :key="row.commitment_id">
              <td>{{ text(row.person_name ?? row.person_id) }}</td>
              <td>{{ text(row.summary ?? row.target_activity) }}</td>
              <td>
                <span :class="String(row.status) === 'open' ? 'chip chip-honey' : 'chip chip-muted'">
                  {{ text(row.status) }}
                </span>
              </td>
              <td class="caption">{{ row.due_at ? dateTime(row.due_at) : text(row.time_hint, '没说时间') }}</td>
              <td class="caption">{{ dateTime(row.created_at) }}</td>
            </tr>
          </tbody>
        </table>
      </StateBlock>
    </SectionCard>

    <SectionCard title="人与群">
      <StateBlock
        :loading="users.loading.value"
        :error="users.error.value"
        :code="users.code.value"
        :empty="userRows.length === 0"
        empty-title="还没有联系人"
        empty-text="没人跟她说过话，或者搜索词没匹配到。"
        :rows="5"
        @retry="users.load()"
      >
        <table class="table">
          <thead>
            <tr>
              <th>人</th>
              <th>阶段</th>
              <th>信任</th>
              <th>熟悉</th>
              <th>亲近</th>
              <th>聊过</th>
              <th>最后</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in userRows" :key="row.person_id">
              <td>
                <div class="stack" style="gap: 2px">
                  <span>{{ text(row.display_name ?? row.nickname ?? row.person_id) }}</span>
                  <span class="caption mono">{{ text(row.qq, row.person_id) }}</span>
                </div>
              </td>
              <td>
                <StatusDot :tone="relationshipOf(row) ? 'success' : 'muted'" :label="stageLabel(row.stage)" />
              </td>
              <td class="num">{{ score(relationshipOf(row)?.trust) }}</td>
              <td class="num">{{ score(relationshipOf(row)?.familiarity) }}</td>
              <td class="num">{{ score(relationshipOf(row)?.closeness) }}</td>
              <td class="num">{{ relationshipOf(row)?.interaction_count ?? row.interaction_count ?? '—' }}</td>
              <td class="caption">{{ relativeTime(row.last_seen) }}</td>
            </tr>
          </tbody>
        </table>
      </StateBlock>

      <p class="caption" style="margin-top: var(--ct-space-4)">群</p>
      <StateBlock
        :loading="groups.loading.value"
        :error="groups.error.value"
        :code="groups.code.value"
        :empty="groupRows.length === 0"
        empty-title="还没有群"
        empty-text="她在群里说过话之后，那个群会出现在这里。"
        :rows="3"
        @retry="groups.load()"
      >
        <table class="table" data-test="relations-groups">
          <thead>
            <tr>
              <th>群</th>
              <th>她在这个群</th>
              <th>最后</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in groupRows" :key="row.group_id">
              <td>
                <div class="stack" style="gap: 2px">
                  <span>{{ text(row.name, `群 ${row.group_id}`) }}</span>
                  <span class="caption mono">{{ row.group_id }}</span>
                </div>
              </td>
              <td>
                <label
                  class="switch"
                  :title="participating(row) ? '点一下静音：她在这个群不再说话' : '点一下参与：她在这个群会说话'"
                >
                  <input
                    type="checkbox"
                    :checked="participating(row)"
                    :data-test="`relations-group-toggle-${row.group_id}`"
                    @change="toggleParticipation(row)"
                  />
                  <span />
                </label>
                <span class="caption"> {{ participating(row) ? '参与中' : '已静音' }}</span>
              </td>
              <td class="caption">{{ relativeTime(row.last_seen) }}</td>
            </tr>
          </tbody>
        </table>
      </StateBlock>
    </SectionCard>

    <SectionCard title="空间">
      <StateBlock
        :loading="spaces.loading.value"
        :error="spaces.error.value"
        :code="spaces.code.value"
        :empty="spaceRows.length === 0"
        empty-title="没有空间记录"
        empty-text="她还没有私聊或群聊的空间记录。"
        :rows="3"
        @retry="spaces.load()"
      >
        <table class="table">
          <thead>
            <tr>
              <th>空间</th>
              <th>类型</th>
              <th>群号</th>
              <th>兴趣</th>
              <th>参与者</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in spaceRows" :key="row.space_id">
              <td>{{ text(row.name, '这个空间') }}</td>
              <td class="caption">{{ text(row.kind) }}</td>
              <td class="caption mono">{{ text(row.qq_group_id) }}</td>
              <td class="num">{{ score(row.interest) }}</td>
              <td class="caption">{{ row.participants?.length ?? 0 }} 人</td>
            </tr>
          </tbody>
        </table>
        <p class="caption" style="margin-top: var(--ct-space-3)">
          已配置 {{ Object.keys(spaceMap).length }} 条群 → 空间映射；映射为空说明群消息还没归到空间里。
        </p>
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
.item {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-1);
  padding: var(--ct-space-3);
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius-md);
}
</style>

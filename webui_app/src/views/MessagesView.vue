<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import Icon from '../components/Icon.vue'
import StateBlock from '../components/StateBlock.vue'
import StatusDot from '../components/StatusDot.vue'
import { ApiError, api, errorCode, errorMessage } from '../api/client'
import { createSlice } from '../composables/slice'
import { onRefresh } from '../composables/hotkeys'
import { dateTime, relativeTime, text } from '../composables/format'
import type {
  ChatMessage,
  Paged,
  SocialGroup,
  SocialOverview,
  SocialSessionRow,
  SocialUser,
  SocialUserDetail,
} from '../types'

type Selection =
  | { kind: 'session'; id: string }
  | { kind: 'person'; id: string }
  | { kind: 'group'; id: string }
  | null

const query = ref('')
const tab = ref<'all' | 'private' | 'group'>('all')
const selection = ref<Selection>(null)
const activeSessionId = ref('')
const activePersonId = ref('')
const timeline = ref<HTMLElement | null>(null)
const detailsOpen = ref(false)
const narrowThread = ref(false)

function setTab(value: typeof tab.value) {
  tab.value = value
  narrowThread.value = false
}

const users = createSlice<Paged<SocialUser>>((signal) =>
  api.get('/social/users', { query: { limit: 50, q: query.value || undefined }, signal }),
)
const groups = createSlice<Paged<SocialGroup>>((signal) => api.get('/social/groups', { signal }))
const overview = createSlice<SocialOverview>((signal) => api.get('/social/overview', { signal }))
const recent = createSlice<Paged<SocialSessionRow>>((signal) =>
  api.get('/social/sessions/recent', { signal }),
)
const personDetail = createSlice<SocialUserDetail>((signal) =>
  api.get(`/social/users/${encodeURIComponent(activePersonId.value)}`, { signal }),
)
const messages = createSlice<{ session_id: string; items: ChatMessage[]; count?: number }>((signal) =>
  api.get(`/social/sessions/${encodeURIComponent(activeSessionId.value)}/messages`, {
    query: { limit: 200 },
    signal,
  }),
)

type TimelineMessage = Omit<ChatMessage, 'id'> & { id: number | string }
type TimelinePayload = { session_id: string; items: TimelineMessage[]; count?: number }
const live = {
  data: ref<TimelinePayload | null>(null),
  loading: ref(false),
  error: ref<string | null>(null),
  code: ref<string | null>(null),
  status: ref<number | null>(null),
}
const groupView = ref<'live' | 'history'>('live')
const isGroup = computed(() => activeSessionId.value.startsWith('group:'))
const isGroupLive = computed(() => isGroup.value && groupView.value === 'live')
const timelineSource = computed(() => isGroupLive.value ? live : messages)
let liveRequest: AbortController | null = null
let liveTimer: number | undefined

function stopLiveRequest() {
  liveRequest?.abort()
  liveRequest = null
  live.loading.value = false
}

async function loadLive(background = false) {
  if (!isGroupLive.value || (background && (liveRequest || document.hidden))) return
  stopLiveRequest()
  const session = activeSessionId.value
  const controller = new AbortController()
  liveRequest = controller
  live.loading.value = !background
  try {
    const id = encodeURIComponent(session.slice('group:'.length))
    const result = await api.get<TimelinePayload>(`/social/groups/${id}/recent-messages`, {
      signal: controller.signal,
    })
    if (liveRequest !== controller || activeSessionId.value !== session || !isGroupLive.value) return
    if (result.session_id !== session) throw new Error('会话已切换，请刷新。')
    if (JSON.stringify(live.data.value) !== JSON.stringify(result)) live.data.value = result
    live.error.value = null
    live.code.value = null
    live.status.value = null
  } catch (error) {
    if (liveRequest !== controller) return
    live.data.value = null
    live.error.value = errorMessage(error)
    live.code.value = errorCode(error)
    live.status.value = error instanceof ApiError ? error.status : null
  } finally {
    if (liveRequest === controller) {
      live.loading.value = false
      liveRequest = null
    }
  }
}

function loadTimeline() {
  if (!activeSessionId.value) return
  if (isGroupLive.value) void loadLive()
  else void messages.load()
}

function showGroupView(value: typeof groupView.value) {
  if (groupView.value === value) return
  stopLiveRequest()
  groupView.value = value
  loadTimeline()
}

/** 端点未就绪（404）：按「接口未接入」如实显示，不画假数据。 */
const messagesEndpointMissing = computed(() => !isGroupLive.value && Boolean(activeSessionId.value) && messages.status.value === 404)

const userRows = computed(() => users.data.value?.items ?? [])
const groupRows = computed(() => groups.data.value?.items ?? [])

// ------------------------------------------------- 会话标题（不把 session_id 摆给用户）

/** `group:<群号>` / `private:<QQ号>`；认不出来就是空。 */
function sessionKind(sessionId: string): 'private' | 'group' | '' {
  if (sessionId.startsWith('group:')) return 'group'
  if (sessionId.startsWith('private:')) return 'private'
  return ''
}

function sessionActor(sessionId: string): string {
  return sessionId.replace(/^(group|private):/, '')
}

const groupNames = computed(() => {
  const map = new Map<string, string>()
  for (const row of groupRows.value) map.set(String(row.group_id), text(row.name, ''))
  return map
})

const personByQq = computed(() => {
  const map = new Map<string, SocialUser>()
  for (const row of userRows.value) {
    const qq = String(row.qq ?? '').trim()
    if (qq) map.set(qq, row)
  }
  return map
})

/**
 * 一段会话的人话标题：**群聊显群名、私聊显对方 QQ 号**。
 *
 * 认不出来也不退回原始 `session_id`：群给「群 <群号>」，私聊给「QQ <号>」，
 * 实在认不出才说「这段会话」。
 */
function sessionTitle(sessionId: string, type?: string): string {
  const kind = sessionKind(sessionId) || (type === 'group' ? 'group' : type === 'private' ? 'private' : '')
  const actor = sessionActor(sessionId)
  if (kind === 'group') return groupNames.value.get(actor) || (actor ? `群 ${actor}` : '这个群')
  if (kind === 'private') {
    const name = personByQq.value.get(actor)?.display_name ?? ''
    if (name) return name
    return actor ? `QQ ${actor}` : '这个人'
  }
  return '这段会话'
}

/** 点人/群时用它拼出会话：只认真实存在的 QQ 号与群号，拼不出来就不装懂。 */
function sessionIdForPerson(row: SocialUser): string {
  const qq = String(row.qq ?? '').trim()
  return qq ? `private:${qq}` : ''
}

function sessionIdForGroup(row: SocialGroup): string {
  return row.group_id ? `group:${row.group_id}` : ''
}

const keyword = computed(() => query.value.trim().toLowerCase())

const recentRows = computed(() => {
  const rows = recent.data.value?.items ?? []
  const byTab = tab.value === 'all' ? rows : rows.filter((row) => row.type === tab.value)
  if (!keyword.value) return byTab
  return byTab.filter((row) => (`${sessionTitle(row.session_id, row.type)} ${sessionActor(row.session_id)}`).toLowerCase().includes(keyword.value))
})

const visibleUsers = computed(() => (tab.value === 'group' ? [] : userRows.value))

/** 搜索覆盖「最近会话 + 群 + 联系人」：群名与群号都参与匹配。 */
const visibleGroups = computed(() => {
  if (tab.value === 'private') return []
  if (!keyword.value) return groupRows.value
  return groupRows.value.filter((row) =>
    `${text(row.name, '')} ${row.group_id}`.toLowerCase().includes(keyword.value),
  )
})

const selectedPerson = computed(() => {
  if (selection.value?.kind !== 'person') return null
  const fromList = userRows.value.find((row) => row.person_id === selection.value?.id)
  const detail = personDetail.data.value?.person
  return detail?.person_id === selection.value.id ? detail : fromList ?? null
})

const selectedGroup = computed(() => {
  if (selection.value?.kind !== 'group') return null
  return groupRows.value.find((row) => row.group_id === selection.value?.id) ?? null
})

const selectedSessionRow = computed(() => {
  if (selection.value?.kind !== 'session') return null
  return recentRows.value.find((row) => row.session_id === selection.value?.id) ?? null
})

const groupThreads = computed(() => {
  const threads = overview.data.value?.active_threads ?? []
  if (selection.value?.kind === 'session') {
    const row = selectedSessionRow.value
    if (!row) return []
    const groupId = row.session_id.startsWith('group:') ? row.session_id.slice('group:'.length) : ''
    return threads.filter((thread) => String(thread.group_id ?? '') === groupId)
  }
  if (selection.value?.kind === 'group') {
    return threads.filter((thread) => String(thread.group_id ?? '') === selection.value?.id)
  }
  return []
})

/** 打开一段会话：只认拼得出来的 session，不猜也不伪造。 */
function openThread(sessionId: string): void {
  stopLiveRequest()
  live.data.value = null
  live.error.value = null
  live.code.value = null
  live.status.value = null
  activeSessionId.value = sessionId
  groupView.value = 'live'
  detailsOpen.value = false
  narrowThread.value = true
  if (sessionId) loadTimeline()
  else void nextTick(() => timeline.value?.scrollTo(0, 0))
}

function selectSession(row: SocialSessionRow): void {
  selection.value = { kind: 'session', id: row.session_id }
  openThread(row.session_id)
}

/** 点联系人＝直接进他跟她的私聊：会话 id 由他的 QQ 号拼出来。 */
function selectPerson(row: SocialUser): void {
  selection.value = { kind: 'person', id: row.person_id }
  activePersonId.value = row.person_id
  void personDetail.load()
  openThread(sessionIdForPerson(row))
}

/** 点群＝直接进这个群的会话。 */
function selectGroup(row: SocialGroup): void {
  selection.value = { kind: 'group', id: row.group_id }
  openThread(sessionIdForGroup(row))
}

/** 右栏标题：始终人话（群名 / 对方 QQ 号），永不露 session_id。 */
const headerTitle = computed(() => {
  if (!selection.value) return '聊天'
  if (activeSessionId.value) return sessionTitle(activeSessionId.value)
  if (selection.value.kind === 'person') return text(selectedPerson.value?.display_name, '这个人')
  if (selection.value.kind === 'group') return text(selectedGroup.value?.name, '这个群')
  return '聊天'
})

const displayedMessages = computed<TimelineMessage[]>(() => {
  const data = timelineSource.value.data.value
  return data?.session_id === activeSessionId.value ? data.items : []
})
const detailReady = computed(() => selection.value?.kind === 'person'
  && personDetail.data.value?.person?.person_id === activePersonId.value)
watch(displayedMessages, async (_current, previous) => {
  const panel = timeline.value
  if (!panel) return
  if (previous.length && panel.scrollHeight - panel.scrollTop - panel.clientHeight > 80) return
  await nextTick()
  panel.scrollTop = panel.scrollHeight
})
const headerSubtitle = computed(() => {
  const kind = sessionKind(activeSessionId.value)
  if (kind === 'group' || selection.value?.kind === 'group') return 'QQ 群聊'
  if (selection.value) return 'QQ 私聊'
  return ''

})

function refresh(): void {
  void users.load()
  void groups.load()
  void overview.load()
  void recent.load()
  loadTimeline()
  if (selection.value?.kind === 'person') void personDetail.load()
}

let searchTimer: number | undefined
watch(query, () => {
  window.clearTimeout(searchTimer)
  searchTimer = window.setTimeout(() => void users.load(), 250)
})

/**
 * 这一页**只读**：这里不再有「清空上下文」和群参与开关。
 *
 * 审计 2026-11-26 指出两处都会写：群开关能把静音群改成参与（她会因此在真实群里说话），
 * 「清空上下文」直接删掉本页显示的那几行本地记录，确认框却写「不会删除原消息」——假话 +
 * 数据丢失点。维护者要的是只能看，所以两个动作都从这一页撤掉，之后各自搬到能负责的页面去。
 */

/**
 * 互动次数：以**关系**那一行为准。
 *
 * 顶层 `interaction_count` 来自旧表（按 QQ 维度），S5 之后真实互动写在关系表里，
 * 顶层永远停在归并前的数字。两处都读同一个来源，别让左右两个数打架。
 */
function interactionCount(row: SocialUser | null | undefined): number {
  return row?.relationship?.interaction_count ?? row?.interaction_count ?? 0
}

function messageTime(stamp?: number | null): string {
  if (!stamp) return ''
  const date = new Date(stamp * 1000)
  return date.toDateString() === new Date().toDateString()
    ? date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
    : dateTime(stamp)
}
function senderLabel(message: TimelineMessage): string {
  if (message.role === 'assistant') return '罐头'
  if (message.role !== 'user') return '消息'
  if (activeSessionId.value.startsWith('group:')) {
    return message.sender_display_name?.trim() || '群成员（昵称未知）'
  }
  return '对方'
}

onUnmounted(() => {
  window.clearTimeout(searchTimer)
  window.clearInterval(liveTimer)
  stopLiveRequest()
})
onMounted(() => {
  refresh()
  liveTimer = window.setInterval(() => void loadLive(true), 8000)
})
onRefresh(refresh)
</script>

<template>
  <div class="page inbox-page">
    <PageHeader title="消息">
      <button class="btn btn-secondary" data-test="refresh" @click="refresh">刷新</button>
    </PageHeader>

    <div class="chat-layout" :class="{ 'show-thread': narrowThread }">
      <aside class="card chat-list">
        <div class="stack" style="gap: var(--ct-space-2)">
          <input v-model="query" class="input" type="search" aria-label="搜索会话、群、联系人" placeholder="搜索会话、群、联系人…" data-test="chat-search" />
          <div class="segmented block">
            <button :class="{ active: tab === 'all' }" :aria-pressed="tab === 'all'" @click="setTab('all')">全部</button>
            <button :class="{ active: tab === 'private' }" :aria-pressed="tab === 'private'" @click="setTab('private')">私聊</button>
            <button :class="{ active: tab === 'group' }" :aria-pressed="tab === 'group'" @click="setTab('group')">群</button>
          </div>
        </div>

        <div class="list-scroll">
          <p class="caption list-title">最近会话</p>
          <StateBlock
            :loading="recent.loading.value"
            :error="recent.status.value === 404 ? null : recent.error.value"
            :code="recent.status.value === 404 ? null : recent.code.value"
            :status="recent.status.value"
            :empty="!recentRows.length"
            :empty-title="recent.status.value === 404 ? '暂时无法查看会话' : '还没有会话记录'"
            :empty-text="keyword ? '试试其他关键词。' : ''"
            :rows="3"
            @retry="recent.load()"
          >
            <button
              v-for="row in recentRows"
              :key="row.session_id"
              class="chat-item"
              data-test="chat-recent-item"
              :data-session-id="row.session_id"
              :class="{ active: selection?.kind === 'session' && selection.id === row.session_id }"
              @click="selectSession(row)"
            >
              <span class="avatar">{{ row.type === 'group' ? '群' : '私' }}</span>
              <span class="chat-item-text">
                <span class="chat-item-name">{{ sessionTitle(row.session_id, row.type) }}</span>
                <span class="caption">{{ row.messages }} 条 · {{ relativeTime(row.last_at) }}</span>
              </span>
            </button>
          </StateBlock>

          <template v-if="visibleUsers.length || users.loading.value">
            <p class="caption list-title">联系人</p>
            <StateBlock
              :loading="users.loading.value"
              :error="users.error.value"
              :code="users.code.value"
              :status="users.status.value"
              :empty="!visibleUsers.length"
              empty-title="没有联系人"
              empty-text="还没有人跟她说过话。"
              :rows="4"
              @retry="users.load()"
            >
              <button
                v-for="row in visibleUsers"
                :key="row.person_id"
                class="chat-item"
                data-test="chat-person-item"
                :data-person-id="row.person_id"
                :data-session-id="sessionIdForPerson(row)"
                :class="{ active: selection?.kind === 'person' && selection.id === row.person_id }"
                @click="selectPerson(row)"
              >
                <span class="avatar">{{ (row.display_name || '?').slice(0, 1) }}</span>
                <span class="chat-item-text">
                  <span class="chat-item-name">{{ row.display_name }}</span>
                  <span v-if="row.qq" class="caption">QQ 私聊</span>
                </span>
                <span class="caption">{{ relativeTime(row.last_seen) }}</span>
              </button>
            </StateBlock>
          </template>

          <template v-if="visibleGroups.length || groups.loading.value">
            <p class="caption list-title">群</p>
            <StateBlock
              :loading="groups.loading.value"
              :error="groups.error.value"
              :code="groups.code.value"
              :status="groups.status.value"
              :empty="!visibleGroups.length"
              empty-title="没有群"
              empty-text="没有读到任何群资料。"
              :rows="3"
              @retry="groups.load()"
            >
              <div
                v-for="row in visibleGroups"
                :key="row.group_id"
                class="chat-item"
                :class="{ active: selection?.kind === 'group' && selection.id === row.group_id }"
              >
                <button class="chat-item-main" data-test="chat-group-open" :data-group-id="row.group_id" :data-session-id="sessionIdForGroup(row)" @click="selectGroup(row)">
                  <span class="avatar">群</span>
                  <span class="chat-item-text">
                    <span class="chat-item-name">{{ text(row.name, row.group_id) }}</span>
                    <span class="caption">
                      {{ row.participation_enabled === 1 || row.participation_enabled === true ? '参与中' : '已静音' }}
                      · {{ relativeTime(row.last_seen) }}
                    </span>
                  </span>
                </button>
              </div>
            </StateBlock>
          </template>
        </div>
      </aside>

      <section class="inbox-thread" aria-label="会话记录">
        <header class="inbox-thread-head">
          <button v-if="selection" type="button" class="btn btn-ghost btn-sm inbox-back"
            @click="narrowThread = false">返回会话</button>
          <div class="inbox-thread-title">
            <h2>{{ selection ? headerTitle : 'QQ 消息' }}</h2>
            <p v-if="headerSubtitle">{{ headerSubtitle }}</p>
          </div>
          <button v-if="selection && selection.kind !== 'session'" type="button"
            class="btn btn-ghost btn-sm inbox-details" aria-label="会话资料" title="会话资料"
            :aria-expanded="detailsOpen" @click="detailsOpen = !detailsOpen"><Icon name="profile" /></button>
        </header>
        <div v-if="selection && isGroup" class="inbox-feed-controls" aria-label="群消息视图">
              <button type="button" class="btn btn-ghost btn-sm" :aria-pressed="isGroupLive"
                @click="showGroupView('live')">最近群消息</button>
              <button type="button" class="btn btn-ghost btn-sm" :aria-pressed="!isGroupLive"
                @click="showGroupView('history')">会话记录</button>
              <button type="button" class="btn btn-ghost btn-sm" aria-label="刷新这段会话"
                title="刷新这段会话" @click="loadTimeline()"><Icon name="refresh" /></button>
            </div>
        <div ref="timeline" class="inbox-timeline" tabindex="0">
          <StateBlock
            v-if="!selection"
            empty
            empty-title="选择一个会话"
          />
          <div v-else class="stack">
            
            <!-- 会话正文：从「最近会话」「联系人」「群」三种入口进来，最后都落到同一段会话上。 -->
            <StateBlock
              v-if="activeSessionId"
              :loading="timelineSource.loading.value"
              :error="messagesEndpointMissing ? null : timelineSource.error.value"
              :code="messagesEndpointMissing ? null : timelineSource.code.value"
              :status="messagesEndpointMissing ? null : timelineSource.status.value"
              :empty="messagesEndpointMissing || !displayedMessages.length"
              :empty-title="messagesEndpointMissing ? '暂时无法查看消息' : isGroupLive ? '暂未收到群消息' : '这段还没有消息'"
              :empty-text="
                messagesEndpointMissing
                  ? '可刷新后重试。'
                  : ''
              "
              :rows="5"
              @retry="loadTimeline()"
            >
              <div class="messages" data-test="chat-messages" :data-session-id="activeSessionId">
                <div
                  v-for="message in displayedMessages"
                  :key="message.id"
                  class="message"
                  :class="message.role === 'assistant' ? 'from-her' : 'from-them'"
                >
                  <div class="message-meta caption">
                    <span data-test="message-sender">{{ senderLabel(message) }}</span> · <span :title="dateTime(message.created_at)">{{ messageTime(message.created_at) }}</span>
                  </div>
                  <div class="bubble">{{ message.content }}</div>
                </div>
              </div>
            </StateBlock>
            <p v-else class="body-s muted">
              没有这个联系人的 QQ 号，暂时无法查看会话。
            </p>

            <div v-if="detailsOpen && groupThreads.length" class="stack">
              <p class="caption">话题线</p>
              <span v-for="(thread, index) in groupThreads" :key="index" class="chip chip-pink">
                {{ text(thread.topic as string, '话题') }} · {{ text(thread.status as string, '观察中') }}
              </span>
            </div>

            <!-- 人的资料放在会话下面，不抢正文的位置。 -->
            <StateBlock
              v-if="detailsOpen && selection.kind === 'person'"
              :loading="personDetail.loading.value"
              :empty="!detailReady"
              empty-title="暂无会话资料"
              :error="personDetail.error.value"
              :code="personDetail.code.value"
              :status="personDetail.status.value"
              :rows="4"
              @retry="personDetail.load()"
            >
              <dl class="facts">
                <dt>阶段</dt>
                <dd>{{ text(selectedPerson?.stage) }}</dd>
                <dt>互动</dt>
                <dd class="num">{{ interactionCount(selectedPerson) }} 次</dd>
                <dt>关系</dt>
                <dd>
                  {{ text(selectedPerson?.relationship?.relation_type) }}
                  <span class="caption">
                    亲近 {{ selectedPerson?.relationship?.closeness ?? '—' }} · 信任
                    {{ selectedPerson?.relationship?.trust ?? '—' }}
                  </span>
                </dd>
                <dt>开放承诺</dt>
                <dd class="num">{{ selectedPerson?.open_commitments ?? 0 }}</dd>
                <dt>标签</dt>
                <dd>
                  <span v-for="tag in selectedPerson?.tags ?? []" :key="tag" class="chip chip-muted">{{ tag }}</span>
                  <span v-if="!(selectedPerson?.tags ?? []).length" class="muted">—</span>
                </dd>
              </dl>

              <div class="stack">
                <p class="caption">她记得的这次互动</p>
                <p class="body-s">
                  {{ text(selectedPerson?.recent_experience, '还没有可读的近期经历。') }}
                </p>
              </div>

              <div class="stack">
                <p class="caption">开放承诺</p>
                <p v-if="!(personDetail.data.value?.commitments ?? []).length" class="body-s muted">没有开放承诺。</p>
                <table v-else class="table">
                  <thead><tr><th>内容</th><th>类型</th><th>状态</th><th>到期</th></tr></thead>
                  <tbody>
                    <tr v-for="item in personDetail.data.value?.commitments ?? []" :key="item.commitment_id">
                      <td>{{ text(item.summary, item.kind) }}</td>
                      <td class="caption">{{ item.kind }}</td>
                      <td><span class="chip chip-muted">{{ item.status }}</span></td>
                      <td class="caption">{{ item.due_at ? dateTime(item.due_at) : '—' }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>

              <div class="stack">
                <p class="caption">经历</p>
                <p v-if="personDetail.data.value?.experiences === null" class="body-s muted">未开启生活模拟，无法查看相关经历。</p>
                <ul v-else-if="(personDetail.data.value?.experiences ?? []).length" class="bullets">
                  <li v-for="(item, index) in personDetail.data.value?.experiences ?? []" :key="index">
                    {{ text(item.summary as string, '（这条经历没有摘要）') }}
                  </li>
                </ul>
                <p v-else class="body-s muted">没有和她有关的经历。</p>
              </div>
            </StateBlock>

            <!-- 群的资料同样放在会话下面。 -->
            <template v-else-if="detailsOpen && selection.kind === 'group'">
              <dl class="facts">
                <dt>群号</dt>
                <dd class="mono">{{ selectedGroup?.group_id }}</dd>
                <dt>参与</dt>
                <dd>
                  <StatusDot
                    :tone="selectedGroup?.participation_enabled === 1 || selectedGroup?.participation_enabled === true ? 'success' : 'muted'"
                    :label="selectedGroup?.participation_enabled === 1 || selectedGroup?.participation_enabled === true ? '参与中' : '已静音'"
                  />
                </dd>
                <dt>最近</dt>
                <dd>{{ relativeTime(selectedGroup?.last_seen) }}</dd>
              </dl>
            </template>
          </div>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.page.inbox-page {
  height: 100dvh;
  min-height: 0;
  box-sizing: border-box;
  max-width: min(100%, 1120px);
  padding-block: var(--ct-space-3);
  gap: var(--ct-space-3);
}
.chat-layout {
  min-height: 0;
  flex: 1;
  display: grid;
  grid-template-columns: clamp(208px, 25vw, 296px) minmax(0, 1fr);
  gap: var(--ct-space-3);
}
.chat-list, .inbox-thread {
  min-height: 0;
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius-xl);
  background: var(--ct-surface);
  overflow: hidden;
  display: flex;
  flex-direction: column;
}
.chat-list { padding: var(--ct-space-3); gap: var(--ct-space-2); }
.inbox-thread-head {
  display: flex;
  align-items: center;
  gap: var(--ct-space-2);
  padding: var(--ct-space-3) var(--ct-space-4);
  background: var(--ct-surface-raised);
  border-bottom: 1px solid var(--ct-border);
}
.inbox-thread-title { flex: 1; min-width: 0; }
.inbox-thread-title h2 { margin: 0; font-size: var(--ct-text-title-m); overflow-wrap: anywhere; }
.inbox-thread-title p { margin: 3px 0 0; font-size: var(--ct-text-body-s); color: var(--ct-ink-muted); }
.inbox-timeline { min-height: 0; flex: 1; overflow-y: auto; padding: var(--ct-space-4); }
.inbox-back { display: none; }
.list-scroll {
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-1);
  min-height: 0;
}
.list-title {
  margin: var(--ct-space-2) 0 var(--ct-space-1);
  text-transform: none;
}
.chat-item {
  display: flex;
  align-items: center;
  gap: var(--ct-space-2);
  width: 100%;
  padding: var(--ct-space-2);
  border: none;
  border-radius: var(--ct-radius-sm);
  background: transparent;
  color: var(--ct-ink);
  text-align: left;
  cursor: pointer;
}
.chat-item:hover {
  background: var(--ct-bg-soft);
}
.chat-item.active {
  background: var(--ct-honey-soft);
}
.chat-item-main {
  display: flex;
  align-items: center;
  gap: var(--ct-space-2);
  flex: 1;
  border: none;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;
  padding: 0;
  min-width: 0;
}
.avatar {
  width: 28px;
  height: 28px;
  border-radius: var(--ct-radius-pill);
  background: var(--ct-strawberry-soft);
  color: var(--ct-strawberry-ink);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: var(--ct-text-caption);
  font-weight: var(--ct-weight-medium);
  flex: none;
}
.chat-item-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
  flex: 1;
}
.chat-item-name {
  font-size: var(--ct-text-body-s);
  font-weight: var(--ct-weight-medium);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.messages {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-3);
  padding-bottom: var(--ct-space-3);
}
.message {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-1);
  max-width: 78%;
}
.inbox-feed-controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: .3rem;
}
.inbox-feed-controls button[aria-pressed="true"] {
  background: var(--ct-surface);
  color: var(--ct-ink);
  box-shadow: var(--ct-shadow-1);
  font-weight: var(--ct-weight-medium);
}
.from-her {
  align-self: flex-end;
  align-items: flex-end;
}
.from-them {
  align-self: flex-start;
}
.bubble {
  padding: var(--ct-space-2) var(--ct-space-3);
  border-radius: var(--ct-radius-md);
  font-size: var(--ct-text-body);
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-word;
}
.from-her .bubble {
  background: var(--ct-honey-soft);
}
.from-them .bubble {
  background: var(--ct-strawberry-soft);
}
.facts {
  display: grid;
  grid-template-columns: 72px minmax(0, 1fr);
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
.bullets {
  margin: 0;
  padding-left: var(--ct-space-4);
  font-size: var(--ct-text-body-s);
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-1);
}
@media (max-width: 760px) {
  .chat-layout { grid-template-columns: minmax(0, 1fr); }
  .chat-layout:not(.show-thread) .inbox-thread,
  .chat-layout.show-thread .chat-list { display: none; }
  .inbox-back { display: inline-flex; }
}

.inbox-feed-controls {
  margin: var(--ct-space-3) var(--ct-space-4) 0;
  align-self: flex-start;
  gap: var(--ct-space-1);
  padding: var(--ct-space-1);
  background: var(--ct-bg-soft);
  border-radius: var(--ct-radius-md);
}
.inbox-feed-controls button[aria-pressed='false'] { color: var(--ct-ink-muted); }
.inbox-thread { box-shadow: var(--ct-shadow-1); }
.chat-item {
  transition: background-color var(--ct-dur-fast) var(--ct-ease),
    box-shadow var(--ct-dur-fast) var(--ct-ease);
}
.chat-item.active { box-shadow: inset 3px 0 var(--ct-honey); }
.chat-item-text, .message { overflow-wrap: anywhere; }
.from-her .bubble { border-bottom-right-radius: var(--ct-radius-xs); }
.from-them .bubble { border-bottom-left-radius: var(--ct-radius-xs); }
.inbox-timeline { overscroll-behavior: contain; }

</style>

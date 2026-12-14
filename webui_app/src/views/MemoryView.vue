<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import SectionCard from '../components/SectionCard.vue'
import StateBlock from '../components/StateBlock.vue'
import Drawer from '../components/Drawer.vue'
import SelectMenu from '../components/SelectMenu.vue'
import { api } from '../api/client'
import { createSlice } from '../composables/slice'
import { onRefresh } from '../composables/hotkeys'
import { toast } from '../composables/toast'
import { dateTime, percent, relativeTime, text } from '../composables/format'
import type { MemoryDetail, MemoryHealth, MemoryPage, MemoryRow } from '../types'

const limit = 20
const offset = ref(0)
const view = ref<'list' | 'timeline'>('list')
const filters = reactive({ q: '', mode: 'hybrid' as 'keyword' | 'semantic' | 'hybrid', status: 'active', layer: '', category: '' })

const health = createSlice<MemoryHealth>((signal) => api.get('/memories/health', { signal }))
const page = createSlice<MemoryPage>((signal) =>
  api.get('/memories', {
    query: {
      q: filters.q || undefined,
      mode: filters.q ? filters.mode : undefined,
      status: filters.status || undefined,
      layer: filters.layer || undefined,
      category: filters.category || undefined,
      limit,
      offset: offset.value,
    },
    signal,
  }),
)
const timeline = createSlice<{ items: MemoryRow[]; count?: number }>((signal) =>
  api.get('/memories/timeline', { query: { limit: 50 }, signal }),
)
const activeMemoryId = ref<number | null>(null)
const detail = createSlice<MemoryDetail>((signal) =>
  api.get(`/memories/${activeMemoryId.value}`, { signal }),
)

const rows = computed(() => page.data.value?.items ?? [])
const total = computed(() => page.data.value?.total ?? null)
const pageCount = computed(() => (total.value ? Math.max(1, Math.ceil(total.value / limit)) : 1))
const currentPage = computed(() => Math.floor(offset.value / limit) + 1)
/**
 * 语义检索到底可不可用：**只认一个口径**。
 * 之前健康卡写 `semantic_enabled === false ? '关闭' : '可用'`（null 会显示成「可用」），
 * 而说明和按钮用 `!== false && !== false`（同一个 null 判成「不可用」）→ 同页自相矛盾。
 * 现在：健康接口给了布尔就听它的，否则看检索回包；都没有才是「未知」。
 */
const semanticEnabled = computed<boolean | null>(() => {
  const fromHealth = health.data.value?.semantic_enabled
  if (typeof fromHealth === 'boolean') return fromHealth
  const fromPage = page.data.value?.semantic_available
  if (typeof fromPage === 'boolean') return fromPage
  return null
})
const semanticAvailable = computed(() => semanticEnabled.value !== false)
const semanticLabel = computed(() =>
  semanticEnabled.value === false ? '关闭' : semanticEnabled.value === null ? '未知' : '可用',
)

/**
 * 过滤候选取 Core 里的**封闭枚举**，不按当前页结果推导：
 * `app/memory/model.py` 的 `LAYERS` / `CATEGORIES` 在写入前强校验（非法值直接抛错），
 * 所以候选天然是完整集——筛到 0 条时下拉里依然有全部选项，也不会随翻页变化。
 * 万一历史数据里有枚举外的值，仍并入候选并在旁边原样显示，避免那些行筛不出来。
 */
const LAYER_LABELS: Record<string, string> = {
  semantic: '她认定的事',
  episodic: '她经历过的事',
}
const CATEGORY_LABELS: Record<string, string> = {
  fact: '事实',
  preference: '偏好',
  profile: '身份',
  project: '计划',
  interest: '兴趣',
  habit: '习惯',
  event: '事件',
  relationship: '关系',
  instruction: '交代',
}

/**
 * 候选 = 封闭枚举 ∪ 当前结果里出现过的值 ∪ **当前实际选中的值**。
 * 最后一项目的是不让下拉出现「选了但显示不出来」：原生 select 的选中项一旦不在
 * option 里就渲染成空白（selectedIndex=-1），而筛选还在生效，用户会看到「全部」却永远 0 条。
 */
function optionList(
  labels: Record<string, string>,
  picked: (row: MemoryRow) => string,
  selected: string,
): { value: string; label: string }[] {
  const values = new Set(Object.keys(labels))
  for (const row of rows.value) {
    const value = picked(row)
    if (value) values.add(value)
  }
  if (selected) values.add(selected)
  return [...values].map((value) => ({ value, label: labels[value] ?? value }))
}

const layerOptions = computed(() => optionList(LAYER_LABELS, (row) => row.layer, filters.layer))
const categoryOptions = computed(() => optionList(CATEGORY_LABELS, (row) => row.category, filters.category))

/** 下拉里永远先放一个「全部」（原来那行原生 option 顶替掉）。 */
const layerMenu = computed(() => [{ value: '', label: '全部层级' }, ...layerOptions.value])
const categoryMenu = computed(() => [{ value: '', label: '全部类别' }, ...categoryOptions.value])

function layerLabel(value?: string | null): string {
  if (!value) return '—'
  return LAYER_LABELS[value] ?? value
}

function categoryLabel(value?: string | null): string {
  if (!value) return '—'
  return CATEGORY_LABELS[value] ?? value
}

const drawerOpen = computed(() => activeMemoryId.value !== null)

function refresh(): void {
  void health.load()
  if (view.value === 'list') void page.load()
  else void timeline.load()
}

function resetAndLoad(): void {
  offset.value = 0
  void page.load()
}

let searchTimer: number | undefined
watch(
  () => filters.q,
  () => {
    window.clearTimeout(searchTimer)
    searchTimer = window.setTimeout(resetAndLoad, 250)
  },
)
watch(
  () => [filters.mode, filters.status, filters.layer, filters.category],
  resetAndLoad,
)
watch(view, (value) => {
  if (value === 'timeline') void timeline.load()
  else void page.load()
})

function go(delta: number): void {
  const next = offset.value + delta * limit
  if (next < 0) return
  if (total.value !== null && next >= total.value) return
  offset.value = next
  void page.load()
}

async function openDetail(row: MemoryRow): Promise<void> {
  activeMemoryId.value = row.memory_id
  await detail.load()
  if (detail.error.value) toast(detail.error.value, 'error')
}

function closeDetail(): void {
  activeMemoryId.value = null
}

function provenanceRows(value: Record<string, unknown> | undefined): [string, string][] {
  if (!value) return []
  return Object.entries(value).map(([key, item]) => [key, typeof item === 'string' ? item : JSON.stringify(item)])
}

onMounted(refresh)
onRefresh(refresh)
</script>

<template>
  <div class="page">
    <PageHeader title="记忆">
      <div class="row">
        <div class="segmented">
          <button :class="{ active: view === 'list' }" @click="view = 'list'">列表</button>
          <button :class="{ active: view === 'timeline' }" @click="view = 'timeline'">时间线</button>
        </div>
        <button class="btn btn-secondary" data-test="refresh" @click="refresh">刷新</button>
      </div>
    </PageHeader>

    <SectionCard title="记忆健康">
      <StateBlock
        :loading="health.loading.value"
        :error="health.error.value"
        :code="health.code.value"
        :empty="health.data.value?.enabled === false"
        empty-title="记忆模块没开"
        empty-text="这是功能状态，不是故障。"
        :rows="2"
        @retry="health.load()"
      >
        <div class="grid-auto">
          <div class="metric"><span class="caption">总数</span><span class="title-m num">{{ health.data.value?.total ?? '—' }}</span></div>
          <div class="metric"><span class="caption">有效</span><span class="title-m num">{{ health.data.value?.active ?? '—' }}</span></div>
          <div class="metric"><span class="caption">已归档</span><span class="title-m num">{{ health.data.value?.archived ?? '—' }}</span></div>
          <div class="metric"><span class="caption">已建语义索引</span><span class="title-m num">{{ health.data.value?.embedded ?? '—' }}</span></div>
          <div class="metric"><span class="caption">索引覆盖</span><span class="title-m num">{{ percent(health.data.value?.embedding_coverage) }}</span></div>
          <div class="metric">
            <span class="caption">语义检索</span>
            <span class="title-m">{{ semanticLabel }}</span>
          </div>
        </div>
      </StateBlock>
    </SectionCard>

    <SectionCard>
      <div class="filters">
        <input v-model="filters.q" class="input" type="search" placeholder="搜索记忆…" data-test="memory-search" />
        <div class="segmented">
          <button :class="{ active: filters.mode === 'keyword' }" @click="filters.mode = 'keyword'">关键词</button>
          <button :class="{ active: filters.mode === 'semantic' }" :disabled="!semanticAvailable" @click="filters.mode = 'semantic'">语义</button>
          <button :class="{ active: filters.mode === 'hybrid' }" :disabled="!semanticAvailable" @click="filters.mode = 'hybrid'">混合</button>
        </div>
        <div class="segmented" role="group" aria-label="状态" data-test="memory-status">
          <button :class="{ active: filters.status === 'active' }" @click="filters.status = 'active'">有效</button>
          <button :class="{ active: filters.status === 'archived' }" @click="filters.status = 'archived'">已归档</button>
        </div>
        <SelectMenu
          :model-value="filters.layer"
          :options="layerMenu"
          aria-label="层级"
          test-id="memory-layer"
          @update:model-value="(value) => (filters.layer = String(value))"
        />
        <SelectMenu
          :model-value="filters.category"
          :options="categoryMenu"
          aria-label="类别"
          test-id="memory-category"
          @update:model-value="(value) => (filters.category = String(value))"
        />
      </div>
      <p v-if="!semanticAvailable" class="caption" style="margin-top: var(--ct-space-2)">
        语义检索没开：现在只能按关键词找。
      </p>

      <template v-if="view === 'list'">
        <StateBlock
          :loading="page.loading.value"
          :error="page.error.value"
          :code="page.code.value"
          :empty="!rows.length"
          :empty-title="filters.q ? '没搜到' : '她还没记住什么'"
          :empty-text="filters.q ? '换个词，或者切回浏览。' : '聊几次就有了。'"
          :rows="6"
          @retry="page.load()"
        >
          <div class="stack">
            <article v-for="row in rows" :key="row.memory_id" class="memory-card">
              <div class="row">
                <span class="chip chip-muted">{{ layerLabel(row.layer) }}</span>
                <span class="chip chip-muted">{{ categoryLabel(row.category) }}</span>
                <span class="spacer" />
                <span class="caption">{{ relativeTime(row.created_at) }}</span>
              </div>
              <p class="body-s">{{ text(row.summary, row.content) }}</p>
              <div class="row">
                <span class="bar bar-sm" style="flex: 1">
                  <span class="bar-fill" :style="{ width: `${Math.round(Math.min(1, Math.max(0, row.importance)) * 100)}%` }" />
                </span>
                <span class="caption num">{{ row.importance }}</span>
                <button class="btn btn-ghost btn-sm" @click="openDetail(row)">详情</button>
              </div>
            </article>
          </div>
        </StateBlock>

        <div class="pager">
          <span class="caption">
            <template v-if="total !== null">共 {{ total }} 条 · 第 {{ currentPage }}/{{ pageCount }} 页</template>
            <template v-else>找到 {{ rows.length }} 条（搜索模式不统计总数）</template>
          </span>
          <span class="spacer" />
          <button class="btn btn-secondary btn-sm" :disabled="offset === 0" @click="go(-1)">上一页</button>
          <button class="btn btn-secondary btn-sm" :disabled="total !== null && offset + limit >= total" @click="go(1)">下一页</button>
        </div>
      </template>

      <template v-else>
        <StateBlock
          :loading="timeline.loading.value"
          :error="timeline.error.value"
          :code="timeline.code.value"
          :empty="!(timeline.data.value?.items ?? []).length"
          empty-title="时间线是空的"
          empty-text="还没有任何记忆变更记录。"
          :rows="6"
          @retry="timeline.load()"
        >
          <table class="table">
            <thead><tr><th>时间</th><th>内容</th><th>层级</th><th>状态</th></tr></thead>
            <tbody>
              <tr v-for="row in timeline.data.value?.items ?? []" :key="row.memory_id">
                <td class="caption">{{ dateTime(row.created_at) }}</td>
                <td>{{ text(row.summary, row.content) }}</td>
                <td class="caption">{{ layerLabel(row.layer) }}</td>
                <td><span class="chip chip-muted">{{ text(row.status) }}</span></td>
              </tr>
            </tbody>
          </table>
        </StateBlock>
      </template>
    </SectionCard>

    <Drawer :open="drawerOpen" title="记忆详情" @close="closeDetail">
      <StateBlock
        :loading="detail.loading.value"
        :error="detail.error.value"
        :code="detail.code.value"
        :rows="6"
        @retry="detail.load()"
      >
        <div class="stack">
          <p class="body-s">{{ text(detail.data.value?.memory.content) }}</p>
          <dl class="facts">
            <dt>摘要</dt>
            <dd>{{ text(detail.data.value?.memory.summary) }}</dd>
            <dt>层级</dt>
            <dd>{{ layerLabel(detail.data.value?.memory.layer) }}</dd>
            <dt>类别</dt>
            <dd>{{ categoryLabel(detail.data.value?.memory.category) }}</dd>
            <dt>范围</dt>
            <dd class="mono">{{ text(detail.data.value?.memory.scope_key) }}</dd>
            <dt>状态</dt>
            <dd>{{ text(detail.data.value?.memory.status) }}</dd>
            <dt>重要度</dt>
            <dd class="num">{{ detail.data.value?.memory.importance ?? '—' }}</dd>
            <dt>置信度</dt>
            <dd class="num">{{ detail.data.value?.memory.confidence ?? '—' }}</dd>
            <dt>创建</dt>
            <dd class="caption">{{ dateTime(detail.data.value?.memory.created_at) }}</dd>
            <dt>更新</dt>
            <dd class="caption">{{ dateTime(detail.data.value?.memory.updated_at) }}</dd>
          </dl>

          <div class="stack">
            <p class="caption">来源（provenance）</p>
            <p v-if="!provenanceRows(detail.data.value?.memory.provenance).length" class="body-s muted">没有记录来源。</p>
            <dl v-else class="facts">
              <template v-for="[key, value] in provenanceRows(detail.data.value?.memory.provenance)" :key="key">
                <dt>{{ key }}</dt>
                <dd class="mono">{{ value }}</dd>
              </template>
            </dl>
          </div>

          <div class="stack">
            <p class="caption">关联记忆（{{ (detail.data.value?.relations ?? []).length }}）</p>
            <p v-if="!(detail.data.value?.relations ?? []).length" class="body-s muted">没有关联记忆。</p>
          </div>

          <div class="stack">
            <p class="caption">替代关系（{{ (detail.data.value?.supersedes ?? []).length }}）</p>
            <p v-if="!(detail.data.value?.supersedes ?? []).length" class="body-s muted">没有替代记录。</p>
          </div>

          <p class="caption">本轮只读：归档、编辑、删除都不在这里提供。</p>
        </div>
      </StateBlock>
    </Drawer>
  </div>
</template>

<style scoped>
.filters {
  display: flex;
  gap: var(--ct-space-2);
  flex-wrap: wrap;
  align-items: center;
  margin-bottom: var(--ct-space-3);
}
.filters .input {
  flex: 1 1 220px;
  min-width: 180px;
}
.filters .select {
  width: auto;
  min-width: 110px;
}
.memory-card {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
  padding: var(--ct-space-3);
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius-md);
  background: var(--ct-surface-raised);
}
.pager {
  display: flex;
  align-items: center;
  gap: var(--ct-space-2);
  margin-top: var(--ct-space-3);
}
.metric {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-1);
  padding: var(--ct-space-3);
  border-radius: var(--ct-radius-md);
  background: var(--ct-bg-soft);
}
.facts {
  display: grid;
  grid-template-columns: 80px minmax(0, 1fr);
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
  word-break: break-word;
}
</style>

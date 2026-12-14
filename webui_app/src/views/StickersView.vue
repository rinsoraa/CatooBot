<script setup lang="ts">
/**
 * 表情：她的表情包库（图片本身，不是说话方式）。
 *
 * 数据：`GET /api/v1/stickers`（q / status / emotion 过滤）；动作：`POST /stickers/{id}/{action}`
 * 与 `POST /stickers/reindex`（重扫目录）。
 *
 * 图片用后端给的 `preview_url`（2026-12-12 起是真路由 `/api/v1/stickers/{id}/image`）。
 * `valid=false` 或图 404 就画占位，不画破图——库里丢了文件的那张本来也发不出去。
 */
import { computed, onMounted, ref, watch } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import SectionCard from '../components/SectionCard.vue'
import StateBlock from '../components/StateBlock.vue'
import SelectMenu from '../components/SelectMenu.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import Drawer from '../components/Drawer.vue'
import { api } from '../api/client'
import { createSlice } from '../composables/slice'
import { onRefresh } from '../composables/hotkeys'
import { toast } from '../composables/toast'
import { reportWriteFailure } from '../composables/errors'
import { relativeTime, text } from '../composables/format'
import type { StickerRow, StickersView } from '../types'

const filters = ref({ q: '', status: '', emotion: '' })
const busyId = ref<number | null>(null)
const reindexing = ref(false)
const pendingReindex = ref(false)
const pendingDelete = ref<StickerRow | null>(null)

const stickers = createSlice<StickersView>((signal) =>
  api.get('/stickers', {
    query: {
      q: filters.value.q || undefined,
      status: filters.value.status || undefined,
      emotion: filters.value.emotion || undefined,
      limit: 120,
    },
    signal,
  }),
)

const rows = computed(() => stickers.data.value?.items ?? [])

/** 取不到图的那几张（404 / 文件丢了）：换成占位，不画破图。 */
const brokenPreviews = ref<Record<string, boolean>>({})

/* --------------------------------------------------------- 详情面板（点一下就看，不用点两次） */

const activeSticker = ref<StickerRow | null>(null)

/**
 * 列表与面板上显示的名字：后端给了显示名就用显示名，没给就退回文件名。
 *
 * 显示名是「后端起的中文短名」，不替代磁盘文件名——文件改名一旦失败，老记录就找不到图。
 * 所以这里只是**显示层**换一个好听的名字，真实文件名在面板里单独列一行，改不了人。
 */
function stickerTitle(row: StickerRow): string {
  const named = String(row.display_name ?? '').trim()
  return named || text(row.file_name, '未命名')
}

/** 识图描述：后端没给这个键时返回空串，面板就不出这一栏。 */
function stickerDescription(row: StickerRow): string {
  return String(row.description ?? '').trim()
}

/**
 * 场合闭集的中文标签，与 Life与记忆 定的 8 类一一对应（`comfort` → 安慰 …）。
 *
 * 后端给了 `usage_labels` 就用后端的；没给才用这张表，且**只认这 8 个 id**——
 * 认不出的值直接跳过，不把 `comfort` 这种内部 token 打到普通用户眼前。
 */
const USAGE_LABELS: Record<string, string> = {
  comfort: '安慰',
  smooth: '缓和',
  thanks: '道谢',
  praise: '夸奖',
  tease: '吐槽',
  coax: '撒娇',
  reply: '应答',
  vent: '自嘲',
}

/**
 * 适合的场合：**只读 `usage_scenes`**（或后端直接给的中文标签）。
 *
 * 早先这里把 `intent_tags` 与 `scene_tags` 合起来显示——那是错的：`scene_tags` 存的是
 * 画面里的物理场景（「室内」「街道」），`intent_tags` 是她说话的意图闭集，合在一起会把
 * 画面场景当成用途，给人看一行假信息。第一个是主用途，排在最前面。
 */
function stickerScenes(row: StickerRow): string[] {
  const labels = (row.usage_labels ?? []).map((item) => String(item ?? '').trim()).filter(Boolean)
  if (labels.length) return [...new Set(labels)]
  const picked: string[] = []
  for (const item of row.usage_scenes ?? []) {
    const label = USAGE_LABELS[String(item ?? '').trim()]
    if (label && !picked.includes(label)) picked.push(label)
  }
  return picked
}

function openSticker(row: StickerRow): void {
  activeSticker.value = row
}

/** 面板上的用途：第一个是主用途，其余放「另有」里（不给就整行不出现）。 */
const activeScenes = computed(() => (activeSticker.value ? stickerScenes(activeSticker.value) : []))

/** 有没有在筛选：决定空状态说「没有匹配」还是「库里还没有」——两件事不能混。 */
const hasStickerFilter = computed(() =>
  Boolean(filters.value.q || filters.value.status || filters.value.emotion),
)

/** 后端只在「取完整个匹配窗口」时给 total，其余为 null——界面照实说，不拿条数冒充总数。 */
const total = computed(() => stickers.data.value?.total ?? null)

/**
 * 情绪候选必须独立于当前筛选：标签既不是封闭枚举（由画面摘要推断、或模型直接给出），
 * 也没有单独的口径接口，所以只能扫全库。
 * 按状态逐个取（带 emotion/intent 关键词时后端只从在用的表情里挑，只有不带关键词
 * 才按状态取全），再与当前结果并集——于是筛到 0 条时下拉里仍然是完整候选。
 */
const FACET_PAGE = 500
const FACET_MAX_ROWS = 2000
const FACET_STATUSES = ['active', 'disabled', 'archived'] as const

const facetEmotions = ref<string[]>([])
const facetsTruncated = ref(false)

async function loadFacets(): Promise<void> {
  const tags = new Set<string>()
  let truncated = false
  try {
    for (const status of FACET_STATUSES) {
      let offset = 0
      for (;;) {
        const data = await api.get<StickersView>('/stickers', {
          query: { status, limit: FACET_PAGE, offset },
        })
        const items = data.items ?? []
        for (const row of items) for (const tag of row.emotion_tags ?? []) if (tag) tags.add(tag)
        offset += items.length
        const total = data.total ?? null
        if (items.length < FACET_PAGE) break
        if (total !== null && offset >= total) break
        if (offset >= FACET_MAX_ROWS) {
          truncated = true
          break
        }
      }
    }
    facetEmotions.value = [...tags].sort()
    facetsTruncated.value = truncated
  } catch {
    // 扫不到就退回当前结果里的标签：先保住筛选可用，不因此报错挡住整页。
    facetEmotions.value = []
    facetsTruncated.value = false
  }
}

const emotionOptions = computed(() => {
  const set = new Set(facetEmotions.value)
  for (const row of rows.value) for (const tag of row.emotion_tags ?? []) if (tag) set.add(tag)
  // 当前生效的情绪必须始终在候选里：否则下拉里找不到这一项，触发按钮会显示成空的，
  // 用户看到「全部情绪」却还在按某个情绪过滤。与记忆页同一口径。
  if (filters.value.emotion) set.add(filters.value.emotion)
  return [...set].sort()
})

/** 下拉选项：先「全部情绪」，再接可用标签。 */
const emotionMenu = computed(() => [
  { value: '', label: '全部情绪' },
  ...emotionOptions.value.map((tag) => ({ value: tag, label: tag })),
])

async function act(row: StickerRow, action: 'enable' | 'disable' | 'delete'): Promise<void> {
  const id = row.sticker_id
  if (id === null || busyId.value !== null) return
  busyId.value = id
  try {
    if (action === 'delete') await api.post(`/stickers/${id}/delete`, { confirm: 'delete' })
    else await api.post(`/stickers/${id}/${action}`)
    toast(action === 'delete' ? '已归档这张表情' : action === 'enable' ? '已启用' : '已停用')
    await stickers.load()
  } catch (error) {
    reportWriteFailure(error, '这张表情没有改成功，可以再试一次。', 'stickers')
  } finally {
    busyId.value = null
    pendingDelete.value = null
  }
}

/**
 * 重扫目录：`POST /stickers/reindex`。
 *
 * 收进库的东西要看得见，**没进库的更要看得见**（维护者 2026-12-12 遇到过图凭空消失：
 * 文件被挪进 `rejected/`，库没写、页面没提示）。所以扫描结果不停在 toast 上，
 * 而是落在页面上；回包带 `rejected` 时逐条说清是哪一个文件、为什么没收。
 *
 * 字段口径与 QQ聊天 2026-12-12 冻结件（`frozen-cdb2474a`）对齐：
 *   `rejected: [{file, reason, moved}]`、`rejected_reasons: {"not_an_image": 2, …}`；
 *   `moved=false` 表示文件**没搬走**（被占用之类），这时不能说「已挪到 rejected」。
 * 明细有 200 条上限，所以「总数」优先用计数里的和，别拿列表长度冒充。
 */
interface RejectedFile {
  file: string
  reason: string
  moved?: boolean
}
interface ReindexResult {
  scanned: number
  added?: number | null
  updated?: number | null
  removed?: number | null
  state?: Record<string, number>
  rejected?: RejectedFile[]
  rejected_reasons?: Record<string, number>
}

const scanReport = ref<{ scanned: number; rejected: RejectedFile[]; total: number; complete: boolean } | null>(null)

/** 没收进库的原因 → 人话。后端这会只可能给两类，其余留位置但认不出就不编。 */
const REJECT_REASONS: Record<string, string> = {
  not_an_image: '不是图片',
  empty_file: '文件是空的',
  unreadable_image: '图片打不开（可能下载不完整）',
  unsupported_type: '这个格式不收',
}

function rejectReason(reason: string): string {
  return REJECT_REASONS[String(reason ?? '').trim()] ?? ''
}

async function reindex(): Promise<void> {
  if (reindexing.value) return
  reindexing.value = true
  try {
    const result = await api.post<ReindexResult>('/stickers/reindex')
    const rejected = Array.isArray(result.rejected) ? result.rejected : []
    const counts = result.rejected_reasons ?? {}
    const counted = Object.values(counts).reduce((sum, value) => sum + Number(value || 0), 0)
    scanReport.value = {
      scanned: Number(result.scanned ?? 0),
      rejected,
      // 明细有上限；有计数就用计数，没有才退回列表长度（不夸大成「全部」）。
      total: counted || rejected.length,
      // 回包里有没有 `rejected` 这个键，决定我能不能说「都进库了」——
      // 没收到拒收列表不等于没有拒收，这一点不能猜。
      complete: Array.isArray(result.rejected),
    }
    toast(
      scanReport.value.total
        ? `扫过 ${scanReport.value.scanned} 张，有 ${scanReport.value.total} 个没进库`
        : `扫过 ${scanReport.value.scanned} 张`,
    )
    await stickers.load()
    void loadFacets()
  } catch (error) {
    reportWriteFailure(error, '重扫没有成功，可以再试一次。', 'stickers')
  } finally {
    reindexing.value = false
    pendingReindex.value = false
  }
}

function statusChip(status: string | null): string {
  if (status === 'active') return 'chip chip-success'
  if (status === 'disabled') return 'chip chip-muted'
  if (status === 'archived') return 'chip chip-muted'
  if (status === 'pending' || status === 'analyzing') return 'chip chip-warning'
  if (status === 'failed') return 'chip chip-danger'
  return 'chip chip-muted'
}

let searchTimer: number | undefined
watch(
  () => [filters.value.q, filters.value.status, filters.value.emotion],
  () => {
    window.clearTimeout(searchTimer)
    searchTimer = window.setTimeout(() => void stickers.load(), 250)
  },
)

onMounted(() => {
  void stickers.load()
  void loadFacets()
})
onRefresh(() => {
  void stickers.load()
  void loadFacets()
})
</script>

<template>
  <div class="page">
    <PageHeader title="表情包">
      <div class="row">
        <input
          v-model="filters.q"
          class="input"
          style="width: 180px"
          type="search"
          placeholder="搜文件名或标签…"
          data-test="stickers-search"
        />
        <SelectMenu
          :model-value="filters.emotion"
          :options="emotionMenu"
          aria-label="情绪"
          test-id="stickers-emotion"
          @update:model-value="(value) => (filters.emotion = String(value))"
        />
        <div class="segmented" role="group" aria-label="状态" data-test="stickers-status">
          <button :class="{ active: filters.status === '' }" @click="filters.status = ''">全部</button>
          <button :class="{ active: filters.status === 'active' }" @click="filters.status = 'active'">启用中</button>
          <button :class="{ active: filters.status === 'disabled' }" @click="filters.status = 'disabled'">已停用</button>
          <button :class="{ active: filters.status === 'archived' }" @click="filters.status = 'archived'">已归档</button>
        </div>
        <button class="btn btn-secondary" :disabled="reindexing" data-test="stickers-reindex" @click="pendingReindex = true">
          重扫目录
        </button>
      </div>
    </PageHeader>

    <SectionCard
      title="表情库"
      :subtitle="total === null ? `本页 ${rows.length} 张` : `共 ${total} 张`"
    >
      <StateBlock
        :loading="stickers.loading.value"
        :error="stickers.error.value"
        :code="stickers.code.value"
        :empty="rows.length === 0"
        :empty-title="hasStickerFilter ? '没有匹配的表情' : '还没有表情'"
        :empty-text="
          hasStickerFilter
            ? '换个情绪、换个状态，或者清掉搜索词试试。'
            : '表情库没启用，或者目录里还没有图；点「重扫目录」会重新扫描磁盘。'
        "
        :rows="5"
        @retry="stickers.load()"
      >
        <div class="stickers">
          <div
            v-for="row in rows"
            :key="String(row.sticker_id)"
            class="sticker"
            data-test="sticker-card"
            tabindex="0"
            @click="openSticker(row)"
            @keydown.enter="openSticker(row)"
          >
            <div class="sticker-thumb">
              <img
                v-if="row.valid && row.preview_url && !brokenPreviews[String(row.sticker_id)]"
                :src="row.preview_url"
                :alt="stickerTitle(row)"
                loading="lazy"
                @error="brokenPreviews[String(row.sticker_id)] = true"
              />
              <span v-else class="caption">看不了预览</span>
            </div>
            <div class="row">
              <span class="body-s strong sticker-name" :title="stickerTitle(row)">{{ stickerTitle(row) }}</span>
              <span class="spacer" />
              <span :class="statusChip(row.status)">{{ text(row.status, '—') }}</span>
            </div>
            <div v-if="row.emotion_tags?.length" class="row-wrap">
              <span v-for="tag in row.emotion_tags" :key="'e' + tag" class="chip chip-pink">{{ tag }}</span>
            </div>
            <span class="caption">
              用过 {{ row.usage_count }} 次 · 最近 {{ relativeTime(row.last_used_at) }} ·
              {{ row.origin === 'collected' ? '从聊天收集' : text(row.origin, '来源未记') }}
            </span>
            <span v-if="!row.valid" class="caption">这张图不见了或打不开，不会发出去。</span>
            <span v-if="row.safety_status && row.safety_status !== 'ok'" class="caption">
              安全检查：{{ row.safety_status }}
            </span>
            <div class="row" @click.stop>
              <button
                class="btn btn-secondary btn-sm"
                :disabled="busyId === row.sticker_id || row.sticker_id === null"
                @click="act(row, row.status === 'active' ? 'disable' : 'enable')"
              >
                {{ row.status === 'active' ? '停用' : '启用' }}
              </button>
              <button
                class="btn btn-ghost btn-sm"
                :disabled="busyId === row.sticker_id || row.sticker_id === null"
                @click="pendingDelete = row"
              >
                归档
              </button>
            </div>
          </div>
        </div>
      </StateBlock>
    </SectionCard>

    <!-- 扫描结果：进了库的、没进库的都摊在页面上，不只在 toast 里闪一下。 -->
    <div v-if="scanReport" class="scan-report" data-test="stickers-scan-report">
      <p class="body-s">
        扫过 {{ scanReport.scanned }} 张{{
          scanReport.complete ? `，${scanReport.total} 个没进库。` : '。'
        }}
      </p>
      <ul v-if="scanReport.rejected.length" class="scan-rejects">
        <li v-for="item in scanReport.rejected" :key="item.file" class="caption">
          {{ item.file }}<template v-if="rejectReason(item.reason)">——{{ rejectReason(item.reason) }}</template>
          <template v-if="item.moved === false">（还在原处，下次重扫会再试）</template>
        </li>
      </ul>
      <p v-if="scanReport.rejected.length < scanReport.total" class="caption">
        只列了前 {{ scanReport.rejected.length }} 个。
      </p>
      <p v-if="scanReport.complete && !scanReport.total" class="caption">都进库了。</p>
      <p v-if="scanReport.rejected.some((item) => item.moved !== false)" class="caption">
        没进库的图会被挪到表情目录下的 rejected 文件夹，可以从那里把文件移回来。
      </p>
    </div>

    <p v-if="facetsTruncated" class="caption">表情超过 2000 张，情绪候选只统计了前面这些。</p>

    <!--
      详情：点卡片就开，一次点击看到图、名字、描述、情绪、适合的场合（维护者 2026-12-12）。
      后端没给的字段（描述、显示名）不显示也不补「暂无」——缺什么就不摆什么。
    -->
    <Drawer
      :open="activeSticker !== null"
      :title="activeSticker ? stickerTitle(activeSticker) : '表情'"
      @close="activeSticker = null"
    >
      <div v-if="activeSticker" class="stack" data-test="sticker-detail">
        <div class="detail-thumb">
          <img
            v-if="activeSticker.valid && activeSticker.preview_url && !brokenPreviews[String(activeSticker.sticker_id)]"
            :src="activeSticker.preview_url"
            :alt="stickerTitle(activeSticker)"
            @error="brokenPreviews[String(activeSticker.sticker_id)] = true"
          />
          <span v-else class="caption">看不了预览</span>
        </div>

        <div class="stack" style="gap: var(--ct-space-1)">
          <span class="caption">名字</span>
          <span class="body-s strong">{{ stickerTitle(activeSticker) }}</span>
          <span
            v-if="activeSticker.file_name && activeSticker.file_name !== stickerTitle(activeSticker)"
            class="caption mono"
          >
            文件：{{ activeSticker.file_name }}
          </span>
        </div>

        <div v-if="stickerDescription(activeSticker)" class="stack" style="gap: var(--ct-space-1)">
          <span class="caption">描述</span>
          <span class="body-s">{{ stickerDescription(activeSticker) }}</span>
        </div>

        <div v-if="activeSticker.emotion_tags?.length" class="stack" style="gap: var(--ct-space-1)">
          <span class="caption">情绪</span>
          <div class="row-wrap">
            <span v-for="tag in activeSticker.emotion_tags" :key="'de' + tag" class="chip chip-pink">{{ tag }}</span>
          </div>
        </div>

        <div v-if="activeScenes.length" class="stack" style="gap: var(--ct-space-1)">
          <span class="caption">适合的场合</span>
          <div class="row-wrap">
            <span class="chip chip-muted">{{ activeScenes[0] }}</span>
          </div>
          <span v-if="activeScenes.length > 1" class="caption">
            另有：{{ activeScenes.slice(1).join('、') }}
          </span>
        </div>

        <span class="caption">
          用过 {{ activeSticker.usage_count }} 次 · 最近 {{ relativeTime(activeSticker.last_used_at) }} ·
          {{ activeSticker.origin === 'collected' ? '从聊天收集' : text(activeSticker.origin, '来源未记') }}
        </span>
        <span v-if="!activeSticker.valid" class="caption">这张图不见了或打不开，不会发出去。</span>
      </div>
    </Drawer>

    <ConfirmDialog
      :open="pendingReindex"
      title="重新扫描表情目录？"
      detail="会扫描表情目录并更新索引；扫描本身不会删除任何记录。大目录可能要等一会儿。"
      confirm-label="开始扫描"
      :busy="reindexing"
      @confirm="reindex"
      @cancel="pendingReindex = false"
    />

    <ConfirmDialog
      :open="pendingDelete !== null"
      title="归档这张表情？"
      detail="归档后她不会再发送这张表情，记录仍会保留。"
      confirm-label="归档"
      :busy="busyId !== null"
      @confirm="pendingDelete && act(pendingDelete, 'delete')"
      @cancel="pendingDelete = null"
    />
  </div>
</template>

<style scoped>
.stickers {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
  gap: var(--ct-card-gap);
}
.sticker {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-1);
  padding: var(--ct-space-3);
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius-md);
  background: var(--ct-bg-soft);
  cursor: pointer;
}
.sticker:hover {
  border-color: var(--ct-honey-strong);
}
/* 名字太长就省略，悬停用 title 露出全名（维护者 2026-12-12 提的）。 */
.sticker-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.detail-thumb {
  min-height: 160px;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--ct-space-3);
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius-md);
  background: var(--ct-bg-soft);
}
.detail-thumb img {
  max-width: 100%;
  max-height: 240px;
  object-fit: contain;
}
.sticker-thumb {
  height: 96px;
  display: flex;
  align-items: center;
  justify-content: center;
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius-sm);
  background: var(--ct-surface);
}
.sticker-thumb img {
  max-width: 100%;
  max-height: 100%;
  object-fit: contain;
}
.scan-report {
  margin-top: var(--ct-space-3);
  padding: var(--ct-space-3);
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius-md);
  background: var(--ct-bg-soft);
}
.scan-rejects {
  margin: var(--ct-space-2) 0;
  padding-left: var(--ct-space-4);
  list-style: disc;
  max-height: 12rem;
  overflow: auto;
}
</style>

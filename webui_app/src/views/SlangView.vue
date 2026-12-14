<script setup lang="ts">
/**
 * 黑话与表情学习：她从聊天里学到的说法（口癖 / pattern）。
 *
 * 数据：`GET /api/v1/expressions`；动作：`POST /api/v1/expressions/{id}/{enable|disable|delete}`。
 * 删除**要** `confirm=delete`（后端会连来源与向量一起删），所以界面上必须让用户看清再点。
 * 与「表情」那页的区别：这里学的是**说话方式**，那页存的是**图片**。
 */
import { computed, onMounted, ref, watch } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import SectionCard from '../components/SectionCard.vue'
import StateBlock from '../components/StateBlock.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import { api } from '../api/client'
import { createSlice } from '../composables/slice'
import { onRefresh } from '../composables/hotkeys'
import { toast } from '../composables/toast'
import { reportWriteFailure } from '../composables/errors'
import { dateTime, relativeTime, text } from '../composables/format'
import type { ExpressionRow, ExpressionsView } from '../types'

const statusFilter = ref('')
const busyId = ref<number | null>(null)
const pendingDelete = ref<ExpressionRow | null>(null)

const expressions = createSlice<ExpressionsView>((signal) =>
  api.get('/expressions', { query: { status: statusFilter.value || undefined }, signal }),
)

const rows = computed(() => expressions.data.value?.items ?? [])
const stats = computed(() => expressions.data.value?.stats ?? {})

const statRows = computed(() => Object.entries(stats.value).map(([key, value]) => ({ key, value })))

async function act(row: ExpressionRow, action: 'enable' | 'disable' | 'delete'): Promise<void> {
  const id = row.pattern_id
  if (id === null || busyId.value !== null) return
  busyId.value = id
  try {
    if (action === 'delete') {
      await api.post(`/expressions/${id}/delete`, { confirm: 'delete' })
      toast('已删除这条说法')
    } else {
      await api.post(`/expressions/${id}/${action}`)
      toast(action === 'enable' ? '已启用' : '已停用')
    }
    await expressions.load()
  } catch (error) {
    reportWriteFailure(error, '这条说话习惯没有改成功，可以再试一次。', 'slang')
  } finally {
    busyId.value = null
    pendingDelete.value = null
  }
}

function statusChip(status: string): string {
  if (status === 'active') return 'chip chip-success'
  if (status === 'disabled' || status === 'rejected') return 'chip chip-muted'
  if (status === 'pending' || status === 'candidate') return 'chip chip-warning'
  return 'chip chip-muted'
}

watch(statusFilter, () => void expressions.load())

onMounted(() => void expressions.load())
onRefresh(() => void expressions.load())
</script>

<template>
  <div class="page">
    <PageHeader title="说话习惯">
      <div class="row">
        <div class="segmented" role="group" aria-label="状态">
          <button :class="{ active: statusFilter === '' }" @click="statusFilter = ''">全部状态</button>
          <button :class="{ active: statusFilter === 'active' }" @click="statusFilter = 'active'">启用中</button>
          <button :class="{ active: statusFilter === 'disabled' }" @click="statusFilter = 'disabled'">已停用</button>
        </div>
        <button class="btn btn-ghost" data-test="slang-refresh" @click="expressions.load()">刷新</button>
      </div>
    </PageHeader>

    <div v-if="statRows.length" class="row-wrap">
      <span v-for="item in statRows" :key="item.key" class="chip chip-muted">
        {{ item.key }} {{ item.value }}
      </span>
    </div>

    <SectionCard title="学到的说法">
      <StateBlock
        :loading="expressions.loading.value"
        :error="expressions.error.value"
        :code="expressions.code.value"
        :empty="rows.length === 0"
        empty-title="还没学到任何说法"
        empty-text="她还没从聊天里学出稳定的说法；也可能是被筛选条件滤掉了。"
        :rows="5"
        @retry="expressions.load()"
      >
        <table class="table">
          <thead>
            <tr>
              <th>说法</th>
              <th>类型</th>
              <th>出现</th>
              <th>说过的人</th>
              <th>她用</th>
              <th>状态</th>
              <th>最近</th>
              <th>动作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in rows" :key="String(row.pattern_id)">
              <td>
                <div class="stack" style="gap: 2px">
                  <span>{{ text(row.pattern) }}</span>
                  <span class="caption mono">{{ text(row.scope_key, '不限群') }}</span>
                </div>
              </td>
              <td class="caption">{{ text(row.kind) }}</td>
              <td class="num">{{ row.occurrences }}</td>
              <td class="num">{{ row.speakers }}</td>
              <td class="num">{{ row.use_count }}</td>
              <td><span :class="statusChip(String(row.status))">{{ text(row.status) }}</span></td>
              <td class="caption" :title="dateTime(row.last_seen)">{{ relativeTime(row.last_seen) }}</td>
              <td>
                <div class="row">
                  <button
                    class="btn btn-secondary btn-sm"
                    :disabled="busyId === row.pattern_id || row.pattern_id === null"
                    @click="act(row, row.status === 'active' ? 'disable' : 'enable')"
                  >
                    {{ row.status === 'active' ? '停用' : '启用' }}
                  </button>
                  <button
                    class="btn btn-ghost btn-sm"
                    :disabled="busyId === row.pattern_id || row.pattern_id === null"
                    @click="pendingDelete = row"
                  >
                    删除
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </StateBlock>
    </SectionCard>

    <p class="caption">
      停用后她不会再用这条说法，记录仍保留。
    </p>

    <ConfirmDialog
      :open="pendingDelete !== null"
      title="删掉这条说法？"
      :detail="
        pendingDelete
          ? `「${text(pendingDelete.pattern)}」连同 ${pendingDelete.occurrences} 次使用线索一起删除，不能撤销。只想让她不再使用时，请选择「停用」。`
          : ''
      "
      confirm-label="删除"
      :busy="busyId !== null"
      @confirm="pendingDelete && act(pendingDelete, 'delete')"
      @cancel="pendingDelete = null"
    />
  </div>
</template>

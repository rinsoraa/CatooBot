<script setup lang="ts">
/**
 * 能力与插件：装了哪些插件、在不在跑、各自带哪些工具，以及插件的安装/更新/回退/卸载。
 *
 * 四条管理流程（安装 / 更新 / 回退 / 卸载）在 `PluginManagementSection` 里，
 * 「模型服务」页用的是同一个组件——功能只有一份实现，两页不会各写一套。
 * 启停（启用 / 停用）由本页注入，因为动作与刷新逻辑在页面这一层。
 */
import { computed, onMounted, ref } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import SectionCard from '../components/SectionCard.vue'
import StateBlock from '../components/StateBlock.vue'
import PluginManagementSection from '../components/PluginManagementSection.vue'
import OptionalComponents from '../components/OptionalComponents.vue'
import { api } from '../api/client'
import { createSlice } from '../composables/slice'
import { onRefresh } from '../composables/hotkeys'
import { toast } from '../composables/toast'
import { text } from '../composables/format'
import { describePluginError } from '../pluginAdmin'
import type { PluginListPayload, PluginRow, ToolListPayload } from '../types'

const plugins = createSlice<PluginListPayload>((signal) => api.get('/plugins', { signal }))
const tools = createSlice<ToolListPayload>((signal) => api.get('/tools', { signal }))

const busyId = ref('')

const rows = computed(() => plugins.data.value?.items ?? [])
const toolRows = computed(() => tools.data.value?.items ?? [])

const frozenRows = computed(() => rows.value.filter((row) => row.frozen))

async function toggle(row: PluginRow): Promise<void> {
  if (busyId.value) return
  busyId.value = String(row.id)
  const action = row.enabled ? 'disable' : 'enable'
  try {
    await api.post(`/plugins/${encodeURIComponent(row.id)}/${action}`, action === 'disable' ? { confirm: true } : {})
    toast(`${row.name} 已${action === 'disable' ? '停用' : '启用'}`)
    await plugins.load()
  } catch (error) {
    const described = describePluginError(error)
    toast(described.text, 'error')
  } finally {
    busyId.value = ''
  }
}

function refresh(): void {
  void plugins.load()
  void tools.load()
}

onMounted(refresh)
onRefresh(refresh)
</script>

<template>
  <div class="page">
    <PageHeader title="能力与插件">
      <div class="row">
        <button class="btn btn-ghost" data-test="plugins-refresh" @click="refresh">刷新</button>
      </div>
    </PageHeader>

    <div v-if="frozenRows.length" class="banner banner-warning">
      有 {{ frozenRows.length }} 个插件被冻结，冻结期间它们的工具不会被执行。
    </div>

    <PluginManagementSection :plugins="plugins" :tools="tools" :toggle-busy="busyId !== ''">
      <template #toggle="{ row, locked }">
        <button
          class="btn btn-secondary btn-sm"
          :disabled="Boolean(locked) || busyId === String(row.id)"
          :title="row.bundled === true ? '随包插件不能卸载，停用和启用随时可以切' : ''"
          :data-test="`plugin-toggle-${row.id}`"
          @click="toggle(row)"
        >
          {{ row.enabled ? '停用' : '启用' }}
        </button>
      </template>
    </PluginManagementSection>

    <OptionalComponents />

    <SectionCard title="工具归属">
      <StateBlock
        :loading="tools.loading.value"
        :error="tools.error.value"
        :code="tools.code.value"
        :empty="toolRows.length === 0"
        empty-title="没有列到工具"
        empty-text="插件没有注册任何工具。"
        :rows="4"
        @retry="tools.load()"
      >
        <table class="table">
          <thead>
            <tr>
              <th>工具</th>
              <th>归属</th>
              <th>分类</th>
              <th>状态</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="tool in toolRows" :key="tool.name">
              <td>{{ tool.name }}</td>
              <td class="caption">{{ text(tool.plugin, 'system') }}</td>
              <td class="caption">{{ text(tool.category) }}</td>
              <td>
                <span v-if="tool.frozen" class="chip chip-warning">冻结</span>
                <span v-else-if="tool.enabled === false" class="chip chip-muted">未启用</span>
                <span v-else class="chip chip-success">可用</span>
              </td>
            </tr>
          </tbody>
        </table>
      </StateBlock>
    </SectionCard>
  </div>
</template>

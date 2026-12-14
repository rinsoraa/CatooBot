<script setup lang="ts">
import { computed, ref } from 'vue'
import ConfirmDialog from './ConfirmDialog.vue'
import PluginCard from './PluginCard.vue'
import SectionCard from './SectionCard.vue'
import StateBlock from './StateBlock.vue'
import { loadAll, type Slice } from '../composables/slice'
import { toast } from '../composables/toast'
import { capsVersion } from '../shell/caps'
import type { PluginListPayload, PluginPreview, PluginRow, ToolListPayload, ToolRow } from '../types'

const props = defineProps<{
  plugins: Slice<PluginListPayload>
  tools: Slice<ToolListPayload>
  toggleBusy?: boolean
}>()
// Parents create one pair of slices; package actions and the tool overview share refreshes.
const { plugins, tools } = props
import {
  copyForCode,
  describePluginError,
  disablePlugin,
  hasShellPicker,
  importPlugin,
  pickPluginZip,
  previewPlugin,
  rollbackPlugin,
  uninstallPlugin,
  type PluginActionError,
} from '../pluginAdmin'
const pluginRows = computed<PluginRow[]>(() => plugins.data.value?.items ?? [])
const allTools = computed<ToolRow[]>(() => tools.data.value?.items ?? [])

/** `/plugins` 端点不存在（旧核）：只给一条 banner，不造假卡。 */
const pluginsApiMissing = computed(() => {
  if (!plugins.error.value) return false
  const code = String(plugins.code.value ?? '')
  return plugins.status.value === 404 || code.includes('not_found') || code.includes('plugins.disabled')
})

function toolsOf(pluginId: string): ToolRow[] {
  return allTools.value.filter((tool) => tool.plugin === pluginId)
}

const listReady = computed(() => plugins.data.value !== null && !plugins.error.value && !plugins.loading.value)

// --------------------------------------------------------- 插件管理（片 1b）
//
// 四条流程都遵守同一个顺序：**先预检 → 再确认 → 最后落盘**。
// 更新/回退/卸载之前必须停用：后端 `installer._require_disabled()` 是硬约束
// （否则 400 `plugin.must_disable_first`），界面不装作能原地热替换。
// 界面一次只跑一个插件操作（busy 期间所有动作禁用）。

/** 桌面壳有没有文件选择器：没有（浏览器 / 没声明的壳）就不渲染安装/更新按钮（不是禁用）。 */
const canPickPlugin = computed(() => {
  capsVersion.value // 依赖能力声明：壳声明到位后按钮自己出现
  return hasShellPicker()
})

const pluginBusy = ref(false)
const pluginBusyLabel = ref('')
const pluginError = ref<PluginActionError | null>(null)

/** 预检结果（有值 = 确认框打开） */
const installFlow = ref<{ path: string; preview: PluginPreview; requestedId: string | null } | null>(null)
const overwriteNeeded = ref(false)

type CardActionKind = 'rollback' | 'uninstall'
const cardAction = ref<{ kind: CardActionKind; row: PluginRow } | null>(null)

const installTitle = computed(() => {
  const preview = installFlow.value?.preview
  if (!preview) return ''
  return preview.action === 'updated' ? `更新 ${preview.name}` : `安装 ${preview.name}`
})

const installDetail = computed(() => {
  const flow = installFlow.value
  if (!flow) return ''
  const preview = flow.preview
  const lines: string[] = [
    `id：${preview.id}`,
    `版本：v${preview.version}`,
  ]
  if (preview.action === 'updated') lines.push(`已安装：v${preview.installed_version ?? '未知'}`)
  if (preview.capabilities.length) lines.push(`能力：${preview.capabilities.join('、')}`)
  if (preview.dependencies.length) {
    const deps = preview.dependencies
      .map((dep) => `${dep.id}>=${dep.version}${dep.satisfied ? '' : '（未满足）'}`)
      .join('、')
    lines.push(`依赖：${deps}`)
  }
  if (overwriteNeeded.value) lines.push('已存在同版本备份：继续会覆盖那份旧备份。')
  lines.push('')
  lines.push('安装插件就是信任它的作者。请只安装来源可信的插件。')
  if (preview.action === 'updated') {
    lines.push('确认后会先停用插件。更新完成后，需要手动启用。')
  }
  return lines.join('\n')
})

const cardDialogTitle = computed(() => {
  const action = cardAction.value
  if (!action) return ''
  if (action.kind === 'uninstall') return `卸载 ${action.row.name}`
  const version = String(action.row.backup_version ?? '')
  return version ? `回退到 v${version}` : '回退'
})

const cardDialogDetail = computed(() => {
  const action = cardAction.value
  if (!action) return ''
  const row = action.row
  const lines: string[] = []
  if (action.kind === 'uninstall') {
    lines.push('插件代码会被移出安装目录（不可逆）。')
    const dataDir = String(row.data_dir ?? '')
    if (dataDir && !/[\\:]/.test(dataDir) && !dataDir.startsWith('/')) {
      lines.push(`数据位置：${dataDir}（不会删除，重新装回来还能用）`)
    } else {
      lines.push('插件数据会保留，重新安装后仍可使用。')
    }
    if (row.enabled || row.loaded) lines.push('它现在还在启用中：确认后会先停用它。')
  } else {
    const version = String(row.backup_version ?? '')
    lines.push(`当前 v${row.version} 会被换成备份里的 v${version || '（未知）'}。`)
    lines.push('插件数据目录不动。')
    if (row.enabled || row.loaded) lines.push('确认后会先停用它。')
  }
  return lines.join('\n')
})

const cardDialogConfirmLabel = computed(() => {
  const action = cardAction.value
  if (!action) return '确定'
  if (action.kind === 'uninstall') return '卸载'
  if (action.kind === 'rollback') return '回退'
  return '确定'
})

/** 卸载必须逐字输入 id 才能确认：后端要求 `confirm === plugin_id`，界面让它看得见。 */
const cardDialogRequireText = computed(() =>
  cardAction.value?.kind === 'uninstall' ? cardAction.value.row.id : '',
)

async function reloadAfterPluginAction(): Promise<void> {
  await loadAll([plugins, tools])
}

/** 三个破坏性动作的共同前置：还在启用/在跑就先停用它。 */
async function ensureDisabled(row: PluginRow): Promise<void> {
  if (row.enabled || row.loaded) await disablePlugin(row.id, true)
}

/** 统一 busy 包装：失败只记一条插件错误，不弹系统对话框。 */
async function runPluginOperation(label: string, work: () => Promise<void>): Promise<void> {
  pluginBusy.value = true
  pluginBusyLabel.value = label
  pluginError.value = null
  try {
    await work()
  } catch (cause) {
    pluginError.value = describePluginError(cause)
  } finally {
    await reloadAfterPluginAction()
    pluginBusy.value = false
    pluginBusyLabel.value = ''
  }
}

/** 安装/更新的第 2 段：选文件 → 预检 → 打开确认框。 */
async function beginInstall(requestedId: string | null): Promise<void> {
  if (!canPickPlugin || !listReady.value || pluginBusy.value || props.toggleBusy) return
  pluginError.value = null
  overwriteNeeded.value = false
  pluginBusy.value = true
  pluginBusyLabel.value = '选择插件包'
  let path: string | null = null
  try {
    path = await pickPluginZip()
  } catch (cause) {
    pluginError.value = describePluginError(cause)
  }
  if (!path) {
    pluginBusy.value = false
    pluginBusyLabel.value = ''
    return
  }
  pluginBusyLabel.value = '预检'
  try {
    const preview = await previewPlugin(path)
    if (preview.blocked?.code) {
      const code = preview.blocked.code
      pluginError.value = { code, text: copyForCode(code), status: null }
      return
    }
    if (requestedId && preview.id !== requestedId) {
      pluginError.value = {
        code: 'ui.package.mismatch',
        text: `所选包是 ${preview.id} 的，不是这个插件的；请选对应的包。`,
        status: null,
      }
      return
    }
    if (requestedId && preview.action !== 'updated') {
      pluginError.value = {
        code: 'ui.package.not_update',
        text: `所选包是新的插件 ${preview.id}，不是这个插件的新版本。`,
        status: null,
      }
      return
    }
    if (!/^[a-f0-9]{64}$/i.test(preview.source_sha256)) {
      pluginError.value = { code: null, text: '无法核对插件包，请重新选择。', status: null }
      return
    }
    installFlow.value = { path, preview, requestedId }
  } catch (cause) {
    pluginError.value = describePluginError(cause)
  } finally {
    pluginBusy.value = false
    pluginBusyLabel.value = ''
  }
}

/** 安装/更新的第 4 段：确认后落盘（必要时先停用）。 */
async function confirmInstall(): Promise<void> {
  const flow = installFlow.value
  if (!flow || pluginBusy.value || props.toggleBusy) return
  const label = flow.preview.action === 'updated' ? '更新' : '安装'
  await runPluginOperation(label, async () => {
    if (flow.preview.action === 'updated') {
      const row = pluginRows.value.find((item) => item.id === flow.preview.id)
      if (row) await ensureDisabled(row)
    }
    try {
      const result = await importPlugin(flow.path, flow.preview.source_sha256, overwriteNeeded.value)
      installFlow.value = null
      overwriteNeeded.value = false
      const version = result.to_version ?? result.version ?? flow.preview.version
      // 装完必查「装载扫描认不认它」：缺 __init__.py 之类的包会安装成功、文件也落盘，
      // 但扫描看不到它（列表里没有 → enable/rollback/uninstall 全部 not_found，重启也一样）。
      // 这不是界面能修的，但必须当场说清楚，别让用户以为装上了。
      await plugins.load()
      const seen = (plugins.data.value?.items ?? []).some((item) => item.id === flow.preview.id)
      if (!seen) {
        pluginError.value = {
          code: 'ui.installed_not_scanned',
          text:
            `包装进去了（v${version}），可是插件列表里没有它：这个包缺少插件必需的入口文件，` +
            `现在用不了，启用、回退、卸载都会找不到它。` +
            `清理办法：到插件目录里删掉名叫「${flow.preview.id}」的那个文件夹，再找作者要结构完整的包重新安装。`,
          status: null,
        }
        return
      }
      toast(
        result.action === 'updated'
          ? `已更新到 v${version}，插件是停用状态，点「启用」才会生效`
          : `已安装 v${version}，点「启用」才会生效`,
      )
    } catch (cause) {
      const error = describePluginError(cause)
      if (error.code === 'plugin.backup_exists') {
        overwriteNeeded.value = true
        pluginError.value = error
        return
      }
      throw cause
    }
  })
}

function openCardAction(kind: CardActionKind, row: PluginRow): void {
  if (!listReady.value || pluginBusy.value || props.toggleBusy || row.bundled === true || typeof row.uninstallable !== 'boolean') return
  if (kind === 'rollback' && !row.backup_version) return
  if (kind === 'uninstall' && row.uninstallable !== true) return
  pluginError.value = null
  cardAction.value = { kind, row }
}

/** 卡内动作。**更新和安装走同一条路**：直接开壳的选择器 → 预检 → 确认；回退/卸载就地确认。 */
async function confirmCardAction(): Promise<void> {
  const action = cardAction.value
  if (!action || pluginBusy.value || props.toggleBusy) return
  const row = action.row
  const label = action.kind === 'uninstall' ? '卸载' : '回退'
  await runPluginOperation(label, async () => {
    await ensureDisabled(row)
    if (action.kind === 'uninstall') {
      await uninstallPlugin(row.id)
      cardAction.value = null
      toast(`已卸载 ${row.name}`)
      return
    }
    const version = String(row.backup_version ?? '')
    await rollbackPlugin(row.id, version || null, true)
    cardAction.value = null
    toast(`已回退 ${row.name}`)
  })
}

</script>

<template>
    <SectionCard title="插件">
      <template #actions>
        <button
          v-if="canPickPlugin && listReady"
          class="btn btn-secondary btn-sm"
          data-test="plugin-action-install"
          :disabled="pluginBusy || toggleBusy"
          :title="pluginBusy ? '另一个插件操作正在进行，等它结束再试' : ''"
          @click="beginInstall(null)"
        >
          从本地安装插件…
        </button>
      </template>

      <p v-if="!canPickPlugin && !pluginsApiMissing" class="caption" data-test="plugin-picker-unavailable">
        暂时不能安装或更新插件：这个窗口打不开选文件的面板。启停不受影响。
      </p>
      <p v-else-if="canPickPlugin" class="caption" data-test="plugin-enable-hint">
        装好或更新之后是停用状态，点卡片上的「启用」才会真正跑起来。
      </p>
      <div v-if="pluginsApiMissing" class="banner banner-warning" data-test="plugins-api-missing">
        当前版本无法管理插件。
      </div>
        <div
          v-if="pluginError"
          class="banner banner-danger"
          data-test="plugin-action-error"
          :data-code="pluginError.code ?? ''"
        >
          <div class="row">
            <span class="body-s">{{ pluginError.text }}</span>
            <span class="spacer" />
            <button class="btn btn-ghost btn-sm" @click="pluginError = null">知道了</button>
          </div>
        </div>
        <p v-if="pluginBusy" class="caption" data-test="plugin-import-busy">
          正在{{ pluginBusyLabel || '处理' }}…（这段时间不接受其它插件操作）
        </p>

      <StateBlock
        :loading="plugins.loading.value"
        :error="plugins.error.value"
        :code="plugins.code.value"
        :status="plugins.status.value"
        human="暂时无法读取插件列表。"
        :empty="!pluginRows.length"
        empty-title="没有已安装的插件"
        empty-text="当前没有插件可显示。"
        :rows="2"
        @retry="plugins.load()"
      >
        <div class="plugins-grid" data-test="plugins-region" :data-plugin-count="pluginRows.length">
          <PluginCard
            v-for="row in pluginRows"
            :key="row.id"
            :row="row"
            :tools="toolsOf(row.id)"
            :busy="pluginBusy || toggleBusy"
            :can-pick="canPickPlugin"
            @update="beginInstall(row.id)"
            @rollback="openCardAction('rollback', row)"
            @uninstall="openCardAction('uninstall', row)"
          >
            <template #toggle>
              <slot name="toggle" :row="row" :locked="pluginBusy || installFlow !== null || cardAction !== null" />
            </template>
          </PluginCard>
        </div>
      </StateBlock>
    </SectionCard>

    <ConfirmDialog
      :open="installFlow !== null"
      :title="installTitle"
      :detail="installDetail"
      test="plugin-action-dialog"
      :preview-id="installFlow?.preview.id ?? ''"
      :preview-version="installFlow?.preview.version ?? ''"
      :confirm-label="overwriteNeeded ? '覆盖备份并更新' : installFlow?.preview.action === 'updated' ? '更新' : '安装'"
      :busy="pluginBusy"
      @confirm="confirmInstall"
      @cancel="!pluginBusy && (installFlow = null)"
    />

    <ConfirmDialog
      :open="cardAction !== null"
      :title="cardDialogTitle"
      :detail="cardDialogDetail"
      test="plugin-action-dialog"
      :require-text="cardDialogRequireText"
      require-hint="按上面显示的名字逐字输入，确认卸载。"
      :confirm-label="cardDialogConfirmLabel"
      :busy="pluginBusy"
      @confirm="confirmCardAction"
      @cancel="!pluginBusy && (cardAction = null)"
    />

</template>

<style scoped>
.plugins-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
  gap: var(--ct-space-3);
  align-items: start;
}
</style>

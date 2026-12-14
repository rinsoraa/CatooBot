<script setup lang="ts">
/**
 * 一张插件卡（V35-08 片 4 只读版 + 片 1b 动作版）。
 *
 * 只读界面上加了三件事（1b）：状态行按 `loaded`/`error` 优先判、
 * 动作按钮（更新/回退/卸载）、以及把「后端字段自相矛盾」如实标出来。
 *
 * 硬规矩（每一条都能被 QA 断言反证）：
 *   1. 标题与 `data-plugin` 只认 `/plugins.name`；`data-plugin` 不从 id 推导。
 *   2. **不比较版本号**：`pending_restart`、`version_changed`、`code_state` 一律只读后端；
 *      不存在 `version === loaded_version` 这类表达式（QA 静态门禁）。
 *   3. **`error.message` 不上屏**：它是原始异常文本（可能带绝对路径），只渲染 `error.code`。
 *   4. **没有 API / 没有壳 → 不渲染按钮**，不是 disabled；有 API 但当前不可用才 disabled + title。
 *   5. `pending_restart=true ∧ loaded=false` 是**合法**的（停用 + stale、启用但装载失败），
 *      此时**不报版本号**，也**不许**判成"后端自相矛盾"。
 */
import { computed, ref } from 'vue'
import { copyForCode } from '../pluginAdmin'
import type { PluginRow, ToolRow } from '../types'

const props = withDefaults(
  defineProps<{
    row: PluginRow
    tools: ToolRow[]
    /** 有插件操作正在进行（界面一次只跑一个，全部动作禁用） */
    busy?: boolean
    /** 桌面壳是否有 `pick_plugin_zip`（浏览器里没有） */
    canPick?: boolean
  }>(),
  { busy: false, canPick: false },
)

const emit = defineEmits<{ update: []; rollback: []; uninstall: [] }>()

const expanded = ref(false)

/** 工具名全量（逗号分隔）：人眼看的是 UI，断言看这个，同源派生。 */
const toolNames = computed(() => props.tools.map((tool) => tool.name).join(','))
const hasTools = computed(() => props.tools.length > 0)
/** 冻结能力块：后端说 frozen 才折叠；不是按插件名猜。 */
const isFrozenCapability = computed(() => props.row.frozen && hasTools.value)
/** 子行 frozen 与父块不一致 → 后端两处不同源，界面如实提示，不挑边。 */
const frozenMismatch = computed(() => {
  if (!props.row.frozen) return false
  return props.tools.some((tool) => tool.frozen !== true)
})

const dims = computed(() => {
  const out: { key: string; label: string }[] = []
  if (props.row.installed) out.push({ key: 'installed', label: '已安装' })
  out.push(props.row.enabled ? { key: 'enabled', label: '已启用' } : { key: 'enabled', label: '已停用' })
  if (props.row.loaded) out.push({ key: 'loaded', label: '已加载' })
  if (props.row.frozen) out.push({ key: 'frozen', label: '已冻结' })
  if (props.row.error) out.push({ key: 'error', label: '有失败记录' })
  return out
})

/** `dir` 只渲染相对名；含分隔符/盘符一律显示 —（隐私防御，E12d 的界面侧）。 */
const safeDir = computed(() => {
  const dir = String(props.row.dir ?? '')
  if (!dir || /[\\/:]/.test(dir)) return '—'
  return dir
})

/** 数据位置同样只认相对路径；缺失就说"未提供"，绝不自造。 */
const safeDataDir = computed(() => {
  const dir = String(props.row.data_dir ?? '')
  if (!dir) return ''
  if (/^[A-Za-z]:|[\\]/.test(dir) || dir.startsWith('/')) return ''
  return dir
})

const subtitle = computed(() => {
  const parts = [props.row.id, `v${props.row.version}`]
  if (props.row.bundled) parts.push('随包')
  return parts.join(' · ')
})

const toggleLabel = computed(() =>
  expanded.value ? '收起' : `展开 ${props.row.tool_count} 项能力`,
)

const errorCode = computed(() => String(props.row.error?.code ?? ''))

/**
 * 加载失败/没加载的**真实原因**（不给用户看「原因未提供」）：
 *   1. 后端给了错误码 → 用码对应的人话；`error.message` 一律不上屏（原始异常文本可能带绝对路径）；
 *   2. 没码 → 用后端其它事实（要重启 / 已冻结 / 这次启动还没加载过）拼一句；
 *   3. 什么都没有 → 指路「后台日志」，并说清这不等于插件坏了。
 */
const loadFailureReason = computed(() => {
  if (errorCode.value) return copyForCode(errorCode.value)
  const bits: string[] = []
  if (props.row.pending_restart) bits.push('它要重启软件后才会加载')
  if (props.row.frozen) bits.push('它现在是冻结状态')
  if (props.row.code_state === 'never_loaded') bits.push('这次启动里它还没被加载过')
  if (bits.length) return `${bits.join('；')}。`
  return '软件里没有它的加载记录；到「后台日志」能看到具体原因。'
})

/**
 * 后端自相矛盾（只认三条；`enabled` **不参与**——`enabled ∧ !loaded` 是可达合法状态）：
 *   a) `pending_restart=false ∧ code_state=stale`
 *   b) `pending_restart=true  ∧ code_state∈{fresh, never_loaded}`
 *   c) `loaded=true          ∧ loaded_version=null`
 * 不认识的 `code_state` 一律不判红（猜枚举会把后端正常演进判成红）。
 */
const inconsistentReason = computed(() => {
  const row = props.row
  const state = row.code_state
  const known = state === 'fresh' || state === 'stale' || state === 'never_loaded'
  const pending = row.pending_restart
  if (pending === false && state === 'stale') return 'a'
  if (pending === true && (state === 'fresh' || state === 'never_loaded')) return 'b'
  if (row.loaded === true && (row.loaded_version === null || row.loaded_version === undefined)) return 'c'
  if (!known && pending === true) return ''
  return ''
})

/** 当下阻断原因是契约漂移（D29 让 409 分支也记 error，所以这个码有决定性）。 */
const driftBlocked = computed(() => errorCode.value === 'plugin.restart_required')

/** 版本号没变但代码变了：只读后端 D30 的布尔值，界面不比较。 */
const sameVersionCodeChanged = computed(
  () => props.row.pending_restart === true && props.row.version_changed === false,
)

// ---------------------------------------------------------------- 动作按钮

/** 后端有没有 1b 字段：`uninstallable` 只有 1b 的 `_row` 才返回。 */
const hasAdminApi = computed(() => typeof props.row.uninstallable === 'boolean')

/** 更新：需要壳选择器 + 1b 字段 + 非随包（随包不可变，后端会 409）。 */
const canOfferUpdate = computed(() => props.canPick && hasAdminApi.value && props.row.bundled !== true)

/** 回退：字段在就渲染；值为 null 时 disabled + title 说原因。 */
const showRollback = computed(() => hasAdminApi.value && props.row.bundled !== true)
const rollbackVersion = computed(() => {
  const value = props.row.backup_version
  return typeof value === 'string' && value ? value : ''
})

/** 卸载：只有明确可卸载才渲染（随包插件连按钮都不出现，改用说明行）。 */
const canOfferUninstall = computed(() => hasAdminApi.value && props.row.uninstallable === true)
const isBundled = computed(() => hasAdminApi.value && props.row.uninstallable === false)

const busyTitle = computed(() => (props.busy ? '另一个插件操作正在进行，等它结束再试' : ''))
</script>

<template>
  <section
    class="card plugin-card"
    data-test="plugin-card"
    :data-plugin="row.name"
    :data-plugin-id="row.id"
    :data-tool-names="toolNames"
    :data-installed="String(row.installed)"
    :data-enabled="String(row.enabled)"
    :data-loaded="String(row.loaded)"
    :data-frozen="String(row.frozen)"
    :data-error="String(Boolean(row.error))"
    :data-code-state="row.code_state ?? ''"
    :data-pending-restart="String(row.pending_restart === true)"
    :data-version-changed="row.version_changed === null ? 'null' : String(row.version_changed ?? '')"
  >
    <div class="row plugin-head">
      <span class="title-m">{{ row.name }}</span>
      <span class="spacer" />
      <span class="caption mono">{{ safeDir }}</span>
    </div>
    <p class="caption mono plugin-id">{{ subtitle }}</p>

    <div class="row-wrap" data-test="plugin-dims">
      <span
        v-for="dim in dims"
        :key="dim.key"
        class="chip"
        :class="dim.key === 'error' ? 'chip-danger' : 'chip-muted'"
      >
        {{ dim.label }}
      </span>
      <span
        v-if="row.pending_restart"
        class="chip chip-honey"
        data-test="plugin-pending-restart"
        :data-loaded-version="row.loaded_version ?? ''"
      >
        重启后生效
      </span>
    </div>

    <!-- 状态行：先看「有没有启用」，再说「加载成没成」——停用的插件绝不冒充「已启用但没加载」。 -->
    <div
      v-if="inconsistentReason"
      class="status problem"
      data-test="plugin-version-inconsistent"
      :data-reason="inconsistentReason"
    >
      版本信息不完整，重启软件后再看一次。
    </div>
    <div v-else-if="!row.enabled" class="status" data-test="plugin-disabled">
      <span class="strong">已停用</span>
      <span class="caption">点「启用」之后它才会真正跑起来。</span>
      <span v-if="errorCode" class="caption" data-test="plugin-last-failure" :data-error="errorCode">
        上次没加载成：{{ loadFailureReason }}
      </span>
    </div>
    <div
      v-else-if="!row.loaded"
      class="status"
      data-test="plugin-load-failed"
      :data-error="errorCode"
    >
      <template v-if="driftBlocked">
        <span class="strong" data-test="plugin-contract-drift-blocking" :data-error-code="errorCode">
          这个插件换过版本，重启软件后才能启用。
        </span>
        <span class="caption">它现在没有在运行；重启后会按新版本加载。</span>
      </template>
      <template v-else>
        <span class="strong">已启用，但没加载成功</span>
        <span class="caption">{{ loadFailureReason }}</span>
      </template>
      <span v-if="row.pending_restart" class="caption">
        插件文件换了，重启软件后才会用新版本。
      </span>
    </div>
    <div v-else class="status">
      <span class="strong">运行中 v{{ row.loaded_version }}</span>
      <span v-if="row.pending_restart" class="caption">新版本已经放好，重启软件后生效。</span>
      <span v-else class="caption">已经是最新的那一版。</span>
      <span
        v-if="errorCode"
        class="caption"
        data-test="plugin-last-op-problem"
        :data-error="errorCode"
      >
        运行中，但最近一次操作有问题：<code class="mono">{{ errorCode }}</code>
      </span>
    </div>

    <p
      v-if="sameVersionCodeChanged"
      class="caption problem"
      data-test="plugin-same-version-code-changed"
      :data-version="row.version"
    >
      版本号没变（v{{ row.version }}），但内容是新的；重启软件后才生效。
    </p>

    <p v-if="row.description" class="caption">{{ row.description }}</p>

    <div v-if="row.dependencies && row.dependencies.length" class="caption deps">
      <span v-for="dep in row.dependencies" :key="dep.id" class="mono">
        {{ dep.id }} &gt;= {{ dep.version }} {{ dep.satisfied ? '✓' : '✗' }}
      </span>
    </div>

    <p v-if="!hasTools" class="caption faint" data-test="plugin-no-tools">这个插件没有附带能力</p>

    <div
      v-else-if="isFrozenCapability"
      class="capability"
      data-test="mc-capability"
      :data-tool-count="row.tool_count"
      :data-tool-names="toolNames"
      :data-frozen-mismatch="String(frozenMismatch)"
    >
      <div class="row">
        <span class="body-s strong">能力</span>
        <span class="caption">{{ row.tool_count }} 项能力</span>
        <span class="spacer" />
        <button
          class="btn btn-secondary btn-sm"
          data-test="mc-tools-toggle"
          :aria-expanded="expanded"
          @click="expanded = !expanded"
        >
          {{ toggleLabel }}
        </button>
      </div>
      <p v-if="frozenMismatch" class="caption problem" data-test="frozen-mismatch-note">
        工具冻结状态和插件对不上。
      </p>
      <p v-if="row.frozen_reason" class="caption faint">{{ row.frozen_reason }}</p>
      <p class="caption faint">冻结状态下这里只做展示，不会连接世界、下载或自动安装。</p>
      <ul v-if="expanded" class="tool-list">
        <li
          v-for="tool in tools"
          :key="tool.name"
          class="tool-row"
          data-test="mc-tool-row"
          :data-tool="tool.name"
          :data-frozen="String(tool.frozen === true)"
          :data-enabled="String(tool.enabled !== false)"
        >
          <span class="mono">{{ tool.name }}</span>
          <span class="caption faint">{{ tool.frozen ? '冻结' : tool.enabled === false ? '已禁用' : '可用' }}</span>
        </li>
      </ul>
    </div>

    <div v-else class="row-wrap" data-test="plugin-tools">
      <span v-for="tool in tools.slice(0, 8)" :key="tool.name" class="chip chip-muted">{{ tool.name }}</span>
      <span v-if="tools.length > 8" class="caption">+{{ tools.length - 8 }}</span>
    </div>

    <!-- 动作行：没有 API / 没有壳 → 不渲染；有 API 但当前不可用 → disabled + title -->
    <div
      v-if="canOfferUpdate || showRollback || canOfferUninstall || isBundled || $slots.toggle"
      class="row-wrap actions"
      data-test="plugin-actions"
      :data-plugin-id="row.id"
    >
      <!-- 启停由父级注入：它拿得到 action 与刷新逻辑，卡片只负责给它一个位置。 -->
      <slot name="toggle" :row="row" :busy="busy" />
      <button
        v-if="canOfferUpdate"
        class="btn btn-secondary btn-sm"
        data-test="plugin-action-update"
        :data-plugin-id="row.id"
        :disabled="busy"
        :title="busyTitle"
        @click="emit('update')"
      >
        从本地更新…
      </button>
      <button
        v-if="showRollback"
        class="btn btn-secondary btn-sm"
        data-test="plugin-action-rollback"
        :data-plugin-id="row.id"
        :data-backup-version="rollbackVersion"
        :disabled="busy || !rollbackVersion"
        :title="busyTitle || (rollbackVersion ? '' : '没有可回退的旧版本')"
        @click="emit('rollback')"
      >
        {{ rollbackVersion ? `回退到 v${rollbackVersion}` : '回退' }}
      </button>
      <button
        v-if="canOfferUninstall"
        class="btn btn-danger btn-sm"
        data-test="plugin-action-uninstall"
        :data-plugin-id="row.id"
        :disabled="busy"
        :title="busyTitle"
        @click="emit('uninstall')"
      >
        卸载
      </button>
      <span v-if="isBundled" class="caption faint" data-test="plugin-disabled-reason">
        随包插件不能卸载（升级会带回来），只能停用。
      </span>
      <span v-if="safeDataDir" class="caption faint" data-test="plugin-data-dir">
        数据位置：<code class="mono">{{ safeDataDir }}</code>（卸载/回退不删除）
      </span>
    </div>
  </section>
</template>

<style scoped>
.plugin-card {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
  min-width: 0;
}
.plugin-head {
  gap: var(--ct-space-2);
}
.plugin-id {
  margin: 0;
  color: var(--ct-ink-faint);
  word-break: break-all;
}
.deps {
  display: flex;
  flex-wrap: wrap;
  gap: var(--ct-space-2);
  color: var(--ct-ink-faint);
}
.status {
  display: flex;
  flex-direction: column;
  gap: 2px;
  margin: 0;
}
.problem {
  margin: 0;
  color: var(--ct-warning-ink);
}
.faint {
  margin: 0;
  color: var(--ct-ink-faint);
}
.actions {
  margin-top: var(--ct-space-1);
  gap: var(--ct-space-2);
  align-items: center;
}
.capability {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
  padding: var(--ct-space-3);
  border: 1px dashed var(--ct-border-strong);
  border-radius: var(--ct-radius-md);
  background: var(--ct-surface-sunken);
}
.tool-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-1);
  max-height: 320px;
  overflow-y: auto;
}
.tool-row {
  display: flex;
  align-items: center;
  gap: var(--ct-space-2);
  padding: var(--ct-space-1) 0;
  border-bottom: 1px solid var(--ct-border);
  min-width: 0;
}
</style>

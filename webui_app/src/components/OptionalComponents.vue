<script setup lang="ts">
/**
 * 可选组件：要给才下的东西（现在是「视频抽帧」），装在软件自己的运行时里。
 *
 * 规则（Chief 2026-12-12）：
 *   - 显示三种真实状态：已安装 / 没装 / 装坏了——状态**只从壳读**，页面不猜。
 *   - 装之前把代价写清楚：约 39 MB 下载、约 106 MB 磁盘占用。
 *   - 聊天页遇到缺组件时指到这里（`ChatView` 的「视频没抽成画面」那句）。
 *
 * 页面不下载、不校验、不写盘：整个过程在壳侧（官方来源 + SHA-256 + 校验后才写入）。
 * 浏览器里没有壳，或这版壳还没实现这两条命令 → 整块只说「还不能装」，不画假按钮。
 */
import { computed, onMounted, ref, watch } from 'vue'
import SectionCard from './SectionCard.vue'
import StateBlock from './StateBlock.vue'
import { bytes } from '../composables/format'
import { toast } from '../composables/toast'
import { capsVersion } from '../shell/caps'
import {
  componentCapsReady,
  componentSupport,
  describeInstallFailure,
  installComponent,
  readComponents,
  FALLBACK_DISK_TEXT,
  FALLBACK_DOWNLOAD_TEXT,
  type InstallFailure,
  type OptionalComponent,
} from '../optionalComponents'

const loading = ref(true)
const error = ref<string | null>(null)
const rows = ref<OptionalComponent[]>([])
const busyId = ref('')
/** 壳说「装组件的位置不在」（`root_ready:false`）：照实说装不了，不画按钮。 */
const rootReady = ref(true)
/** 每条自己的失败说法；码只放在 `data-component-error` 上给自动化核对，不上屏。 */
const rowError = ref<Record<string, InstallFailure>>({})

/** 能力声明是异步读的：把 `capsVersion` 放进依赖，壳声明到位后这一块自己重算。 */
const support = computed(() => {
  void capsVersion.value
  if (!componentCapsReady()) return 'pending'
  return componentSupport()
})

/** 只声明了读、没声明装：状态照实显示，按钮不画（不画假按钮）。 */
const canInstall = computed(() => support.value === 'full' && rootReady.value)

const STATE_TEXT: Record<OptionalComponent['state'], string> = {
  installed: '已安装',
  missing: '没装',
  broken: '装坏了',
}

const STATE_CLASS: Record<OptionalComponent['state'], string> = {
  installed: 'chip chip-success',
  missing: 'chip chip-muted',
  broken: 'chip chip-warning',
}

/** 下载与占盘：壳给了真数字就用真数字（38893483 / 105464901），没给才用固定说法。 */
function downloadText(row: OptionalComponent): string {
  return row.downloadBytes === null ? FALLBACK_DOWNLOAD_TEXT : `约 ${bytes(row.downloadBytes)}`
}

function diskText(row: OptionalComponent): string {
  return row.diskBytes === null ? FALLBACK_DISK_TEXT : `约 ${bytes(row.diskBytes)}`
}

/** 这条现在能不能点：自己正在装、或壳说它正在装（另一个窗口发起的），都不点。 */
function installing(row: OptionalComponent): boolean {
  return busyId.value === row.id || (busyId.value === '' && row.busy)
}

const emptyText = computed(() => '现在没有需要另外下载的东西。')

async function load(): Promise<void> {
  if (support.value === 'none') {
    loading.value = false
    rows.value = []
    error.value = null
    return
  }
  if (support.value === 'pending') {
    // 声明还没到：保持骨架，等 watch 再叫一次。
    loading.value = true
    return
  }
  loading.value = true
  error.value = null
  try {
    const status = await readComponents()
    rows.value = status.items
    rootReady.value = status.rootReady
  } catch (cause) {
    rows.value = []
    error.value = cause instanceof Error ? cause.message : '读不到组件状态。'
  } finally {
    loading.value = false
  }
}

async function install(row: OptionalComponent): Promise<void> {
  if (busyId.value || row.restoreBlocked) return
  busyId.value = row.id
  const cleared = { ...rowError.value }
  delete cleared[row.id]
  rowError.value = cleared
  try {
    const outcome = await installComponent(row.id)
    if (outcome.ok) {
      toast(`${row.label}装好了，不用重开软件。`)
    } else {
      // 壳的失败是 reject，码在错误里；这里只翻成人话，码不显示。
      const failure = describeInstallFailure(outcome.code)
      if (failure.tone === 'info') toast(failure.text)
      else {
        rowError.value = { ...rowError.value, [row.id]: failure }
        toast(failure.text, 'error')
      }
    }
    await load()
  } finally {
    busyId.value = ''
  }
}

onMounted(() => void load())

/** 声明到位（或从「等声明」变成「没有」）之后重来一次，别把骨架留在页上。 */
watch(support, (value) => {
  if (value === 'pending') return
  void load()
})

</script>

<template>
  <SectionCard title="可选组件">
    <p v-if="support === 'none'" class="caption" data-test="component-unsupported">
      这版桌面软件还不能装可选组件。
    </p>

    <StateBlock
      v-else
      :loading="loading"
      :error="error"
      :human="error"
      :empty="!loading && !error && rows.length === 0"
      empty-title="没有可选组件"
      :empty-text="emptyText"
      :rows="2"
      @retry="load()"
    >
      <div v-if="!rootReady" class="caption" data-test="component-root-missing">
        安装目录不完整，现在装不了组件。
      </div>

      <div class="component-list" data-test="optional-components">
        <div
          v-for="row in rows"
          :key="row.id"
          class="component-row"
          :data-test="`component-row-${row.id}`"
        >
          <div class="stack" style="gap: var(--ct-space-1)">
            <div class="row">
              <span class="body-s strong">{{ row.label }}</span>
              <span :class="STATE_CLASS[row.state]" :data-test="`component-state-${row.id}`">
                {{ STATE_TEXT[row.state] }}
              </span>
              <span v-if="row.state === 'installed' && row.version" class="caption mono">
                {{ row.version }}
              </span>
            </div>
            <span v-if="row.state !== 'installed'" class="caption">
              要下 {{ downloadText(row) }}，装完占 {{ diskText(row) }}。
            </span>
            <span
              v-if="row.restoreBlocked || rowError[row.id]"
              class="caption"
              :data-component-error="(row.restoreBlocked ? 'component.restore_failed' : rowError[row.id]?.code) || ''"
            >
              {{ row.restoreBlocked ? describeInstallFailure('component.restore_failed').text : rowError[row.id]?.text }}
            </span>
          </div>

          <span class="spacer" />

          <button
            v-if="canInstall && row.state !== 'installed'"
            class="btn btn-secondary btn-sm"
            :disabled="busyId !== '' || row.busy || row.restoreBlocked"
            :data-test="`component-install-${row.id}`"
            @click="install(row)"
          >
            {{
              installing(row)
                ? row.progressPercent !== null
                  ? `正在装 ${row.progressPercent}%`
                  : '正在装…'
                : row.state === 'broken'
                  ? '重装'
                  : '装上'
            }}
          </button>
          <span v-else-if="!canInstall && row.state !== 'installed'" class="caption">
            这版桌面软件还不能装它。
          </span>
        </div>
      </div>
    </StateBlock>
  </SectionCard>
</template>

<style scoped>
.component-list {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
}
.component-row {
  display: flex;
  align-items: center;
  gap: var(--ct-space-2);
  padding: var(--ct-space-2) 0;
  border-top: 1px solid var(--ct-border);
}
.component-row:first-child {
  border-top: 0;
  padding-top: 0;
}
</style>

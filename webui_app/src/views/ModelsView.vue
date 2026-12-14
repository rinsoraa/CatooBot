<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import SectionCard from '../components/SectionCard.vue'
import StateBlock from '../components/StateBlock.vue'
import StatusDot from '../components/StatusDot.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import { api, errorMessage } from '../api/client'
import { createSlice, loadAll } from '../composables/slice'
import { onRefresh } from '../composables/hotkeys'
import { toast } from '../composables/toast'
import { compactNumber, text } from '../composables/format'
import type {
  AiModel,
  AiProvider,
  AiRole,
  AiStatus,
  AiUsageRow,
  TestResult,
} from '../types'

const groupBy = ref<'model' | 'provider' | 'purpose' | 'error_type'>('model')

/** 聚合方式是 4 个短选项，用分段控件（原来那个原生 select 展开是浏览器画的）。 */
const groupByOptions: { value: 'model' | 'provider' | 'purpose' | 'error_type'; label: string }[] = [
  { value: 'model', label: '按模型' },
  { value: 'provider', label: '按服务商' },
  { value: 'purpose', label: '按用途' },
  { value: 'error_type', label: '按错误类型' },
]

/** 换聚合方式要重新拉用量（原来靠 select 的 change 事件）。 */
function setGroupBy(value: 'model' | 'provider' | 'purpose' | 'error_type'): void {
  if (groupBy.value === value) return
  groupBy.value = value
  void usage.load()
}


const status = createSlice<AiStatus>((signal) => api.get('/ai/status', { signal }))
const models = createSlice<{ items: AiModel[] }>((signal) => api.get('/ai/models', { signal }))
const roles = createSlice<{ items: AiRole[] }>((signal) => api.get('/ai/roles', { signal }))
const usage = createSlice<{ items: AiUsageRow[] }>((signal) =>
  api.get('/ai/usage', { query: { days: 7, group_by: groupBy.value }, signal }),
)
const providers = createSlice<{ items: AiProvider[] }>((signal) => api.get('/ai/providers', { signal }))

const slices = [status, models, roles, usage, providers]

const roleLabels: Record<string, string> = {
  chat: '聊天回复',
  vision: '图片理解',
  decision: '决策',
  conversation: '会话判断',
  extraction: '记忆抽取',
  social: '社交判断',
  planner: '任务规划',
  evaluator: '任务评估',
  embedding: '语义检索',
}

const healthTone = computed(() => {
  switch (status.data.value?.status) {
    case 'ready':
      return 'success'
    case 'degraded':
      return 'warning'
    case 'unavailable':
      return 'danger'
    default:
      return 'muted'
  }
})

const healthLabel = computed(() => {
  switch (status.data.value?.status) {
    case 'ready':
      return '就绪'
    case 'degraded':
      return '降级'
    case 'unavailable':
      return '不可用'
    case 'not_configured':
      return '未配置'
    default:
      return '未知'
  }
})

const modelRows = computed(() =>
  [...(models.data.value?.items ?? [])].sort((a, b) => (a.order ?? 0) - (b.order ?? 0)),
)

const usageRows = computed(() => {
  const rows = usage.data.value?.items ?? []
  const max = Math.max(1, ...rows.map((row) => row.calls || 0))
  return rows.map((row) => ({ ...row, ratio: (row.calls || 0) / max }))
})

// ---------------------------------------------------------------- 模型测试

const testingModel = ref<string | null>(null)
const confirmTest = ref<string | null>(null)
const testResult = ref<TestResult | null>(null)
const testError = ref<string | null>(null)
const testLabel = ref('')
const testTone = ref<'info' | 'warning' | 'danger'>('warning')

function describeProbe(name: string, result: TestResult): void {
  const alias = result.routed_alias
  const verdict = result.probe_verdict
  testTone.value = 'warning'
  if (result.ok === false) {
    testTone.value = 'danger'
    testLabel.value = '测试失败：' + name
  } else if (result.ok !== true || !alias || result.requested_model !== name) {
    testLabel.value = '无法确认响应来自哪个模型，' + name + ' 未验证'
  } else if (verdict === 'target' && alias === name && !result.error_type) {
    testTone.value = 'info'
    testLabel.value = '目标模型 ' + name + ' 响应正常'
  } else if (verdict === 'fallback' && alias !== name) {
    testLabel.value = '备用模型 ' + alias + ' 响应，目标 ' + name + ' 未验证'
  } else if (verdict === 'truncated' && alias === name) {
    testLabel.value = '目标模型 ' + name + ' 已连通，预算耗尽，未生成正文'
  } else if (verdict === 'fallback_truncated' && alias !== name) {
    testLabel.value = '备用模型 ' + alias + ' 已连通但未生成正文，目标 ' + name + ' 未验证'
  } else {
    testLabel.value = '路由结果不明确，' + name + ' 未验证'
  }
}

async function runTest(): Promise<void> {
  const name = confirmTest.value
  if (!name || testingModel.value !== null) return
  testingModel.value = name
  testResult.value = null
  testError.value = null
  try {
    const result = await api.post<TestResult>(`/ai/models/${encodeURIComponent(name)}/test`, {
      prompt: 'ping',
    })
    describeProbe(name, result)
    testResult.value = result
    toast(testLabel.value, testTone.value === 'danger' ? 'error' : 'info')
  } catch {
    testTone.value = 'danger'
    testError.value = '未收到测试结果，请检查服务状态'
    toast(testError.value, 'error')
  } finally {
    testingModel.value = null
    confirmTest.value = null
  }
}

function refresh(): void {
  void loadAll(slices)
}


const editorForm = ref<HTMLFormElement | null>(null)
const editor = ref<'provider' | 'model' | 'key' | null>(null)
const busy = ref(false)
const saveError = ref('')
const providerForm = ref({ name: '', url: '' })
const modelForm = ref({ name: '', provider: '', id: '' })
const keyTarget = ref<AiProvider | null>(null)
const apiKey = ref('')
const roleDraft = ref<Record<string, string>>({})
const cleanName = (name: string) => encodeURIComponent(name)
const providerRows = computed(() => providers.data.value?.items ?? [])
const enabledModels = computed(() => modelRows.value.filter(row => row.enabled))
const configUnavailable = computed(() =>
  !models.data.value || !providers.data.value || Boolean(models.error.value || providers.error.value)
  || models.loading.value || providers.loading.value,
)
const keyRefFor = (name: string) => 'CATOOBOT_PROVIDER_' + name.toUpperCase().replace(/-/g, '_') + '_API_KEY'

function credentialAllowed(row: AiProvider): boolean {
  return !row.has_key && row.api_key_env === keyRefFor(row.name)
    && providerRows.value.filter(p => p.api_key_env.toUpperCase() === row.api_key_env.toUpperCase()).length === 1
}

function openEditor(kind: 'provider' | 'model' | 'key', provider?: AiProvider): void {
  if (busy.value) return
  saveError.value = ''
  providerForm.value = { name: '', url: '' }
  modelForm.value = { name: '', provider: provider?.name ?? providerRows.value[0]?.name ?? '', id: '' }
  keyTarget.value = kind === 'key' ? provider ?? null : null
  apiKey.value = ''
  editor.value = kind
  void nextTick(() => {
    editorForm.value?.scrollIntoView({ block: 'nearest' })
    editorForm.value?.querySelector('input')?.focus({ preventScroll: true })
  })
}

function closeEditor(): void {
  editor.value = null
  keyTarget.value = null
  apiKey.value = ''
  saveError.value = ''
}

async function saveEditor(): Promise<void> {
  if (busy.value || !editor.value || configUnavailable.value) return
  saveError.value = ''
  busy.value = true
  try {
    if (editor.value === 'provider') {
      const name = providerForm.value.name.trim()
      if (!/^[A-Za-z0-9_-]{1,32}$/.test(name)) throw new Error('供应商名称需为 1 到 32 位字母、数字、下划线或短横线。')
      const ref = keyRefFor(name)
      if (providerRows.value.some(p => p.name.toLowerCase() === name.toLowerCase()
          || p.api_key_env.toUpperCase() === ref)) throw new Error('供应商名称或密钥位置已存在，请换个名称。')
      const base = new URL(providerForm.value.url.trim())
      const loopback = ['localhost', '127.0.0.1', '[::1]'].includes(base.hostname)
      if ((base.protocol !== 'https:' && !(loopback && base.protocol === 'http:'))
          || base.username || base.password || base.search || base.hash)
        throw new Error('请填写 HTTPS 接口地址；本机接口可使用 HTTP。地址里不要放密钥或参数。')
      await api.put<AiProvider>('/ai/providers/' + cleanName(name), {
        type: 'openai_compatible', base_url: base.href, api_key_env: ref,
      })
      toast('供应商已添加', 'info')
    } else if (editor.value === 'model') {
      const { provider, id } = modelForm.value
      const name = modelForm.value.name.trim()
      if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/.test(name)) throw new Error('模型别名需以字母或数字开头，最多 64 位。')
      if (name.toLowerCase() === 'order' || modelRows.value.some(m => m.name.toLowerCase() === name.toLowerCase()))
        throw new Error('这个模型别名不可用，请换一个。')
      if (!providerRows.value.some(row => row.name === provider) || !id.trim())
        throw new Error('请选择供应商并填写模型 ID。')
      await api.put<AiModel>('/ai/models/' + cleanName(name), { provider, model: id.trim(), enabled: true })
      toast('模型已添加', 'info')
    } else {
      const target = providerRows.value.find(row => row.name === keyTarget.value?.name)
      if (!target || !credentialAllowed(target) || !apiKey.value.trim() || /[\r\n]/.test(apiKey.value))
        throw new Error('无法保存密钥，请确认供应商及密钥格式。')
      await api.put('/credentials/ai/' + cleanName(target.api_key_env), { value: apiKey.value.trim() })
      toast('API 密钥已保存', 'info')
    }
    closeEditor()
    await loadAll([models, providers, roles, status])
  } catch (error) {
    const isKey = editor.value === 'key'
    if (isKey) apiKey.value = ''
    saveError.value = isKey ? '密钥未确认保存，请刷新供应商状态再试。'
      : error instanceof TypeError ? '请填写完整的接口地址。' : errorMessage(error)
  } finally {
    busy.value = false
  }
}

function roleValue(row: AiRole): string {
  return roleDraft.value[row.role] ?? row.model
}
function updateRoleDraft(role: string, event: Event): void {
  roleDraft.value = { ...roleDraft.value, [role]: (event.target as HTMLSelectElement).value }
}
const roleError = ref('')
async function saveRole(row: AiRole): Promise<void> {
  if (busy.value || configUnavailable.value || roles.error.value || roles.loading.value) return
  const model = roleValue(row)
  if (row.role === 'embedding' || model === row.model || (!model && row.role === 'chat')
      || (model && !enabledModels.value.some(item => item.name === model))) return
  roleError.value = ''
  busy.value = true
  try {
    const result = await api.put<AiRole>('/ai/roles/' + cleanName(row.role), { model })
    delete roleDraft.value[row.role]
    toast(result.restart_required ? '绑定已保存，重启后生效' : '绑定已保存', 'info')
    await loadAll([models, roles, status])
  } catch (error) {
    roleError.value = errorMessage(error)
  } finally {
    busy.value = false
  }
}

onMounted(refresh)
onRefresh(refresh)
</script>

<template>
  <div class="page models-page">
    <PageHeader title="模型服务">
      <button class="btn btn-secondary" data-test="refresh" :disabled="busy" @click="refresh">刷新</button>
    </PageHeader>


    <SectionCard v-if="editor" class="editor-card" :title="editor === 'provider' ? '添加供应商' : editor === 'model' ? '添加模型' : '设置 API 密钥'">
      <form ref="editorForm" class="stack config-form" @submit.prevent="saveEditor">
        <fieldset :disabled="busy" class="config-fields">
          <template v-if="editor === 'provider'">
            <label class="field"><span class="field-label">供应商名称</span><input v-model="providerForm.name" class="input" required maxlength="32" autocomplete="off" /></label>
            <label class="field"><span class="field-label">接口地址</span><input v-model="providerForm.url" class="input" type="url" required placeholder="https://example.com/v1" autocomplete="off" /></label>
            <span class="chip chip-muted">OpenAI 兼容</span>
          </template>
          <template v-else-if="editor === 'model'">
            <label class="field"><span class="field-label">模型别名</span><input v-model="modelForm.name" class="input" required maxlength="64" autocomplete="off" /></label>
            <div class="field"><label for="model-provider" class="field-label">供应商</label><select id="model-provider" v-model="modelForm.provider" class="input" required><option v-for="p in providerRows" :key="p.name" :value="p.name">{{ p.name }}</option></select></div>
            <label class="field"><span class="field-label">模型 ID</span><input v-model="modelForm.id" class="input" required autocomplete="off" /></label>
          </template>
          <template v-else>
            <strong>{{ keyTarget?.name }}</strong>
            <label class="field"><span class="field-label">API 密钥</span><input v-model="apiKey" class="input" type="password" required autocomplete="new-password" spellcheck="false" /></label>
          </template>
        </fieldset>
        <p v-if="saveError" class="banner banner-danger" role="alert">{{ saveError }}</p>
        <div class="row-wrap">
          <button class="btn btn-primary" type="submit" :disabled="busy || configUnavailable">{{ busy ? '保存中…' : '保存' }}</button>
          <button class="btn btn-secondary" type="button" :disabled="busy" @click="closeEditor">取消</button>
        </div>
      </form>
    </SectionCard>

    <SectionCard class="health-card" title="AI 状态">
      <StateBlock
        :loading="status.loading.value"
        :error="status.error.value"
        :code="status.code.value"
        :rows="3"
        @retry="status.load()"
      >
        <div class="row-wrap">
          <StatusDot
            :tone="healthTone"
            :breathing="status.data.value?.status === 'ready'"
            :label="healthLabel"
          />
          <span class="chip chip-muted">聊天模型 {{ text(status.data.value?.chat_model) }}</span>
          <span class="chip chip-muted">
            服务商 {{ status.data.value?.providers?.with_key ?? 0 }}/{{
              status.data.value?.providers?.total ?? 0
            }}
            有密钥
          </span>
          <span class="chip chip-muted">
            模型可用 {{ status.data.value?.models?.usable ?? 0 }}/{{
              status.data.value?.models?.total ?? 0
            }}
          </span>
          <span class="chip chip-muted">冷却 {{ status.data.value?.models?.cooldown ?? 0 }}</span>
        </div>
        <div
          v-if="(status.data.value?.fallback_chain ?? []).length"
          class="row-wrap"
          style="margin-top: var(--ct-space-3)"
        >
          <span class="caption">故障转移链</span>
          <span
            v-for="(model, index) in status.data.value?.fallback_chain ?? []"
            :key="model"
            class="row"
          >
            <span class="chip chip-honey">{{ model }}</span>
            <span
              v-if="index < (status.data.value?.fallback_chain ?? []).length - 1"
              class="caption"
            >
              →
            </span>
          </span>
        </div>
        <p
          v-if="status.data.value?.providers?.missing_key?.length"
          class="caption"
          style="margin-top: var(--ct-space-2)"
        >
          缺密钥的服务商：{{ status.data.value?.providers?.missing_key?.join('、') }}
        </p>
      </StateBlock>
    </SectionCard>

    <div class="grid-2 model-grid">
      <div class="stack model-column">
      <SectionCard class="providers-card" title="模型供应商">
        <template #actions><button class="btn btn-secondary btn-sm" :disabled="busy || configUnavailable" @click="openEditor('provider')">＋ 添加供应商</button></template>
        <StateBlock
          :loading="providers.loading.value"
          :error="providers.error.value"
          :code="providers.code.value"
          :empty="!(providers.data.value?.items ?? []).length"
          empty-title="没有服务商"
          
          :rows="3"
          @retry="providers.load()"
        >
          <table class="table">
            <thead>
              <tr>
                <th>名称</th>
                <th>类型</th>
                <th>密钥</th>
                <th>模型</th>
                <th></th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in providers.data.value?.items ?? []" :key="row.name">
                <td>{{ row.name }}</td>
                <td class="caption">{{ row.type === 'openai_compatible' ? 'OpenAI 兼容' : row.type }}</td>
                <td>
                  <span class="chip" :class="row.has_key ? 'chip-success' : 'chip-danger'">
                    {{ row.has_key ? '已配置' : '缺密钥' }}
                  </span>

                </td>
                <td class="caption num">{{ row.models?.length ?? 0 }}</td>
                <td>
                  <button v-if="credentialAllowed(row)" class="btn btn-ghost btn-sm" :disabled="busy || configUnavailable" @click="openEditor('key', row)">设置密钥</button>
                </td>
              </tr>
            </tbody>
          </table>
        </StateBlock>
      </SectionCard>
      <SectionCard class="roles-card" title="角色绑定">
        <StateBlock
          :loading="roles.loading.value"
          :error="roles.error.value"
          :code="roles.code.value"
          :empty="!(roles.data.value?.items ?? []).length"
          empty-title="没有角色绑定"
          
          :rows="6"
          @retry="roles.load()"
        >

          <div class="stack role-list">
            <div v-for="row in roles.data.value?.items ?? []" :key="row.role" class="role-row" :class="{ changed: roleValue(row) !== row.model }">
              <label :for="'role-' + row.role" class="body-s strong">{{ roleLabels[row.role] ?? row.role }}</label>
              <template v-if="row.role !== 'embedding'">
                <select :id="'role-' + row.role" class="input" :value="roleValue(row)"
                  :disabled="busy || configUnavailable || roles.loading.value"
                  @change="updateRoleDraft(row.role, $event)">
                  <option value="" :disabled="row.role === 'chat'">{{ row.role === 'chat' ? '请先添加模型' : '不指定模型' }}</option>
                  <option v-if="row.model && !enabledModels.some(m => m.name === row.model)" :value="row.model" disabled>{{ row.model }}（不可选）</option>
                  <option v-for="m in enabledModels" :key="m.name" :value="m.name">{{ m.name }}</option>
                </select>
                <button class="btn btn-sm" :class="roleValue(row) === row.model ? 'btn-secondary' : 'btn-primary'" :aria-label="'保存' + (roleLabels[row.role] ?? row.role)"
                  :disabled="busy || configUnavailable || roles.loading.value || roleValue(row) === row.model"
                  @click="saveRole(row)">保存</button>
                <span v-if="row.restart_required && roleValue(row) !== row.model" class="chip chip-warning">重启后生效</span>
              </template>
              <output v-else :id="'role-' + row.role" class="body-s">{{ text(row.model) }} <span class="chip chip-muted">独立配置</span></output>
            </div>
            <p v-if="roleError" class="banner banner-danger" role="alert">{{ roleError }}</p>
          </div>

        </StateBlock>
      </SectionCard>
      </div>
      <div class="stack model-column">
      <SectionCard class="models-card" title="模型">
        <template #actions><button class="btn btn-secondary btn-sm" :disabled="busy || configUnavailable || !providerRows.length" @click="openEditor('model')">＋ 添加模型</button></template>
        <StateBlock
          :loading="models.loading.value"
          :error="models.error.value"
          :code="models.code.value"
          :empty="!modelRows.length"
          empty-title="还没配模型"
          
          :rows="5"
          @retry="models.load()"
        >
          <div class="stack">
            <div v-for="row in modelRows" :key="row.name" class="model-row">
              <div class="row">
                <span class="caption mono">#{{ row.order }}</span>
                <span class="body-s strong model-name">{{ row.name }}</span>
                <StatusDot
                  :tone="row.in_cooldown ? 'warning' : row.live ? 'success' : 'muted'"
                  :label="row.in_cooldown ? '冷却中' : row.live ? '在线' : '未知'"
                />
                <span class="spacer" />
                <button
                  class="btn btn-ghost btn-sm"
                  :disabled="testingModel !== null"
                  @click="confirmTest = row.name"
                >
                  测一下
                </button>
              </div>
              <span class="caption">
                {{ row.provider }} / {{ row.model }}
                <template v-if="row.roles?.length"> · {{ row.roles.map(role => roleLabels[role] ?? role).join('、') }}</template>
              </span>
              <span class="caption">
                调用 {{ compactNumber(row.usage?.calls ?? 0) }} · 失败 {{ row.usage?.failures ?? 0 }} ·
                平均 {{ row.usage?.avg_latency_ms ?? '—' }} ms
                <template v-if="row.in_cooldown && row.cooldown_remaining_seconds">
                  · 冷却还剩 {{ Math.round(row.cooldown_remaining_seconds) }}s
                </template>
              </span>
              <p v-if="row.last_error" class="caption" style="color: var(--ct-danger-ink)">
                {{ row.last_error }}
              </p>
            </div>
          </div>
        </StateBlock>
        <div
          v-if="testResult || testError"
          class="banner"
          :class="'banner-' + testTone"
          role="status" data-test="probe-result"
          style="margin-top: var(--ct-space-3)"
        >
          <div class="stack" style="gap: var(--ct-space-1)">
            <span>
              {{ testError || testLabel }}
              <template v-if="testResult"> · {{ testResult.latency_ms }} ms</template>
              <template v-if="testResult?.http_status"> · HTTP {{ testResult.http_status }}</template>
            </span>
            <span v-if="testResult?.error_type" class="mono">{{ testResult.error_type }}</span>
          </div>
        </div>
      </SectionCard>
      <SectionCard class="usage-card" title="近 7 天用量">
        <template #actions>
        <div class="segmented" role="group" aria-label="聚合方式">
          <button
            v-for="option in groupByOptions"
            :key="option.value"
            :class="{ active: groupBy === option.value }"
            @click="setGroupBy(option.value)"
          >
            {{ option.label }}
          </button>
        </div>
        </template>
        <StateBlock
          :loading="usage.loading.value"
          :error="usage.error.value"
          :code="usage.code.value"
          :empty="!usageRows.length"
          empty-title="这几天还没调用过"
          
          :rows="4"
          @retry="usage.load()"
        >
          <div class="stack">
            <div v-for="row in usageRows" :key="row.key" class="stack" style="gap: var(--ct-space-1)">
              <div class="row">
                <span class="body-s strong">{{ row.key }}</span>
                <span class="spacer" />
                <span class="caption num">
                  {{ row.calls }} 次 · {{ compactNumber(row.tokens) }} tokens
                </span>
              </div>
              <div class="bar bar-sm">
                <div
                  class="bar-fill"
                  :style="{ width: `${Math.round(Math.min(1, row.ratio) * 100)}%` }"
                />
              </div>
              <span class="caption">失败 {{ row.failures }} · 平均 {{ row.avg_latency_ms ?? '—' }} ms</span>
            </div>
          </div>
        </StateBlock>
      </SectionCard>
      </div>
    </div>

    <ConfirmDialog
      :open="confirmTest !== null"
      :title="'测试模型「' + confirmTest + '」？'"
      detail="将向供应商发送真实请求。可能自动重试或切换至备用模型，每次请求都可能产生费用。"
      confirm-label="开始测试"
      :busy="testingModel !== null"
      @confirm="runTest"
      @cancel="confirmTest = null"
    />
  </div>
</template>

<style scoped>
.model-row {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-1);
  padding-bottom: var(--ct-space-2);
  border-bottom: 1px solid var(--ct-border);
}
.model-row:last-child {
  border-bottom: none;
  padding-bottom: 0;
}
.tool-group {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
  padding: var(--ct-space-3);
  border-radius: var(--ct-radius-md);
  background: var(--ct-bg-soft);
}

.model-grid { align-items: start; }
.model-column { min-width: 0; gap: var(--ct-space-3); }
.config-form { max-width: 36rem; }
.config-fields { display: grid; gap: var(--ct-space-3); margin: 0; padding: 0; border: 0; min-width: 0; }
.config-fields .chip { justify-self: start; }
.role-row { display: grid; grid-template-columns: minmax(4rem, .85fr) minmax(6rem, 1.5fr) auto; align-items: center; gap: var(--ct-space-2); }
.role-row .input { min-width: 0; }
.role-row .chip-warning { grid-column: 2 / -1; justify-self: start; }

.models-page {
  gap: var(--ct-space-4);
  padding-block-start: var(--ct-space-5);
  overflow-wrap: anywhere;
}
.models-page :deep(.card-head) { flex-wrap: wrap; }
.models-page :deep(.card-head .title-m) { white-space: nowrap; }
.models-page :deep(.chip) { max-width: 100%; white-space: normal; }
.models-page .row { flex-wrap: wrap; min-width: 0; }
.models-page .row .strong { min-width: 0; }
.models-page .role-row output { grid-column: 2 / -1; }
.models-page .role-row .input { text-overflow: ellipsis; }
.models-page .role-row.changed .input { border-color: var(--ct-honey); }
.models-page .role-list { gap: var(--ct-space-2); }
.models-page .role-row .btn:disabled { border-color: transparent; }
.models-page .role-row .btn:not(:disabled) { box-shadow: var(--ct-shadow-1); }
.models-page .role-row .input { transition: border-color var(--ct-dur-fast) var(--ct-ease); }
.models-page .model-column { gap: var(--ct-card-gap); }
.models-page .model-row { padding-bottom: var(--ct-space-3); }
.models-page .model-row:last-child { padding-bottom: 0; }
.models-page .model-name { font-size: var(--ct-text-body); }
.models-page .providers-card :deep(.table td) {
  padding-inline: var(--ct-space-1);
  vertical-align: middle;
}
.models-page .providers-card :deep(.table th) { padding-inline: var(--ct-space-1); }
.models-page .providers-card :deep(.table td:first-child) { font-weight: var(--ct-weight-medium); }
.models-page .providers-card :deep(.table td:nth-child(3) .chip) { white-space: nowrap; }
.models-page .providers-card :deep(.table td:last-child) { padding-right: 0; }
.models-page .usage-card .segmented { flex-wrap: wrap; max-width: 100%; }
.models-page .usage-card .segmented button { white-space: nowrap; padding-inline: var(--ct-space-2); }
.models-page .editor-card {
  border-color: var(--ct-border-strong);
  box-shadow: var(--ct-shadow-2);
}
.models-page .config-form { max-width: 100%; }
.models-page .config-form .config-fields {
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 200px), 1fr));
  align-items: end;
}
.models-page .config-fields .field { min-width: 0; }
.models-page .config-fields .chip { align-self: center; }
.models-page .config-form .row-wrap { justify-content: flex-end; }
@media (max-width: 1019px) {
  .models-page .model-grid { grid-template-columns: minmax(0, 1fr); }
  .models-page .model-column { display: contents; }
  .models-page .providers-card { order: 1; }
  .models-page .models-card { order: 2; }
  .models-page .roles-card { order: 3; }
  .models-page .usage-card { order: 4; }
}
@media (prefers-reduced-motion: no-preference) {
  .models-page .editor-card { animation: editor-arrive var(--ct-dur) var(--ct-ease-out); }
  @keyframes editor-arrive {
    from { opacity: .55; transform: translateY(-5px); }
    to { opacity: 1; transform: translateY(0); }
  }
}

</style>

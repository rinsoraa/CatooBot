<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import PageHeader from '../components/PageHeader.vue'
import SectionCard from '../components/SectionCard.vue'
import StateBlock from '../components/StateBlock.vue'
import StatusDot from '../components/StatusDot.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import { api } from '../api/client'
import { createSlice, loadAll } from '../composables/slice'
import { onRefresh } from '../composables/hotkeys'
import { toast } from '../composables/toast'
import { reportWriteFailure } from '../composables/errors'
import { dateTime, relativeTime, shortSha, stageLabel, text } from '../composables/format'
import type {
  BibleApplyResult,
  BibleValidation,
  CharacterPayload,
  CharacterState,
  Paged,
  RelationshipRow,
  SocialSpace,
  SocialUser,
  BibleStatus,
} from '../types'

const character = createSlice<CharacterPayload>((signal) => api.get('/character', { signal }))
const state = createSlice<CharacterState>((signal) => api.get('/character/state', { signal }))
const bible = createSlice<BibleStatus>((signal) => api.get('/persona/bible', { signal }))
const relationships = createSlice<Paged<RelationshipRow>>((signal) =>
  api.get('/social/relationships', { query: { limit: 5 }, signal }),
)
const users = createSlice<Paged<SocialUser>>((signal) => api.get('/social/users', { query: { limit: 8 }, signal }))
const spaces = createSlice<{ items: SocialSpace[]; map?: Record<string, string> }>((signal) =>
  api.get('/social/spaces', { signal }),
)

const slices = [character, state, bible, relationships, users, spaces]

const persona = computed(() => character.data.value?.persona ?? null)
const personaSource = computed(() => {
  const source = character.data.value?.source
  if (source === 'database') return '数据库里的人设（已覆盖档案文件）'
  if (source === 'config') return '配置文件里的人设'
  return '来源未知'
})

const identityRows = computed(() => {
  const p = persona.value
  if (!p) return []
  const rows: { label: string; value: string }[] = []
  const push = (label: string, value: unknown) => {
    if (value === null || value === undefined) return
    const str = Array.isArray(value) ? value.join('、') : String(value).trim()
    if (str) rows.push({ label, value: str })
  }
  push('名字', p.name)
  push('别名', p.aliases)
  push('年龄', p.age)
  push('性别', p.gender)
  push('身高', p.height)
  push('生日', p.birthday)
  push('外貌', p.appearance)
  return rows
})

const stateRows = computed(() => {
  const s = state.data.value
  if (!s) return []
  const rows: { label: string; value: string }[] = []
  const push = (label: string, value: unknown) => {
    if (value === null || value === undefined || String(value).trim() === '') return
    rows.push({ label, value: String(value) })
  }
  push('心情', s.mood)
  push('精力', s.energy)
  push('正在', s.activity)
  push('地点', s.location)
  push('关注', s.current_focus)
  push('项目', s.current_project)
  push('社交', s.social_state)
  return rows
})

const versionMismatch = computed(() => Boolean(bible.data.value?.version_changed_since_start))
const compileError = computed(() => bible.data.value?.compile_error ?? '')
const validating = ref(false)
const applying = ref(false)
const confirmApply = ref(false)
const lastValidation = ref<BibleValidation | null>(null)
const lastApply = ref<BibleApplyResult | null>(null)

const applyDetail = computed(() => {
  const status = bible.data.value
  const lines = [
    '会用磁盘上的档案文件重新编译并热加载人设。',
    `备份目录：${status?.backup_dir ?? '—'}`,
  ]
  if (status?.world_reset_required) {
    lines.push('⚠ 版本变化可能触发世界重置（D19 fail-closed），请先确认已备份 data/catoobot.db。')
  }
  if (status?.world_reset_warning) lines.push(status.world_reset_warning)
  return lines.join('\n')
})

async function validateBible(): Promise<void> {
  if (validating.value) return
  validating.value = true
  try {
    const result = await api.post<BibleValidation>('/persona/bible/validate')
    lastValidation.value = result
    if (result.ok) toast(`能编译，版本 ${shortSha(result.compiled_version)}`)
    else toast(result.error || '档案编译失败', 'error')
    void bible.load()
  } catch (error) {
    reportWriteFailure(error, '档案没能校验，可以再试一次。', 'profile')
  } finally {
    validating.value = false
  }
}

async function applyBible(): Promise<void> {
  if (applying.value) return
  applying.value = true
  try {
    const result = await api.post<BibleApplyResult>('/persona/bible/apply', { confirm: 'apply_bible' })
    lastApply.value = result
    toast(result.applied ? `档案已应用，备份在 ${result.backup_path}` : '档案没有应用')
    confirmApply.value = false
    void loadAll(slices)
  } catch (error) {
    reportWriteFailure(error, '档案没有应用成功，可以再试一次。', 'profile')
  } finally {
    applying.value = false
  }
}

function refresh(): void {
  void loadAll(slices)
}

onMounted(refresh)
onRefresh(refresh)
</script>

<template>
  <div class="page">
    <PageHeader title="罐头档案">
      <div class="row">
        <button class="btn btn-secondary" :disabled="validating || bible.data.value?.exists === false" data-test="validate-bible" @click="validateBible">
          {{ validating ? '校验中…' : '校验档案' }}
        </button>
        <button
          class="btn btn-primary"
          :disabled="applying || Boolean(compileError) || bible.data.value?.exists === false"
          data-test="apply-bible"
          @click="confirmApply = true"
        >
          应用档案
        </button>
      </div>
    </PageHeader>

    <SectionCard title="角色档案">
      <StateBlock
        :loading="character.loading.value"
        :error="character.error.value"
        :code="character.code.value"
        :empty="!persona"
        empty-title="档案还没装"
        empty-text="可以在「档案文件」里检查档案是否存在。"
        :rows="3"
        @retry="character.load()"
      >
        <div class="row-wrap">
          <h2 class="title-l">{{ text(persona?.name, '未命名') }}</h2>
          <span v-if="persona?.aliases?.length" class="chip">{{ persona?.aliases?.join('、') }}</span>
          <span class="spacer" />
          <span class="chip chip-muted">{{ personaSource }}</span>
          <span class="chip chip-muted mono">编译 {{ shortSha(bible.data.value?.compiled_version) }}</span>
          <span class="chip chip-muted mono">运行 {{ shortSha(bible.data.value?.running_version) }}</span>
        </div>
        <div v-if="versionMismatch" class="banner banner-warning">
          档案有未生效的修改，点「应用档案」后生效。
        </div>
        <div v-if="bible.data.value?.exists === false" class="banner banner-danger">
          档案文件不在：{{ text(bible.data.value?.relative_path) }}
        </div>
        <div v-if="compileError" class="banner banner-danger">
          档案校验失败：{{ compileError }}
        </div>
      </StateBlock>
    </SectionCard>

    <div class="grid-2">
      <SectionCard title="身份与设定（只读）">
        <StateBlock
          :loading="character.loading.value"
          :error="character.error.value"
          :code="character.code.value"
          :empty="!identityRows.length"
          empty-title="读不到身份资料"
          empty-text="档案里暂时没有身份资料。"
          @retry="character.load()"
        >
          <dl class="facts">
            <template v-for="row in identityRows" :key="row.label">
              <dt>{{ row.label }}</dt>
              <dd>{{ row.value }}</dd>
            </template>
          </dl>
        </StateBlock>
      </SectionCard>

      <SectionCard title="她现在的状态（只读）">
        <StateBlock
          :loading="state.loading.value"
          :error="state.error.value"
          :code="state.code.value"
          :empty="!stateRows.length"
          empty-title="暂无状态"
          empty-text="暂时读不到她的状态。"
          @retry="state.load()"
        >
          <dl class="facts">
            <template v-for="row in stateRows" :key="row.label">
              <dt>{{ row.label }}</dt>
              <dd>{{ row.value }}</dd>
            </template>
            <dt>更新时间</dt>
            <dd class="caption">{{ dateTime(state.data.value?.updated_at) }}</dd>
          </dl>
        </StateBlock>
      </SectionCard>

      <SectionCard title="关系网（前 5）">
        <StateBlock
          :loading="relationships.loading.value"
          :error="relationships.error.value"
          :code="relationships.code.value"
          :empty="!(relationships.data.value?.items ?? []).length"
          empty-title="她还没跟谁熟起来"
          empty-text="这里还没有关系记录。"
          @retry="relationships.load()"
        >
          <div class="stack">
            <div v-for="row in relationships.data.value?.items ?? []" :key="row.person_id" class="rel-row">
              <div class="row">
                <span class="body-s strong">{{ row.display_name }}</span>
                <span class="chip chip-muted">{{ text(row.relation_type) }}</span>
                <span class="spacer" />
                <span class="caption num">{{ row.closeness }}</span>
              </div>
              <div class="bar bar-sm">
                <div class="bar-fill" :style="{ width: `${Math.round(Math.min(1, Math.max(0, row.closeness)) * 100)}%` }" />
              </div>
              <span class="caption">互动 {{ row.interaction_count }} 次 · 最近 {{ relativeTime(row.last_interaction_at) }}</span>
            </div>
          </div>
        </StateBlock>
      </SectionCard>

      <SectionCard title="关系人（前 8）">
        <StateBlock
          :loading="users.loading.value"
          :error="users.error.value"
          :code="users.code.value"
          :empty="!(users.data.value?.items ?? []).length"
          empty-title="还没有关系人"
          empty-text="没有任何可读的用户资料。"
          @retry="users.load()"
        >
          <table class="table">
            <thead><tr><th>名字</th><th>阶段</th><th>互动</th><th>最近</th></tr></thead>
            <tbody>
              <tr v-for="row in users.data.value?.items ?? []" :key="row.person_id">
                <td>{{ row.display_name }}</td>
                <td class="caption">{{ stageLabel(row.stage) }}</td>
                <td class="num">{{ row.interaction_count ?? 0 }}</td>
                <td class="caption">{{ relativeTime(row.last_seen) }}</td>
              </tr>
            </tbody>
          </table>
        </StateBlock>
      </SectionCard>

      <SectionCard title="生活空间">
        <StateBlock
          :loading="spaces.loading.value"
          :error="spaces.error.value"
          :code="spaces.code.value"
          :empty="!(spaces.data.value?.items ?? []).length"
          empty-title="没有可读的空间"
          empty-text="这里还没有空间记录。"
          @retry="spaces.load()"
        >
          <div class="row-wrap">
            <span v-for="space in spaces.data.value?.items ?? []" :key="space.space_id" class="chip">
              {{ text(space.name, space.space_id) }}
            </span>
          </div>
        </StateBlock>
      </SectionCard>

      <SectionCard title="档案文件">
        <StateBlock
          :loading="bible.loading.value"
          :error="bible.error.value"
          :code="bible.code.value"
          :rows="4"
          @retry="bible.load()"
        >
          <dl class="facts">
            <dt>路径</dt>
            <dd class="mono">{{ text(bible.data.value?.relative_path) }}</dd>
            <dt>状态</dt>
            <dd>
              <StatusDot
                :tone="bible.data.value?.exists ? (compileError ? 'danger' : 'success') : 'muted'"
                :label="bible.data.value?.exists ? (compileError ? '未通过检查' : '通过检查') : '文件不在'"
              />
            </dd>
            <dt>大小</dt>
            <dd class="num">{{ bible.data.value?.bytes ?? 0 }} B</dd>
            <dt>sha256</dt>
            <dd class="mono">{{ shortSha(bible.data.value?.sha256) }}</dd>
            <dt>备份目录</dt>
            <dd class="mono">{{ text(bible.data.value?.backup_dir) }}</dd>
          </dl>

          <div v-if="lastValidation" class="banner" :class="lastValidation.ok ? 'banner-info' : 'banner-danger'">
            校验结果：{{ lastValidation.ok ? '通过检查' : '失败' }}
            <span v-if="lastValidation.ok" class="mono">· {{ shortSha(lastValidation.compiled_version) }}</span>
            <span v-else>· {{ lastValidation.error }}</span>
          </div>
          <div v-if="lastApply" class="banner banner-info">
            已应用：{{ shortSha(lastApply.old_version) }} → {{ shortSha(lastApply.new_version) }}，备份
            <span class="mono">{{ lastApply.backup_path }}</span>
          </div>
        </StateBlock>
      </SectionCard>
    </div>

    <ConfirmDialog
      :open="confirmApply"
      title="应用新的角色档案？"
      :detail="applyDetail"
      confirm-label="应用"
      :busy="applying"
      @confirm="applyBible"
      @cancel="confirmApply = false"
    />
  </div>
</template>

<style scoped>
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
  word-break: break-word;
}
.rel-row {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-1);
  padding-bottom: var(--ct-space-2);
  border-bottom: 1px solid var(--ct-border);
}
.rel-row:last-child {
  border-bottom: none;
  padding-bottom: 0;
}
</style>

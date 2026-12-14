<script setup lang="ts">
/**
 * 设置：普通 / 高级 两栏。
 *
 * 普通栏只放「用户真的会想调、而且改了不会把软件搞坏」的几项；其余全部在高级栏。
 * 三条硬规矩：
 *   1. 写入只走现有 `PATCH /config`（`values`），不新造语义；
 *   2. **没有值域约束的数值 + 需重启** 的键不给输入框（DEF-01 一族：`web.port`/`onebot.port`/
 *      `onebot.api_timeout` 写错会让下次启动 Bind 失败、WebUI 起不来），只读展示 + 写明后果；
 *   3. 敏感项（`sensitive=true`）一律不做输入框——后端本来就 400 `config.readonly_key`。
 *
 * 前端值域只是第一道：`constraints.min/max` 来自 `/config/schema`，最终以后端 422 为准；
 * 后端「先校验再落盘」，所以非法值天然零写入，混合请求也不会部分落盘。
 */
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import PageHeader from '../components/PageHeader.vue'
import SectionCard from '../components/SectionCard.vue'
import SelectMenu from '../components/SelectMenu.vue'
import RangeField from '../components/RangeField.vue'
import StateBlock from '../components/StateBlock.vue'
import StatusDot from '../components/StatusDot.vue'
import { api, ApiError } from '../api/client'
import { createSlice } from '../composables/slice'
import { onRefresh } from '../composables/hotkeys'
import { toast } from '../composables/toast'
import { useBotService } from '../composables/botService'
import { maskQq, text } from '../composables/format'
import type {
  ConfigEffectiveRow,
  ConfigSaveResult,
  ConfigSchemaItem,
  ConfigSchemaView,
  CredentialRow,
} from '../types'

type Tab = 'common' | 'advanced'

const tab = ref<Tab>('common')
const query = ref('')

const schema = createSlice<ConfigSchemaView>((signal) => api.get('/config/schema', { signal }))
const effective = createSlice<{ items: ConfigEffectiveRow[]; count: number }>((signal) =>
  api.get('/config/effective', { signal }),
)
const restartPending = createSlice<{ pending: string[]; since: number | null }>((signal) =>
  api.get('/config/restart-pending', { signal }),
)
const credentials = createSlice<{ items: CredentialRow[]; domains: string[] }>((signal) =>
  api.get('/credentials', { signal }),
)
const raw = createSlice<{ yaml: string; path: string }>((signal) => api.get('/config/raw', { signal }))

/** Bot 启停只在设置页：NapCat 的启停在「QQ 连接」，两边不共用一套控件。 */
const bot = useBotService()

/** 普通栏的固定清单：键都是注册表里真实存在的可写项，不凑数、不画假控件。 */
const COMMON: { key: string; label: string; hint?: string }[] = [
  { key: 'bot.name', label: '她的名字' },
  { key: 'memory.enabled', label: '记住聊过的事', hint: '关掉之后她不再写入新记忆，已有的不删。' },
  { key: 'ai.default_temperature', label: '说话的发散度', hint: '越低越稳，越高越活泼。' },
  { key: 'sandbox.conversation_max_response_chars', label: '一次回复最长多少字' },
  { key: 'onebot.enabled', label: '启用 QQ 连接' },
]

const effectiveMap = computed(() => {
  const map = new Map<string, ConfigEffectiveRow>()
  for (const row of effective.data.value?.items ?? []) map.set(row.key, row)
  return map
})

interface Field {
  key: string
  label: string
  type: string
  level: string
  area: string
  sectionLabel: string
  min: number | null
  max: number | null
  choices: string[]
  restart: boolean
  value: unknown
}

function toField(row: ConfigSchemaItem): Field {
  const constraints = (row as ConfigSchemaItem & { constraints?: Record<string, number> }).constraints ?? {}
  const min = typeof constraints.min === 'number' ? constraints.min : null
  const max = typeof constraints.max === 'number' ? constraints.max : null
  return {
    key: row.key,
    label: text(row.label, row.key),
    type: String(row.type ?? ''),
    level: String(row.level ?? ''),
    area: text(row.area, ''),
    sectionLabel: text(row.section_label, text(row.section, '')),
    min,
    max,
    choices: row.choices ?? [],
    restart: Boolean(row.restart_required),
    value: effectiveMap.value.get(row.key)?.value,
  }
}

/** 可以安全编辑的基本类型；dict / list 只在高级栏用 JSON 文本框单独处理。 */
const SCALAR = new Set(['bool', 'boolean', 'int', 'float', 'str'])

/** DEF-01 一族：数值 + 没有值域 + 需重启 → 改了可能让软件起不来，只读展示。 */
function isRisk(field: Field): boolean {
  const numeric = field.type === 'int' || field.type === 'float'
  return numeric && field.min === null && field.max === null
}

/**
 * 区间很窄的数值（0–1 这类）用滑块，「一次回复最长多少字」这种宽区间留数字框。
 * 判据是 span ≤ 2，跟具体键名无关，换字段也不会漏。
 */
function isBoundedRange(field: Field): boolean {
  if (field.type !== 'float' && field.type !== 'int') return false
  if (field.min === null || field.max === null) return false
  return field.max - field.min <= 2
}

function stepOf(field: Field): number {
  return field.type === 'int' ? 1 : 0.05
}

/** 选择项转成 SelectMenu 的形状（值都是字符串，回写时按字符串存草稿）。 */
function choicesOf(field: Field): { value: string; label: string }[] {
  return field.choices.map((choice) => ({ value: choice, label: choice }))
}

/**
 * 这一行到底有没有输入框。
 *
 * **保存只提交有输入框的行**（V12-DEF-10）：只读行、风险键、非标量类型都不该被回传——
 * 它们没有草稿值，硬发就是 `null` 或字符串 `"undefined"`，服务端按整份配置校验会整批 422。
 */
function hasInput(field: Field): boolean {
  if (field.type === 'dict') return true
  if (!SCALAR.has(field.type)) return false
  return !isRisk(field)
}

const allFields = computed<Field[]>(() => {
  const items = schema.data.value?.items ?? []
  return items
    .filter((row) => !row.sensitive && !row.hidden)
    .filter((row) => !row.key.includes('<n>') && !row.key.includes('[i]'))
    .map(toField)
})

const commonFields = computed(() => {
  const byKey = new Map(allFields.value.map((field) => [field.key, field]))
  return COMMON.map((entry) => ({ ...entry, field: byKey.get(entry.key) ?? null }))
})

/**
 * 高级栏里不给编辑入口的键（配置本身仍兼容读取，只是界面不再提供改它的地方）。
 *
 * - `sandbox.core_friend_identities`：普通栏「主人是谁」有专门入口（带校验与回读），
 *   高级栏再给一份 JSON 编辑器就是两处各写各的，后存的把先存的盖掉；
 * - `sandbox.core_friend_ids`：**旧写法**（类型是「列表或映射」），界面按文本框提交必然对不上
 *   类型，一点保存就整批 422 —— 维护者 2026-11-25 定：主人就是核心好友，只认「主人是谁」这一处。
 *
 * 注意：这里只是不给入口，**不是删除配置**。老配置文件里还写着这两项时，Core 照样读得懂、照样生效。
 */
const HIDDEN_ADVANCED_KEYS = new Set([
  'sandbox.core_friend_identities',
  'sandbox.core_friend_ids',
])

const advancedFields = computed(() => {
  const keyword = query.value.trim().toLowerCase()
  return allFields.value
    .filter((field) => field.level !== 'basic' || !COMMON.some((entry) => entry.key === field.key))
    .filter((field) => !HIDDEN_ADVANCED_KEYS.has(field.key))
    .filter((field) => {
      if (!keyword) return true
      return field.key.toLowerCase().includes(keyword) || field.label.toLowerCase().includes(keyword)
    })
})

const dictFields = computed(() =>
  allFields.value.filter(
    (field) => field.type === 'dict' && !HIDDEN_ADVANCED_KEYS.has(field.key),
  ),
)

/** 「共 N 项可看」要减掉高级栏里被藏起来的键，否则数字和能看到的行数对不上。 */
const visibleFieldCount = computed(
  () => allFields.value.filter((field) => !HIDDEN_ADVANCED_KEYS.has(field.key)).length,
)

// ------------------------------------------------------------------ 草稿

type DraftValue = string | boolean
const draft = reactive<Record<string, DraftValue>>({})
const dictDraft = reactive<Record<string, string>>({})
const errors = reactive<Record<string, string>>({})
const saving = ref(false)
const lastResult = ref<ConfigSaveResult | null>(null)
const saveError = ref<{ text: string; code: string; detail: string } | null>(null)

/**
 * 保存失败的**人话**（V12-DEF-11）。
 *
 * 后端 422 的 `message` 是 pydantic 原文（`46 validation errors for AppConfig`、字段名、
 * `errors.pydantic.dev` 链接），这类东西一律不上屏；页面上只说「哪一类问题」，
 * 机器原文收进折叠的「技术细节」，用户要看再看。
 */
function explainSaveError(error: unknown): { text: string; code: string; detail: string } {
  if (!(error instanceof ApiError)) {
    const detail = error instanceof Error ? error.message : String(error)
    return {
      text: '保存没有成功。可以再试一次；还是不行就到「后台日志」看具体原因。',
      code: '',
      detail,
    }
  }
  const code = error.code || ''
  const parts = [
    error.field ? `配置项：${error.field}` : '',
    error.message,
    typeof error.detail === 'string' ? error.detail : error.detail ? JSON.stringify(error.detail) : '',
  ]
  const detail = parts.filter((part) => part && String(part).trim()).join('\n')
  const known: Record<string, string> = {
    'validation.failed': '有几项的值不合法，这次一项都没保存。',
    'config.readonly_key': '这一项是只读的，不能改。',
    'config.unknown_key': '有一项在这个版本里不存在，这次没有保存。',
    'config.type_mismatch': '有几项类型不对（比如该填数字的地方填了文字），这次没有保存。',
  }
  return {
    text: known[code] ?? '保存没有成功，这次一项都没保存。原因在下面的技术细节里，也可以到「后台日志」看。',
    code,
    detail,
  }
}

// ------------------------------------------------------------ 主人是谁（核心好友）

/**
 * 「主人 QQ」的友好入口：只写 `sandbox.core_friend_identities` 这一项，走现有 `PATCH /config`。
 *
 * 这一项决定「谁算主人」：记忆、约定、亲密度和主动性都跟它走。两个坑写在界面上：
 *   1. 名字必须和档案里声明的主人一致——不匹配时**保存阶段就拒绝**（写前校验 + 启动期
 *      fail-closed 兜底），所以这里不替用户猜名字；
 *   2. **保存即生效，不用重启**：`bot.core_friend_ids` 是读运行中配置的 property，
 *      解析器、`is_core_friend`、主动聊天和日志遮盖共用这一份（2026-11-25 改）。
 *      配置登记表仍把 `sandbox.*` 归在「重启后生效」一类，所以提示文案以真实行为为准，
 *      不照抄那面旗子——说「要重启」等于骗用户。
 */
const OWNER_KEY = 'sandbox.core_friend_identities'
/** 旧写法（列表或映射）。仍兼容读取，所以卡片要把它算进「现在生效的是谁」。 */
const LEGACY_OWNER_KEY = 'sandbox.core_friend_ids'

const ownerField = computed(() => allFields.value.find((field) => field.key === OWNER_KEY) ?? null)
const legacyOwnerField = computed(
  () => allFields.value.find((field) => field.key === LEGACY_OWNER_KEY) ?? null,
)

/**
 * 把两种写法的值统一成「QQ → 称呼」条目。
 *
 * 旧写法可能是 `["123456"]`（只有号，名字要档案里才有）或 `{"123456": "名字"}`；
 * 新写法是 `{"123456": "名字"}`。认不出的条目直接丢，不猜。
 */
function ownerEntriesFrom(value: unknown): { qq: string; name: string }[] {
  const valid = (item: unknown): string => {
    const qq = String(item ?? '').trim()
    return /^\d{5,12}$/.test(qq) ? qq : ''
  }
  if (Array.isArray(value)) {
    return value.map(valid).filter(Boolean).map((qq) => ({ qq, name: '' }))
  }
  if (value && typeof value === 'object') {
    const rows: { qq: string; name: string }[] = []
    for (const [rawQq, rawName] of Object.entries(value as Record<string, unknown>)) {
      const qq = valid(rawQq)
      if (!qq) continue
      rows.push({ qq, name: String(rawName ?? '').trim() })
    }
    return rows
  }
  return []
}

/**
 * 「现在到底是谁在当主人」——**取最终生效的绑定**，不是只看新键。
 *
 * 优先 `/config/effective`（合并后的生效值），取不到才退回 schema 里的当前值。
 * 顺序：新写法 → 旧写法。只看新键就会出现「旧写法明明生效、卡片却说还没设置」。
 */
const ownerBinding = computed<{ rows: { qq: string; name: string }[]; legacy: boolean }>(() => {
  const identityValue = effectiveMap.value.get(OWNER_KEY)?.value ?? ownerField.value?.value
  const identity = ownerEntriesFrom(identityValue).filter((row) => row.name)
  if (identity.length) return { rows: identity, legacy: false }
  const legacyValue = effectiveMap.value.get(LEGACY_OWNER_KEY)?.value ?? legacyOwnerField.value?.value
  const legacy = ownerEntriesFrom(legacyValue)
  if (legacy.length) return { rows: legacy, legacy: true }
  return { rows: [], legacy: false }
})

const ownerQq = ref('')
const ownerName = ref('')
const ownerSaving = ref(false)
const ownerNotice = ref<{ tone: 'info' | 'success' | 'warning' | 'error'; text: string; detail: string } | null>(null)

watch(
  () => ownerBinding.value,
  (binding) => {
    // 旧写法列了多个号时不预填第一个：那是替后端挑人，属于「猜」。让用户自己填。
    if (binding.legacy && binding.rows.length > 1) {
      ownerQq.value = ''
      ownerName.value = ''
      return
    }
    ownerQq.value = binding.rows[0]?.qq ?? ''
    ownerName.value = binding.rows[0]?.name ?? ''
  },
  { immediate: true },
)

/**
 * 摘要行：「现在谁在当主人」。
 *
 * 号码**遮成头尾**（维护者 2026-12-12 定：主人号不直接打在界面上）。输入框不遮——那是唯一
 * 能改主人的地方，用户得看清自己填了什么。遮的是这个只读摘要，作用只是「确认是不是这个号」，
 * 露头三位加尾三位已经够认，不必把整串摆在屏幕上。
 */
const ownerSummary = computed(() => {
  const { rows, legacy } = ownerBinding.value
  if (!rows.length) return '还没设置'
  const shown = rows
    .map((row) => (row.name ? `${maskQq(row.qq)} → ${row.name}` : `${maskQq(row.qq)}（称呼按档案里声明的来）`))
    .join('、')
  if (!legacy) return shown
  /*
   * 旧写法（列表）不是「谁写谁就是主人」：后端只在档案里恰好一名核心好友时采纳它
   * （`app/config/settings.py:909`）。列了多个号时说「按旧写法生效」就是假话——那时后端
   * 一个都不认。这一处只**描述**后端规则，不替它挑人。
   */
  if (rows.length > 1) {
    return `旧写法里记了 ${rows.length} 个号（${shown}）；档案里只有一位核心好友时它才算数，否则她一个都不认。把上面改成你要的那一个号，点「保存主人」就写明确了。`
  }
  return `${shown}；现在按旧写法生效，保存一次就换成新写法`
})

const ownerDirty = computed(() => {
  const first = ownerBinding.value.rows[0]
  const qq = ownerQq.value.trim()
  const name = ownerName.value.trim()
  if (!first) return Boolean(qq) || Boolean(name)
  return qq !== first.qq || name !== first.name
})

function ownerProblem(): string {
  const qq = ownerQq.value.trim()
  const name = ownerName.value.trim()
  if (!/^\d{5,12}$/.test(qq)) return '第一栏填 5–12 位数字的 QQ 号。'
  if (!name) return '第二栏填她在档案里对你的称呼。'
  return ''
}

async function saveOwner(): Promise<void> {
  const problem = ownerProblem()
  if (problem) {
    ownerNotice.value = { tone: 'warning', text: problem, detail: '' }
    return
  }
  if (ownerSaving.value) return
  ownerSaving.value = true
  ownerNotice.value = null
  try {
    /*
     * 只提交**这一条**绑定，不把旧映射展开进来。
     *
     * 原来写的是 `{ ...ownerMap.value, [qq]: name }`——换主人时把旧号一起提交，
     * 后端再做字典递归合并，结果 A 换 B 之后两个号都指向同一档案人物（审计 2026-11-25 高危①）。
     * 替换语义由后端保证（只对身份绑定走替换）；前端这边不该再制造「追加」。
     */
    const values = { [ownerQq.value.trim()]: ownerName.value.trim() }
    await api.patch<ConfigSaveResult>('/config', { values: { [OWNER_KEY]: values } })
    ownerNotice.value = {
      tone: 'success',
      text: '已保存，立刻生效：从现在起她把你当主人，QQ 上和她说话也会认你，不用重启软件。',
      detail: '',
    }
    await Promise.all([schema.load(), effective.load(), restartPending.load(), reloadRaw()])
    seedDrafts()
  } catch (error) {
    const explained = explainSaveError(error)
    ownerNotice.value = { tone: 'error', text: explained.text, detail: explained.detail }
  } finally {
    ownerSaving.value = false
  }
}

function seedDrafts(): void {
  for (const field of allFields.value) {
    // 被藏的键连草稿都不铺：铺了它就会进脏值比较，最后照样被提交上去。
    if (HIDDEN_ADVANCED_KEYS.has(field.key)) continue
    if (field.type === 'dict') {
      dictDraft[field.key] = JSON.stringify(field.value ?? {}, null, 2)
      continue
    }
    if (!SCALAR.has(field.type) || isRisk(field)) continue
    const value = field.value
    if (field.type === 'bool' || field.type === 'boolean') draft[field.key] = Boolean(value)
    else draft[field.key] = value === null || value === undefined ? '' : String(value)
  }
}

function valueOf(field: Field): DraftValue | undefined {
  return draft[field.key]
}

function originalValue(field: Field): DraftValue {
  if (field.type === 'bool' || field.type === 'boolean') return Boolean(field.value)
  return field.value === null || field.value === undefined ? '' : String(field.value)
}

function isDirty(key: string, field: Field): boolean {
  // 被藏的键永远不算「改过」：它们没有可见输入框，混进脏值就会进保存载荷。
  if (HIDDEN_ADVANCED_KEYS.has(field.key)) return false
  // 没有输入框的行永远不会「被改过」：它们的 value 只是展示，不能进保存载荷。
  if (!hasInput(field)) return false
  if (field.type === 'dict') {
    try {
      const parsed = JSON.parse(dictDraft[key] || '{}')
      return JSON.stringify(parsed) !== JSON.stringify(field.value ?? {})
    } catch {
      return true
    }
  }
  return draft[key] !== originalValue(field)
}

const dirtyKeys = computed(() => allFields.value.filter((field) => isDirty(field.key, field)).map((field) => field.key))

function validate(field: Field, raw_: DraftValue | string): string {
  if (field.type === 'int' || field.type === 'float') {
    const text_ = String(raw_).trim()
    if (!text_) return '要填一个数字'
    const num = Number(text_)
    if (!Number.isFinite(num)) return '这不是数字'
    if (field.type === 'int' && !Number.isInteger(num)) return '这里要填整数'
    if (field.min !== null && num < field.min) return `最小是 ${field.min}`
    if (field.max !== null && num > field.max) return `最大是 ${field.max}`
    if (field.choices.length && !field.choices.map(String).includes(text_)) return '不在可选范围里'
    return ''
  }
  if (field.choices.length && !field.choices.includes(String(raw_))) return '不在可选范围里'
  return ''
}

watch(
  draft,
  () => {
    for (const field of allFields.value) {
      if (!(field.key in draft) || field.type === 'dict') continue
      const message = validate(field, draft[field.key])
      if (message) errors[field.key] = message
      else delete errors[field.key]
    }
  },
  { deep: true },
)

function dictError(key: string): string {
  const rawValue = dictDraft[key] ?? ''
  if (!rawValue.trim()) return ''
  try {
    const parsed = JSON.parse(rawValue)
    if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) return '要填一个「键: 值」的对象'
    return ''
  } catch {
    return '格式不对：要能解析的 JSON'
  }
}

const blocked = computed(() => {
  if (Object.keys(errors).length) return true
  return dictFields.value.some((field) => Boolean(dictError(field.key)))
})

function collectValues(): Record<string, unknown> {
  const values: Record<string, unknown> = {}
  for (const field of allFields.value) {
    // 第三道闸：就算前两处哪天被改回去，提交这一步也不会把被藏的键带上。
    if (HIDDEN_ADVANCED_KEYS.has(field.key)) continue
    if (!hasInput(field)) continue
    if (!isDirty(field.key, field)) continue
    if (field.type === 'dict') {
      values[field.key] = JSON.parse(dictDraft[field.key] || '{}')
      continue
    }
    const raw_ = draft[field.key]
    if (raw_ === undefined) continue
    if (field.type === 'bool' || field.type === 'boolean') values[field.key] = Boolean(raw_)
    else if (field.type === 'int' || field.type === 'float') {
      const number = Number(String(raw_).trim())
      if (!Number.isFinite(number)) continue
      values[field.key] = number
    } else values[field.key] = String(raw_)
  }
  return values
}

async function save(): Promise<void> {
  if (saving.value || blocked.value) return
  const values = collectValues()
  const keys = Object.keys(values)
  if (!keys.length) return
  saving.value = true
  lastResult.value = null
  saveError.value = null
  try {
    const result = await api.patch<ConfigSaveResult>('/config', { values })
    lastResult.value = result
    const restart = result.restart ?? []
    toast(
      restart.length
        ? `已保存 ${keys.length} 项；其中 ${restart.length} 项要重启才生效`
        : `已保存 ${keys.length} 项，立刻生效`,
    )
    await Promise.all([schema.load(), effective.load(), restartPending.load(), reloadRaw()])
    seedDrafts()
  } catch (error) {
    const info = explainSaveError(error)
    saveError.value = info
    toast(info.text, 'error')
  } finally {
    saving.value = false
  }
}

function resetDrafts(): void {
  for (const key of Object.keys(draft)) delete draft[key]
  for (const key of Object.keys(errors)) delete errors[key]
  seedDrafts()
  lastResult.value = null
}

const areaLabel = (field: Field): string => text(field.sectionLabel, field.area)

/** 当前值只做展示：对象/数组给截断的 JSON，别把 [object Object] 摆到用户面前。 */
function showValue(field: Field): string {
  const value = field.value
  if (value === null || value === undefined) return '—'
  if (typeof value === 'object') {
    const json = JSON.stringify(value)
    return json.length > 60 ? json.slice(0, 60) + '…' : json
  }
  return String(value)
}

/** 普通栏：模型与密钥不在这一页改，指到单一入口去（不重复造第二套）。 */
const MODEL_LINK = '/models'

/**
 * 高级栏那份「原文」按需加载。
 *
 * 普通页一进来就把整份覆盖配置（/config/raw 的 YAML）取到浏览器里，属于「为了不用它的功能也先把全部配置读一遍」——
 * 主人卡读号码是编辑所需，整份 YAML 不是。所以只有真的切到高级栏才取。
 */
const rawLoaded = ref(false)
function loadRaw(): void {
  if (rawLoaded.value) return
  rawLoaded.value = true
  void raw.load()
}
/** 保存后按需重读：没打开过高级栏就不去取。 */
function reloadRaw(): Promise<unknown> {
  return rawLoaded.value ? raw.load() : Promise.resolve()
}

watch(
  () => tab.value,
  (next) => {
    if (next === 'advanced') loadRaw()
  },
)

function refresh(): void {
  void schema.load()
  void effective.load()
  void restartPending.load()
  void credentials.load()
  // 原文不在这里取：延迟到真正打开高级栏（loadRaw）。
}

let seeded = false
/** 数据到位后再铺草稿：/config/schema 与 /config/effective 是两个请求，先到先等。 */
watch(
  () => [schema.data.value, effective.data.value] as const,
  () => {
    if (seeded) return
    if (!schema.data.value || !effective.data.value) return
    seeded = true
    seedDrafts()
  },
)

onMounted(() => {
  refresh()
  bot.startPolling()
  if (schema.data.value && effective.data.value) {
    seeded = true
    seedDrafts()
  }
})
onUnmounted(() => bot.stopPolling())
onRefresh(refresh)
</script>

<template>
  <div class="page">
    <PageHeader title="设置">
      <div class="row">
        <div class="segmented">
          <button :class="{ active: tab === 'common' }" data-test="settings-tab-common" @click="tab = 'common'">
            普通
          </button>
          <button :class="{ active: tab === 'advanced' }" data-test="settings-tab-advanced" @click="tab = 'advanced'">
            高级
          </button>
        </div>
        <button class="btn btn-ghost" data-test="settings-refresh" @click="refresh">刷新</button>
      </div>
    </PageHeader>

    <div v-if="restartPending.data.value?.pending?.length" class="banner banner-warning">
      有 {{ restartPending.data.value.pending.length }} 项改过了但还没重启，重启之后才会生效。
    </div>

    <div v-if="lastResult" class="banner" :class="lastResult.warnings?.length ? 'banner-warning' : 'banner-success'">
      <div v-for="(warning, index) in lastResult.warnings ?? []" :key="index" class="body-s">
        {{ text(warning.message, '保存时有一条提醒') }}
      </div>
      <div v-if="lastResult.restart?.length" class="body-s">
        已保存，重启后生效：{{ lastResult.restart.length }} 项
      </div>
      <div v-if="!lastResult.warnings?.length && !lastResult.restart?.length" class="body-s">已保存。</div>
    </div>

    <!-- 保存失败：页面上只说人话，机器原文收进折叠的技术细节（DEF-11）。 -->
    <div v-if="saveError" class="banner banner-danger" data-test="settings-save-error">
      <div class="body-s">{{ saveError.text }}</div>
      <details v-if="saveError.detail" style="margin-top: var(--ct-space-2)">
        <summary class="caption">技术细节</summary>
        <pre class="caption mono detail-text">{{ saveError.detail }}</pre>
      </details>
    </div>

    <template v-if="tab === 'common'">
      <SectionCard title="Bot">
        <div class="row">
          <StatusDot
            :tone="bot.tone.value"
            :breathing="bot.botState.value === 'starting'"
            :label="bot.label.value"
          />
          <span class="spacer" />
          <template v-if="bot.canControl()">
            <button
              class="btn btn-primary btn-sm"
              data-test="settings-bot-start"
              :disabled="
                bot.busy.value || bot.botState.value === 'starting' || bot.botState.value === 'ready'
              "
              @click="bot.control('start')"
            >
              启动 Bot
            </button>
            <button
              class="btn btn-secondary btn-sm"
              data-test="settings-bot-stop"
              :disabled="
                bot.busy.value || bot.botState.value === 'stopping' || bot.botState.value === 'offline'
              "
              @click="bot.control('stop')"
            >
              停止 Bot
            </button>
          </template>
          <span v-else class="caption">这一版桌面软件还没提供启停控制。</span>
        </div>
        <p v-if="!bot.canRead()" class="caption" style="margin-top: var(--ct-space-2)">
          读不到 Bot 现在的运行状态，所以这里不显示猜出来的结果。
        </p>
        <p v-if="bot.botState.value === 'fault'" class="caption" style="margin-top: var(--ct-space-2)">
          上一次启动没成功——可以再点一次「启动 Bot」，或者到「后台日志」看具体报错。
        </p>
        <p v-if="bot.error.value" class="caption" style="margin-top: var(--ct-space-2)">
          {{ bot.error.value }}
        </p>
      </SectionCard>

      <SectionCard title="主人是谁">
        <p class="caption" style="margin-bottom: var(--ct-space-3)">
          填你自己的 QQ 号，她才会把你当主人——记忆、约定和亲密度都跟着这一条走。
          <strong>主人就是她的核心好友</strong>：这里填的就是核心好友的 QQ 号，软件里不再有第二个地方设核心好友。
          第二栏填她在档案里对你的称呼；名字写错会保存不进去，所以别猜。
        </p>
        <div class="grid-2">
          <label class="field">
            <span class="body-s strong">你的 QQ 号</span>
            <input
              v-model="ownerQq"
              class="input"
              data-test="settings-owner-qq"
              inputmode="numeric"
              autocomplete="off"
              placeholder="5–12 位数字"
            />
          </label>
          <label class="field">
            <span class="body-s strong">她在档案里怎么叫你</span>
            <input
              v-model="ownerName"
              class="input"
              data-test="settings-owner-name"
              autocomplete="off"
              placeholder="和档案里的主人名字一致"
            />
          </label>
        </div>
        <div class="row" style="margin-top: var(--ct-space-3)">
          <span class="caption" data-test="settings-owner-current">现在：{{ ownerSummary }}</span>
          <span class="spacer" />
          <button
            class="btn btn-primary btn-sm"
            data-test="settings-owner-save"
            :disabled="ownerSaving || !ownerDirty"
            @click="saveOwner"
          >
            {{ ownerSaving ? '正在保存…' : '保存主人' }}
          </button>
        </div>
        <p class="caption" style="margin-top: var(--ct-space-2)">
          改完点「保存主人」立刻生效，不用重启软件。
        </p>
        <div
          v-if="ownerNotice"
          class="banner"
          :class="
            ownerNotice.tone === 'error'
              ? 'banner-danger'
              : ownerNotice.tone === 'warning'
                ? 'banner-warning'
                : ownerNotice.tone === 'success'
                  ? 'banner-success'
                  : 'banner-info'
          "
          data-test="settings-owner-notice"
          role="status"
        >
          <span>{{ ownerNotice.text }}</span>
          <details v-if="ownerNotice.detail" style="margin-top: var(--ct-space-2)">
            <summary class="caption">技术细节</summary>
            <pre class="caption mono detail-text">{{ ownerNotice.detail }}</pre>
          </details>
        </div>
      </SectionCard>

      <SectionCard title="常用">
        <p class="caption" style="margin-bottom: var(--ct-space-3)">
          改完点下面的按钮保存；有些项要重启才会生效，保存后会单独告诉你。
        </p>
        <div class="stack">
          <label v-for="entry in commonFields" :key="entry.key" class="field">
            <span class="body-s strong">{{ entry.label }}</span>
            <template v-if="entry.field">
              <!-- 开关型：原生 select「开/关」换成开关，点卡片就能切。 -->
              <label v-if="entry.field.type === 'bool' || entry.field.type === 'boolean'" class="row">
                <span class="switch">
                  <input
                    v-model="draft[entry.field.key]"
                    type="checkbox"
                    :aria-label="entry.label"
                    :data-test="`settings-input-${entry.field.key}`"
                  />
                  <span />
                </span>
                <span class="caption">{{ draft[entry.field.key] ? '开' : '关' }}</span>
              </label>
              <!-- 固定选项：原生 select 的展开列表改不了样式，换自定义下拉（带键盘支持）。 -->
              <SelectMenu
                v-else-if="entry.field.choices.length"
                :model-value="String(draft[entry.field.key] ?? '')"
                :options="choicesOf(entry.field)"
                :aria-label="entry.label"
                :test-id="`settings-input-${entry.field.key}`"
                block
                @update:model-value="
                  (value) => {
                    if (entry.field) draft[entry.field.key] = String(value)
                  }
                "
              />
              <!-- 窄区间的数值（0–1 这类）用滑块；滑块右边仍能直接敲数字。 -->
              <RangeField
                v-else-if="isBoundedRange(entry.field)"
                :model-value="Number(draft[entry.field.key] ?? entry.field.min ?? 0)"
                :min="entry.field.min ?? 0"
                :max="entry.field.max ?? 1"
                :step="stepOf(entry.field)"
                :aria-label="entry.label"
                :test-id="`settings-input-${entry.field.key}`"
                @update:model-value="
                  (value) => {
                    if (entry.field) draft[entry.field.key] = String(value)
                  }
                "
              />
              <input
                v-else
                v-model="draft[entry.field.key]"
                class="input"
                :type="entry.field.type === 'int' || entry.field.type === 'float' ? 'number' : 'text'"
                :min="entry.field.min ?? undefined"
                :max="entry.field.max ?? undefined"
                :aria-label="entry.label"
                :data-test="`settings-input-${entry.field.key}`"
              />
              <span v-if="errors[entry.field.key]" class="caption error">{{ errors[entry.field.key] }}</span>
              <span v-else-if="entry.hint" class="caption">{{ entry.hint }}</span>
              <span v-if="entry.field.restart" class="caption">这一项要重启后生效。</span>
              <span
                v-if="!isBoundedRange(entry.field) && (entry.field.min !== null || entry.field.max !== null)"
                class="caption"
              >
                允许范围：{{ entry.field.min ?? '—' }} ~ {{ entry.field.max ?? '—' }}
              </span>
            </template>
            <span v-else class="caption">这个版本里没有这一项。</span>
          </label>
        </div>
      </SectionCard>

      <SectionCard title="模型与密钥">
        <p class="body-s">
          模型、密钥和路由都在
          <RouterLink :to="MODEL_LINK" data-test="settings-models-link">模型服务</RouterLink>
          那一页改，这里不重复放第二套入口。
        </p>
      </SectionCard>

      <div class="row">
        <button
          class="btn btn-primary"
          :disabled="saving || blocked || !dirtyKeys.length"
          data-test="settings-save"
          @click="save"
        >
          {{ saving ? '保存中…' : dirtyKeys.length ? `保存 ${dirtyKeys.length} 项` : '没有改动' }}
        </button>
        <button class="btn btn-ghost" :disabled="saving || !dirtyKeys.length" @click="resetDrafts">撤销</button>
        <span v-if="blocked" class="caption">先把标红的地方改对再保存。</span>
      </div>
    </template>

    <template v-else>
      <SectionCard title="高级">
        <div class="filters">
          <input v-model="query" class="input" type="search" placeholder="搜配置名…" data-test="settings-search" />
          <span class="caption">共 {{ visibleFieldCount }} 项可看，其中能改的只有带输入框的。</span>
        </div>

        <StateBlock
          :loading="schema.loading.value"
          :error="schema.error.value"
          :code="schema.code.value"
          :empty="advancedFields.length === 0"
          empty-title="没有匹配的配置"
          empty-text="换个词试试。"
          :rows="8"
          @retry="schema.load()"
        >
          <table class="table">
            <thead>
              <tr>
                <th>配置</th>
                <th>区</th>
                <th>当前值</th>
                <th>改成</th>
                <th>生效</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="field in advancedFields" :key="field.key" :data-config-key="field.key">
                <td>
                  <span class="body-s">{{ field.label }}</span>
                  <span class="caption mono">{{ field.key }}</span>
                </td>
                <td class="caption">{{ areaLabel(field) }}</td>
                <td class="caption" data-test="settings-current-value">
                  {{ showValue(field) }}
                </td>
                <td>
                  <template v-if="isRisk(field)">
                    <span class="caption">这一项没有安全范围校验，本版不给改（写错会让软件起不来）。</span>
                  </template>
                  <template v-else-if="field.type === 'dict'">
                    <textarea
                      v-model="dictDraft[field.key]"
                      class="input mono"
                      rows="3"
                      :data-test="`settings-input-${field.key}`"
                    />
                    <span v-if="dictError(field.key)" class="caption error">{{ dictError(field.key) }}</span>
                  </template>
                  <template v-else-if="field.type === 'list'">
                    <span class="caption">列表型不在这一版改。</span>
                  </template>
                  <template v-else-if="field.type === 'bool' || field.type === 'boolean'">
                    <label class="row">
                      <span class="switch">
                        <input
                          v-model="draft[field.key]"
                          type="checkbox"
                          :aria-label="field.label"
                          :data-test="`settings-input-${field.key}`"
                        />
                        <span />
                      </span>
                      <span class="caption">{{ draft[field.key] ? '开' : '关' }}</span>
                    </label>
                  </template>
                  <template v-else-if="field.choices.length">
                    <SelectMenu
                      :model-value="String(draft[field.key] ?? '')"
                      :options="choicesOf(field)"
                      :aria-label="field.label"
                      :test-id="`settings-input-${field.key}`"
                      block
                      @update:model-value="(value) => (draft[field.key] = String(value))"
                    />
                  </template>
                  <!-- 窄区间数值（0–1 这类）：滑杆负责快调，右边小框负责精确值。 -->
                  <template v-else-if="isBoundedRange(field)">
                    <RangeField
                      compact
                      :model-value="Number(draft[field.key] ?? field.min ?? 0)"
                      :min="field.min ?? 0"
                      :max="field.max ?? 1"
                      :step="stepOf(field)"
                      :aria-label="field.label"
                      :test-id="`settings-input-${field.key}`"
                      @update:model-value="(value) => (draft[field.key] = String(value))"
                    />
                    <span v-if="errors[field.key]" class="caption error">{{ errors[field.key] }}</span>
                  </template>
                  <template v-else-if="SCALAR.has(field.type)">
                    <input
                      v-model="draft[field.key]"
                      class="input"
                      :type="field.type === 'int' || field.type === 'float' ? 'number' : 'text'"
                      :data-test="`settings-input-${field.key}`"
                    />
                    <span v-if="errors[field.key]" class="caption error">{{ errors[field.key] }}</span>
                  </template>
                  <template v-else>
                    <span class="caption">这一版不改这种类型（{{ field.type }}）。</span>
                  </template>
                </td>
                <td class="caption">{{ field.restart ? '重启后' : '立刻' }}</td>
              </tr>
            </tbody>
          </table>
        </StateBlock>

        <div class="row" style="margin-top: var(--ct-space-3)">
          <button
            class="btn btn-primary"
            :disabled="saving || blocked || !dirtyKeys.length"
            data-test="settings-save-advanced"
            @click="save"
          >
            {{ saving ? '保存中…' : dirtyKeys.length ? `保存 ${dirtyKeys.length} 项` : '没有改动' }}
          </button>
          <button class="btn btn-ghost" :disabled="saving || !dirtyKeys.length" @click="resetDrafts">撤销</button>
        </div>
      </SectionCard>

      <SectionCard title="你改过的配置">
        <StateBlock
          :loading="raw.loading.value"
          :error="raw.error.value"
          :code="raw.code.value"
          :empty="!(raw.data.value?.yaml ?? '').trim()"
          empty-title="还没有改过任何配置"
          empty-text="动过的项会记在这里。"
          :rows="3"
          @retry="raw.load()"
        >
          <pre class="mono caption" style="white-space: pre-wrap">{{ raw.data.value?.yaml }}</pre>
        </StateBlock>
      </SectionCard>

      <SectionCard title="凭据">
        <StateBlock
          :loading="credentials.loading.value"
          :error="credentials.error.value"
          :code="credentials.code.value"
          :empty="!(credentials.data.value?.items ?? []).length"
          empty-title="没有凭据项"
          empty-text="这里没有需要配置的密钥位置。"
          :rows="3"
          @retry="credentials.load()"
        >
          <div class="stack">
            <div v-for="row in credentials.data.value?.items ?? []" :key="row.domain" class="row">
              <span class="body-s">{{ row.domain }}</span>
              <span class="spacer" />
              <span class="chip" :class="row.configured ? 'chip-success' : 'chip-danger'">
                {{ row.configured ? '已配置' : '还没配' }}
              </span>
            </div>
          </div>
          <p class="caption" style="margin-top: var(--ct-space-2)">这里只看配没配，不显示、也不能在这里改。</p>
        </StateBlock>
      </SectionCard>
    </template>
  </div>
</template>

<style scoped>
.field {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-1);
  max-width: 520px;
}
.filters {
  display: flex;
  gap: var(--ct-space-2);
  align-items: center;
  flex-wrap: wrap;
  margin-bottom: var(--ct-space-3);
}
.filters .input {
  flex: 1 1 220px;
  min-width: 160px;
}
.error {
  color: var(--ct-danger-ink, #c0392b);
}
.detail-text {
  margin: var(--ct-space-1) 0 0;
  white-space: pre-wrap;
  word-break: break-word;
}
</style>

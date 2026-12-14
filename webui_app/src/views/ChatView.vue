<script setup lang="ts">
/**
 * 「聊天」= 软件内的第一方私聊（维护者 2026-11-25 定）。
 *
 * 和「消息」页的分工：这一页只有**主人一个会话**，能双向说话；那边只回看 QQ 的记录、不能发。
 * 两段记录后端分开存（第一方是 `local:<人物>`，QQ 是 `private:<号>` / `group:<群号>`），
 * 对面是同一个人物、共用同一份记忆——《消息》页不会看到这里的对话，这里也不会看到 QQ 的。
 *
 * 三件事都**读后端的结论**，页面不自己解释配置、也不猜谁没谁：
 *   1. 主人是谁：`/social/users` 每行的 `relationship.relation_type`（后端按关系阶段表算）；
 *   2. 绑定有没有经过档案校验：`/runtime` 里**只在没校验时**出现的 `core_friend`（四态）；
 *   3. 这段对话能不能成立：直接问 `/chat/first-party/messages`，它的 4xx 中文说明就是答案
 *      （没填主人 / 多位主人 / 沙盒没起来 / 对不上档案 / 空话）。
 *
 * 沙盒关着时身份层其实还认你，所以那种情况**绝不许**说「还没认出你是谁」——那两件事不一样。
 *
 * 还有一句**不能写**（Life与记忆 2026-11-26 裁定）：「她会记得你在软件里说的话」。本机发言这一版
 * 不产生沙盒交互事实，学习链路只在 QQ 那边启动，所以它学不到本机说的内容；这里只能写「记忆是同一份」
 * （读得到同一份），不许写成会学、会记住。「本机发言能被学」归 V35-04，届时改这条注释与文案。
 */
import { computed, onMounted, ref, watch } from 'vue'
import Icon from '../components/Icon.vue'
import BotAvatar from '../components/BotAvatar.vue'
import StateBlock from '../components/StateBlock.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import { API_BASE, ApiError, api, errorMessage } from '../api/client'
import { createSlice } from '../composables/slice'
import { onRefresh } from '../composables/hotkeys'
import { toast } from '../composables/toast'
import { reportWriteFailure } from '../composables/errors'
import { dateTime, text } from '../composables/format'
import type {
  CoreFriendBlock,
  FirstPartyClearReceipt,
  FirstPartyReceipt,
  FirstPartyThread,
  RuntimeData,
  StickersView,
} from '../types'

const draft = ref('')
const sending = ref(false)
const timeline = ref<HTMLElement | null>(null)
const settingsOpen = ref(false)
const followLatest = ref(true)
const minInputHeight = 56
const maxInputHeight = 240
const inputHeight = ref(64)
const inputBox = ref<HTMLTextAreaElement | null>(null)
let resizeDrag: { id: number; y: number; height: number } | null = null

function setInputHeight(height: number) {
  inputHeight.value = Math.max(minInputHeight, Math.min(maxInputHeight, height))
}

function beginResize(event: PointerEvent) {
  if (event.button !== 0 || resizeDrag) return
  const handle = event.currentTarget as HTMLElement
  handle.setPointerCapture(event.pointerId)
  resizeDrag = { id: event.pointerId, y: event.clientY, height: inputBox.value?.offsetHeight ?? inputHeight.value }
  event.preventDefault()
  handle.focus({ preventScroll: true })
}

function moveResize(event: PointerEvent) {
  if (resizeDrag?.id !== event.pointerId) return
  setInputHeight(resizeDrag.height + resizeDrag.y - event.clientY)
}

function endResize(event: PointerEvent) {
  if (resizeDrag?.id === event.pointerId) resizeDrag = null
}

function onResizeKey(event: KeyboardEvent) {
  const height = inputBox.value?.offsetHeight ?? inputHeight.value
  const targets: Record<string, number> = {
    ArrowUp: height + 12, ArrowDown: height - 12, Home: minInputHeight, End: maxInputHeight,
  }
  const target = targets[event.key]
  if (target === undefined) return
  event.preventDefault()
  setInputHeight(target)
}

function trackScroll() {
  const el = timeline.value
  if (el) followLatest.value = el.scrollHeight - el.scrollTop - el.clientHeight < 48
}

function jumpToLatest() {
  const el = timeline.value
  if (el) el.scrollTop = el.scrollHeight
  followLatest.value = true
}

function onComposerKey(event: KeyboardEvent) {
  if (event.key !== 'Enter' || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey ||
      event.isComposing || event.keyCode === 229) return
  event.preventDefault()
  void send()
}

/* --------------------------------------------------- 一条记录里带什么（文字 / 表情 / 图片…） */

/**
 * 后端把「这条带了什么」写成 content 里的行内标记（QQ聊天 2026-12-12 的契约）：
 *   纯表情 `[[sticker:<id>]]`，图片/视频/文件 `[[image]]` / `[[video]]` / `[[file]]`，
 *   带文字就是「文字＋标记」。**标记要先剥掉再显示文字**，否则用户会看到一串内部写法。
 *
 * 这些标记在喂给模型之前已经被服务端剥掉了，不会污染对话；页面这边只负责画出来。
 */
type MediaKind = 'image' | 'video' | 'file'

interface ParsedLine {
  /** 剥掉标记之后的正文 */
  text: string
  /** 表情 id，空串表示没有 */
  sticker: string
  /** 图片/视频/文件，空串表示没有 */
  kind: MediaKind | ''
}

const STICKER_MARK = /\[\[sticker:([^\]]*)\]\]/g
const KIND_MARKS: { mark: string; kind: MediaKind }[] = [
  { mark: '[[image]]', kind: 'image' },
  { mark: '[[video]]', kind: 'video' },
  { mark: '[[file]]', kind: 'file' },
]

function parseLine(raw: unknown): ParsedLine {
  let body = String(raw ?? '')
  let sticker = ''
  body = body.replace(STICKER_MARK, (_all, id: string) => {
    sticker = String(id ?? '').trim()
    return ''
  })
  let kind: MediaKind | '' = ''
  for (const item of KIND_MARKS) {
    if (body.includes(item.mark)) {
      kind = item.kind
      body = body.split(item.mark).join('')
    }
  }
  return { text: body.trim(), sticker, kind }
}

const KIND_LABELS: Record<MediaKind, string> = { image: '图片', video: '视频', file: '文件' }

function kindLabel(kind: MediaKind | ''): string {
  return kind ? KIND_LABELS[kind] : ''
}

/** 表情图片的真实地址（QQ聊天 2026-12-12 加的路由；同源，带 cookie 直接能取）。 */
function stickerSrc(stickerId: string): string {
  return `${API_BASE}/stickers/${encodeURIComponent(stickerId)}/image`
}

/** 画不出来的表情（404 / 文件丢了）在这里登记，换成占位，不画破图。 */
const brokenStickers = ref<Record<string, boolean>>({})

/* --------------------------------------------------------------- 附件识别结果的六种说法 */

/**
 * 「她有没有看懂你发的东西」——按后端给的 `attachment.reason` 说人话，不笼统讲“没识别”。
 * 成功（`recognized=true`）时 reason 是空串，这里不会有对应项。
 */
const ATTACHMENT_REASONS: Record<string, string> = {
  sticker_unknown: '这张表情在库里查不到说明，她只当收到一个表情',
  vision_unavailable: '图片没看成：这一轮识别功能没开着',
  vision_failed: '图片没看成：识别的时候出错了',
  vision_empty: '图片打开了，但没读出内容',
  ffmpeg_unavailable: '视频没抽成画面：抽帧组件没装，「能力与插件」里的「可选组件」装上就能看；这条只记了名字和大小',
  frame_extract_failed: '视频没能抽出画面',
  unsupported_type: '这种文件她只看到名字和大小',
}

function attachmentNote(reason: unknown): string {
  return ATTACHMENT_REASONS[String(reason ?? '').trim()] ?? ''
}

/* --------------------------------------------- 链接读取的结果（失败也得让人看见） */

/**
 * 原话里的链接没读到 / 不许读时，**由页面自己说出来**，不能指望她解释：
 * 模型可能这一轮沉默（`silent=true`）或干脆不提，那条失败就彻底看不见了（QA-S10-LINK-01）。
 *
 * 只用服务端给的安全中文 `reason_text`；没有就用一句通用话。
 * **不显示网址**（用户原话里本来就有，再摊一遍只会更乱），**不显示 reason 码**（内部值不上屏）。
 * 这里只拼一段提示文字，不碰对账与「要不要重发」的判断。
 */
const LINK_NOTE_LIMIT = 3
const LINK_FALLBACK_TEXT = '这个链接没读到'

function linkNoticeText(attachment: unknown): string {
  const record = (attachment ?? null) as { links?: unknown } | null
  const items = record && Array.isArray(record.links) ? record.links : []
  const notes: string[] = []
  for (const raw of items) {
    const item = (raw ?? null) as { state?: unknown; reason_text?: unknown } | null
    const state = String(item?.state ?? '').trim().toLowerCase()
    if (state !== 'failed' && state !== 'refused') continue
    notes.push(String(item?.reason_text ?? '').trim() || LINK_FALLBACK_TEXT)
  }
  if (!notes.length) return ''
  const shown = notes.slice(0, LINK_NOTE_LIMIT)
  const rest = notes.length - shown.length
  return `链接没读到：${shown.join('；')}${rest > 0 ? `；还有 ${rest} 个链接没读到` : ''}。`
}

/* --------------------------------------------------- 这次发出去的是什么（重发要照原样再发） */

type Outgoing =
  | { type: 'text'; text: string }
  | { type: 'sticker'; stickerId: string }
  | { type: 'file'; file: File }

/** 对账要看哪些特征：文字按剥标记后的正文比，表情按 id，文件按类型。 */
interface Expect {
  text: string | null
  sticker: string | null
  kind: MediaKind | null
}

/**
 * 临时上屏的那一条：不是后端记录，只用来「立刻看见自己说的话」。
 *
 * `seen` 是发送前见过的用户消息 id 快照，**跟着气泡一起留着**——刷新之后要拿同一份快照
 * 重新对账，不能因为重拉了一次就把「这条到底进没进去」忘掉（审计 2026-12-12）。
 * `session` 记下当时是哪一段会话，换了会话就不再拿这段的旧快照去比。
 * `rejected` 记下「服务端**在写库之前**就拒了这一条」——只有这种才允许在「确实没入库」时
 * 说「没送到」并给重发（Chief 2026-12-12）。判它的是错误码，不是状态码。
 */
type PendingState = 'sending' | 'failed' | 'unknown'
const pending = ref<{
  state: PendingState
  seen: string[]
  session: string
  rejected: boolean
  /** 重发要照原样再发一次：文字、表情 id、还是同一个文件 */
  outgoing: Outgoing
  /** 对账特征 */
  expect: Expect
  /** 气泡里画什么 */
  line: ParsedLine
  /** 文案里的说法：「你刚才那句」「这个表情」「这个文件」 */
  label: string
} | null>(null)
const notice = ref<{ tone: 'info' | 'warning' | 'error'; text: string; detail: string } | null>(null)
const lastReceipt = ref<{
  turnId: string
  sessionMatch: boolean
  delta: number
  silent: boolean
  /** 后端给的沉默原因码，只给机器核对用（`data-silent-reason`），不进用户可见文本。 */
  silentReason: string
  /** 她这一轮回的表情 id（服务端从库里验过的）；没有就是空串，只给机器核对用。 */
  replySticker: string
  ok: boolean
} | null>(null)

/* --------------------------------------------------------------- 后端给的两个读数 */

const runtime = createSlice<RuntimeData>((signal) => api.get('/runtime', { signal }))

/** 第一方这段对话本身：读得到就说明后端认得出主人、沙盒也在。 */
const thread = createSlice<FirstPartyThread>((signal) =>
  api.get('/chat/first-party/messages', { query: { limit: 200 }, signal }),
)

/** 绑定状态：只有「没经过档案校验」时后端才给这一块。 */
const binding = computed<CoreFriendBlock | null>(() => runtime.data.value?.core_friend ?? null)
const unverified = computed(() => binding.value?.state === 'unverified_no_archive')

/** 后端有没有认下这段对话（认下来才会带 person_id / session_id）。 */
const threadReady = computed(() => {
  const data = thread.data.value
  return Boolean(data?.person_id) && Boolean(data?.session_id)
})

/**
 * 读不出来的原因：4xx 的 `message` 是后端写给人看的中文（不含号码），直接用。
 * 其它错误（网络、500）也说一句实话，不把 HTTP 原文摆上来。
 */
const threadBlocked = computed(() => {
  const status = thread.status.value
  if (status === null || status === undefined) return ''
  if (status >= 400 && status < 500) return errorMessage(thread.error.value)
  return ''
})

const messages = computed(() => thread.data.value?.messages ?? [])
/** 把每条记录翻成「画什么」：剥掉标记后的正文、表情 id、媒体类型。 */
const lines = computed(() =>
  messages.value.map((message) => ({
    id: message.id,
    role: message.role,
    created_at: message.created_at,
    ...parseLine(message.content),
  })),
)
const canSend = computed(() => threadReady.value && !sending.value)

/* ------------------------------------------------------------------ 表情包库（真读，不画假图） */

/**
 * 挑表情要看的库：`GET /api/v1/stickers`，图片地址是同源的 `preview_url`
 * （QQ聊天 2026-12-12 把 `preview_url` 从恒 null 改成了真路由）。
 *
 * 只取启用的那些（`status=active`）；`valid=false` 的那条后端也没法给出图片，画占位不画破图。
 */
const stickers = createSlice<StickersView>((signal) =>
  api.get('/stickers', { query: { status: 'active', limit: 200 }, signal }),
)
const stickerRows = computed(() => (stickers.data.value?.items ?? []).filter((row) => row.sticker_id !== null))
const stickerPanel = ref(false)

function toggleStickers(): void {
  stickerPanel.value = !stickerPanel.value
  if (stickerPanel.value && !stickers.data.value && !stickers.loading.value) void stickers.load()
}

/* --------------------------------------------------------------- 沉默的原因（后端给的码，翻成人话） */

/**
 * 六个稳定码（`app/conversation/first_party.py:70-75`，对话修复 2026-12-12 加）：
 * 模型没被调用或抛错 / 答了但不合规矩 / 她自己选择不说 / 没把握 / 这一轮不许开口 / 没有可发的内容。
 *
 * 两条纪律：
 *   1. **码不上屏**：用户看到的是下面这几句人话，不是 `model_unavailable` 这种内部名字；
 *   2. **认不出的码不猜**：返回空串，退回「这一轮没接上话」的老说法。装的是更早的 Core
 *      （V9 及以前）时整个键都不存在，也走这条路——不许拿「没字段」当成某种原因。
 */
const SILENT_REASONS: Record<string, { text: string; tone: 'info' | 'warning' }> = {
  model_unavailable: {
    text: '这一轮没接上话：模型这边没拿到回复（网络或服务的问题），不是你发的没送到',
    tone: 'warning',
  },
  response_invalid: { text: '模型答了，但这次的内容没法按规矩发出来', tone: 'warning' },
  silent_by_choice: { text: '是她自己选择这一轮不说', tone: 'info' },
  low_confidence: { text: '她没把握，就先没接话', tone: 'info' },
  not_allowed: { text: '这一轮不允许她开口', tone: 'info' },
  no_reply: { text: '这一轮没有能发出来的内容', tone: 'info' },
}

function silentReason(code: unknown): { text: string; tone: 'info' | 'warning' } | null {
  return SILENT_REASONS[String(code ?? '').trim()] ?? null
}

/**
 * 把「为什么没回」和「你那句到底在不在」两件事拼成一句话。
 *
 * 前半句是后端给的原因（认不出原因就整句省掉），后半句**只照重拉回来的服务端数据说**：
 * 找到了就明说已经记下，没看到就说没看到，读不到就只说读不到——不能替她保证「已经存了」。
 */
function silentNotice(
  reason: { text: string; tone: 'info' | 'warning' } | null,
  landedState: LandedState,
): { tone: 'info' | 'warning'; text: string } {
  const head = reason?.text ?? '这一轮没接上话（不是软件坏了）'
  const tone = reason?.tone ?? 'info'
  if (landedState === 'landed') {
    return { tone, text: `${head}。你刚才那句已经记在这段对话里了，想再问就再发一句。` }
  }
  if (landedState === 'absent') {
    return {
      tone,
      text: `${head}。不过记录里没看到你刚才那句——点右上角「刷新」再看一次；一直这样，就到「后台日志」看原因。`,
    }
  }
  return {
    tone,
    text: `${head}。这次也没能确认你刚才那句有没有记下来，先点右上角「刷新」看一眼，再决定要不要重发——别重复问一遍。`,
  }
}

/* --------------------------------------------------------------- 发送（真链路） */

/**
 * 重拉记录，然后只认「**我没见过的那条用户消息**」。
 *
 * 为什么不能数条数（审计 2026-12-12）：本页按 `limit=200` 读历史，满 200 条之后新消息即使
 * 已经入库，列表长度还是 200——按长度判断会给假阴性，页面反而劝用户重发，正好造出两条
 * 一模一样的问句。而 `slice.load()` 在读失败时**保留旧数据**，所以「没查到」也不能当「没存」。
 *
 * 三种状态分开说：`landed`（找到没见过的同文用户行）/ `absent`（读到了，就是没有）/ `unknown`
 * （这次没读成功，不下结论）。
 */
type LandedState = 'landed' | 'absent' | 'unknown'

/**
 * 只看**已经拿在手里的那份列表**：有没有「没见过、而且特征对得上」的用户行。
 *
 * 特征按这条发的是什么比（`Expect`）：文字比剥掉标记后的正文，表情比 id，文件比类型。
 * 这样带表情的那条只要标记对上就算，不会被「正文里夹着 [[sticker:…]]」误判。
 *
 * 单独拆出来，是为了让「刷新后重新对账」不必再拉一次（`refresh()` 已经拉过了）。
 * 读失败时 `slice` 保留旧数据，所以那种情况一律 `unknown`——旧数据不能当「没存」的证据。
 */
function landedInLoaded(expect: Expect, seen: Set<string>): LandedState {
  // slice 只在出错时写 status；成功时 status 保持 null。两者都空才是「这次真读到了」。
  if (thread.error.value || thread.status.value !== null) return 'unknown'
  const hit = messages.value.some((message) => {
    if (message.role !== 'user' || seen.has(String(message.id))) return false
    const parsed = parseLine(message.content)
    if (expect.sticker !== null && parsed.sticker !== expect.sticker) return false
    if (expect.kind !== null && parsed.kind !== expect.kind) return false
    if (expect.text !== null && parsed.text !== expect.text) return false
    return true
  })
  return hit ? 'landed' : 'absent'
}

async function probeLanded(expect: Expect, seen: Set<string>): Promise<LandedState> {
  await thread.load()
  return landedInLoaded(expect, seen)
}

/**
 * **写库之前就拒掉的那几个码**——只有它们能证明「库里没动」，才允许说「没送到」并给重发
 * （Chief 2026-12-12 第三次口径：按错误码认，不按状态码认）。
 *
 * 清单来自 `first_party.py`：这些都在落用户那句（`_append`）**之前**抛出，服务端当场返回、
 * 库里没有这一条：
 *   `chat.empty_text`（`:300`）、`chat.no_owner`（`:151`）、`chat.ambiguous_owner`（`:156`）、
 *   `chat.sandbox_disabled`（`:163`）、`chat.identity_unverified`（`:174`）、
 *   `chat.not_archive_person`（`:180`）、`chat.file_empty`（`:383`）、`chat.file_too_large`（`:386`）。
 * 后两个是 2026-12-12 随附件功能新增的：识别被**刻意放在落库之前**（`:305-314`「太大/读不出来
 * 要当场拒，不能先写一行再报错」），流式读超限也在进 `send()` 之前就拒（`social_api.py:341-372`）。
 *
 * 别的一律不算：先落库再装配上下文叫模型，中途抛 `ValueError` 也会被 API 包装层
 * （`common.py:94-101`）回成 **同一个 422**，码是 `validation.failed`——那时库里很可能已经有
 * 你这条，给重发就是再制造一条重复（审计 2026-12-12）。
 * 通用 422、5xx、超时、断网、回包成功却没匹配到，全部只能「暂时无法确认」。
 */
const PRE_WRITE_REJECTIONS = new Set([
  'chat.empty_text',
  'chat.no_owner',
  'chat.ambiguous_owner',
  'chat.sandbox_disabled',
  'chat.identity_unverified',
  'chat.not_archive_person',
  'chat.file_empty',
  'chat.file_too_large',
])

/** 其中这几个是「先去把设置/档案修好」：拒的理由不在这一句话上，文案要跟着换个说法。 */
const CONFIG_REJECTIONS = new Set([
  'chat.no_owner',
  'chat.ambiguous_owner',
  'chat.sandbox_disabled',
  'chat.identity_unverified',
  'chat.not_archive_person',
])

/** 文件类拒收：文案说「这个文件」，不给「可以再发一次」那种笼统话。 */
const FILE_REJECTIONS = new Set(['chat.file_empty', 'chat.file_too_large'])

/** 写库前被拒的性质；不是名单里的码就返回 null（= 不能对它下「没入库」的结论）。 */
function preWriteRejection(error: unknown): 'empty' | 'config' | 'file' | null {
  if (!(error instanceof ApiError)) return null
  if (!PRE_WRITE_REJECTIONS.has(error.code)) return null
  if (CONFIG_REJECTIONS.has(error.code)) return 'config'
  if (FILE_REJECTIONS.has(error.code)) return 'file'
  return 'empty'
}

/**
 * 把还没核实的那条气泡，按**刚拿到的最新列表**重新对一次账。
 *
 * 为什么必须在对账这件事上「跨刷新保留状态」（Chief 2026-12-12）：只重拉列表、不重新核对，
 * 真记录已经出现在列表里，旧气泡和「重发」按钮还留着——用户点重发就真的多出一条。
 * 反过来，刷新一下就丢掉气泡，等于把「这句可能没送到」这件事瞒过去。
 *
 * 三态分开：对上了撤掉气泡（真记录顶上）；**只有服务端明确拒过、且确实没入库**才说
 * 「没送到」给重发；其余（包括成功回包却没匹配到、报错、超时）一律「暂时无法确认」，
 * 只给刷新，**不给重发**。
 */
function reconcilePending(): void {
  const item = pending.value
  if (!item) return
  // 正在发的那条以在途请求为准，别在它还没回来时抢先下结论。
  if (item.state === 'sending') return
  const sessionNow = String(thread.data.value?.session_id ?? '')
  if (item.session && sessionNow && sessionNow !== item.session) {
    // 换了一段会话：这条不属于眼前这段，撤掉气泡，不在这里对它下任何结论。
    pending.value = null
    return
  }
  const state = landedInLoaded(item.expect, new Set(item.seen))
  if (state === 'landed') {
    pending.value = null
    return
  }
  pending.value = { ...item, state: state === 'absent' && item.rejected ? 'failed' : 'unknown' }
}

/* ------------------------------------------------------- 发出去（文字 / 表情 / 文件同一条链路） */

/** 这次要发的东西怎么变成请求：文字的走 JSON，表情走 JSON，文件走 multipart。 */
function outgoingRequest(outgoing: Outgoing): Promise<FirstPartyReceipt> {
  if (outgoing.type === 'file') {
    const form = new FormData()
    form.append('file', outgoing.file, outgoing.file.name)
    return api.postForm<FirstPartyReceipt>('/chat/first-party/messages', form)
  }
  const body = outgoing.type === 'sticker' ? { sticker_id: outgoing.stickerId } : { text: outgoing.text }
  return api.post<FirstPartyReceipt>('/chat/first-party/messages', body)
}

/**
 * 本地按 MIME 先猜一个类型，**只用来画气泡**；对账用服务端回包里的 `attachment.kind`
 * （服务端按魔数判，扩展名说了不算——猜错了也不会让页面把「没核实」说成别的）。
 */
function fileKind(file: File): MediaKind {
  if (file.type.startsWith('image/')) return 'image'
  if (file.type.startsWith('video/')) return 'video'
  return 'file'
}

async function send(): Promise<void> {
  const line = draft.value.trim()
  if (!line || !canSend.value) return
  draft.value = ''
  await deliver({ type: 'text', text: line })
}

/** 点一张表情就发这个表情；输入框里的字不动（不替用户把两件事混成一条）。 */
function sendSticker(stickerId: string): void {
  if (!canSend.value) return
  stickerPanel.value = false
  void deliver({ type: 'sticker', stickerId })
}

const fileInput = ref<HTMLInputElement | null>(null)

function pickFile(): void {
  if (!canSend.value) return
  fileInput.value?.click()
}

function onFilePicked(event: Event): void {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  // 同一个文件再选一次也要能触发 change。
  input.value = ''
  if (!file || !canSend.value) return
  void deliver({ type: 'file', file })
}

/** 重发：只在「确认没送到」时给按钮（`unknown` 不给，递上去就是可能重复的两条）。 */
async function resend(): Promise<void> {
  const item = pending.value
  if (!item || !canSend.value) return
  pending.value = null
  await deliver(item.outgoing)
}

/**
 * 送出去一条（文字／表情／文件都走这里）。
 *
 * 乐观上屏：先让它在记录末尾出现并标「发送中」，成功换成真记录；只有「服务端在写库之前
 * 拒过、且确实没入库」才标「这条没送到」并给重发，其余失败一律「暂时无法确认」。
 * **这条临时气泡不是后端记录**，也不进 `seen`——「是否已存」只看重拉回来的服务端数据。
 *
 * 附件另有两条口径（QQ聊天 2026-12-12）：
 *   - 认没认出来看回包 `attachment.reason`，逐码说人话，不笼统讲"没识别"；
 *   - 对账按标记比（`[[sticker:<id>]]` / `[[image]]` 等），不能只比正文——纯表情正文是空的。
 */
async function deliver(outgoing: Outgoing): Promise<void> {
  const before = messages.value.length
  const seen = new Set(
    messages.value.filter((message) => message.role === 'user').map((message) => String(message.id)),
  )
  const sessionBefore = String(thread.data.value?.session_id ?? '')
  const guessKind: MediaKind | null = outgoing.type === 'file' ? fileKind(outgoing.file) : null
  const line: ParsedLine =
    outgoing.type === 'sticker'
      ? { text: '', sticker: outgoing.stickerId, kind: '' }
      : outgoing.type === 'file'
        ? { text: outgoing.file.name, sticker: '', kind: guessKind ?? '' }
        : { text: outgoing.text, sticker: '', kind: '' }
  const label = outgoing.type === 'sticker' ? '这个表情' : outgoing.type === 'file' ? '这个文件' : '你刚才那句'
  /*
   * 对账要「剥标记后的正文」和「标记」两段都对上（QQ聊天 2026-12-12 修掉 `正文 or 标记` 之后
   * 两者总是并存：纯表情 `[[sticker:s1]]`、一句话＋图 `看这个[[image]]`）。
   * 纯文件这条我发的时候没带文字，所以正文期望值是空串——写别的就说明不是我这条，宁可说没核实。
   */
  const expect: Expect =
    outgoing.type === 'sticker'
      ? { text: null, sticker: outgoing.stickerId, kind: null }
      : outgoing.type === 'file'
        ? { text: '', sticker: null, kind: guessKind }
        : { text: outgoing.text, sticker: null, kind: null }
  const base = { seen: [...seen], session: sessionBefore, rejected: false, outgoing, expect, line, label }
  sending.value = true
  notice.value = null
  pending.value = { ...base, state: 'sending' }
  try {
    const receipt = await outgoingRequest(outgoing)
    // 文件类型以服务端按魔数判的为准：它说是什么，就对账比什么。
    const serverKind = String(receipt.attachment?.kind ?? '')
    const finalExpect: Expect =
      outgoing.type === 'file' && (serverKind === 'image' || serverKind === 'video' || serverKind === 'file')
        ? { ...expect, kind: serverKind as MediaKind }
        : expect
    const landedState = await probeLanded(finalExpect, seen)
    /*
     * 回包成功却在历史里没匹配到：**不许说「没送到」**。服务端是先落库再问模型的，
     * 没匹配到可能是读的瞬间还没写全、或这段太长被截到了 200 条之外——只能说「没核实到」，
     * 交给下次刷新继续对账（Chief 2026-12-12）。
     */
    if (landedState === 'landed') pending.value = null
    else pending.value = { ...base, expect: finalExpect, state: 'unknown' }
    const rows = messages.value
    const delta = rows.length - before
    const sessionAfter = String(thread.data.value?.session_id ?? receipt.session_id ?? '')
    const sessionMatch = !sessionBefore || sessionAfter === sessionBefore
    const last = rows[rows.length - 1]
    const reply = String(receipt.reply ?? '').trim()
    /*
     * 比「她说的话」时两边口径必须一致：回包的 `reply` 是**剥掉标记的纯文本**，而落库那条
     * content 是「正文＋标记」。用原始字符串严格相等永远为假，于是每次她回表情都被判成
     * 「记录里有一处对不上」——正常成功路径上弹一句假警告（质量与发布 2026-12-12 在真 Provider
     * 根上抓到，两轮都这样）。所以这里复用画图那一套剥法（`parseLine`），不另写一份替换。
     *
     * 她这一轮如果回了表情，回包里的 `reply_attachment.sticker_id` 是服务端从库里验过的，
     * 就再核一次那条记录上的标记是不是同一个：对不上才算真对不上。
     */
    const lastParsed = parseLine(last?.content ?? '')
    const assistantMatch = reply ? last?.role === 'assistant' && lastParsed.text === reply : true
    const herSticker = String(receipt.reply_attachment?.sticker_id ?? '')
    const stickerMatch = !herSticker || lastParsed.sticker === herSticker
    const ok = Boolean(receipt.turn_id) && sessionMatch && landedState === 'landed' && assistantMatch && stickerMatch
    lastReceipt.value = {
      turnId: String(receipt.turn_id ?? ''),
      sessionMatch,
      delta,
      silent: Boolean(receipt.silent),
      silentReason: String(receipt.silent_reason ?? ''),
      // 服务端校验过的 id 才在这里；正文里的标记可能是她自己写出来的字，不作证据。
      replySticker: String(receipt.reply_attachment?.sticker_id ?? ''),
      ok,
    }
    if (!reply) {
      /*
       * 没回复：原因照后端给的码说（认不出就不说原因），"这条在不在"照重拉的数据说。
       * 页面**不许替她挑一种解释**——上游 503 时回包也是 200 + `silent=true`。
       *
       * 链接没读到这件事必须单独挂上去：她沉默的时候，用户唯一能看到的就是这一句
       * （QA-S10-LINK-01，质量与发布 2026-12-12 实测页面关于链接一无所知）。
       */
      const silent = silentNotice(silentReason(receipt.silent_reason), landedState)
      const linkNote = linkNoticeText(receipt.attachment)
      notice.value = {
        ...silent,
        text: linkNote ? `${silent.text} ${linkNote}` : silent.text,
        detail: '',
      }
    } else if (!ok) {
      const linkNote = linkNoticeText(receipt.attachment)
      const baseText =
        landedState === 'landed'
          ? '回复拿到了，但记录里有一处对不上。点右上角「刷新」再看一次。'
          : '回复拿到了，但记录里没看到你刚发的那条（或这次读不到）。点右上角「刷新」再看一次，先别重发。'
      notice.value = {
        tone: 'warning',
        text: linkNote ? `${baseText} ${linkNote}` : baseText,
        detail: '',
      }
    } else {
      // 她回话了：这一条附件的识别结果、以及链接读没读到，都照后端给的说明讲清楚。
      const note = attachmentNote(receipt.attachment?.reason)
      const linkNote = linkNoticeText(receipt.attachment)
      if (note || linkNote) {
        const text = [note ? `${note}。` : '', '这条已经记在这段对话里了。', linkNote]
          .filter(Boolean)
          .join(' ')
        notice.value = { tone: 'info', text, detail: '' }
      }
    }
  } catch (error) {
    /*
     * 出错也要重拉并核对：后端把用户那条的提交放在调模型之前，「报错」不等于「没发出去」。
     * 不核对的话用户会重发，库里就多一条重复。
     *
     * 但**核对不到**也不能倒推成「没送到」：只有服务端在写库之前拒过这一条（那几个 `chat.*` 码）
     * 才给重发，其余（通用 422、5xx、超时、断网）都只能说「暂时无法确认」（Chief 2026-12-12）。
     */
    const rejected = preWriteRejection(error)
    const landedState = await probeLanded(expect, seen)
    if (landedState === 'landed') pending.value = null
    else {
      pending.value = {
        ...base,
        rejected: Boolean(rejected),
        state: rejected && landedState === 'absent' ? 'failed' : 'unknown',
      }
    }
    const root = errorMessage(error).replace(/[。！？!?]+$/u, '')
    notice.value = {
      tone: 'error',
      text:
        landedState === 'landed'
          ? `${root}。${label}已经记进这段记录了，先看一眼再决定要不要重发，别重复问一遍。`
          : rejected === 'empty'
            ? `${root}。记录里还没看到${label}，可以再发一次。`
            : rejected === 'config'
              ? `${root}。${label}没进记录；先照上面的提示处理好，再发一次。`
              : rejected === 'file'
                ? `${root}。${label}没发出去，换一个再试。`
                : `${root}。这次没能确认${label}有没有记下来，先点「刷新」看一眼——先别重发，免得变成两条一样的。`,
      detail: '',
    }
  } finally {
    sending.value = false
  }
}

/**
 * 刷新 = 重拉读数 + **把还挂着的气泡重新对账**。
 *
 * 以前这里只重拉列表，气泡和「重发」按钮留在页面上不跟真记录对账（审计 2026-12-12）。
 * 现在重拉完立刻对一次：真记录到了就撤气泡，确实没有才说「没送到」。
 */
async function refresh(): Promise<void> {
  void runtime.load()
  await thread.load()
  reconcilePending()
}

/* --------------------------------------------------- 会话设置（只清本机这段） */

const confirmOpen = ref(false)
const clearing = ref(false)

/**
 * 清空本机这段记录：`POST /chat/first-party/clear`，只发一个确认，**不带任何会话标识**。
 *
 * 会话由服务端按当前主人自己算（`app/conversation/first_party.py:199-221`：调用方指定不了
 * 清哪一段，所以「能清哪一段」不靠前端克制），并且只认主人。回包只给条数，不给正文。
 *
 * 它到底删什么（对话修复 2026-11-26 核过 `app/ai/context.py:58-64`）：一句
 * `DELETE FROM conversations WHERE session_id = ?`，精确匹配——只删这一段会话的全部行。
 * 不会碰 QQ 服务器上的原消息，也不会碰记忆、关系、约定、生活记录。所以文案照实写，
 * 不许写「不会删除任何消息」（本机这段正是它要删的）。
 */
async function clearLocal(): Promise<void> {
  if (clearing.value) return
  clearing.value = true
  try {
    const receipt = await api.post<FirstPartyClearReceipt>('/chat/first-party/clear', { confirm: 'clear' })
    confirmOpen.value = false
    toast(receipt.cleared ? `本机这段已清空（${receipt.removed} 条）` : '这次没有清掉任何记录')
    await thread.load()
  } catch (error) {
    reportWriteFailure(error, '这段记录没有清空，可以再试一次；一直不行就到「后台日志」看原因。', 'chat')
  } finally {
    clearing.value = false
  }
}

function chatStamp(stamp: number | null) {
  if (!stamp) return ''
  const date = new Date(stamp * 1000)
  const time = date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
  return date.toDateString() === new Date().toDateString() ? time : dateTime(stamp)
}

function roleLabel(role: string): string {
  return role === 'assistant' ? '她' : '我'
}

watch(() => [lines.value[lines.value.length - 1]?.id, pending.value?.state, threadReady.value, notice.value], () => {
  if (followLatest.value || pending.value?.state === 'sending') jumpToLatest()
}, { flush: 'post' })

onMounted(refresh)
onRefresh(refresh)
</script>

<template>
  <div class="page fp-page">
    <header class="fp-header">
      <BotAvatar class="fp-brand-avatar" />
      <div class="fp-heading"><h1>罐头</h1><p>本机聊天</p></div>
      <div class="fp-header-actions">
        <button type="button" class="btn btn-ghost btn-sm" data-test="refresh" @click="refresh">刷新</button>
        <button type="button" class="btn btn-ghost fp-icon-btn" data-test="fp-settings-toggle"
          aria-label="会话设置" title="会话设置" :aria-expanded="settingsOpen"
          @click="settingsOpen = !settingsOpen"><Icon name="gear" /></button>
      </div>
    </header>
    <div v-if="settingsOpen" class="fp-session-settings" data-test="fp-session-settings">
      <p>聊天回复可能产生模型费用。</p>
      <button v-if="threadReady" type="button" class="btn btn-secondary btn-sm" data-test="fp-clear-open"
        @click="confirmOpen = true">清空本机记录</button>
    </div>
    <section class="fp-room" aria-label="本机会话">
      <div ref="timeline" class="fp-timeline" tabindex="0" aria-label="聊天记录" @scroll.passive="trackScroll">

    <div v-if="unverified" class="banner banner-warning" data-test="fp-unverified">
      当前没有完成身份校验。请检查「生活」里的沙盒状态和人物档案，然后重启。
    </div>

      <!-- 后端认下了这段对话：正常显示消息。 -->
      <template v-if="threadReady">
        <!--
          气泡不放在这个默认插槽里：插槽只在「不加载、不报错、不为空」时渲染，
          空会话发第一句会被空态挡住、刷新加载时又会被骨架顶掉（审计 2026-12-12）。
          所以空态与加载态都要把气泡算进去，气泡本体放到外层单独一块。
        -->
        <StateBlock
          :loading="thread.loading.value && !messages.length && !pending"
          :error="null"
          :status="null"
          :empty="!messages.length && !pending"
          empty-title="还没聊过"
          empty-text="说一句试试。"
          :rows="4"
          @retry="thread.load()"
        >
          <div class="fp-messages" data-test="fp-messages">
            <!--
              每条按 content 里的标记画：表情画图、图片/视频/文件画一个类型标记，正文剥掉标记
              再显示（标记是内部写法，不能给用户看到）。
            -->
            <div
              v-for="line in lines"
              :key="line.id"
              class="fp-message"
              :class="line.role === 'assistant' ? 'from-her' : 'from-me'"
              data-test="fp-line"
              :data-media="line.sticker ? `sticker:${line.sticker}` : line.kind"
            >
              <div class="fp-meta caption">{{ roleLabel(line.role) }} · <span :title="dateTime(line.created_at)">{{ chatStamp(line.created_at) }}</span></div>
              <!--
                标记是存储层的写法，任何时候都不进用户视线（质量与发布 2026-12-12 QA-S4-03：
                图取不到时原来把 `[[sticker:<id>]]` 原样当正文显示，用户看到的是一串乱码）。
                取不到图就只留正文 + 一句人话占位；这也不算替她认「她发了表情」——图没出来。
              -->
              <div v-if="line.sticker || line.kind" class="fp-bubble fp-bubble-media">
                <img
                  v-if="line.sticker && !brokenStickers[line.sticker]"
                  class="fp-sticker-img"
                  :src="stickerSrc(line.sticker)"
                  alt="表情"
                  @error="brokenStickers[line.sticker] = true"
                />
                <span v-else-if="line.sticker" class="fp-media-chip">表情显示不出来</span>
                <span v-if="line.kind" class="fp-media-chip">{{ kindLabel(line.kind) }}</span>
                <div v-if="line.text" class="fp-media-text">{{ line.text }}</div>
              </div>
              <div v-else class="fp-bubble">{{ line.text }}</div>
            </div>
          </div>
        </StateBlock>

        <!--
          乐观上屏：点完「发送」，我那句立刻出现，标「发送中」；成功就换成真记录，
          失败（确认没入库）才标「这条没送到」并给重发。它**不是**后端记录，
          也不参与「是否已存」的判断（那个只看重拉回来的服务端数据）。
          刷新后它仍然在，并在刷新完成时重新对账（`reconcilePending`）：对上就撤掉。
        -->
        <div
          v-if="pending"
          class="fp-messages fp-pending"
          :data-state="pending.state"
          data-test="fp-pending"
          role="status"
        >
          <div class="fp-message from-me">
            <div class="fp-meta caption">
              我 · {{ pending.state === 'sending' ? '发送中' : pending.state === 'failed' ? '这条没送到' : '不确定送没送到' }}
            </div>
            <div v-if="pending.line.sticker || pending.line.kind" class="fp-bubble fp-bubble-media">
              <img
                v-if="pending.line.sticker && !brokenStickers[pending.line.sticker]"
                class="fp-sticker-img"
                :src="stickerSrc(pending.line.sticker)"
                alt="表情"
                @error="brokenStickers[pending.line.sticker] = true"
              />
              <span v-else-if="pending.line.sticker" class="fp-media-chip">表情</span>
              <span v-if="pending.line.kind" class="fp-media-chip">{{ kindLabel(pending.line.kind) }}</span>
              <div v-if="pending.line.text" class="fp-media-text">{{ pending.line.text }}</div>
            </div>
            <div v-else class="fp-bubble">{{ pending.line.text }}</div>
            <div v-if="pending.state === 'failed'" class="row" style="gap: var(--ct-space-2)">
              <button class="btn btn-secondary btn-sm" data-test="fp-resend" @click="resend">重发</button>
            </div>
            <div v-else-if="pending.state === 'unknown'" class="row" style="gap: var(--ct-space-2)">
              <button class="btn btn-secondary btn-sm" data-test="fp-pending-refresh" @click="refresh">刷新</button>
            </div>
          </div>
        </div>
      </template>

      <!-- 读不出来：说后端给的那句实话（没填主人 / 多位主人 / 沙盒没起来 / 对不上档案）。 -->
      <div v-else-if="threadBlocked" class="banner banner-warning" data-test="fp-blocked">
        {{ threadBlocked }}
        <span class="caption" style="display: block; margin-top: var(--ct-space-2)">
          主人是谁在「设置」的「主人是谁」里改；沙盒在「生活」里看。
        </span>
      </div>

      <StateBlock v-else-if="thread.loading.value" :loading="true" :rows="4" />

      <!-- 兜底：既没认下、也没有可读的拒绝原因时，只说「读不到」，不编一个原因。 -->
      <div v-else class="banner banner-warning" data-test="fp-unreadable">
        这次读不到这段对话，点右上角「刷新」再试一次；一直不行就到「后台日志」看原因。
      </div>

        <div
          v-if="notice"
          class="banner"
          :class="notice.tone === 'error' ? 'banner-danger' : notice.tone === 'warning' ? 'banner-warning' : 'banner-info'"
          data-test="fp-notice"
          role="status"
        >
          <span>{{ notice.text }}</span>
        </div>
      <div v-if="sending && threadReady" class="fp-thinking" role="status">等待罐头回复…</div>
      </div>
      <div v-if="!followLatest" class="fp-latest">
        <button type="button" class="btn btn-secondary btn-sm" @click="jumpToLatest">回到最新</button>
      </div>
      <form class="fp-composer" data-test="fp-composer" @submit.prevent="send">
        <div class="fp-input-box">
          <div class="fp-resize" role="separator" aria-orientation="horizontal" aria-label="调整输入框高度"
            aria-controls="fp-chat-input" :aria-valuemin="minInputHeight" :aria-valuemax="maxInputHeight"
            :aria-valuenow="inputHeight" tabindex="0" data-test="fp-resize"
            @pointerdown="beginResize" @pointermove="moveResize" @pointerup="endResize"
            @pointercancel="endResize" @lostpointercapture="endResize" @keydown="onResizeKey">
            <span aria-hidden="true"></span>
          </div>
          <div class="row fp-tools">
            <button type="button" class="btn btn-ghost fp-icon-btn" data-test="fp-sticker-open"
              :aria-label="stickerPanel ? '收起表情包' : '表情包'" :title="stickerPanel ? '收起表情包' : '表情包'"
              :aria-expanded="stickerPanel" :disabled="!canSend" @click="toggleStickers">
              <Icon name="smile" />
            </button>
            <button type="button" class="btn btn-ghost fp-icon-btn" data-test="fp-file-open"
              aria-label="添加文件" title="添加文件" :disabled="!canSend" @click="pickFile">
              <Icon name="plus" />
            </button>
            <input ref="fileInput" type="file" hidden data-test="fp-file-input" @change="onFilePicked" />
          </div>
          <textarea id="fp-chat-input" ref="inputBox" v-model="draft" class="input fp-input" data-test="fp-input"
            :style="{ height: inputHeight + 'px' }" rows="2" aria-label="发消息给罐头"
            placeholder="跟罐头说点什么…" :disabled="!canSend" @keydown="onComposerKey" />
          <div class="row fp-send-row">
            <button class="btn btn-primary btn-sm" data-test="fp-send" type="submit" :disabled="!canSend || !draft.trim()">
              {{ sending ? '正在发…' : '发送' }}
            </button>
          </div>
        </div>

        <!--
          表情库：真读 `/api/v1/stickers`，图片用后端给的 `preview_url`。
          库里没有就直说「还没有表情包」，不画假图；`valid=false` 的没图可画，给占位也不画破图。
        -->
        <div v-if="stickerPanel" class="fp-sticker-panel" data-test="fp-sticker-panel">
          <StateBlock
            :loading="stickers.loading.value"
            :error="stickers.error.value"
            :code="stickers.code.value"
            :status="stickers.status.value"
            :empty="!stickerRows.length"
            empty-title="还没有表情包"
            empty-text="去「表情包」页加几张，这里就能挑了。"
            :rows="2"
            @retry="stickers.load()"
          >
            <div class="fp-sticker-grid">
              <button
                v-for="row in stickerRows"
                :key="String(row.sticker_id)"
                type="button"
                class="fp-sticker-cell"
                :title="row.file_name || '表情'"
                :disabled="!canSend"
                @click="sendSticker(String(row.sticker_id))"
              >
                <img
                  v-if="row.valid && row.preview_url && !brokenStickers[String(row.sticker_id)]"
                  :src="row.preview_url"
                  :alt="row.file_name || '表情'"
                  loading="lazy"
                  @error="brokenStickers[String(row.sticker_id)] = true"
                />
                <span v-else class="caption">这张用不了</span>
              </button>
            </div>
          </StateBlock>
        </div>

        <!--
          机器核对用的一条空节点：`data-*` 给能读属性的通道，`aria-label` 给只读可访问名
          的通道（质量与发布 2026-12-12：AX 树读不到 data 属性值）。aria-label 里只写人话，
          不带内部 id——id 的正确性由服务端判。
        -->
        <div
          v-if="lastReceipt"
          data-test="fp-receipt"
          role="note"
          :aria-label="lastReceipt.replySticker ? '她回了一个表情' : ''"
          :data-turn-id="lastReceipt.turnId"
          :data-session-match="lastReceipt.sessionMatch ? 'true' : 'false'"
          :data-count-delta="lastReceipt.delta"
          :data-silent="lastReceipt.silent ? 'true' : 'false'"
          :data-silent-reason="lastReceipt.silentReason"
          :data-reply-sticker="lastReceipt.replySticker"
          :data-verified="lastReceipt.ok ? 'true' : 'false'"
        />

      </form>

    </section>

    <ConfirmDialog
      :open="confirmOpen"
      title="清空本机这段记录？"
      detail="清空只会删掉本机这段对话的记录，QQ 服务器上的原消息不动；她学到的记忆、关系和生活记录都不受影响。删掉就恢复不了。"
      confirm-label="清空记录"
      :busy="clearing"
      @confirm="clearLocal"
      @cancel="confirmOpen = false"
    />
  </div>
</template>

<style scoped>
.page.fp-page {
  height: 100dvh;
  min-height: 0;
  max-width: min(100%, 1120px);
  box-sizing: border-box;
  gap: var(--ct-space-2);
  padding-block: var(--ct-space-3);
}
.fp-header {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--ct-space-3);
  padding: var(--ct-space-1) var(--ct-space-2);
}
.fp-brand-avatar { --bot-avatar-size: 42px; }
.fp-heading { flex: 1; min-width: 74px; }
.fp-heading h1 { margin: 0; font-size: var(--ct-text-title-l); line-height: 1.15; }
.fp-heading p { margin: 2px 0 0; color: var(--ct-ink-muted); font-size: var(--ct-text-body-s); }
.fp-header-actions { display: flex; gap: var(--ct-space-1); }
.fp-room {
  position: relative;
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  background: var(--ct-surface);
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius-xl);
  overflow: hidden;
}
.fp-timeline {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  padding: var(--ct-space-5) clamp(12px, 4vw, 42px);
}
.fp-latest { align-self: center; padding-block: var(--ct-space-1); }
.fp-thinking { padding: var(--ct-space-3) 0; color: var(--ct-ink-muted); font-size: var(--ct-text-body-s); }
.fp-timeline .banner { margin-block: var(--ct-space-2); }
.fp-messages {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-3);
  padding: var(--ct-space-2) 0;
}

.fp-message {
  display: flex;
  flex-direction: column;
  gap: 2px;
  max-width: 76%;
}

.fp-message.from-me {
  align-self: flex-end;
  align-items: flex-end;
}

.fp-message.from-her {
  align-self: flex-start;
  align-items: flex-start;
}

.fp-meta {
  color: var(--ct-ink-faint);
}

.fp-bubble {
  padding: var(--ct-space-2) var(--ct-space-3);
  border-radius: var(--ct-radius-md);
  background: var(--ct-bg-soft);
  color: var(--ct-ink);
  font-size: var(--ct-text-body);
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
}

.fp-message.from-me .fp-bubble {
  background: var(--ct-honey-soft);
}

.fp-composer {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
  flex-shrink: 0;
  padding: var(--ct-space-3) clamp(12px, 4vw, 42px);
  background: var(--ct-surface-raised);
  border-top: 1px solid var(--ct-border);
}

.fp-input-box {
  background: var(--ct-bg);
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius-md);
}
.fp-input-box:focus-within { border-color: var(--ct-border-strong); }
.fp-resize {
  height: 12px;
  display: grid;
  place-items: center;
  cursor: ns-resize;
  touch-action: none;
  user-select: none;
  border-radius: var(--ct-radius-md) var(--ct-radius-md) 0 0;
}
.fp-resize span {
  width: 32px;
  height: 3px;
  border-radius: var(--ct-radius-pill);
  background: var(--ct-border-strong);
}
.fp-resize:hover span,
.fp-resize:focus-visible span { background: var(--ct-honey-strong); }
.fp-icon-btn { padding: 0; width: 34px; height: 34px; display: inline-grid; place-items: center; }
.fp-icon-btn[aria-expanded='true'] { background: var(--ct-honey-soft); }
.fp-input.input {
  display: block;
  width: 100%;
  min-height: 56px;
  max-height: min(38vh, 240px);
  box-sizing: border-box;
  resize: none;
  border: 0;
  background: transparent;
  box-shadow: none;
  padding: var(--ct-space-1) var(--ct-space-3);
  font-family: inherit;
}
.fp-send-row { justify-content: flex-end; padding: var(--ct-space-1) var(--ct-space-2) var(--ct-space-2); }

.fp-pending .fp-bubble {
  opacity: 0.72;
}

.fp-pending[data-state='failed'] .fp-bubble {
  border: 1px dashed var(--ct-danger);
  background: var(--ct-danger-soft);
}

.fp-pending[data-state='unknown'] .fp-bubble {
  border: 1px dashed var(--ct-warning);
}

.fp-session-settings {
  display: flex;
  align-items: center;
  gap: var(--ct-space-2);
  justify-content: space-between;
  flex-wrap: wrap;
  padding: var(--ct-space-2) var(--ct-space-3);
  background: var(--ct-bg-soft);
  border-radius: var(--ct-radius-md);
}

.fp-session-settings p { margin: 0; color: var(--ct-ink-muted); }
.fp-message.from-her .fp-bubble { border-bottom-left-radius: var(--ct-radius-xs); }
.fp-message.from-me .fp-bubble { border-bottom-right-radius: var(--ct-radius-xs); }

/* 表情、图片与文件 */

.fp-tools {
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ct-space-1);
  padding-inline: var(--ct-space-2);
}

.fp-bubble-media {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
  align-items: flex-start;
}

.fp-sticker-img {
  max-width: 160px;
  max-height: 160px;
  border-radius: var(--ct-radius-sm);
  object-fit: contain;
}

.fp-media-chip {
  display: inline-block;
  padding: 2px var(--ct-space-2);
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius-pill);
  background: var(--ct-surface);
  color: var(--ct-ink-muted);
  font-size: var(--ct-text-caption);
}

.fp-media-text {
  font-size: var(--ct-text-body-s);
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
}

.fp-sticker-panel {
  padding: var(--ct-space-3);
  max-height: min(26vh, 220px);
  overflow: auto;
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius-md);
  background: var(--ct-bg-soft);
}

.fp-sticker-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(64px, 1fr));
  gap: var(--ct-space-2);
}

.fp-sticker-cell {
  height: 72px;
  padding: var(--ct-space-1);
  display: flex;
  align-items: center;
  justify-content: center;
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius-sm);
  background: var(--ct-surface);
  cursor: pointer;
}

.fp-sticker-cell:hover:not(:disabled) {
  border-color: var(--ct-honey-strong);
}

.fp-sticker-cell:disabled {
  cursor: not-allowed;
  opacity: 0.6;
}

.fp-sticker-cell img {
  max-width: 100%;
  max-height: 100%;
  object-fit: contain;
}

.fp-input-box {
  transition: border-color var(--ct-dur-fast) var(--ct-ease), box-shadow var(--ct-dur) var(--ct-ease);
}
.fp-input-box:focus-within {
  border-color: var(--ct-honey);
  box-shadow: 0 0 0 3px var(--ct-honey-soft);
}
.fp-room { box-shadow: var(--ct-shadow-1); }
.fp-resize span {
  transition: background-color var(--ct-dur-fast) var(--ct-ease), transform var(--ct-dur-fast) var(--ct-ease);
}
.fp-composer { max-height: 76%; overflow-y: auto; overscroll-behavior: contain; }
.fp-input-box, .fp-sticker-panel { flex-shrink: 0; }
.fp-session-settings, .fp-bubble { overflow-wrap: anywhere; }
@media (prefers-reduced-motion: no-preference) {
  .fp-resize:hover span, .fp-resize:focus-visible span { transform: scaleX(1.4); }
  .fp-session-settings, .fp-sticker-panel { animation: tray-arrive var(--ct-dur) var(--ct-ease-out); }
  @keyframes tray-arrive {
    from { opacity: .4; transform: translateY(4px); }
    to { opacity: 1; transform: translateY(0); }
  }
}

</style>


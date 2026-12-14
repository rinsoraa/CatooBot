<script setup lang="ts">
/**
 * 向导入口的四种状态：
 *   setup     —— 正常四步（initialized=false）；
 *   entering  —— 第 4 步点「完成」后：壳正在 `setup_complete → 起 Core → 开主窗口`，本窗停在这一屏等它切走；
 *   readonly  —— 本实例要用的 Web 端口被别的实例占着且已初始化：说明「本实例不启动自己的 Bot」，给退出/重试；
 *   done      —— 已经初始化过（壳误加载本页时的兜底），给「打开主界面」。
 *
 * 状态来源（都不需要 Core）：壳注入的 `window.__CATOO_WIZARD__` 或 URL 的 `?mode=`。
 * 拿不到就按 setup 走——setup_status 会告诉我们真实情况。
 *
 * 「完成」后**不再让用户点第二次**（W-3，维护者真机反馈）：进 entering 态、按钮全部收起，
 * 由壳开主窗口；只有等太久（>25s）才露出兜底按钮，且兜底也先扒一次晚注入的地址。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import WelcomeView from '../views/WelcomeView.vue'
import { loadSetup, quitApp, setup } from '../setup'
import { fetchServiceStatus, sendServiceCommand } from '../serviceControl'
import { theme, toggleTheme, themeLabel } from '../composables/theme'

interface WizardHint {
  mode?: 'setup' | 'readonly' | 'done'
  reason?: string
  coreUrl?: string
  /** 本实例要用的 Web 端口（壳从有效配置读；旧壳不给就没有） */
  webPort?: number | string
}

const host = window as unknown as { __CATOO_WIZARD__?: WizardHint }
const hint: WizardHint = host.__CATOO_WIZARD__ ?? {}
const queryMode = new URLSearchParams(window.location.search).get('mode')

function pickMode(value: string | undefined): 'setup' | 'readonly' | 'done' | null {
  return value === 'readonly' || value === 'done' || value === 'setup' ? value : null
}

const mode = ref<'setup' | 'readonly' | 'done'>(
  pickMode(hint.mode) ?? pickMode(queryMode ?? undefined) ?? 'setup',
)
const reason = ref(hint.reason ?? '')
const coreUrl = ref(hint.coreUrl ?? '')
/** 端口只从壳来；壳没给就不在文案里写数字（写死 8080 会在用户改端口后变成假话）。 */
const webPort = ref<string>(portOf(hint.webPort))
const booting = ref(true)

function portOf(value: unknown): string {
  const n = Number(value)
  return Number.isInteger(n) && n > 0 && n < 65536 ? String(n) : ''
}

/** 只读态的默认说明：端口能拿到就报端口，拿不到就说「已有实例」，绝不写死 8080。 */
const readonlyReason = computed(() => {
  if (reason.value) return reason.value
  const port = webPort.value
  return port
    ? `已经有另一份 CatooBot 占着 ${port} 端口，这里只读展示，不会再启一个。`
    : '已经有另一份 CatooBot 在跑，这里只读展示，不会再启一个。'
})
/** 第 4 步点完「完成」：壳正在起 Core / 开主窗口，这一屏只负责等，不放按钮。 */
const entering = ref(false)
/** 等太久（壳没开窗 / Core 没起来）：露出兜底按钮，并说明为什么还停在这。 */
const enterStalled = ref(false)
/** 兜底点「打开主界面」但壳始终没给地址：原地说明，别假装切走了。 */
const enterNoUrl = ref(false)
let enterPoll = 0
let enterWait = 0
/** 只读态点「打开主界面」但壳没给地址：原地说明，别切到一张「已经初始化过了」的死角卡片。 */
const noUrlNote = ref(false)

/**
 * 「已初始化」兜底页的「启动 Bot」（P2 退化修复）。
 *
 * 场景：初始化完成、但用户关掉了「打开软件时自动启动 Bot」。壳把本页拿出来时 Core 没起，
 * 而「打开主界面」需要 coreUrl —— 壳没给就没有可跳的地址，那个按钮点下去是空操作。
 * 所以给这条命一条真出路：直接发 `bot_start`，等壳把 Bot 拉起来；期间一旦壳补上地址就切走。
 */
const startingBot = ref(false)
const botStarted = ref(false)
const botPort = ref<number | null>(null)
const botProblem = ref('')

async function startBotFromWizard(): Promise<void> {
  if (startingBot.value) return
  startingBot.value = true
  botProblem.value = ''
  try {
    const reply = await sendServiceCommand('bot_start')
    if (!reply.accepted) {
      botProblem.value = `桌面软件没受理这次启动：${reply.message || reply.code || '没给原因'}`
      return
    }
    await waitForBot()
  } catch (cause) {
    botProblem.value = cause instanceof Error ? cause.message : '桌面软件没有提供启动 Bot 的功能'
  } finally {
    startingBot.value = false
  }
}

/** 等壳把 Bot 拉起来；同时一直盯晚注入的主界面地址，一出现就直接切过去。 */
async function waitForBot(): Promise<void> {
  const deadline = Date.now() + 90000
  while (Date.now() < deadline) {
    const url = lateCoreUrl()
    if (url) {
      window.location.replace(url)
      return
    }
    try {
      const status = await fetchServiceStatus()
      const bot = status.bot
      if (bot.state === 'running') {
        botStarted.value = true
        botPort.value = bot.port ?? null
        return
      }
      if (bot.state === 'failed') {
        botProblem.value = bot.last_error?.message
          ? `Bot 启动失败：${bot.last_error.message}`
          : 'Bot 启动失败，软件没给原因（到「后台日志」看看）'
        return
      }
    } catch {
      // 状态这一刻读不到（Core 正在起）不算失败，继续等
    }
    await new Promise((resolve) => window.setTimeout(resolve, 2000))
  }
  if (!botStarted.value) {
    botProblem.value = '等了 90 秒还没看到 Bot 起来；可以关掉这个窗口重新打开软件，或者到「后台日志」看看。'
  }
}

/** 壳可能在本页脚本之后才 `eval` 注入地址（晚注入）：每次要地址都重读一次。 */
function lateCoreUrl(): string {
  const late = host.__CATOO_WIZARD__
  if (late?.coreUrl) coreUrl.value = late.coreUrl
  return coreUrl.value
}

const title = computed(() =>
  mode.value === 'readonly' ? '已经有一个 CatooBot 在跑' : '已经初始化过了',
)

onMounted(async () => {
  // 壳若在页面脚本之后才注入（WebviewWindow::eval），这里再读一次，别把只读态错当成向导。
  const late = host.__CATOO_WIZARD__
  if (late && late !== hint) {
    const lateMode = pickMode(late.mode)
    if (lateMode) mode.value = lateMode
    if (late.reason) reason.value = late.reason
    if (late.coreUrl) coreUrl.value = late.coreUrl
    const latePort = portOf(late.webPort)
    if (latePort) webPort.value = latePort
  }

  if (mode.value !== 'setup') {
    booting.value = false
    return
  }
  await loadSetup()
  booting.value = false
  if (setup.initialized) mode.value = 'done'
})

function openMain(): void {
  const url = lateCoreUrl()
  if (url) {
    window.location.replace(url)
    return
  }
  // 壳没给地址：不猜端口。只读态原地说明（那边才是主界面），其余状态才回到「已就绪」卡片。
  if (mode.value === 'readonly') {
    noUrlNote.value = true
    return
  }
  mode.value = 'done'
}

function stopEnterTimers(): void {
  if (enterPoll) window.clearInterval(enterPoll)
  if (enterWait) window.clearTimeout(enterWait)
  enterPoll = 0
  enterWait = 0
}

/**
 * 第 4 步完成：一屏「正在进入」，把主动权交给壳。
 *   有地址 → 立刻切；没地址 → 每 0.5s 扒一次晚注入的地址，25s 后露兜底按钮。
 * 壳正常时会先把本窗关掉/销毁，这一屏用户最多闪一眼。
 */
function onWizardDone(): void {
  entering.value = true
  enterStalled.value = false
  enterNoUrl.value = false
  const url = lateCoreUrl()
  if (url) {
    window.location.replace(url)
    return
  }
  stopEnterTimers()
  enterPoll = window.setInterval(() => {
    const late = lateCoreUrl()
    if (!late) return
    stopEnterTimers()
    window.location.replace(late)
  }, 500)
  enterWait = window.setTimeout(() => {
    enterStalled.value = true
  }, 25000)
}

/** entering 态的兜底按钮：再扒一次地址，还是没有就原地说明（不切死角卡片）。 */
function manualEnter(): void {
  const url = lateCoreUrl()
  if (url) {
    window.location.replace(url)
    return
  }
  enterNoUrl.value = true
}

onUnmounted(stopEnterTimers)

async function closeApp(): Promise<void> {
  // 真窗口实测：window.close() 只收掉 WebView，留一个空白窗口、进程不退。
  // 优先让壳优雅退出（quit_app）；壳没这条命令就退回 window.close（至少不比以前差）。
  try {
    await quitApp()
  } catch {
    window.close()
  }
}

function retry(): void {
  window.location.reload()
}
</script>

<template>
  <div class="wizard-root">
    <div v-if="booting" class="boot-card">
      <p class="body-s">正在读初始化状态…</p>
    </div>

    <WelcomeView v-else-if="mode === 'setup' && !entering" @done="onWizardDone" />

    <div v-else-if="entering" class="state-card entering" data-test="wizard-entering">
      <h1 class="title-l">正在进入主界面</h1>
      <p class="caption">
        配置已经写进安装目录，正在启动 Bot。起来后这个窗口会自己切过去，不用再点任何按钮。
      </p>
      <p v-if="!enterStalled" class="caption faint">第一次启动要等几秒。</p>
      <template v-else>
        <p class="caption note">
          等了一会儿还没切过去。可能是服务起得慢，也可能没能自己开主窗口——可以点下面的按钮手动进，或者关掉这个窗口后重新打开软件。
        </p>
        <p v-if="enterNoUrl" class="caption note" data-test="wizard-enter-no-url">
          桌面软件没有把主界面地址传进来，所以这边打不开。配置已经保存好了，重开软件就是主界面。
        </p>
        <div class="row">
          <button class="btn btn-primary" data-test="wizard-enter-manual" @click="manualEnter">打开主界面</button>
          <button class="btn btn-ghost" @click="closeApp">退出</button>
        </div>
      </template>
    </div>

    <div v-else-if="mode === 'readonly'" class="state-card">
      <h1 class="title-l">{{ title }}</h1>
      <p class="caption">
        {{ readonlyReason }}
      </p>
      <ul class="caption list">
        <li>这边不会抢端口，也不会停掉那边的 Bot。</li>
        <li>要看实时数据，请打开正在跑的那一份。</li>
      </ul>
      <p v-if="noUrlNote" class="caption note">
        这个窗口拿不到那边的地址（桌面软件没把地址传进来），所以主界面开不了。正在跑的那一份本身就是主界面；这边点「退出」就行。
      </p>
      <div class="row">
        <button class="btn btn-primary" @click="openMain">打开主界面</button>
        <button class="btn btn-secondary" @click="closeApp">退出</button>
        <button class="btn btn-ghost" title="重新读一次状态" @click="retry">重试</button>
      </div>
    </div>

    <div v-else class="state-card">
      <h1 class="title-l">{{ title }}</h1>
      <p class="caption">初始化已经完成，不需要再走一遍向导。</p>
      <p v-if="botStarted" class="caption note" data-test="wizard-bot-started">
        Bot 已经起来了{{ botPort ? `（端口 ${botPort}）` : '' }}。这个窗口拿不到主界面地址，所以不会自己跳过去——关掉它、重新打开软件就直接进主界面。
      </p>
      <p v-if="botProblem" class="caption problem" data-test="wizard-bot-problem">{{ botProblem }}</p>
      <div class="row">
        <button
          class="btn btn-primary"
          data-test="wizard-open-main"
          :disabled="!coreUrl"
          :title="coreUrl ? '' : '还没拿到主界面地址：先点「启动 Bot」，不行就关掉窗口重开软件'"
          @click="openMain"
        >
          打开主界面
        </button>
        <button
          v-if="!botStarted"
          class="btn btn-secondary"
          data-test="wizard-start-bot"
          :disabled="startingBot"
          @click="startBotFromWizard"
        >
          {{ startingBot ? '正在启动 Bot…' : '启动 Bot' }}
        </button>
        <button class="btn btn-ghost" @click="closeApp">退出</button>
      </div>
    </div>

    <button v-if="mode !== 'setup'" class="theme-toggle btn btn-ghost btn-sm" :title="`当前主题：${themeLabel(theme)}`" @click="toggleTheme">
      {{ theme === 'home' ? '宅家' : '深夜' }}
    </button>
  </div>
</template>

<style scoped>
.wizard-root {
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--ct-space-5);
  background: var(--ct-bg);
  position: relative;
}
.boot-card,
.state-card {
  width: min(560px, 100%);
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-3);
  padding: var(--ct-space-5);
  border-radius: var(--ct-radius-lg);
  background: var(--ct-surface);
  border: 1px solid var(--ct-border);
  box-shadow: var(--ct-shadow-2);
}
.list {
  margin: 0;
  padding-left: var(--ct-space-5);
}
.note {
  margin: 0;
  padding: var(--ct-space-3);
  border-radius: var(--ct-radius-md);
  background: var(--ct-surface-sunken);
  border: 1px dashed var(--ct-border-strong);
  color: var(--ct-ink-muted);
}
.problem {
  margin: 0;
  color: var(--ct-warning-ink);
}
.theme-toggle {
  position: absolute;
  top: var(--ct-space-4);
  right: var(--ct-space-4);
}
</style>

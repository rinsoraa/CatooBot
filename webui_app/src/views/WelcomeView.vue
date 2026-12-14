<script setup lang="ts">
/**
 * 首启向导（四步）：定位 QQ → 选 NapCat → 确认数据目录（只读）→ 自动启动开关 → 完成。
 *
 * 规矩：
 *   - 只有四个字段：qq_exe_path / napcat_mode / napcat_custom_path / autostart_bot。
 *     没有 data_dir —— 数据就在安装根，只展示、不给改。
 *   - 每个动作都真调壳命令；命令没注册就显示「壳未提供 xxx」并禁用，绝不假装成功。
 *   - 只在 initialized=false 时被 App.vue 强制显示；完成后回到主界面。
 */
import { computed, onMounted, ref } from 'vue'
import {
  completeSetup,
  pickNapcatDir,
  pickQq,
  probeQq,
  setAutostart,
  setup,
  validateNapcatDir,
  COMMAND_LABEL,
  SETUP_COMMANDS,
  type NapcatMode,
} from '../setup'
import { theme, toggleTheme, themeLabel } from '../composables/theme'

const emit = defineEmits<{ done: [] }>()

const step = ref(1)
const busy = ref(false)
const missing = ref<Record<string, boolean>>({})
const notes = ref<string[]>([])

const qqPath = ref<string | null>(setup.qq_exe_path)
const qqSource = ref<'registry' | null>(null)
const qqProbed = ref(false)

const napcatMode = ref<NapcatMode>(setup.napcat_mode)
const napcatPath = ref<string | null>(setup.napcat_custom_path)
const napcatMissing = ref<string[]>([])
const napcatChecked = ref(false)

const autostart = ref(setup.autostart_bot)

const steps = [
  { index: 1, label: '定位 QQ' },
  { index: 2, label: '选 NapCat' },
  { index: 3, label: '数据目录' },
  { index: 4, label: '自动启动' },
]

function markMissing(command: string): void {
  missing.value = { ...missing.value, [command]: true }
  const label = COMMAND_LABEL[command] ?? command
  const text = `这个版本没有提供「${label}」：这项操作在这里不可用，界面不会替你编一个结果。`
  if (!notes.value.includes(text)) notes.value = [...notes.value, text]
}

function missingText(command: string): string {
  return missing.value[command]
    ? '这个版本没有提供这项功能，按钮不可用'
    : ''
}

async function run<T>(command: string, action: () => Promise<T>): Promise<T | null> {
  if (busy.value) return null
  busy.value = true
  notes.value = []
  try {
    return await action()
  } catch (cause) {
    if (cause && typeof cause === 'object' && 'command' in cause) {
      markMissing(String((cause as { command: string }).command))
    } else {
      markMissing(command)
    }
    return null
  } finally {
    busy.value = false
  }
}

async function doProbe(): Promise<void> {
  const reply = await run(SETUP_COMMANDS.probeQq, probeQq)
  if (!reply) return
  qqProbed.value = true
  if (reply.ok && reply.path) {
    qqPath.value = reply.path
    qqSource.value = reply.source
  } else {
    qqSource.value = null
  }
}

async function doPickQq(): Promise<void> {
  const reply = await run(SETUP_COMMANDS.pickQq, pickQq)
  if (!reply || !reply.ok || !reply.path) return
  qqPath.value = reply.path
  qqSource.value = null
}

async function doPickNapcat(): Promise<void> {
  const reply = await run(SETUP_COMMANDS.pickNapcat, pickNapcatDir)
  if (!reply || !reply.ok || !reply.path) return
  napcatPath.value = reply.path
  napcatMissing.value = []
  napcatChecked.value = false
  await doValidateNapcat(reply.path)
}

async function doValidateNapcat(path?: string): Promise<void> {
  const target = path ?? napcatPath.value
  if (!target) return
  const reply = await run(SETUP_COMMANDS.validateNapcat, () => validateNapcatDir(target))
  if (!reply) return
  napcatChecked.value = true
  napcatMissing.value = reply.missing
}

async function doToggleAutostart(next: boolean): Promise<void> {
  const reply = await run(SETUP_COMMANDS.autostart, () => setAutostart(next))
  if (!reply) return
  if (reply.ok) autostart.value = reply.autostart_bot
  else markMissing(SETUP_COMMANDS.autostart)
}

const napcatOk = computed(() =>
  napcatMode.value === 'builtin' ? true : Boolean(napcatPath.value) && napcatChecked.value && napcatMissing.value.length === 0,
)

const qqOk = computed(() => Boolean(qqPath.value))
const canNext = computed(() => {
  if (step.value === 1) return qqOk.value
  if (step.value === 2) return napcatOk.value
  return true
})

function next(): void {
  if (!canNext.value || step.value >= 4) return
  step.value += 1
}

function back(): void {
  if (step.value > 1) step.value -= 1
}

async function finish(): Promise<void> {
  if (!qqPath.value) return
  const ok = await run(SETUP_COMMANDS.complete, () =>
    completeSetup({
      qq_exe_path: qqPath.value as string,
      napcat_mode: napcatMode.value,
      napcat_custom_path: napcatMode.value === 'custom' ? napcatPath.value : null,
      autostart_bot: autostart.value,
    }),
  )
  if (!ok) return
  setup.initialized = true
  setup.qq_exe_path = qqPath.value
  setup.napcat_mode = napcatMode.value
  setup.napcat_custom_path = napcatMode.value === 'custom' ? napcatPath.value : null
  setup.autostart_bot = autostart.value
  emit('done')
}

onMounted(() => {
  if (setup.available) void doProbe()
})
</script>

<template>
  <div class="wizard">
    <div class="wizard-frame">
      <header class="wizard-head">
        <div class="stack" style="gap: var(--ct-space-1)">
          <h1 class="title-l">先把她的房间安顿好</h1>
          <p class="caption">四步就能跑起来；这一步只写路径与开关，模型与人设仍在 config 文件里。</p>
        </div>
        <span class="spacer" />
        <button class="btn btn-ghost btn-sm" :title="`当前主题：${themeLabel(theme)}`" @click="toggleTheme">
          {{ theme === 'home' ? '宅家' : '深夜' }}
        </button>
      </header>

      <ol class="stepper">
        <li
          v-for="item in steps"
          :key="item.index"
          class="step"
          :class="{ active: step === item.index, done: step > item.index }"
        >
          <span class="step-dot">{{ item.index }}</span>
          <span class="step-label">{{ item.label }}</span>
        </li>
      </ol>

      <div v-if="!setup.available" class="banner banner-warning">
        这次运行的桌面软件没有提供初始化功能，所以向导里的动作都会是禁用的。这不是装好了，是没接上。
      </div>

      <div v-for="(note, index) in notes" :key="index" class="banner banner-warning">{{ note }}</div>

      <section v-if="step === 1" class="pane">
        <h2 class="title-m">① 他在哪儿：QQ 程序</h2>
        <p class="caption">
          先自动找一下。找不到或想换一个，就手动选。这里只记路径，不读 QQ 的任何数据。
        </p>
        <div class="readout">
          <span class="caption">当前 QQ</span>
          <code class="mono">{{ qqPath ?? '还没确定' }}</code>
          <span v-if="qqSource === 'registry'" class="chip chip-muted">自动找到的</span>
          <span v-else-if="qqPath" class="chip chip-muted">手动选择</span>
        </div>
        <p v-if="qqProbed && !qqPath" class="caption">
          没自动找到 QQ。手动选一次 <code class="mono">QQ.exe</code> 就行。
        </p>
        <div class="row">
          <button class="btn btn-secondary" :disabled="busy || missing[SETUP_COMMANDS.probeQq]" :title="missingText(SETUP_COMMANDS.probeQq)" @click="doProbe"
            data-test="probe">
            重新找一次
          </button>
          <button class="btn btn-secondary" :disabled="busy || missing[SETUP_COMMANDS.pickQq]" :title="missingText(SETUP_COMMANDS.pickQq)" @click="doPickQq"
            data-test="pick-qq">
            手动选择 QQ.exe…
          </button>
        </div>
      </section>

      <section v-else-if="step === 2" class="pane">
        <h2 class="title-m">② 用哪个 NapCat</h2>
        <p class="caption">内置的那份随安装包一起走，离线可用；也可以指到你已经装好的目录。</p>
        <label class="choice" :class="{ picked: napcatMode === 'builtin' }">
          <input v-model="napcatMode" type="radio" value="builtin"
            data-test="napcat-builtin" />
          <span class="choice-mark" aria-hidden="true" />
          <span class="stack" style="gap: var(--ct-space-1)">
            <span class="strong">使用内置 NapCat（默认）</span>
            <span class="caption">安装目录里的那份，不联网下载，也不需要另外配置。</span>
          </span>
        </label>
        <label class="choice" :class="{ picked: napcatMode === 'custom' }">
          <input v-model="napcatMode" type="radio" value="custom"
            data-test="napcat-custom" />
          <span class="choice-mark" aria-hidden="true" />
          <span class="stack" style="gap: var(--ct-space-1)">
            <span class="strong">使用机器上已有的 NapCat 目录</span>
            <span class="caption">选好之后会检查这个目录是不是完整的 NapCat。</span>
          </span>
        </label>

        <template v-if="napcatMode === 'custom'">
          <div class="readout">
            <span class="caption">目录</span>
            <code class="mono">{{ napcatPath ?? '还没选' }}</code>
          </div>
          <div class="row">
            <button class="btn btn-secondary" :disabled="busy || missing[SETUP_COMMANDS.pickNapcat]" :title="missingText(SETUP_COMMANDS.pickNapcat)" @click="doPickNapcat"
            data-test="pick-napcat">
              选择目录…
            </button>
            <button
              class="btn btn-ghost"
              :disabled="busy || !napcatPath || missing[SETUP_COMMANDS.validateNapcat]"
              :title="napcatPath ? missingText(SETUP_COMMANDS.validateNapcat) || '再检查一次' : '先选一个目录'"
              @click="doValidateNapcat()"
            >
              再检查一次
            </button>
          </div>
          <p v-if="napcatChecked && napcatMissing.length" class="banner banner-danger">
            这个目录缺文件：<code class="mono">{{ napcatMissing.join('、') }}</code>
          </p>
          <p v-else-if="napcatChecked" class="caption">四个文件都在，可以用。</p>
        </template>
      </section>

      <section v-else-if="step === 3" class="pane">
        <h2 class="title-m">③ 数据就放在安装目录里</h2>
        <p class="caption">便携用的就是这一条：整个目录拷到 U 盘或别的机器，配置、记忆、日志都跟着走。</p>
        <div class="readout">
          <span class="caption">安装根（只读）</span>
          <code class="mono">{{ setup.root || '没有拿到安装路径' }}</code>
        </div>
        <ul class="caption list">
          <li><code class="mono">config/</code> 配置与人设</li>
          <li><code class="mono">data/</code> 数据库与记忆</li>
          <li><code class="mono">logs/</code> 运行日志</li>
        </ul>
        <p class="caption">这里不能改成别处——数据离开安装根，“拷走就能用”就不成立了。</p>
      </section>

      <section v-else class="pane">
        <h2 class="title-m">④ 要不要随软件启动</h2>
        <label class="choice" :class="{ picked: autostart }">
          <input
            type="checkbox"
            :checked="autostart"
            data-test="autostart"
            :disabled="busy || missing[SETUP_COMMANDS.autostart]"
            :title="missingText(SETUP_COMMANDS.autostart)"
            @change="doToggleAutostart(($event.target as HTMLInputElement).checked)"
          />
          <span class="choice-mark square" aria-hidden="true" />
          <span class="stack" style="gap: var(--ct-space-1)">
            <span class="strong">打开软件时自动启动 Bot</span>
            <span class="caption">只写进安装目录的配置；不会开机自启，也不注册系统服务。</span>
          </span>
        </label>
        <p class="caption">
          点「完成」会保存这些设置，然后回到主界面。
        </p>
      </section>

      <footer class="wizard-foot">
        <button class="btn btn-ghost" :disabled="step === 1 || busy" @click="back"
            data-test="wizard-back">上一步</button>
        <span class="spacer" />
        <span class="caption">{{ step }} / 4</span>
        <button v-if="step < 4" class="btn btn-primary" :disabled="!canNext || busy" :title="canNext ? '' : '这一步还没填完'" @click="next"
            data-test="wizard-next">
          下一步
        </button>
        <button v-else class="btn btn-primary" :disabled="!qqOk || busy || missing[SETUP_COMMANDS.complete]" :title="missingText(SETUP_COMMANDS.complete)" @click="finish"
            data-test="wizard-finish">
          完成
        </button>
      </footer>
    </div>
  </div>
</template>

<style scoped>
.wizard {
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--ct-space-5);
  background: var(--ct-bg);
}
.wizard-frame {
  width: min(760px, 100%);
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-4);
  padding: var(--ct-space-5);
  border-radius: var(--ct-radius-lg);
  background: var(--ct-surface);
  border: 1px solid var(--ct-border);
  box-shadow: var(--ct-shadow-2);
}
.wizard-head {
  display: flex;
  align-items: flex-start;
  gap: var(--ct-space-3);
}
.stepper {
  display: flex;
  gap: var(--ct-space-2);
  margin: 0;
  padding: 0;
  list-style: none;
  flex-wrap: wrap;
}
.step {
  display: inline-flex;
  align-items: center;
  gap: var(--ct-space-2);
  padding: var(--ct-space-2) var(--ct-space-3);
  border-radius: var(--ct-radius-pill);
  background: var(--ct-bg-soft);
  color: var(--ct-ink-muted);
  font-size: var(--ct-text-caption);
}
.step.active {
  background: var(--ct-honey-soft);
  color: var(--ct-ink);
}
.step.done {
  color: var(--ct-success-ink);
}
.step-dot {
  display: inline-grid;
  place-items: center;
  width: 20px;
  height: 20px;
  border-radius: 50%;
  background: var(--ct-surface);
  border: 1px solid var(--ct-border-strong);
  font-size: var(--ct-text-caption);
}
.step.active .step-dot {
  background: var(--ct-honey);
  border-color: var(--ct-honey);
  color: var(--ct-ink-invert);
}
.pane {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-3);
}
.readout {
  display: flex;
  align-items: center;
  gap: var(--ct-space-2);
  flex-wrap: wrap;
  padding: var(--ct-space-3);
  border-radius: var(--ct-radius-sm);
  background: var(--ct-surface-sunken);
  min-height: 44px;
}
.list {
  margin: 0;
  padding-left: var(--ct-space-5);
}
.wizard-foot {
  display: flex;
  align-items: center;
  gap: var(--ct-space-3);
  padding-top: var(--ct-space-3);
  border-top: 1px solid var(--ct-border);
}
</style>

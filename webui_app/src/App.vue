<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import AppRail from './components/AppRail.vue'
import ToastHost from './components/ToastHost.vue'
import LoginView from './views/LoginView.vue'
import WelcomeView from './views/WelcomeView.vue'
import { loadSetup, setup } from './setup'
import { auth, bootstrap, retryBootstrap } from './auth'
import { api } from './api/client'
import { isTypingTarget, requestRefresh } from './composables/hotkeys'
import { refreshTray } from './composables/tray'

const route = useRoute()
const router = useRouter()

const collapsed = ref(false)
const connected = ref(false)
const version = ref('')
let pingTimer: number | undefined

// 数字键 1–9 按新导航顺序取前三段的前九项（日常 3 + 角色前 6）
const navOrder = [
  'home',
  'chat',
  'qq',
  'profile',
  'memory',
  'relations',
  'sandbox',
  'slang',
  'stickers',
]
const currentName = computed(() => (route.name as string) || 'home')

async function ping(): Promise<void> {
  try {
    const meta = await api.get<{ app_version: string }>('/meta', { skipAuthHandler: true })
    version.value = meta.app_version || ''
    connected.value = true
  } catch {
    connected.value = false
  }
}

function syncWidth(): void {
  collapsed.value = window.innerWidth < 1180
}

function onKeydown(event: KeyboardEvent): void {
  if (event.defaultPrevented) return
  const meta = event.ctrlKey || event.metaKey
  if (meta && event.key.toLowerCase() === 'k') {
    event.preventDefault()
    const input = document.querySelector<HTMLInputElement>('.page input.input')
    input?.focus()
    return
  }
  if (isTypingTarget(event.target)) return
  if (event.key.toLowerCase() === 'r' && !meta) {
    requestRefresh()
    return
  }
  if (!meta && !event.altKey && /^[1-9]$/.test(event.key)) {
    const target = navOrder[Number(event.key) - 1]
    if (target && target !== currentName.value) void router.push({ name: target })
  }
}

watch(
  () => auth.authed,
  (authed) => {
    if (!authed) {
      connected.value = false
      return
    }
    void ping()
    window.clearInterval(pingTimer)
    pingTimer = window.setInterval(ping, 30000)
  },
)

onMounted(async () => {
  syncWidth()
  window.addEventListener('resize', syncWidth)
  window.addEventListener('keydown', onKeydown)
  void refreshTray()
  await bootstrap()
  if (auth.authed) {
    await loadSetup()
    await ping()
    window.clearInterval(pingTimer)
    pingTimer = window.setInterval(ping, 30000)
  }
})

/** Core 刚起来 / 壳刚接好时重来一遍引导。 */
async function retryEnter(): Promise<void> {
  await retryBootstrap()
  if (auth.authed) {
    await loadSetup()
    await ping()
    window.clearInterval(pingTimer)
    pingTimer = window.setInterval(ping, 30000)
  }
}

onUnmounted(() => {
  window.removeEventListener('resize', syncWidth)
  window.removeEventListener('keydown', onKeydown)
  window.clearInterval(pingTimer)
})
</script>

<template>
  <div v-if="!auth.ready" class="boot" aria-live="polite">
    <div class="boot-mark paw-watermark" aria-hidden="true" />
    <p class="title-m">{{ auth.phase === 'waking' ? '正在等她起来…' : '正在进她的房间…' }}</p>
    <p class="caption boot-hint">第一次启动会慢几秒。</p>
    <div class="skeleton skeleton-line w-50" style="width: 220px" />
  </div>

  <div v-else-if="auth.phase === 'waking'" class="boot" aria-live="polite">
    <div class="boot-mark paw-watermark" aria-hidden="true" />
    <p class="title-m">还没等到她起来</p>
    <p class="caption boot-hint">{{ auth.desktopReason || '本机服务没有回话。' }}</p>
    <p class="caption boot-hint">可能还在启动，也可能没有起来；到「后台日志」能看出原因。</p>
    <button class="btn btn-primary" type="button" @click="retryEnter">再等一下</button>
  </div>

  <LoginView v-else-if="!auth.authed" />

  <WelcomeView v-else-if="setup.ready && !setup.initialized" @done="router.replace({ name: 'home' })" />

  <div v-else class="shell">
    <AppRail :collapsed="collapsed" :connected="connected" :version="version" />
    <main class="main">
      <RouterView />
    </main>
  </div>

  <ToastHost />
</template>

<style scoped>
.boot {
  height: 100vh;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--ct-space-3);
}
.boot-mark {
  width: 120px;
  height: 120px;
  border-radius: var(--ct-radius-xl);
  background: var(--ct-surface);
  box-shadow: var(--ct-shadow-2);
  position: relative;
}
.boot-hint {
  max-width: 460px;
  text-align: center;
}
.shell {
  display: flex;
  min-height: 100vh;
  align-items: stretch;
}
.main {
  flex: 1 1 auto;
  min-width: 0;
  min-height: 100vh;
}
</style>

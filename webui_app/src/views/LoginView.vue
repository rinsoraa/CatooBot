<script setup lang="ts">
import { ref } from 'vue'
import { auth, login, retryBootstrap } from '../auth'

const password = ref('')
/** 手动重试自动登录时的一次性状态，避免和 auth.busy 混用。 */
const retrying = ref(false)

async function submit(): Promise<void> {
  if (!password.value || auth.busy) return
  const ok = await login(password.value)
  if (ok) password.value = ''
}

async function retryAuto(): Promise<void> {
  if (retrying.value) return
  retrying.value = true
  try {
    await retryBootstrap()
  } finally {
    retrying.value = false
  }
}
</script>

<template>
  <div class="login">
    <form class="login-card card paw-watermark" @submit.prevent="submit">
      <h1 class="title-l">罐头</h1>
      <p class="caption">
        {{ auth.desktop ? '桌面软件本该免密进来，这次没成功。' : '浏览器打开时要密码；从桌面软件进来自动登录。' }}
      </p>

      <div v-if="auth.error" class="banner banner-danger" role="alert">{{ auth.error }}</div>

      <div class="field">
        <label class="field-label" for="password">密码</label>
        <input
          id="password"
          v-model="password"
          class="input"
          type="password"
          autocomplete="current-password"
          placeholder="输入 WebUI 密码"
          data-test="password"
        />
      </div>

      <button class="btn btn-primary btn-block" type="submit" :disabled="auth.busy || !password">
        {{ auth.busy ? '正在进…' : '进去' }}
      </button>

      <button
        v-if="auth.desktop"
        class="btn btn-secondary btn-block"
        type="button"
        :disabled="retrying"
        @click="retryAuto"
      >
        {{ retrying ? '正在重试…' : '重试自动登录' }}
      </button>

      <p v-if="auth.desktop" class="caption login-note">
        手动兜底：安装目录下 <span class="mono">config\catoobot-desktop.json</span> 里的
        <span class="mono">loopback_web_password</span>。正常使用不该需要它。
      </p>
    </form>
  </div>
</template>

<style scoped>
.login {
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--ct-space-6);
}
.login-card {
  width: 360px;
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-3);
  box-shadow: var(--ct-shadow-2);
  position: relative;
}
.login-note {
  margin: 0;
  color: var(--ct-ink-faint);
}
</style>

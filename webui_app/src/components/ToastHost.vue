<script setup lang="ts">
/** 一次性结果提示：错误不自动消失。 */
import { dismiss, toasts } from '../composables/toast'
import Icon from './Icon.vue'
</script>

<template>
  <Teleport to="body">
    <div class="toasts" aria-live="polite">
      <div
        v-for="item in toasts"
        :key="item.id"
        class="toast"
        :class="item.tone === 'error' ? 'toast-error' : 'toast-info'"
      >
        <span class="toast-text">{{ item.text }}</span>
        <button class="toast-close" aria-label="关闭提示" @click="dismiss(item.id)">
          <Icon name="close" :size="14" />
        </button>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.toasts {
  position: fixed;
  right: var(--ct-space-5);
  bottom: var(--ct-space-5);
  z-index: var(--ct-z-toast);
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
  max-width: 420px;
}
.toast {
  display: flex;
  align-items: flex-start;
  gap: var(--ct-space-2);
  padding: var(--ct-space-3) var(--ct-space-4);
  border-radius: var(--ct-radius-md);
  background: var(--ct-surface-raised);
  box-shadow: var(--ct-shadow-3);
  border: 1px solid var(--ct-border);
  font-size: var(--ct-text-body-s);
}
.toast-info {
  border-left: 3px solid var(--ct-honey);
}
.toast-error {
  border-left: 3px solid var(--ct-danger);
}
.toast-text {
  flex: 1;
}
.toast-close {
  border: none;
  background: transparent;
  color: var(--ct-ink-muted);
  cursor: pointer;
  padding: 0;
  display: inline-flex;
}
</style>

<script setup lang="ts">
/** 右侧抽屉（记忆详情、人物快速事实）。Esc 关闭，scrim 点击关闭。 */
import { watch } from 'vue'
import Icon from './Icon.vue'

const props = defineProps<{ open: boolean; title: string }>()
const emit = defineEmits<{ close: [] }>()

function onKey(event: KeyboardEvent) {
  if (event.key === 'Escape') emit('close')
}

watch(
  () => props.open,
  (open) => {
    if (open) document.addEventListener('keydown', onKey)
    else document.removeEventListener('keydown', onKey)
  },
  { immediate: true },
)
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="drawer-scrim" @click.self="emit('close')">
      <aside class="drawer" role="dialog" aria-modal="true" :aria-label="title">
        <header class="drawer-head">
          <h2 class="title-m">{{ title }}</h2>
          <span class="spacer" />
          <button class="drawer-close" aria-label="关闭" @click="emit('close')">
            <Icon name="close" :size="18" />
          </button>
        </header>
        <div class="drawer-body">
          <slot />
        </div>
      </aside>
    </div>
  </Teleport>
</template>

<style scoped>
.drawer-scrim {
  position: fixed;
  inset: 0;
  z-index: var(--ct-z-drawer);
  background: var(--ct-scrim);
  display: flex;
  justify-content: flex-end;
}
.drawer {
  width: var(--ct-drawer-width);
  max-width: 92vw;
  height: 100%;
  background: var(--ct-surface-raised);
  box-shadow: var(--ct-shadow-3);
  display: flex;
  flex-direction: column;
}
.drawer-head {
  display: flex;
  align-items: center;
  gap: var(--ct-space-2);
  padding: var(--ct-space-4) var(--ct-space-5);
  border-bottom: 1px solid var(--ct-border);
}
.drawer-close {
  border: none;
  background: transparent;
  color: var(--ct-ink-muted);
  cursor: pointer;
  display: inline-flex;
}
.drawer-body {
  padding: var(--ct-space-5);
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-4);
}
</style>

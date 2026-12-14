<script setup lang="ts">
/** 状态点：颜色 + 文字，不单靠颜色表达状态。 */
withDefaults(
  defineProps<{
    tone?: 'success' | 'warning' | 'danger' | 'muted' | 'honey'
    breathing?: boolean
    label?: string
  }>(),
  { tone: 'muted', breathing: false, label: '' },
)
</script>

<template>
  <span class="dot-wrap" :class="`tone-${tone}`">
    <span class="dot" :class="{ breathing }" />
    <span v-if="label" class="dot-label">{{ label }}</span>
  </span>
</template>

<style scoped>
.dot-wrap {
  display: inline-flex;
  align-items: center;
  gap: var(--ct-space-2);
  white-space: nowrap;
}
.dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: currentColor;
  flex: none;
}
.tone-success {
  color: var(--ct-success);
}
.tone-warning {
  color: var(--ct-warning);
}
.tone-danger {
  color: var(--ct-danger-ink);
}
.tone-honey {
  color: var(--ct-honey-strong);
}
.tone-muted {
  color: var(--ct-ink-faint);
}
.dot-label {
  font-size: var(--ct-text-caption);
  font-weight: var(--ct-weight-medium);
  color: var(--ct-ink-muted);
}
@keyframes breathe {
  0%,
  100% {
    opacity: 0.5;
  }
  50% {
    opacity: 1;
  }
}
.breathing {
  animation: breathe 2.4s var(--ct-ease) infinite;
}
@media (prefers-reduced-motion: reduce) {
  .breathing {
    animation: none;
    opacity: 1;
  }
}
</style>

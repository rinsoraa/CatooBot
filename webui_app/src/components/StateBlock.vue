<script setup lang="ts">
/**
 * 加载 / 空 / 错误三态的统一外壳：每张卡各自用自己的状态，不遮全屏。
 *
 * 错误态只把**一句人话**放在可见区，机器原文（HTTP 状态、错误码、后端 message）
 * 收进折叠的「技术细节」——与设置页保存失败同一口径，失败原因不删，只是不糊在脸上。
 */
import { computed } from 'vue'
import { explainReadError } from '../composables/errors'

const props = withDefaults(
  defineProps<{
    loading?: boolean
    error?: string | null
    code?: string | null
    status?: number | null
    /** 覆盖可见区那一句（有些页面自己有更贴合场景的说法）。 */
    human?: string | null
    /** 覆盖折叠区里的机器原文。 */
    detail?: string | null
    empty?: boolean
    emptyTitle?: string
    emptyText?: string
    rows?: number
  }>(),
  {
    loading: false,
    error: null,
    code: null,
    status: null,
    human: null,
    detail: null,
    empty: false,
    emptyTitle: '这里还是空的',
    emptyText: '',
    rows: 3,
  },
)

const explained = computed(() => {
  const base = explainReadError({ message: props.error, code: props.code, status: props.status })
  return {
    text: props.human || base.text,
    detail: props.detail || base.detail,
  }
})

defineEmits<{ retry: [] }>()
</script>

<template>
  <div v-if="loading" class="skeleton-list" aria-busy="true" aria-live="polite">
    <div
      v-for="row in rows"
      :key="row"
      class="skeleton skeleton-line"
      :class="row % 3 === 0 ? 'w-50' : row % 2 === 0 ? 'w-70' : ''"
    />
  </div>

  <div v-else-if="error" class="state state-error" role="alert" data-test="state-error">
    <div class="state-title">这里没读出来</div>
    <div class="state-text">{{ explained.text }}</div>
    <details v-if="explained.detail" class="state-detail">
      <summary class="caption">技术细节</summary>
      <pre class="state-detail-body mono caption">{{ explained.detail }}</pre>
    </details>
    <button class="btn btn-secondary btn-sm" data-test="retry" @click="$emit('retry')">
      再试一次
    </button>
  </div>

  <div v-else-if="empty" class="state">
    <div class="state-title">{{ emptyTitle }}</div>
    <div v-if="emptyText" class="state-text">{{ emptyText }}</div>
    <slot name="empty-action" />
  </div>

  <slot v-else />
</template>

<style scoped>
.skeleton-list {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
}

.state-detail {
  margin: var(--ct-space-2) 0;
}

.state-detail > summary {
  cursor: pointer;
  color: var(--ct-ink-muted);
  user-select: none;
}

.state-detail-body {
  margin: var(--ct-space-2) 0 0;
  padding: var(--ct-space-2) var(--ct-space-3);
  max-height: 12rem;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-word;
  color: var(--ct-ink-muted);
  background: var(--ct-surface-sunken);
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius-sm);
}
</style>

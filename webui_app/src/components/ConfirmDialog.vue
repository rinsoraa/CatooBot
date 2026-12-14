<script setup lang="ts">
/** 危险动作二次确认：必须写清后果；危险按钮在右侧。 */
import { computed, nextTick, ref, watch } from 'vue'
import Icon from './Icon.vue'

const props = withDefaults(
  defineProps<{
    open: boolean
    title: string
    detail?: string
    confirmLabel?: string
    cancelLabel?: string
    busy?: boolean
    /** 断言钩子：写到 `.dialog` 上的 `data-test`（默认不加） */
    test?: string
    /** 预检回包的真实 id/version（V35-08 片 1b：确认框必须显示真实值） */
    previewId?: string
    previewVersion?: string
    /** 需要用户逐字输入才允许确认（后端要求 confirm === id 时用） */
    requireText?: string
    requireHint?: string
  }>(),
  {
    detail: '',
    confirmLabel: '确定',
    cancelLabel: '算了',
    busy: false,
    test: '',
    previewId: '',
    previewVersion: '',
    requireText: '',
    requireHint: '',
  },
)

const emit = defineEmits<{ confirm: []; cancel: [] }>()
const confirmButton = ref<HTMLButtonElement | null>(null)
const typed = ref('')

const canConfirm = computed(() => !props.requireText || typed.value.trim() === props.requireText)

watch(
  () => props.open,
  async (open) => {
    typed.value = ''
    if (!open) return
    await nextTick()
    confirmButton.value?.focus()
  },
)

function onKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape') emit('cancel')
}
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="scrim" @click.self="emit('cancel')" @keydown="onKeydown">
      <div
        class="dialog card"
        role="dialog"
        aria-modal="true"
        :aria-label="title"
        :data-test="test || undefined"
        :data-preview-id="previewId || undefined"
        :data-preview-version="previewVersion || undefined"
      >
        <div class="card-head">
          <h2 class="title-m">{{ title }}</h2>
          <span class="spacer" />
          <button class="icon-btn" aria-label="关闭" @click="emit('cancel')">
            <Icon name="close" :size="18" />
          </button>
        </div>
        <p class="body-s muted" style="white-space: pre-line">{{ detail }}</p>
        <div v-if="requireText" class="typed">
          <p v-if="requireHint" class="caption">{{ requireHint }}</p>
          <input
            v-model="typed"
            class="input mono"
            type="text"
            autocomplete="off"
            spellcheck="false"
            :placeholder="requireText"
            data-test="confirm-typed"
          />
        </div>
        <div class="dialog-actions">
          <button class="btn btn-ghost" :disabled="busy" @click="emit('cancel')">
            {{ cancelLabel }}
          </button>
          <button
            ref="confirmButton"
            class="btn btn-danger"
            :disabled="busy || !canConfirm"
            data-test="confirm"
            @click="emit('confirm')"
          >
            {{ busy ? '处理中…' : confirmLabel }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.scrim {
  position: fixed;
  inset: 0;
  z-index: var(--ct-z-dialog);
  background: var(--ct-scrim);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--ct-space-5);
}
.dialog {
  width: 440px;
  max-width: 100%;
  background: var(--ct-surface-raised);
  box-shadow: var(--ct-shadow-3);
}
.dialog-actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--ct-space-2);
  margin-top: var(--ct-space-4);
}
.typed {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-1);
  margin-top: var(--ct-space-3);
}
.icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  border: none;
  border-radius: var(--ct-radius-sm);
  background: transparent;
  color: var(--ct-ink-muted);
  cursor: pointer;
}
.icon-btn:hover {
  background: var(--ct-bg-soft);
  color: var(--ct-ink);
}
</style>

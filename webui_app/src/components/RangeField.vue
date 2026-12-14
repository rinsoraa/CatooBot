<script setup lang="ts">
/**
 * 滑块 + 可精确输入（替代 `input[type=number]` 用于 0–1 这类有明确区间的值）。
 *
 * 为什么不是纯数字框：给「说话的发散度」（0–1）画数字框本来就用错了控件，
 * spinner 修好了也还是别扭。为什么不是纯滑杆：拖动手感不精确，
 * 所以右边保留一个能直接敲数字的窄框，两条路都通。
 */
import { computed, ref, watch } from 'vue'

const props = withDefaults(
  defineProps<{
    modelValue?: number | null
    min?: number
    max?: number
    step?: number
    label?: string
    /** 小数位数；不传就按 step 推。 */
    decimals?: number
    ariaLabel?: string
    testId?: string
    disabled?: boolean
    /** 表格单元格里用：不放标签行和范围说明，只留滑杆 + 精确输入。 */
    compact?: boolean
  }>(),
  {
    modelValue: null,
    min: 0,
    max: 1,
    step: 0.05,
    label: '',
    decimals: undefined,
    ariaLabel: '',
    testId: '',
    disabled: false,
    compact: false,
  },
)

const emit = defineEmits<{ 'update:modelValue': [value: number] }>()

const digits = computed(() => {
  if (typeof props.decimals === 'number') return props.decimals
  return props.step < 1 ? 2 : 0
})

const value = computed(() => {
  const raw = typeof props.modelValue === 'number' ? props.modelValue : props.min
  return Math.min(props.max, Math.max(props.min, raw))
})

const shown = computed(() => value.value.toFixed(digits.value))

/** 输入框用自己的草稿：敲到一半（比如 "0."）不要被立刻改回去。 */
const draft = ref(shown.value)
watch(shown, (next) => {
  draft.value = next
})

function commitNumber(): void {
  const parsed = Number.parseFloat(draft.value)
  if (!Number.isFinite(parsed)) {
    draft.value = shown.value
    return
  }
  const clamped = Math.min(props.max, Math.max(props.min, parsed))
  draft.value = clamped.toFixed(digits.value)
  if (clamped !== props.modelValue) emit('update:modelValue', clamped)
}

function onSlide(event: Event): void {
  const next = Number((event.target as HTMLInputElement).value)
  if (Number.isFinite(next)) emit('update:modelValue', next)
}
</script>

<template>
  <div class="range-field" :class="{ compact }">
    <div v-if="label && !compact" class="range-head">
      <span class="body-s strong">{{ label }}</span>
      <span class="caption">{{ shown }}</span>
    </div>
    <div class="range-row">
      <input
        class="range"
        type="range"
        :min="min"
        :max="max"
        :step="step"
        :value="value"
        :aria-label="ariaLabel || label || '数值'"
        :data-test="testId ? `${testId}-range` : undefined"
        :disabled="disabled"
        @input="onSlide"
      />
      <input
        v-model="draft"
        class="input range-number"
        type="text"
        inputmode="decimal"
        :aria-label="(ariaLabel || label || '数值') + '（可直接输入）'"
        :data-test="testId ? `${testId}-number` : undefined"
        :disabled="disabled"
        @change="commitNumber"
        @blur="commitNumber"
        @keydown.enter.prevent="commitNumber"
      />
    </div>
    <span v-if="!compact" class="caption">范围 {{ min }} – {{ max }}</span>
  </div>
</template>

<style scoped>
.range-field {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
}

.range-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--ct-space-2);
}

.range-row {
  display: flex;
  align-items: center;
  gap: var(--ct-space-3);
}

.range {
  flex: 1;
  min-width: 0;
  height: 28px;
  appearance: none;
  background: transparent;
  cursor: pointer;
}

.range::-webkit-slider-runnable-track {
  height: 6px;
  border-radius: var(--ct-radius-pill);
  background: var(--ct-border-strong);
}

.range::-webkit-slider-thumb {
  appearance: none;
  width: 16px;
  height: 16px;
  margin-top: -5px;
  border-radius: 50%;
  background: var(--ct-honey);
  border: 2px solid var(--ct-surface);
  box-shadow: var(--ct-shadow-1);
}

.range:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.range-number {
  flex: none;
  width: 92px;
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.range-field.compact {
  gap: var(--ct-space-1);
}

.range-field.compact .range-number {
  width: 76px;
}
</style>

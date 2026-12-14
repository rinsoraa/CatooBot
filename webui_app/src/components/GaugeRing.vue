<script setup lang="ts">
/**
 * 环形图元：一个 0–100 的百分比 + 中心大字 + 一行说明。
 *
 * 传 `null` 时**不画成 0**：环是空的、中心显示「—」，由调用方在 caption 里
 * 说明是「还没采到」还是「此平台不采集」。
 */
import { computed } from 'vue'

type Tone = 'honey' | 'warning' | 'danger' | 'success' | 'muted'

/** 色调只走 token；`muted` 没有对应的主色变量，用最淡的字色，避免写出不存在的变量名。 */
const TONE_VAR: Record<Tone, string> = {
  honey: 'var(--ct-honey)',
  warning: 'var(--ct-warning)',
  danger: 'var(--ct-danger)',
  success: 'var(--ct-success)',
  muted: 'var(--ct-ink-faint)',
}

const props = withDefaults(
  defineProps<{
    value?: number | null
    label: string
    /** 中心大字；不传就显示百分比。 */
    primary?: string
    caption?: string
    tone?: Tone
    size?: number
  }>(),
  { value: null, primary: '', caption: '', tone: 'honey', size: 132 },
)

const stroke = 10
const radius = computed(() => Math.max(8, props.size / 2 - stroke / 2 - 2))
const circumference = computed(() => 2 * Math.PI * radius.value)
const clamped = computed(() => (typeof props.value === 'number' ? Math.min(100, Math.max(0, props.value)) : 0))
const dash = computed(() => (clamped.value / 100) * circumference.value)
const hasValue = computed(() => typeof props.value === 'number' && Number.isFinite(props.value))

const center = computed(() => {
  if (props.primary) return props.primary
  if (!hasValue.value) return '—'
  return `${Math.round(clamped.value)}%`
})

const strokeColor = computed(() => TONE_VAR[props.tone])
</script>

<template>
  <div class="ring">
    <div class="ring-frame" :style="{ width: `${size}px`, height: `${size}px` }">
      <svg :width="size" :height="size" :viewBox="`0 0 ${size} ${size}`" role="img" :aria-label="`${label} ${center}`">
        <circle
          :cx="size / 2"
          :cy="size / 2"
          :r="radius"
          fill="none"
          stroke="var(--ct-border)"
          :stroke-width="stroke"
        />
        <circle
          v-if="hasValue && clamped > 0"
          :cx="size / 2"
          :cy="size / 2"
          :r="radius"
          fill="none"
          :stroke="strokeColor"
          :stroke-width="stroke"
          stroke-linecap="round"
          :stroke-dasharray="`${dash} ${circumference}`"
          :transform="`rotate(-90 ${size / 2} ${size / 2})`"
          class="ring-arc"
        />
      </svg>
      <span class="ring-center">
        <span class="ring-value">{{ center }}</span>
        <span class="ring-label">{{ label }}</span>
      </span>
    </div>
    <span v-if="caption" class="caption ring-caption">{{ caption }}</span>
  </div>
</template>

<style scoped>
.ring {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--ct-space-2);
  min-width: 0;
}

.ring-frame {
  position: relative;
  display: grid;
  place-items: center;
}

.ring-arc {
  transition: stroke-dasharray var(--ct-dur) var(--ct-ease);
}

.ring-center {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 2px;
  pointer-events: none;
}

.ring-value {
  font-size: var(--ct-text-title-m);
  font-weight: 650;
  color: var(--ct-ink);
  font-variant-numeric: tabular-nums;
}

.ring-label {
  font-size: var(--ct-text-caption);
  color: var(--ct-ink-muted);
}

.ring-caption {
  text-align: center;
  max-width: 22ch;
}
</style>

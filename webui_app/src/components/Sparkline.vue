<script setup lang="ts">
/**
 * 曲线图元：把一串采样点画成折线（带淡色填充）。
 *
 * 只画形状，不显示数字——数字由调用方放在旁边，避免图元里再编一套格式。
 * 少于 2 个点时**不画线**（一个点连不成曲线），由调用方说明「正在采样」。
 */
import { computed } from 'vue'

type Tone = 'honey' | 'warning' | 'danger' | 'success' | 'muted'

/** 同 GaugeRing：只认已存在的 token，`muted` 落到最淡的字色。 */
const TONE_VAR: Record<Tone, string> = {
  honey: 'var(--ct-honey)',
  warning: 'var(--ct-warning)',
  danger: 'var(--ct-danger)',
  success: 'var(--ct-success)',
  muted: 'var(--ct-ink-faint)',
}

const props = withDefaults(
  defineProps<{
    points: number[]
    tone?: Tone
    /** 纵轴上限；不传就按当前窗口的峰值留 20% 余量。 */
    max?: number | null
    height?: number
    label?: string
  }>(),
  { tone: 'honey', max: null, height: 72, label: '' },
)

const scaleMax = computed(() => {
  if (typeof props.max === 'number' && props.max > 0) return props.max
  const peak = props.points.length ? Math.max(...props.points) : 0
  return Math.max(1, Math.ceil(peak * 1.2))
})

const coords = computed(() => {
  const list = props.points
  if (list.length < 2) return []
  const last = list.length - 1
  return list.map((value, index) => {
    const x = (index / last) * 100
    const ratio = Math.min(1, Math.max(0, value / scaleMax.value))
    return [x, 100 - ratio * 100] as const
  })
})

const line = computed(() =>
  coords.value.length ? coords.value.map(([x, y], i) => `${i === 0 ? 'M' : 'L'}${x.toFixed(2)} ${y.toFixed(2)}`).join(' ') : '',
)

const area = computed(() => (line.value ? `${line.value} L100 100 L0 100 Z` : ''))

/** 最后一个点的纵向位置：只有 1 个点时靠它显示「第一个采样点已经到了」。 */
const lastRatio = computed(() => {
  const list = props.points
  if (!list.length) return 0
  const value = list[list.length - 1]
  return Math.min(1, Math.max(0, value / scaleMax.value))
})

const strokeColor = computed(() => TONE_VAR[props.tone])
</script>

<template>
  <div class="spark" :style="{ height: `${height}px` }">
    <svg
      v-if="coords.length"
      class="spark-svg"
      viewBox="0 0 100 100"
      preserveAspectRatio="none"
      role="img"
      :aria-label="label || '曲线'"
    >
      <path :d="area" :fill="strokeColor" fill-opacity="0.12" stroke="none" />
      <path
        :d="line"
        fill="none"
        :stroke="strokeColor"
        stroke-width="2"
        stroke-linejoin="round"
        stroke-linecap="round"
        vector-effect="non-scaling-stroke"
      />
    </svg>
    <div v-else class="spark-empty" aria-hidden="true" />
    <!-- 当前值：只有一个采样点时它是「第一点已经到了」的唯一可见证据。 -->
    <span
      v-if="points.length"
      class="spark-dot"
      :style="{ bottom: `calc(${lastRatio * 100}% - 3px)`, background: strokeColor }"
      aria-hidden="true"
    />
  </div>
</template>

<style scoped>
.spark {
  position: relative;
  width: 100%;
  border-radius: var(--ct-radius-sm);
  background: var(--ct-bg-soft);
  overflow: hidden;
}

.spark-svg {
  display: block;
  width: 100%;
  height: 100%;
}

/* 还没有第二个点时，画一条贴着底边的虚线，表示「在等基线」。 */
.spark-empty {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 6px;
  border-bottom: 1px dashed var(--ct-border-strong);
}

.spark-dot {
  position: absolute;
  right: 3px;
  width: 6px;
  height: 6px;
  border-radius: var(--ct-radius-pill);
  transition: bottom var(--ct-dur) var(--ct-ease);
}
</style>

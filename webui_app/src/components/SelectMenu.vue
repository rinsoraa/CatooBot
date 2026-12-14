<script setup lang="ts">
/**
 * 自定义下拉（替代原生 `<select>`）。
 *
 * 为什么不用原生：`<option>` 展开的列表由浏览器绘制，CSS 只能改底色和字色，
 * 圆角、边框、间距、选中态都改不了——深色主题里就是一块白底灰字。
 *
 * 可访问性按 listbox 模式做全：
 *   - 触发按钮 `aria-haspopup="listbox"` / `aria-expanded`；
 *   - 上下键移动、Enter/空格选中、Esc 关闭、Tab 关闭；
 *   - 点外部关闭；关闭后焦点回到触发按钮。
 */
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'

interface Option {
  value: string | number
  label: string
}

const props = withDefaults(
  defineProps<{
    modelValue?: string | number | null
    options: Option[]
    ariaLabel?: string
    /** 触发按钮宽度：true 撑满，false 按内容。 */
    block?: boolean
    disabled?: boolean
    /** 真窗定位用，落在触发按钮上。 */
    testId?: string
  }>(),
  { modelValue: null, ariaLabel: '', block: false, disabled: false, testId: '' },
)

const emit = defineEmits<{ 'update:modelValue': [value: string | number] }>()

const open = ref(false)
const activeIndex = ref(-1)
const trigger = ref<HTMLButtonElement | null>(null)
const list = ref<HTMLElement | null>(null)

const selectedIndex = computed(() =>
  props.options.findIndex((option) => String(option.value) === String(props.modelValue ?? '')),
)

const currentLabel = computed(() => {
  const index = selectedIndex.value
  return index >= 0 ? props.options[index]?.label ?? '' : ''
})

function close(focusTrigger = true): void {
  if (!open.value) return
  open.value = false
  document.removeEventListener('mousedown', onDocumentDown, true)
  if (focusTrigger) void nextTick(() => trigger.value?.focus())
}

function onDocumentDown(event: MouseEvent): void {
  const target = event.target as Node | null
  if (target && (trigger.value?.contains(target) || list.value?.contains(target))) return
  close(false)
}

async function show(): Promise<void> {
  if (props.disabled || open.value) return
  open.value = true
  activeIndex.value = selectedIndex.value >= 0 ? selectedIndex.value : 0
  document.addEventListener('mousedown', onDocumentDown, true)
  await nextTick()
  list.value?.focus()
  scrollActiveIntoView()
}

function pick(index: number): void {
  const option = props.options[index]
  if (!option) return
  emit('update:modelValue', option.value)
  close()
}

function move(step: number): void {
  if (!props.options.length) return
  const next = Math.min(props.options.length - 1, Math.max(0, activeIndex.value + step))
  activeIndex.value = next
  scrollActiveIntoView()
}

function scrollActiveIntoView(): void {
  void nextTick(() => {
    const node = list.value?.querySelector<HTMLElement>(`[data-index="${activeIndex.value}"]`)
    node?.scrollIntoView({ block: 'nearest' })
  })
}

/** 列表自己接键盘：焦点在列表上时不用鼠标也能选完。 */
function onListKeydown(event: KeyboardEvent): void {
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    move(1)
    return
  }
  if (event.key === 'ArrowUp') {
    event.preventDefault()
    move(-1)
    return
  }
  if (event.key === 'Home') {
    event.preventDefault()
    activeIndex.value = 0
    scrollActiveIntoView()
    return
  }
  if (event.key === 'End') {
    event.preventDefault()
    activeIndex.value = props.options.length - 1
    scrollActiveIntoView()
    return
  }
  if (event.key === 'Enter' || event.key === ' ') {
    event.preventDefault()
    pick(activeIndex.value)
    return
  }
  if (event.key === 'Escape') {
    event.preventDefault()
    close()
    return
  }
  if (event.key === 'Tab') close(false)
}

/** 触发按钮上的键盘：没展开时也能用上下键打开。 */
function onTriggerKeydown(event: KeyboardEvent): void {
  if (event.key === 'ArrowDown' || event.key === 'Enter' || event.key === ' ') {
    event.preventDefault()
    void show()
  }
  if (event.key === 'Escape') close()
}

watch(
  () => props.disabled,
  (disabled) => {
    if (disabled) close(false)
  },
)

onBeforeUnmount(() => document.removeEventListener('mousedown', onDocumentDown, true))
</script>

<template>
  <div class="menu" :class="{ block }">
    <button
      ref="trigger"
      type="button"
      class="input menu-trigger"
      :class="{ open, empty: !currentLabel }"
      :data-test="testId || undefined"
      :aria-label="ariaLabel || undefined"
      aria-haspopup="listbox"
      :aria-expanded="open"
      :disabled="disabled"
      @click="open ? close() : show()"
      @keydown="onTriggerKeydown"
    >
      <span class="menu-value">{{ currentLabel || '请选择' }}</span>
      <span class="menu-caret" aria-hidden="true" />
    </button>

    <ul
      v-if="open"
      ref="list"
      class="menu-list"
      role="listbox"
      :aria-label="ariaLabel || undefined"
      tabindex="-1"
      @keydown="onListKeydown"
    >
      <li
        v-for="(option, index) in options"
        :key="String(option.value)"
        role="option"
        :aria-selected="index === selectedIndex"
        :data-index="index"
        class="menu-option"
        :class="{ active: index === activeIndex, chosen: index === selectedIndex }"
        @mouseenter="activeIndex = index"
        @click="pick(index)"
      >
        {{ option.label }}
      </li>
    </ul>
  </div>
</template>

<style scoped>
.menu {
  position: relative;
  display: inline-block;
}

.menu.block {
  display: block;
  width: 100%;
}

.menu-trigger {
  display: inline-flex;
  align-items: center;
  gap: var(--ct-space-2);
  width: auto;
  min-width: 120px;
  padding-right: var(--ct-space-2);
  cursor: pointer;
  text-align: left;
}

.menu.block .menu-trigger {
  width: 100%;
}

.menu-trigger:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.menu-value {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.menu-trigger.empty .menu-value {
  color: var(--ct-ink-faint);
}

.menu-caret {
  flex: none;
  width: 8px;
  height: 8px;
  margin-right: var(--ct-space-1);
  border-right: 2px solid var(--ct-ink-muted);
  border-bottom: 2px solid var(--ct-ink-muted);
  transform: translateY(-2px) rotate(45deg);
  transition: transform var(--ct-dur-fast) var(--ct-ease);
}

.menu-trigger.open .menu-caret {
  transform: translateY(2px) rotate(-135deg);
}

.menu-list {
  position: absolute;
  z-index: var(--ct-z-banner);
  top: calc(100% + var(--ct-space-1));
  left: 0;
  min-width: 100%;
  max-height: 280px;
  overflow-y: auto;
  margin: 0;
  padding: var(--ct-space-1);
  list-style: none;
  background: var(--ct-surface);
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius-md);
  box-shadow: var(--ct-shadow-2);
}

.menu-list:focus {
  outline: none;
}

.menu-option {
  padding: var(--ct-space-2) var(--ct-space-3);
  border-radius: var(--ct-radius-sm);
  color: var(--ct-ink);
  font-size: var(--ct-text-body-s);
  cursor: pointer;
  white-space: nowrap;
}

.menu-option.active {
  background: var(--ct-honey-soft);
}

.menu-option.chosen {
  color: var(--ct-honey-strong);
  font-weight: var(--ct-weight-medium);
}
</style>

<script setup lang="ts">
/**
 * 通用内容卡：标题行 + 可选动作 + 内容区。
 *
 * 标题行由「有标题」**或**「给了 actions 插槽」任一条件渲染：动作必须总有地方放，
 * 否则像后台日志那种「无标题、动作在 #actions 里」的卡会整组控件被吞掉。
 */
withDefaults(defineProps<{ title?: string; subtitle?: string }>(), { title: '', subtitle: '' })
</script>

<template>
  <section class="card">
    <div v-if="title || $slots.actions" class="card-head">
      <div v-if="title" class="stack" style="gap: 0">
        <h2 class="title-m">{{ title }}</h2>
        <p v-if="subtitle" class="caption">{{ subtitle }}</p>
      </div>
      <span class="spacer" />
      <slot name="actions" />
    </div>
    <slot />
  </section>
</template>

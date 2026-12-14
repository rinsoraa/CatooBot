<script setup lang="ts">
/** 屏头：一屏只有一个 display 标题。 */
defineProps<{ title: string; subtitle?: string }>()
</script>

<template>
  <header class="page-head">
    <div class="page-head-text">
      <h1 class="display">{{ title }}</h1>
      <p v-if="subtitle" class="page-sub">{{ subtitle }}</p>
    </div>
    <span class="spacer" />
    <slot />
  </header>
</template>

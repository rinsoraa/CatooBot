<script setup lang="ts">
import { useQQAvatar } from '../composables/qqAvatar'

const photo = useQQAvatar()
</script>
<template>
  <span class="bot-avatar" aria-hidden="true" data-test="bot-avatar">
    <img v-if="photo" :src="photo" alt="" />
    <span v-else>罐</span>
  </span>
</template>
<style scoped>
.bot-avatar {
  width: var(--bot-avatar-size, 28px);
  height: var(--bot-avatar-size, 28px);
  flex: none;
  display: inline-grid;
  place-items: center;
  overflow: hidden;
  border-radius: var(--ct-radius-sm);
  background: var(--ct-honey-soft);
  color: var(--ct-ink);
  font-size: var(--ct-text-body-s);
  font-weight: var(--ct-weight-bold);
}
.bot-avatar img { width: 100%; height: 100%; object-fit: cover; }
</style>

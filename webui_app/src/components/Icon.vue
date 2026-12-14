<script setup lang="ts">
/** 线性图标（24×24，1.75 描边）——不用 emoji 当图标。 */
const props = withDefaults(defineProps<{ name: string; size?: number }>(), { size: 20 })

const paths: Record<string, string> = {
  home: 'M4 11.2 12 4l8 7.2V20a1 1 0 0 1-1 1h-4.5v-5.5h-5V21H5a1 1 0 0 1-1-1z',
  chat: 'M4 5.5h16v10.5H12l-5 3.5v-3.5H4z',
  profile: 'M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8ZM4.5 20c.7-3.6 3.8-5.5 7.5-5.5s6.8 1.9 7.5 5.5',
  memory: 'M12 3.5 20 7.5 12 11.5 4 7.5zM4 12l8 4 8-4M4 16.5l8 4 8-4',
  models: 'M8 4h8v3h3v8h-3v3H8v-3H5V7h3zM10 9h4v4h-4z',
  console: 'M4 5.5h16v13H4zM7.5 10l2.5 2-2.5 2M12 14.5h4.5',
  sun: 'M12 16.5a4.5 4.5 0 1 0 0-9 4.5 4.5 0 0 0 0 9ZM12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.2 5.2l1.4 1.4M17.4 17.4l1.4 1.4M18.8 5.2l-1.4 1.4M6.6 17.4l-1.4 1.4',
  moon: 'M19 14.5A7.5 7.5 0 0 1 9.5 5a7.5 7.5 0 1 0 9.5 9.5Z',
  refresh: 'M20 12a8 8 0 1 1-2.5-5.8M20 4v4h-4',
  search: 'M11 18a7 7 0 1 0 0-14 7 7 0 0 0 0 14ZM16 16l4 4',
  chevron: 'M6 9.5 12 15.5 18 9.5',
  close: 'M6 6l12 12M18 6 6 18',
  pause: 'M9 6v12M15 6v12',
  play: 'M8 5.5v13L19 12z',
  clock: 'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18ZM12 7.5V12l3 2',
  pin: 'M12 21s6.5-6 6.5-11a6.5 6.5 0 1 0-13 0C5.5 15 12 21 12 21ZM12 12.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5Z',
  dot: 'M12 17a5 5 0 1 0 0-10 5 5 0 0 0 0 10Z',
  tray: 'M4 5.5h16v9.5H4zM9.5 12 12 14.5 14.5 12M3 19.5h18',
  sliders: 'M5 8h5M14 8h5M5 16h9M18 16h1M9.5 8a2 2 0 1 1-4 0 2 2 0 0 1 4 0ZM20 16a2 2 0 1 1-4 0 2 2 0 0 1 4 0Z',
  leaf: 'M5 19c0-7 5-12 14-13 1 9-4 14-11 14M5 19c3-3 6-5 9-6',
  plug: 'M9 3.5v4M15 3.5v4M7 7.5h10v3a5 5 0 0 1-10 0zM12 15.5v5',
  users: 'M9 11a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7ZM2.5 20c.6-3.4 3.4-5 6.5-5s5.9 1.6 6.5 5M16 5.5a3 3 0 0 1 0 6M18.5 20c-.2-2.2-1-3.8-2.4-4.8',
  quote: 'M4 5.5h16v9.5H12l-4.5 3.5V15H4zM8.5 9h3M13 9h3',
  image: 'M4 5h16v14H4zM8.5 10.5a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3ZM4 16l5-4 4 3 3-2 4 3',
  gauge: 'M12 20a8 8 0 1 0-8-8M12 20h8M12 15.5 16 10',
  qq: 'M20 4 3 11l7 3 3 7zM10 14l3.5-3.5',
  plus: 'M12 5v14M5 12h14',
  smile: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM8 14c1.6 3 6.4 3 8 0M9 9.5v.5M15 9.5v.5',
  gear: 'M10 3h4l.6 2.5 1.5.9 2.5-.7 2 3.5-1.9 1.8v2l1.9 1.8-2 3.5-2.5-.7-1.5.9L14 21h-4l-.6-2.5-1.5-.9-2.5.7-2-3.5 1.9-1.8v-2L3.4 9.2l2-3.5 2.5.7 1.5-.9ZM15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0Z',
}

const path = paths[props.name] ?? paths.dot
</script>

<template>
  <svg
    :width="size"
    :height="size"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    stroke-width="1.75"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
  >
    <path :d="path" />
  </svg>
</template>


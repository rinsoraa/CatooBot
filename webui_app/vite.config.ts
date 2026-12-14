import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

/**
 * 桌面新前端独立构建。
 *
 * - `base: './'`：主应用由 Core 挂在 `/app/`，首启向导要能被壳当**本地嵌入资源**
 *   直接加载（`tauri://…/wizard.html`），绝对路径 `/app/assets/*` 在本地页面里会 404。
 *   相对路径两种场景都对：`/app/` → `/app/assets/*`；本地文件 → 同级 `assets/`。
 * - 两个入口：`index.html`（六屏主应用，由 Core 提供）+ `wizard.html`
 *   （首启向导 + 只读态，壳在 `initialized=false` 时本地加载，**不依赖 Core**）。
 * - `cacheDir` 放在本目录内：依赖装在 webui_app/node_modules，vite 缓存
 *   绝不写进旧 WebUI 的目录。
 * - 不配路径别名：源码统一相对路径 import，省掉 node 类型依赖。
 */
export default defineConfig({
  base: './',
  cacheDir: './.vite-cache',
  plugins: [vue()],
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    sourcemap: false,
    rollupOptions: {
      input: {
        main: 'index.html',
        wizard: 'wizard.html',
      },
    },
  },
})

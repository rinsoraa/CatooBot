// 必须先于任何读壳桥的模块：WebView2 下把消息通道装成 Tauri 同形的 invoke。
import '../shell/webview'
import { createApp } from 'vue'
import WizardRoot from './WizardRoot.vue'
import '../styles/tokens.css'
import '../styles/base.css'

/**
 * 首启向导入口（`wizard.html`）——**不 import 任何 Core API 模块**。
 *
 * 壳在 `initialized=false` 时直接加载这份本地页面（`tauri://…/wizard.html`），
 * 七个命令全走 IPC，所以 Core 的 Web 端口被占、Core 没起来也不影响向导。
 * 同一入口还承载「只读态」：本实例要用的 Web 端口被别的实例占着且已初始化时，壳用
 * `?mode=readonly` 或注入 `window.__CATOO_WIZARD__` 打开它。
 */
createApp(WizardRoot).mount('#wizard')

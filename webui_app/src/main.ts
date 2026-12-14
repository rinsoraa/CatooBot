// 必须先于任何读壳桥的模块：WebView2 下把消息通道装成 Tauri 同形的 invoke。
import './shell/webview'
import { loadShellCaps } from './shell/caps'
import { createApp } from 'vue'
import App from './App.vue'
import { router } from './router'
import './styles/tokens.css'
import './styles/base.css'

createApp(App).use(router).mount('#app')

// 能力声明是异步读的（壳回包才作数）：先不阻塞挂载，读到后 buttons 自己会出现。
void loadShellCaps()

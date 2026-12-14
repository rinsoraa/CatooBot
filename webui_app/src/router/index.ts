import { createRouter, createWebHistory } from 'vue-router'
import { auth } from '../auth'
import { setup } from '../setup'

export const router = createRouter({
  history: createWebHistory('/app/'),
  routes: [
    { path: '/', name: 'home', component: () => import('../views/HomeView.vue') },
    { path: '/chat', name: 'chat', component: () => import('../views/ChatView.vue') },
    { path: '/messages', name: 'messages', component: () => import('../views/MessagesView.vue') },
    { path: '/profile', name: 'profile', component: () => import('../views/ProfileView.vue') },
    { path: '/memory', name: 'memory', component: () => import('../views/MemoryView.vue') },
    { path: '/models', name: 'models', component: () => import('../views/ModelsView.vue') },
    { path: '/console', name: 'console', component: () => import('../views/ConsoleView.vue') },
    // 补充八页：原生页里六页没有的内容，实现放在 /app/ 内（不切 WPF 页）
    { path: '/sandbox', name: 'sandbox', component: () => import('../views/SandboxView.vue') },
    { path: '/plugins', name: 'plugins', component: () => import('../views/PluginsView.vue') },
    { path: '/relations', name: 'relations', component: () => import('../views/RelationsView.vue') },
    { path: '/slang', name: 'slang', component: () => import('../views/SlangView.vue') },
    { path: '/stickers', name: 'stickers', component: () => import('../views/StickersView.vue') },
    { path: '/qq', name: 'qq', component: () => import('../views/QqView.vue') },
    { path: '/self', name: 'self', component: () => import('../views/SelfView.vue') },
    { path: '/settings', name: 'settings', component: () => import('../views/SettingsView.vue') },
    { path: '/welcome', name: 'welcome', component: () => import('../views/WelcomeView.vue') },
    { path: '/:pathMatch(.*)*', redirect: '/' },
  ],
})

router.beforeEach((to) => {
  if (!auth.ready) return true
  if (!auth.authed && to.name !== 'login') return { name: 'home' }
  // 新装（壳说 initialized=false）时锁在向导里，六屏一律不让进
  if (setup.ready && !setup.initialized && to.name !== 'welcome') return { name: 'welcome' }
  return true
})

<script setup lang="ts">
/**
 * 左侧一级导航：**三段 15 项**，按用户任务排，不按后端接口排。
 *
 *   日常（4）：罐头在干嘛 / 聊天 / 消息 / QQ 连接
 *   角色（6）：罐头档案 / 记忆 / 关系 / 生活 / 说话习惯 / 表情包
 *   管理（5）：模型服务 / 能力与插件 / 设置 / 后台日志 / 本体与功能状态
 *
 * 「聊天」是软件内的第一方私聊入口（只有主人一个会话），「消息」只回看 QQ 那边的记录、不能发
 * （维护者 2026-11-25 定：原「聊天」改名「消息」并去掉发送能力，另加「聊天」页）。两项分工不同，
 * 不要合并成一个入口。
 *
 * 「服务与设置」这一项已经取消（维护者 2026-11-24 定）：NapCat 控制与扫码归「QQ 连接」、
 * Bot 启停归「设置」。那两件事在 S3 落地前，这里**不留**悬空入口。
 *
 * 每一项都是一条前端路由，不切原生 WPF 页——切过去会把主内容区从 WebView2 拿走，栏和主题都会断。
 * 折叠态（innerWidth < 1180）只留图标，靠 `title` 悬浮提示认项；分组用小横线保留。
 */
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import Icon from './Icon.vue'
import BotAvatar from './BotAvatar.vue'
import StatusDotInline from './StatusDot.vue'
import { toggleTheme, theme, themeLabel } from '../composables/theme'
import { tray, trayHint } from '../composables/tray'
import { auth } from '../auth'

defineProps<{ collapsed: boolean; connected: boolean; version: string }>()

const route = useRoute()

interface NavItem {
  to: string
  name: string
  label: string
  icon: string
}

/** 三段 14 项（顺序即维护者定的顺序）。 */
const sections: { key: string; label: string; items: NavItem[] }[] = [
  {
    key: 'daily',
    label: '日常',
    items: [
      { to: '/', name: 'home', label: '罐头在干嘛', icon: 'home' },
      { to: '/chat', name: 'chat', label: '聊天', icon: 'chat' },
      { to: '/messages', name: 'messages', label: '消息', icon: 'quote' },
      { to: '/qq', name: 'qq', label: 'QQ 连接', icon: 'qq' },
    ],
  },
  {
    key: 'character',
    label: '角色',
    items: [
      { to: '/profile', name: 'profile', label: '罐头档案', icon: 'profile' },
      { to: '/memory', name: 'memory', label: '记忆', icon: 'memory' },
      { to: '/relations', name: 'relations', label: '关系', icon: 'users' },
      { to: '/sandbox', name: 'sandbox', label: '生活', icon: 'leaf' },
      { to: '/slang', name: 'slang', label: '说话习惯', icon: 'quote' },
      { to: '/stickers', name: 'stickers', label: '表情包', icon: 'image' },
    ],
  },
  {
    key: 'admin',
    label: '管理',
    items: [
      { to: '/models', name: 'models', label: '模型服务', icon: 'models' },
      { to: '/plugins', name: 'plugins', label: '能力与插件', icon: 'plug' },
      { to: '/settings', name: 'settings', label: '设置', icon: 'gear' },
      { to: '/console', name: 'console', label: '后台日志', icon: 'console' },
      { to: '/self', name: 'self', label: '本体与功能状态', icon: 'gauge' },
    ],
  },
]

const activeName = computed(() => (route.name as string) || 'home')
</script>

<template>
  <nav class="rail" :class="{ collapsed }" aria-label="主导航">
    <div class="brand">
      <BotAvatar />
      <span v-if="!collapsed" class="brand-name">罐头</span>
    </div>

    <ul class="nav-list">
      <template v-for="section in sections" :key="section.key">
        <li class="nav-section">
          <span v-if="!collapsed" class="nav-section-label">{{ section.label }}</span>
          <span v-else class="nav-section-rule" aria-hidden="true" />
        </li>
        <li v-for="item in section.items" :key="item.to">
          <RouterLink
            :to="item.to"
            class="nav-item"
            :class="{ active: activeName === item.name }"
            :title="item.label"
            :data-test="`nav-${item.name}`"
          >
            <Icon :name="item.icon" :size="20" />
            <span v-if="!collapsed" class="nav-label">{{ item.label }}</span>
          </RouterLink>
        </li>
      </template>
    </ul>

    <span class="spacer" />

    <div class="rail-foot">
      <button
        class="nav-item"
        type="button"
        :title="`主题：${themeLabel(theme)}（点击切换）`"
        data-test="theme-toggle"
        @click="toggleTheme"
      >
        <Icon :name="theme === 'home' ? 'sun' : 'moon'" :size="20" />
        <span v-if="!collapsed" class="nav-label">{{ theme === 'home' ? '宅家' : '深夜' }}</span>
      </button>
      <div class="rail-status" :title="connected ? '服务连接正常' : '读不到运行时状态'">
        <StatusDotInline :connected="connected" />
        <span v-if="!collapsed" class="caption">{{ connected ? '已连接' : '未连接' }}</span>
      </div>
      <div v-if="!collapsed" class="caption faint">
        {{ auth.username || 'admin' }} · {{ version || '—' }}
      </div>
      <div
        v-if="tray.available && !collapsed"
        class="rail-tray"
        :title="trayHint()"
        data-test="rail-tray"
      >
        <Icon name="tray" :size="12" />
        <span class="caption faint">{{ tray.closeToTray ? '关窗口收进托盘' : '有托盘' }}</span>
      </div>
    </div>
  </nav>
</template>

<style scoped>
.rail {
  width: var(--ct-rail-width);
  flex: none;
  height: 100vh;
  position: sticky;
  top: 0;
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-2);
  padding: var(--ct-space-3) var(--ct-space-2);
  background: var(--ct-bg-soft);
  border-right: 1px solid var(--ct-border);
  z-index: var(--ct-z-rail);
  transition: width var(--ct-dur) var(--ct-ease);
}
.rail.collapsed {
  width: var(--ct-rail-width-collapsed);
  align-items: center;
}
.brand {
  display: flex;
  align-items: center;
  gap: var(--ct-space-2);
  padding: var(--ct-space-1) var(--ct-space-3);
  margin-bottom: var(--ct-space-1);
}
.brand-name {
  font-size: var(--ct-text-title-m);
  font-weight: var(--ct-weight-bold);
}
.nav-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
  width: 100%;
  /* 14 项 + 3 个分组标题在 713px 高的小窗里刚好塞不下：让导航自己滚，页脚始终可见 */
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
}
/* 分组标题：展开态是小字，折叠态换成一条发丝线，保留分组感又不占宽 */
.nav-section {
  display: flex;
  align-items: center;
  padding: var(--ct-space-2) var(--ct-space-3) 2px;
}
.nav-section:first-child {
  padding-top: 0;
}
.nav-section-label {
  font-size: var(--ct-text-caption);
  font-weight: var(--ct-weight-medium);
  color: var(--ct-ink-faint);
  letter-spacing: 0.04em;
}
.nav-section-rule {
  display: block;
  width: 100%;
  height: 1px;
  background: var(--ct-border);
}
.nav-item {
  display: flex;
  align-items: center;
  gap: var(--ct-space-3);
  width: 100%;
  /* 整栏要在 713px 的内容高度里全部露出（不靠滚），所以纵向只留 3px */
  padding: 3px var(--ct-space-3);
  border: none;
  border-radius: var(--ct-radius-md);
  background: transparent;
  color: var(--ct-ink-muted);
  font-size: var(--ct-text-body-s);
  font-weight: var(--ct-weight-medium);
  cursor: pointer;
  text-decoration: none;
  text-align: left;
  transition: background-color var(--ct-dur-fast) var(--ct-ease),
    color var(--ct-dur-fast) var(--ct-ease);
}
.nav-item:hover {
  background: var(--ct-bg);
  color: var(--ct-ink);
}
.nav-item.active {
  background: var(--ct-honey-soft);
  color: var(--ct-ink);
  box-shadow: inset 3px 0 0 var(--ct-honey);
}
.rail.collapsed .nav-item {
  justify-content: center;
  padding: var(--ct-space-2);
}
.nav-label {
  white-space: nowrap;
}
.rail-foot {
  display: flex;
  flex-direction: column;
  gap: var(--ct-space-1);
  width: 100%;
  padding: var(--ct-space-1) var(--ct-space-3) 0;
  border-top: 1px solid var(--ct-border);
}
.rail.collapsed .rail-foot {
  align-items: center;
  padding-left: 0;
  padding-right: 0;
}
.rail-status {
  display: flex;
  align-items: center;
  gap: var(--ct-space-2);
  padding: var(--ct-space-1) 0;
}
.rail-tray {
  display: flex;
  align-items: center;
  gap: var(--ct-space-1);
  padding: var(--ct-space-1) 0;
  color: var(--ct-ink-faint);
}
</style>

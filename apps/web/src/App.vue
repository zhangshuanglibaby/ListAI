<script setup lang="ts">
import { onMounted, ref } from 'vue'
import {
  fetchHealth,
  fetchSession,
  login,
  logout,
  type ServiceState,
  type SessionInfo,
} from './api'

const state = ref<ServiceState>('checking')
const message = ref('正在检查本地服务状态…')
const lastChecked = ref('')

const session = ref<SessionInfo | null>(null)
const sessionChecked = ref(false)
const sessionMessage = ref('')
const username = ref('')
const password = ref('')
const loginError = ref('')
const submitting = ref(false)

const STATUS_LABEL: Record<ServiceState, string> = {
  checking: '检查中',
  available: '可用',
  unavailable: '暂不可用',
}

async function refreshHealth() {
  const result = await fetchHealth()
  state.value = result.state
  message.value =
    result.state === 'available'
      ? '本地应用可用：API 与 PostgreSQL 均已就绪。'
      : '暂不可用：无法连接本地服务或数据库，请确认服务已启动后点击刷新重查。'
  lastChecked.value = new Date().toLocaleString('zh-CN')
}

async function refreshSession() {
  session.value = await fetchSession()
  sessionChecked.value = true
}

async function refresh() {
  state.value = 'checking'
  message.value = '正在检查本地服务状态…'
  await Promise.all([refreshHealth(), refreshSession()])
}

async function submitLogin() {
  if (submitting.value) return
  submitting.value = true
  loginError.value = ''
  const outcome = await login(username.value, password.value)
  // 提交后立即清空密码输入框，任何情况下都不保留明文密码
  password.value = ''
  submitting.value = false
  if (outcome.ok) {
    session.value = outcome.session
    sessionChecked.value = true
    sessionMessage.value = ''
    username.value = ''
    return
  }
  loginError.value = outcome.message
}

async function submitLogout() {
  const current = session.value
  if (!current) return
  const revoked = await logout(current.csrf_token)
  password.value = ''
  username.value = ''
  if (revoked) {
    session.value = null
    sessionMessage.value = '已退出登录，请重新登录。'
    return
  }
  const remaining = await fetchSession()
  session.value = remaining
  sessionMessage.value = remaining
    ? '退出未成功，请重试。'
    : '会话已失效，请重新登录。'
}

onMounted(() => {
  void refresh()
})
</script>

<template>
  <main class="page">
    <h1>ListAI 本地运行状态</h1>
    <p class="lead">仅用于确认本地应用与数据库是否就绪，不连接店铺、外部模型或云服务。</p>

    <section class="card" :data-status="state">
      <span class="label">当前状态</span>
      <strong data-testid="overall-status" :data-status="state" aria-live="polite">
        {{ STATUS_LABEL[state] }}
      </strong>
      <p class="message" data-testid="status-message">{{ message }}</p>
      <p v-if="lastChecked" class="meta">最近检查：{{ lastChecked }}</p>
      <button type="button" :disabled="state === 'checking'" @click="refresh">刷新重查</button>
    </section>

    <section v-if="session" class="card" data-testid="session-card">
      <span class="label">当前会话</span>
      <strong data-testid="session-username">{{ session.username }}</strong>
      <p class="message">已登录 admin 会话，可访问受保护页面。</p>
      <p v-if="session.expires_at" class="meta">有效期至：{{ session.expires_at }}</p>
      <button type="button" data-testid="logout-button" @click="submitLogout">退出登录</button>
    </section>

    <section v-else class="card" data-testid="login-card">
      <span class="label">管理员登录</span>
      <form class="login-form" @submit.prevent="submitLogin">
        <label class="field">
          <span>用户名</span>
          <input
            v-model="username"
            name="username"
            type="text"
            autocomplete="username"
            placeholder="admin"
            data-testid="login-username"
          />
        </label>
        <label class="field">
          <span>密码</span>
          <input
            v-model="password"
            name="password"
            type="password"
            autocomplete="current-password"
            data-testid="login-password"
          />
        </label>
        <button
          type="submit"
          :disabled="submitting || !sessionChecked"
          data-testid="login-submit"
        >
          登录
        </button>
      </form>
      <p v-if="loginError" class="error" role="alert" data-testid="login-error">
        {{ loginError }}
      </p>
      <p v-if="!sessionChecked" class="meta">正在检查会话状态…</p>
      <p v-if="sessionMessage" class="meta">{{ sessionMessage }}</p>
    </section>
  </main>
</template>

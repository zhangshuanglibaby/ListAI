<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  createDemo,
  fetchHealth,
  fetchScopes,
  fetchSession,
  fetchSettings,
  fetchWorkbench,
  login,
  logout,
  resetDemo,
  type ModuleItem,
  type ResetResult,
  type ScopeItem,
  type ServiceState,
  type SessionInfo,
  type SettingsPayload,
  type WorkbenchPayload,
} from './api'

const NAV_COLLAPSED_KEY = 'listai.pref.navCollapsed'
const SCOPE_KEY = 'listai.pref.scopeId'

function readPreference(key: string): string {
  try {
    if (typeof localStorage === 'undefined') return ''
    return localStorage.getItem(key) ?? ''
  } catch {
    return ''
  }
}

function writePreference(key: string, value: string): void {
  try {
    if (typeof localStorage === 'undefined') return
    localStorage.setItem(key, value)
  } catch {
    // 偏好写入失败不影响功能
  }
}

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

const workbench = ref<WorkbenchPayload | null>(null)
const modules = ref<ModuleItem[]>([])
const settings = ref<SettingsPayload | null>(null)
const scopes = ref<ScopeItem[]>([])
const snapshotLoading = ref(false)
const snapshotError = ref('')
const activeModule = ref('workspace')
const navCollapsed = ref(false)
const assistantOpen = ref(false)

const demoName = ref('')
const demoBusy = ref(false)
const demoError = ref('')
const demoMessage = ref('')
const demoNameInput = ref<HTMLInputElement | null>(null)

const resetPreview = ref<ResetResult | null>(null)
const resetBusy = ref(false)
const resetError = ref('')
const resetMessage = ref('')

const STATUS_LABEL: Record<ServiceState, string> = {
  checking: '检查中',
  available: '可用',
  unavailable: '暂不可用',
}

const currentScope = computed<ScopeItem | null>(() => workbench.value?.scope ?? null)
const currentScopeId = computed<string>(() => workbench.value?.scope_id ?? '')
const activeModuleItem = computed<ModuleItem | null>(
  () => modules.value.find((item) => item.key === activeModule.value) ?? null,
)
const breadcrumbTrail = computed<string[]>(() => [
  '工作台',
  activeModuleItem.value?.name ?? '工作台',
])
const isDemoScope = computed<boolean>(() => currentScope.value?.kind === 'demo')
const todoTotal = computed<number>(() => workbench.value?.todos?.total ?? 0)
const todoItems = computed<unknown[]>(() => workbench.value?.todos?.items ?? [])
const samples = computed<string[]>(() => workbench.value?.samples ?? [])
const emptyActions = computed<string[]>(
  () => workbench.value?.empty_state?.actions ?? [],
)

function formatTodo(item: unknown): string {
  if (typeof item === 'string') return item
  try {
    return JSON.stringify(item)
  } catch {
    return ''
  }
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

// 快照请求序号：只允许最新一次请求写入界面，较慢的旧响应不得覆盖新范围
let snapshotSeq = 0

function clearProtected() {
  // 使仍在途中的快照请求失效，避免退出或会话失效后旧响应重新填充受保护数据
  snapshotSeq += 1
  workbench.value = null
  modules.value = []
  settings.value = null
  scopes.value = []
  snapshotError.value = ''
  resetPreview.value = null
  resetError.value = ''
  resetMessage.value = ''
  demoError.value = ''
  demoMessage.value = ''
}

async function loadSettings() {
  const result = await fetchSettings()
  settings.value = result.ok ? result.data : null
}

async function refreshScopes() {
  const result = await fetchScopes()
  scopes.value = result.ok ? (result.data.scopes ?? []) : []
}

function applySnapshot(payload: WorkbenchPayload) {
  workbench.value = payload
  modules.value = Array.isArray(payload.modules) ? payload.modules : []
  writePreference(SCOPE_KEY, payload.scope_id)
}

async function loadSnapshot(scopeId?: string | null) {
  const requested = (scopeId ?? '').trim()
  const seq = ++snapshotSeq
  snapshotLoading.value = true
  snapshotError.value = ''
  // 切换范围时先清空旧范围快照与提示，避免展示过期范围信息
  workbench.value = null
  modules.value = []
  resetPreview.value = null
  resetError.value = ''
  resetMessage.value = ''
  demoError.value = ''
  demoMessage.value = ''

  const result = await fetchWorkbench(requested || null)
  // 期间已发起更新的请求时丢弃本次过期响应，不写入任何状态
  if (seq !== snapshotSeq) return
  if (result.ok) {
    snapshotLoading.value = false
    applySnapshot(result.data)
    return
  }

  if (requested) {
    // 范围不存在或不可用时回退到默认范围，并清除失效偏好
    writePreference(SCOPE_KEY, '')
    const fallback = await fetchWorkbench(null)
    if (seq !== snapshotSeq) return
    snapshotLoading.value = false
    if (fallback.ok) {
      applySnapshot(fallback.data)
      return
    }
    snapshotError.value = fallback.message
    return
  }

  snapshotLoading.value = false
  snapshotError.value = result.message
}

async function loadProtected() {
  await Promise.all([loadSettings(), refreshScopes()])
  await loadSnapshot(readPreference(SCOPE_KEY))
}

async function refresh() {
  state.value = 'checking'
  message.value = '正在检查本地服务状态…'
  await Promise.all([refreshHealth(), refreshSession()])
  if (session.value) {
    await loadProtected()
  } else {
    clearProtected()
  }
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
    await loadProtected()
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
    clearProtected()
    return
  }
  const remaining = await fetchSession()
  session.value = remaining
  sessionMessage.value = remaining
    ? '退出未成功，请重试。'
    : '会话已失效，请重新登录。'
  if (!remaining) {
    clearProtected()
  }
}

function selectModule(key: string) {
  activeModule.value = key
}

function toggleNav() {
  navCollapsed.value = !navCollapsed.value
  writePreference(NAV_COLLAPSED_KEY, navCollapsed.value ? '1' : '0')
}

function toggleAssistant() {
  assistantOpen.value = !assistantOpen.value
}

function onScopeChange(event: Event) {
  const target = event.target as HTMLSelectElement | null
  if (!target) return
  void loadSnapshot(target.value)
}

function reloadCurrentScope() {
  void loadSnapshot(currentScopeId.value || null)
}

function focusDemoForm() {
  activeModule.value = 'workspace'
  demoNameInput.value?.focus()
}

async function submitCreateDemo() {
  const current = session.value
  const name = demoName.value.trim()
  if (!current) return
  if (!name) {
    demoError.value = '请填写演示实例名称。'
    return
  }
  demoBusy.value = true
  demoError.value = ''
  demoMessage.value = ''
  const result = await createDemo(name, current.csrf_token)
  demoBusy.value = false
  if (!result.ok) {
    demoError.value = result.message
    return
  }
  demoName.value = ''
  const created = result.data
  const notice = `已创建演示实例 ${created.demo_id}，范围 ${created.scope_id}，样例文件 ${created.sample_manifest.count} 个。`
  await refreshScopes()
  await loadSnapshot(created.scope_id)
  // 快照切换完成后才提示，且仅当界面仍停留在刚创建的范围时展示
  if (currentScopeId.value === created.scope_id) {
    demoMessage.value = notice
  }
}

async function requestResetPreview() {
  const current = session.value
  const demoId = currentScope.value?.demo_id
  if (!current || !demoId) return
  resetBusy.value = true
  resetError.value = ''
  resetMessage.value = ''
  const result = await resetDemo(demoId, { confirm: false }, current.csrf_token)
  resetBusy.value = false
  if (!result.ok) {
    resetError.value = result.message
    return
  }
  resetPreview.value = result.data
}

async function confirmReset() {
  const current = session.value
  const demoId = currentScope.value?.demo_id
  const scopeId = currentScopeId.value
  if (!current || !demoId || !scopeId) return
  resetBusy.value = true
  resetError.value = ''
  const result = await resetDemo(
    demoId,
    { confirm: true, scope_id: scopeId },
    current.csrf_token,
  )
  resetBusy.value = false
  if (!result.ok) {
    resetError.value = result.message
    return
  }
  resetPreview.value = null
  const reloadedScope = result.data.scope_id
  // 重新读取服务端快照后再提示结果，避免展示旧范围信息
  await loadSnapshot(reloadedScope)
  if (currentScopeId.value === reloadedScope) {
    resetMessage.value = `已重置范围 ${reloadedScope}，实例本身保留。`
  }
}

function cancelReset() {
  resetPreview.value = null
  resetError.value = ''
}

onMounted(() => {
  navCollapsed.value = readPreference(NAV_COLLAPSED_KEY) === '1'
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

    <div v-if="session" class="workbench" data-testid="workbench">
      <nav class="sidebar" :data-collapsed="navCollapsed ? 'true' : 'false'">
        <div class="sidebar-head">
          <strong class="sidebar-title">导航</strong>
          <button type="button" data-testid="nav-toggle" @click="toggleNav">
            {{ navCollapsed ? '展开导航' : '折叠导航' }}
          </button>
        </div>
        <ul v-show="!navCollapsed" class="module-list">
          <li v-for="item in modules" :key="item.key">
            <button
              type="button"
              class="module-button"
              :data-enabled="item.enabled ? 'true' : 'false'"
              :data-testid="'module-' + item.key"
              :aria-current="item.key === activeModule ? 'true' : 'false'"
              @click="selectModule(item.key)"
            >
              <span class="module-name">{{ item.name }}</span>
              <span v-if="!item.enabled" class="badge">未启用</span>
            </button>
          </li>
        </ul>
        <button type="button" data-testid="assistant-entry" @click="toggleAssistant">
          助手入口
        </button>
      </nav>

      <section class="content">
        <nav class="breadcrumbs" aria-label="面包屑" data-testid="breadcrumbs">
          <button type="button" class="crumb" @click="selectModule('workspace')">
            {{ breadcrumbTrail[0] }}
          </button>
          <span class="crumb" data-testid="breadcrumb-module">{{ breadcrumbTrail[1] }}</span>
          <span class="crumb scope-crumb" data-testid="breadcrumb-scope">
            当前范围：{{ currentScope?.name ?? '未选择' }}
          </span>
        </nav>

        <div class="scope-bar">
          <label class="field">
            <span>切换范围</span>
            <select
              :value="currentScopeId"
              data-testid="scope-select"
              @change="onScopeChange"
            >
              <option v-for="item in scopes" :key="item.scope_id" :value="item.scope_id">
                {{ item.name }}（{{ item.kind === 'demo' ? '演示实例' : '普通范围' }}）
              </option>
            </select>
          </label>
          <button
            type="button"
            data-testid="scope-refresh"
            :disabled="snapshotLoading"
            @click="reloadCurrentScope"
          >
            刷新范围快照
          </button>
        </div>

        <p v-if="snapshotLoading" class="meta" data-testid="snapshot-loading">
          正在读取范围快照…
        </p>
        <p v-else-if="snapshotError" class="error" role="alert" data-testid="snapshot-error">
          {{ snapshotError }}
        </p>

        <template v-else-if="workbench">
          <section v-if="activeModule === 'settings'" class="card" data-testid="settings-panel">
            <span class="label">设置</span>
            <h2>模拟站点与规则来源</h2>
            <dl class="settings-list">
              <div>
                <dt>站点模式</dt>
                <dd data-testid="store-mode">{{ settings?.store.mode ?? '—' }}</dd>
              </div>
              <div>
                <dt>市场</dt>
                <dd data-testid="store-market">{{ settings?.store.market ?? '—' }}</dd>
              </div>
              <div>
                <dt>语言</dt>
                <dd data-testid="store-language">{{ settings?.store.language ?? '—' }}</dd>
              </div>
              <div>
                <dt>货币</dt>
                <dd data-testid="store-currency">{{ settings?.store.currency ?? '—' }}</dd>
              </div>
              <div>
                <dt>模型模式</dt>
                <dd data-testid="model-mode">{{ settings?.model.mode ?? '—' }}</dd>
              </div>
              <div>
                <dt>规则来源</dt>
                <dd data-testid="rules-source">{{ settings?.rules_source ?? '—' }}</dd>
              </div>
            </dl>
            <p class="meta">
              本页只显示固定的模拟美国站，不收集店铺域名、令牌或任何绑定凭据，也不提供店铺连接入口。
            </p>
          </section>

          <section
            v-else-if="activeModuleItem && !activeModuleItem.enabled"
            class="card"
            data-testid="module-disabled"
          >
            <span class="label">未启用</span>
            <h2>{{ activeModuleItem.name }}</h2>
            <p class="message">该模块在当前任务中未启用，不提供任何数据。</p>
            <p v-if="activeModuleItem.description" class="meta">
              {{ activeModuleItem.description }}
            </p>
          </section>

          <section v-else class="card" data-testid="workspace-panel">
            <span class="label">当前范围</span>
            <h2 data-testid="current-scope-name">
              {{ currentScope?.name ?? currentScopeId }}
            </h2>
            <p class="meta" data-testid="current-scope-id">范围标识：{{ currentScopeId }}</p>

            <h3>待办</h3>
            <p data-testid="todo-total">待办数：{{ todoTotal }}</p>
            <ul v-if="todoItems.length" class="plain-list">
              <li v-for="(item, index) in todoItems" :key="index">
                {{ formatTodo(item) }}
              </li>
            </ul>
            <div v-else class="empty-state" data-testid="empty-state">
              <p class="message">当前范围没有待办。可以导入本地商品资料，或初始化一个演示实例。</p>
              <div class="empty-actions">
                <button
                  v-if="emptyActions.includes('import')"
                  type="button"
                  data-testid="empty-import"
                  @click="selectModule('products')"
                >
                  前往导入
                </button>
                <button
                  v-if="emptyActions.includes('demo')"
                  type="button"
                  data-testid="empty-demo"
                  @click="focusDemoForm"
                >
                  初始化演示实例
                </button>
              </div>
            </div>

            <h3>本地样例清单</h3>
            <p v-if="!samples.length" class="meta" data-testid="samples-empty">
              当前范围没有样例清单。
            </p>
            <ul v-else class="plain-list" data-testid="sample-list">
              <li v-for="file in samples" :key="file">{{ file }}</li>
            </ul>
            <p class="meta">样例只在导入任务中接入，不会直接写入已审批商品。</p>

            <h3>初始化演示实例</h3>
            <form class="demo-form" @submit.prevent="submitCreateDemo">
              <label class="field">
                <span>演示实例名称</span>
                <input
                  ref="demoNameInput"
                  v-model="demoName"
                  type="text"
                  data-testid="demo-name"
                  placeholder="例如：演示实例 A"
                />
              </label>
              <button type="submit" :disabled="demoBusy" data-testid="demo-create">
                创建演示实例
              </button>
            </form>
            <p v-if="demoError" class="error" role="alert" data-testid="demo-error">
              {{ demoError }}
            </p>
            <p v-if="demoMessage" class="meta" data-testid="demo-message">{{ demoMessage }}</p>

            <div v-if="isDemoScope" class="reset-block">
              <h3>重置演示实例</h3>
              <p class="meta">重置只清空该演示实例范围内的数据，实例本身保留。</p>
              <button
                type="button"
                data-testid="reset-preview"
                :disabled="resetBusy"
                @click="requestResetPreview"
              >
                查看影响范围
              </button>
              <div v-if="resetPreview" class="impact" data-testid="reset-impact">
                <p class="message">确认后将清理以下数据：</p>
                <ul class="plain-list">
                  <li v-for="(value, key) in resetPreview.impact" :key="key">
                    {{ key }}：{{ value }}
                  </li>
                </ul>
                <button
                  type="button"
                  data-testid="reset-confirm"
                  :disabled="resetBusy"
                  @click="confirmReset"
                >
                  确认重置
                </button>
                <button
                  type="button"
                  data-testid="reset-cancel"
                  :disabled="resetBusy"
                  @click="cancelReset"
                >
                  取消
                </button>
              </div>
              <p v-if="resetError" class="error" role="alert" data-testid="reset-error">
                {{ resetError }}
              </p>
              <p v-if="resetMessage" class="meta" data-testid="reset-message">
                {{ resetMessage }}
              </p>
            </div>
          </section>
        </template>

        <section v-if="assistantOpen" class="card assistant" data-testid="assistant-panel">
          <span class="label">助手入口</span>
          <p class="message">助手仅查询和提议；当前任务未启用助手能力，不会生成任何结论。</p>
          <p class="meta">当前范围：{{ currentScope?.name ?? '未选择' }}</p>
          <button type="button" @click="toggleAssistant">收起助手</button>
        </section>
      </section>
    </div>
  </main>
</template>

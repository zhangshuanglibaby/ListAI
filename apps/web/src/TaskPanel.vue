<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  cancelTask,
  enqueueProfileCheck,
  fetchTask,
  fetchTasks,
  openTaskEvents,
  retryTask,
  type Product,
  type TaskEvent,
  type TaskItem,
} from './api'

const props = defineProps<{
  scopeId: string
  csrfToken: string
  products?: Product[]
  failedCount?: number
}>()

// 任务状态变化会影响工作台计数：通知外层重新读取工作台摘要
const emit = defineEmits<{ (event: 'tasks-changed'): void }>()

function notifyTasksChanged(): void {
  emit('tasks-changed')
}

const items = ref<TaskItem[]>([])
const nextCursor = ref<string | null>(null)
const statusFilter = ref('')
const loading = ref(false)
const busy = ref(false)
const error = ref('')
const message = ref('')
const selectedProductId = ref('')
const detail = ref<TaskItem | null>(null)
const detailError = ref('')
const events = ref<TaskEvent[]>([])
const streamState = ref<'idle' | 'connected' | 'interrupted'>('idle')
const lastEventId = ref(0)

let source: EventSource | null = null
let pollTimer: ReturnType<typeof setInterval> | null = null
let reconnectTimer: ReturnType<typeof setTimeout> | null = null
let activeDetailTaskId = ''
let reconnectAttempts = 0

const TERMINAL_STATUSES = new Set(['SUCCEEDED', 'FAILED', 'CANCELLED'])
const POLL_INTERVAL_MS = 1500
const MAX_RECONNECT_ATTEMPTS = 3

function isTerminal(status: string): boolean {
  return TERMINAL_STATUSES.has(status)
}

const STATUS_LABEL: Record<string, string> = {
  PENDING: '排队中',
  RUNNING: '运行中',
  WAITING_HUMAN: '等待人工确认',
  SUCCEEDED: '成功',
  FAILED: '失败',
  CANCELLED: '已取消',
}

// 每个状态都给出文字原因与下一步，不只靠颜色区分
const STATUS_REASON: Record<string, string> = {
  PENDING: '任务已受理，尚未被 Worker 领取。',
  RUNNING: 'Worker 正在执行检查，持有租约。',
  WAITING_HUMAN: '检查需要人工确认后才能继续。',
  SUCCEEDED: '检查已完成，结果已写入任务记录。',
  FAILED: '任务未完成，业务结果未写入。',
  CANCELLED: '任务已被取消，不再写回任何结果。',
}

const STATUS_NEXT: Record<string, string> = {
  PENDING: '下一步：等待执行；刷新或关闭页面不影响执行。',
  RUNNING: '下一步：等待结果；可在任务详情查看事件。',
  WAITING_HUMAN: '下一步：请在审核流程中完成人工确认。',
  SUCCEEDED: '下一步：无需操作，可查看检查结果。',
  FAILED: '下一步：可重试的任务请点重试；不可重试请先修正数据。',
  CANCELLED: '下一步：如需重新检查，请重新提交。',
}

const EVENT_TYPE_LABEL: Record<string, string> = {
  node_finished: '节点完成',
  waiting_human: '等待人工',
  failed: '失败',
  completed: '完成',
}

const selectableProducts = computed<Product[]>(() => props.products ?? [])
const selectedProduct = computed<Product | null>(
  () =>
    selectableProducts.value.find(
      (item) => item.product_id === selectedProductId.value,
    ) ?? null,
)

function statusLabel(status: string): string {
  return STATUS_LABEL[status] ?? status
}

function statusReason(status: string): string {
  return STATUS_REASON[status] ?? '未知状态，请刷新后重试。'
}

function statusNext(status: string): string {
  return STATUS_NEXT[status] ?? '下一步：请刷新任务列表。'
}

function eventLabel(type: string): string {
  return EVENT_TYPE_LABEL[type] ?? type
}

function stopPolling(): void {
  if (pollTimer !== null) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

function closeStream(): void {
  if (reconnectTimer !== null) {
    clearTimeout(reconnectTimer)
    reconnectTimer = null
  }
  if (source) {
    source.close()
    source = null
  }
  if (streamState.value === 'connected') {
    streamState.value = 'idle'
  }
}

// 持续断线时退化为轮询任务快照：终态立即停止，不把断线写成业务失败。
function startPolling(taskId: string): void {
  if (isTerminal(detail.value?.status ?? '')) {
    stopPolling()
    return
  }
  stopPolling()
  pollTimer = setInterval(() => {
    if (activeDetailTaskId !== taskId) {
      stopPolling()
      return
    }
    void refreshDetail(taskId)
  }, POLL_INTERVAL_MS)
}

async function loadTasks(): Promise<void> {
  loading.value = true
  error.value = ''
  const result = await fetchTasks({
    scopeId: props.scopeId || null,
    status: statusFilter.value || null,
  })
  loading.value = false
  if (!result.ok) {
    error.value = result.message
    items.value = []
    nextCursor.value = null
  } else {
    items.value = result.data.items ?? []
    nextCursor.value = result.data.next_cursor ?? null
  }
  // 列表内容变化后计数可能已过期：提交、重试、取消与查询都走这里，统一通知外层刷新
  notifyTasksChanged()
}

async function submitTask(): Promise<void> {
  const product = selectedProduct.value
  if (!product || busy.value) return
  busy.value = true
  error.value = ''
  message.value = ''
  const result = await enqueueProfileCheck({
    productId: product.product_id,
    expectedRevision: product.revision,
    csrfToken: props.csrfToken,
    scopeId: props.scopeId || null,
  })
  busy.value = false
  if (!result.ok) {
    error.value = result.message
    return
  }
  message.value =
    '已受理：任务 ' +
    result.data.task_id +
    '（状态 ' +
    result.data.status +
    '）。结果由独立 Worker 写入，刷新或关闭页面不影响执行。'
  await loadTasks()
}

async function refreshDetail(taskId: string): Promise<void> {
  const result = await fetchTask(taskId, props.scopeId || null)
  if (activeDetailTaskId !== taskId) return
  if (!result.ok) {
    // 会话过期或查询失败只显示查询错误，不把断线显示为业务失败
    detailError.value = result.message
    return
  }
  detailError.value = ''
  const previousStatus = detail.value?.status ?? null
  const incoming = result.data
  // 终态不得回退：滞后快照不能把已完成状态改回非终态
  if (isTerminal(previousStatus) && !isTerminal(incoming.status)) {
    return
  }
  const incomingLastId =
    typeof incoming.last_event_id === 'number' ? incoming.last_event_id : 0
  lastEventId.value = Math.max(lastEventId.value, incomingLastId)
  detail.value = incoming
  if (isTerminal(incoming.status)) {
    stopPolling()
    closeStream()
    streamState.value = 'idle'
  }
  if (previousStatus !== incoming.status) {
    // 状态从失败变为其他状态（或相反）时，工作台失败计数必须同步刷新
    notifyTasksChanged()
  }
}

function connectStream(taskId: string): void {
  closeStream()
  if (isTerminal(detail.value?.status ?? '')) {
    stopPolling()
    streamState.value = 'idle'
    return
  }
  const opened = openTaskEvents(taskId, props.scopeId || null, lastEventId.value)
  if (!opened) {
    streamState.value = 'interrupted'
    startPolling(taskId)
    return
  }
  source = opened
  streamState.value = 'connected'
  reconnectAttempts = 0
  const types = ['node_finished', 'waiting_human', 'failed', 'completed']
  for (const type of types) {
    opened.addEventListener(type, (raw: MessageEvent) => {
      try {
        const parsed = JSON.parse(String(raw.data)) as TaskEvent
        // 按序号去重，不重复展示、也不回退到更早的序号
        if (
          Number.isInteger(parsed.id) &&
          parsed.id > lastEventId.value &&
          parsed.task_id === taskId &&
          !events.value.some((item) => item.id === parsed.id)
        ) {
          events.value = [...events.value, parsed].sort((a, b) => a.id - b.id)
          lastEventId.value = parsed.id
        }
      } catch {
        // 无法解析的事件不展示，也不改变任务状态
      }
      void refreshDetail(taskId)
    })
  }
  opened.onerror = () => {
    // 断线、事件缺口与历史过期都不是业务失败：先取最新快照，再按游标重连或轮询
    closeStream()
    streamState.value = 'interrupted'
    void refreshDetail(taskId).then(() => {
      if (activeDetailTaskId !== taskId) return
      if (isTerminal(detail.value?.status ?? '')) {
        stopPolling()
        streamState.value = 'idle'
        return
      }
      startPolling(taskId)
      reconnectAttempts += 1
      if (reconnectAttempts <= MAX_RECONNECT_ATTEMPTS) {
        reconnectTimer = setTimeout(() => {
          reconnectTimer = null
          if (
            activeDetailTaskId === taskId &&
            !isTerminal(detail.value?.status ?? '')
          ) {
            connectStream(taskId)
          }
        }, 1000 * reconnectAttempts)
      }
    })
  }
}

async function openDetail(taskId: string): Promise<void> {
  activeDetailTaskId = taskId
  events.value = []
  detail.value = null
  detailError.value = ''
  lastEventId.value = 0
  reconnectAttempts = 0
  stopPolling()
  await refreshDetail(taskId)
  if (activeDetailTaskId === taskId && !isTerminal(detail.value?.status ?? '')) {
    connectStream(taskId)
  }
}

function closeDetail(): void {
  activeDetailTaskId = ''
  closeStream()
  stopPolling()
  detail.value = null
  events.value = []
  lastEventId.value = 0
  reconnectAttempts = 0
  streamState.value = 'idle'
}

async function reconnect(): Promise<void> {
  const current = detail.value
  if (!current) return
  reconnectAttempts = 0
  stopPolling()
  // 重连前先取最新快照，避免把断线显示为处理失败或回退已完成状态
  await refreshDetail(current.task_id)
  if (isTerminal(detail.value?.status ?? '')) {
    streamState.value = 'idle'
    return
  }
  connectStream(current.task_id)
}

async function retryCurrent(): Promise<void> {
  const current = detail.value
  if (!current || busy.value) return
  busy.value = true
  detailError.value = ''
  const result = await retryTask(
    current.task_id,
    current.revision,
    props.csrfToken,
    props.scopeId || null,
  )
  busy.value = false
  if (!result.ok) {
    detailError.value = result.message
    return
  }
  detail.value = result.data
  message.value = '已重新入队，尝试次数与领取代次都已递增。'
  // 重试后任务回到非终态：重新连接事件流接收本次尝试的事件（按事件 id 去重，不重复展示）
  connectStream(current.task_id)
  await loadTasks()
}

async function cancelCurrent(): Promise<void> {
  const current = detail.value
  if (!current || busy.value) return
  busy.value = true
  detailError.value = ''
  const result = await cancelTask(
    current.task_id,
    props.csrfToken,
    props.scopeId || null,
  )
  busy.value = false
  if (!result.ok) {
    detailError.value = result.message
    return
  }
  detail.value = result.data
  message.value = '任务已取消，被取消的任务不会再写回结果。'
  closeStream()
  stopPolling()
  streamState.value = 'idle'
  await loadTasks()
}

function showFailed(): void {
  statusFilter.value = 'FAILED'
  void loadTasks()
}

watch(
  () => props.scopeId,
  () => {
    closeDetail()
    items.value = []
    void loadTasks()
  },
)

void loadTasks()

onBeforeUnmount(() => {
  closeStream()
  stopPolling()
})
</script>

<template>
  <div class="task-panel" data-testid="task-panel">
    <h3>档案检查任务</h3>
    <p class="meta">
      任务由独立 Worker 进程执行；本页只读取持久化记录，关闭或刷新页面不影响执行。
    </p>

    <p data-testid="task-failed-count">
      工作台失败计数：{{ props.failedCount ?? 0 }}
      <button type="button" data-testid="task-show-failed" @click="showFailed">
        查看失败任务列表
      </button>
    </p>

    <form class="task-form" @submit.prevent="submitTask">
      <label class="field">
        <span>选择商品</span>
        <select v-model="selectedProductId" data-testid="task-product-select">
          <option value="">请选择</option>
          <option
            v-for="item in selectableProducts"
            :key="item.product_id"
            :value="item.product_id"
          >
            {{ item.name }}（{{ item.internal_code }}，修订 {{ item.revision }}）
          </option>
        </select>
      </label>
      <button
        type="submit"
        :disabled="busy || !selectedProduct"
        data-testid="task-submit"
      >
        提交档案检查
      </button>
    </form>

    <form class="task-form" @submit.prevent="loadTasks">
      <label class="field">
        <span>状态筛选</span>
        <select v-model="statusFilter" data-testid="task-status-filter">
          <option value="">全部</option>
          <option value="PENDING">排队中</option>
          <option value="RUNNING">运行中</option>
          <option value="WAITING_HUMAN">等待人工确认</option>
          <option value="SUCCEEDED">成功</option>
          <option value="FAILED">失败</option>
          <option value="CANCELLED">已取消</option>
        </select>
      </label>
      <button type="submit" :disabled="loading" data-testid="task-search">
        查询任务
      </button>
    </form>

    <p v-if="error" class="error" role="alert" data-testid="task-error">
      {{ error }}
    </p>
    <p v-if="message" class="meta" data-testid="task-message">{{ message }}</p>
    <p v-if="loading" class="meta">正在读取任务…</p>

    <ul v-if="items.length" class="task-list" data-testid="task-list">
      <li
        v-for="item in items"
        :key="item.task_id"
        class="task-item"
        :data-testid="'task-item-' + item.task_id"
      >
        <p class="task-title">
          <span class="task-status" :data-status="item.status">
            {{ statusLabel(item.status) }}
          </span>
          <span class="meta">任务 {{ item.task_id }}</span>
          <span class="meta">商品 {{ item.product_id }}</span>
        </p>
        <p class="meta">原因：{{ statusReason(item.status) }}</p>
        <p class="meta">{{ statusNext(item.status) }}</p>
        <p class="meta">
          尝试 {{ item.attempt }} / {{ item.max_attempts }}；领取代次
          {{ item.execution_generation }}；输入修订 {{ item.input_revision }}
        </p>
        <p v-if="item.failure_category" class="meta">
          失败类别：{{ item.failure_category }}
        </p>
        <button
          type="button"
          :data-testid="'task-open-' + item.task_id"
          @click="openDetail(item.task_id)"
        >
          查看详情
        </button>
      </li>
    </ul>
    <p v-else class="meta" data-testid="task-empty">当前条件下没有任务。</p>

    <div v-if="detail" class="task-detail" data-testid="task-detail">
      <h4>任务详情</h4>
      <p class="meta">任务：{{ detail.task_id }}；追踪：{{ detail.trace_id }}</p>
      <p class="meta" data-testid="task-detail-status">
        状态：{{ statusLabel(detail.status) }}
      </p>
      <p class="meta">原因：{{ statusReason(detail.status) }}</p>
      <p class="meta">{{ statusNext(detail.status) }}</p>
      <p class="meta">
        尝试 {{ detail.attempt }} / {{ detail.max_attempts }}；领取代次
        {{ detail.execution_generation }}；可重试：{{ detail.retryable ? '是' : '否' }}
      </p>
      <p v-if="detail.failure_category" class="meta">
        失败类别：{{ detail.failure_category }}
      </p>
      <p v-if="detail.lease_until" class="meta">租约至：{{ detail.lease_until }}</p>

      <p v-if="detailError" class="error" role="alert" data-testid="task-detail-error">
        {{ detailError }}
      </p>

      <p v-if="streamState === 'interrupted'" class="meta" data-testid="task-stream-interrupted">
        事件连接已中断，已取最新任务快照；连接中断不代表任务失败。
        <button type="button" data-testid="task-reconnect" @click="reconnect">
          重新连接事件流
        </button>
      </p>

      <div class="task-actions">
        <button
          type="button"
          :disabled="busy || !detail.retryable"
          data-testid="task-retry"
          @click="retryCurrent"
        >
          重试
        </button>
        <button
          type="button"
          :disabled="busy"
          data-testid="task-cancel"
          @click="cancelCurrent"
        >
          取消
        </button>
        <button type="button" data-testid="task-close" @click="closeDetail">
          关闭详情
        </button>
      </div>

      <ul v-if="events.length" class="task-events" data-testid="task-events">
        <li v-for="event in events" :key="event.id">
          #{{ event.id }} {{ eventLabel(event.type) }}（修订 {{ event.revision }}）
        </li>
      </ul>
      <p v-else class="meta">暂无事件。</p>
    </div>
  </div>
</template>

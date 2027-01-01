<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  CARD_LINK_TARGET_KINDS,
  fetchCardLinkCatalogue,
  resolveCardLink,
  syncCardLinkTask,
  type CardLinkCatalogue,
  type CardLinkResolution,
  type CardLinkTaskEvent,
  type CardLinkTaskSync,
} from './api'

const props = defineProps<{
  scopeId: string
  csrfToken: string
  products?: Array<{ product_id: string; name?: string }>
}>()

// 联动只读：本面板不提供任何确认、批准、导出、入队或重试入口。
const STATUS_LABEL: Record<string, string> = {
  ok: '可访问',
  invalid: '已拒绝（不是受控业务标识）',
  not_found: '目标不存在或已删除',
  out_of_scope: '目标不属于当前范围，不可访问',
  kind_mismatch: '目标类型与建议类型不匹配',
  stale: '目标版本已过期',
  unavailable: '读取来源暂不可用',
}

const STATUS_HINT: Record<string, string> = {
  ok: '可以打开下方受控页面。',
  invalid: '联动已拒绝：目标不是受控业务标识，不会打开任何页面。',
  not_found: '目标不存在或已被删除；请回到助手重新核对后再联动。',
  out_of_scope: '目标不属于当前范围；请切回原范围后再联动。',
  kind_mismatch: '该标识在当前范围内属于另一种受控类型。',
  stale: '目标版本已过期；请回到助手重新核对版本后再联动。',
  unavailable: '读取来源暂不可用；本次不给出任何目标，稍后重试。',
}

const targetKind = ref<string>(CARD_LINK_TARGET_KINDS[0])
const targetId = ref('')
const qualifierProductId = ref('')
const qualifierThreadId = ref('')
const expectedRevision = ref('')

// 原对话上下文：逐字保存，切换页面不改写。
const originTurnId = ref('')
const originQuestion = ref('')
const originProductId = ref('')
const originSkuId = ref('')
const originTaskId = ref('')
const originRevision = ref('')

const busy = ref(false)
const error = ref('')
const result = ref<CardLinkResolution | null>(null)
const proposed = ref<Record<string, unknown> | null>(null)
const sentOrigin = ref<Record<string, unknown> | null>(null)
const catalogue = ref<CardLinkCatalogue | null>(null)

const syncTaskId = ref('')
const syncBusy = ref(false)
const syncError = ref('')
const syncResult = ref<CardLinkTaskSync | null>(null)
const events = ref<CardLinkTaskEvent[]>([])
const lastEventId = ref(0)

const selectableProducts = computed(() => props.products ?? [])

function buildOrigin(): Record<string, unknown> {
  const origin: Record<string, unknown> = {}
  if (originTurnId.value) origin.turn_id = originTurnId.value
  if (originQuestion.value) origin.question = originQuestion.value
  if (originProductId.value) origin.product_id = originProductId.value
  if (originSkuId.value) origin.sku_id = originSkuId.value
  if (originTaskId.value) origin.task_id = originTaskId.value
  if (originRevision.value !== '') {
    const parsed = Number(originRevision.value)
    if (Number.isInteger(parsed) && parsed >= 0) origin.revision = parsed
  }
  return origin
}

function parseRevision(): number | null {
  if (expectedRevision.value === '') return null
  const parsed = Number(expectedRevision.value)
  return Number.isInteger(parsed) && parsed >= 0 ? parsed : null
}

const statusLabel = computed(() => {
  const status = result.value?.status
  return status ? (STATUS_LABEL[status] ?? status) : '—'
})

const statusHint = computed(() => {
  const status = result.value?.status
  return status ? (STATUS_HINT[status] ?? '') : ''
})

// 建议目标是否被改写：解析结果回显的 requested 必须与提交时逐字一致。
const targetRewritten = computed(() => {
  if (!proposed.value || !result.value) return false
  return JSON.stringify(result.value.requested) !== JSON.stringify(proposed.value)
})

const originChanged = computed(() => {
  if (!sentOrigin.value || !result.value) return false
  return JSON.stringify(result.value.origin) !== JSON.stringify(sentOrigin.value)
})

const originDigestStable = computed(() => {
  if (!result.value) return false
  return result.value.origin_digest.length === 64
})

async function loadCatalogue(): Promise<void> {
  const outcome = await fetchCardLinkCatalogue()
  if (outcome.ok) catalogue.value = outcome.data
}

async function resolve(): Promise<void> {
  if (busy.value) return
  if (!props.csrfToken) {
    error.value = '会话校验令牌不可用，请刷新页面后重试。'
    return
  }
  if (!targetId.value.trim()) {
    error.value = '请先填写目标标识：联动不会替你猜目标。'
    return
  }
  busy.value = true
  error.value = ''
  const origin = buildOrigin()
  const revision = parseRevision()
  // 先把建议目标与原上下文定格，再请求；后续任何页面切换都不得改写它们。
  proposed.value = {
    scope_id: props.scopeId,
    target_kind: targetKind.value,
    target_id: targetId.value.trim(),
    product_id: qualifierProductId.value || null,
    thread_id: qualifierThreadId.value || null,
    expected_revision: revision,
  }
  sentOrigin.value = origin
  const outcome = await resolveCardLink({
    scopeId: props.scopeId,
    targetKind: targetKind.value,
    targetId: targetId.value.trim(),
    productId: qualifierProductId.value || null,
    threadId: qualifierThreadId.value || null,
    expectedRevision: revision,
    origin,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    result.value = null
    error.value = outcome.message
    return
  }
  result.value = outcome.data
}

function clearResult(): void {
  result.value = null
  proposed.value = null
  sentOrigin.value = null
  error.value = ''
}

async function syncTask(): Promise<void> {
  if (syncBusy.value) return
  if (!props.csrfToken) {
    syncError.value = '会话校验令牌不可用，请刷新页面后重试。'
    return
  }
  if (!syncTaskId.value.trim()) {
    syncError.value = '请先填写任务标识。'
    return
  }
  syncBusy.value = true
  syncError.value = ''
  const outcome = await syncCardLinkTask({
    scopeId: props.scopeId,
    taskId: syncTaskId.value.trim(),
    afterEventId: lastEventId.value > 0 ? lastEventId.value : null,
    csrfToken: props.csrfToken,
  })
  syncBusy.value = false
  if (!outcome.ok) {
    syncError.value = outcome.message
    return
  }
  syncResult.value = outcome.data
  // 按序号去重：重连不重复计入同一批事件，也不回退到更早的序号。
  const merged = new Map<number, CardLinkTaskEvent>()
  for (const item of events.value) merged.set(item.id, item)
  for (const item of outcome.data.events) {
    if (Number.isInteger(item.id) && item.id > lastEventId.value) {
      merged.set(item.id, item)
    }
  }
  events.value = [...merged.values()].sort((a, b) => a.id - b.id)
  lastEventId.value = Math.max(lastEventId.value, outcome.data.last_event_id)
}

function resetSync(): void {
  syncResult.value = null
  events.value = []
  lastEventId.value = 0
  syncError.value = ''
}

// 切换范围只清空解析结论，不改写建议目标与原对话上下文。
watch(
  () => props.scopeId,
  () => {
    result.value = null
    error.value = ''
    resetSync()
  },
)

void loadCatalogue()
</script>

<template>
  <section class="card card-links" data-testid="card-link-panel">
    <h4>卡片跨页联动（只读）</h4>
    <p class="meta">
      目标只有四种受控类型，标识必须通过服务端结构闸门；本面板不打开任何外部地址，
      不执行任何脚本，也不提供确认、批准、导出、入队或重试入口。联动不会替你确认任务。
    </p>

    <div class="card-link-form">
      <label class="field">
        <span>目标类型</span>
        <select v-model="targetKind" data-testid="card-link-kind">
          <option v-for="kind in CARD_LINK_TARGET_KINDS" :key="kind" :value="kind">
            {{ kind }}
          </option>
        </select>
      </label>
      <label class="field">
        <span>目标标识</span>
        <input v-model="targetId" type="text" data-testid="card-link-target" />
      </label>
      <label class="field">
        <span>限定商品（可选，证据目标必填）</span>
        <select v-model="qualifierProductId" data-testid="card-link-product">
          <option value="">（不限定）</option>
          <option
            v-for="product in selectableProducts"
            :key="product.product_id"
            :value="product.product_id"
          >
            {{ product.name ?? product.product_id }}（{{ product.product_id }}）
          </option>
        </select>
      </label>
      <label class="field">
        <span>限定线程（证据目标必填）</span>
        <input v-model="qualifierThreadId" type="text" data-testid="card-link-thread" />
      </label>
      <label class="field">
        <span>期望版本（可选）</span>
        <input v-model="expectedRevision" type="text" data-testid="card-link-revision" />
      </label>
    </div>

    <fieldset class="card-link-origin">
      <legend>原对话上下文（逐字保留，切换页面不改写）</legend>
      <label class="field">
        <span>轮次</span>
        <input v-model="originTurnId" type="text" data-testid="card-link-origin-turn" />
      </label>
      <label class="field">
        <span>问题</span>
        <input v-model="originQuestion" type="text" data-testid="card-link-origin-question" />
      </label>
      <label class="field">
        <span>原商品</span>
        <input v-model="originProductId" type="text" data-testid="card-link-origin-product" />
      </label>
      <label class="field">
        <span>原规格</span>
        <input v-model="originSkuId" type="text" data-testid="card-link-origin-sku" />
      </label>
      <label class="field">
        <span>原任务</span>
        <input v-model="originTaskId" type="text" data-testid="card-link-origin-task" />
      </label>
      <label class="field">
        <span>原版本</span>
        <input v-model="originRevision" type="text" data-testid="card-link-origin-revision" />
      </label>
    </fieldset>

    <div class="card-link-actions">
      <button type="button" :disabled="busy" data-testid="card-link-resolve" @click="resolve">
        {{ busy ? '解析中…' : '解析受控页面' }}
      </button>
      <button type="button" data-testid="card-link-clear" @click="clearResult">清空结论</button>
    </div>

    <p v-if="error" class="error" role="alert" data-testid="card-link-error">{{ error }}</p>

    <div v-if="result" class="card-link-result" data-testid="card-link-result">
      <p class="meta" data-testid="card-link-status">
        判定：{{ statusLabel }}（{{ result.status }} / {{ result.code }}）
      </p>
      <p class="meta">{{ result.message }}</p>
      <p v-if="statusHint" class="meta">{{ statusHint }}</p>
      <p class="meta">当前范围：{{ props.scopeId || '未选择' }}</p>
      <p class="meta">
        建议目标（提交时定格）：
        {{ proposed ? JSON.stringify(proposed) : '—' }}
      </p>
      <p class="meta" data-testid="card-link-requested">
        服务端回显：{{ JSON.stringify(result.requested) }}
      </p>
      <p v-if="targetRewritten" class="error" role="alert" data-testid="card-link-rewritten">
        建议目标被改写，这不应该发生；请停止联动并核对服务端。
      </p>
      <p class="meta" data-testid="card-link-origin-echo">
        原上下文回显：{{ JSON.stringify(result.origin) }}
      </p>
      <p class="meta">原上下文摘要：{{ result.origin_digest }}</p>
      <p v-if="originChanged" class="error" role="alert" data-testid="card-link-origin-changed">
        原上下文被改写，这不应该发生；请停止联动并核对服务端。
      </p>
      <p v-if="!originDigestStable" class="error" role="alert">原上下文摘要形状异常。</p>
      <p class="meta">当前版本：{{ result.current_revision ?? '—' }}</p>

      <div v-if="result.page" class="card-link-page" data-testid="card-link-page">
        <p class="meta">受控页面：{{ result.page.label }}</p>
        <p class="meta">模块：{{ result.page.module_key }} · 面板：{{ result.page.panel }}</p>
        <p class="meta">页面键：{{ result.page.page }}</p>
        <p class="meta">范围：{{ result.page.scope_id }}</p>
        <p class="meta">目标：{{ result.page.target_kind }} / {{ result.page.target_id }}</p>
      </div>
      <p v-else class="meta" data-testid="card-link-no-page">
        本次不给出任何可打开的页面。
      </p>

      <div v-if="result.target" class="card-link-target" data-testid="card-link-target-view">
        <p class="meta">目标摘要（只读）：{{ JSON.stringify(result.target) }}</p>
      </div>
      <p class="meta">只读：{{ result.read_only ? '是' : '否' }}</p>
    </div>

    <div class="card-link-sync">
      <h5>断线恢复（同步最新任务快照）</h5>
      <label class="field">
        <span>任务标识</span>
        <input v-model="syncTaskId" type="text" data-testid="card-link-sync-task" />
      </label>
      <div class="card-link-actions">
        <button
          type="button"
          :disabled="syncBusy"
          data-testid="card-link-sync"
          @click="syncTask"
        >
          {{ syncBusy ? '同步中…' : '同步最新快照' }}
        </button>
        <button type="button" data-testid="card-link-sync-reset" @click="resetSync">
          重置游标
        </button>
      </div>
      <p v-if="syncError" class="error" role="alert" data-testid="card-link-sync-error">
        {{ syncError }}
      </p>
      <div v-if="syncResult" data-testid="card-link-sync-result">
        <p class="meta">判定：{{ syncResult.status }} / {{ syncResult.code }}</p>
        <p class="meta">最新快照：{{ JSON.stringify(syncResult.snapshot) }}</p>
        <p class="meta" data-testid="card-link-sync-cursor">
          游标状态：{{ syncResult.cursor_state }}；需要重取快照：{{
            syncResult.resync_required ? '是' : '否'
          }}
        </p>
        <p class="meta" data-testid="card-link-sync-counts">
          任务数量：{{ syncResult.task_total }}（{{ JSON.stringify(syncResult.task_counts) }}）
        </p>
        <p class="meta">本次补发 {{ syncResult.event_count }} 条，去重丢弃 {{ syncResult.dropped_event_count }} 条</p>
        <ul v-if="events.length" data-testid="card-link-sync-events">
          <li v-for="event in events" :key="event.id">
            #{{ event.id }} {{ event.type }}（修订 {{ event.revision }}）
          </li>
        </ul>
        <p v-else class="meta">暂无事件。</p>
      </div>
    </div>

    <p v-if="catalogue" class="meta" data-testid="card-link-catalogue">
      受控目标类型：{{ catalogue.target_kinds.join(' / ') }}；受控页面：
      {{ Object.keys(catalogue.pages).join(' / ') }}
    </p>
  </section>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  cancelBatchItems,
  dispatchBatch,
  fetchBatch,
  fetchBatches,
  planBatch,
  retryBatchItems,
  submitBatch,
  type BatchItem,
  type BatchListEntry,
  type BatchPlan,
  type BatchState,
} from './api'

const props = defineProps<{
  scopeId: string
  csrfToken: string
  products: Array<{ product_id: string; name?: string }>
}>()

const EVENT_LABELS: Record<string, string> = {
  batch_created: '批次已创建',
  batch_reused: '复用已有批次',
  item_dispatched: '开始执行',
  dispatch_failed: '派发失败（仍排队）',
  item_waiting_human: '进入人工等待',
  item_succeeded: '已完成',
  item_failed: '失败',
  item_retried: '已重试',
  item_cancelled: '已取消',
}

const RETRY_REASON_LABELS: Record<string, string> = {
  not_failed: '当前不是失败款',
  cancelled: '已取消',
  evidence_gap_waits_for_human: '证据缺口：等人工，不重试',
  failure_not_retryable: '该失败类别不可重试',
  attempts_exhausted: '重试预算已用尽',
}

const selected = ref<string[]>([])
const importBatchId = ref('')
const budget = ref(2)
const busy = ref(false)
const error = ref('')
const message = ref('')
const plan = ref<BatchPlan | null>(null)
const state = ref<BatchState | null>(null)
const batches = ref<BatchListEntry[]>([])
const activeBatchId = ref('')

const items = computed<BatchItem[]>(() => state.value?.items ?? [])
const summary = computed(() => state.value?.summary ?? null)
const history = computed(() => state.value?.history ?? [])
const retryableIds = computed(() =>
  items.value.filter((item) => item.retry_eligible).map((item) => item.product_id),
)
const cancellableIds = computed(() =>
  items.value
    .filter((item) => ['QUEUED', 'RUNNING', 'WAITING_HUMAN'].includes(item.status))
    .map((item) => item.product_id),
)

function label(kind: string): string {
  return EVENT_LABELS[kind] ?? kind
}

function toggle(productId: string) {
  if (selected.value.includes(productId)) {
    selected.value = selected.value.filter((id) => id !== productId)
  } else {
    selected.value = [...selected.value, productId]
  }
  plan.value = null
}

async function loadList() {
  const listed = await fetchBatches({ scopeId: props.scopeId || null })
  if (!listed.ok) {
    error.value = listed.message
    return
  }
  error.value = ''
  batches.value = listed.data.batches
}

async function loadBatch(batchId: string) {
  if (!batchId) return
  const detail = await fetchBatch({ batchId, scopeId: props.scopeId || null })
  if (!detail.ok) {
    error.value = detail.message
    return
  }
  error.value = ''
  state.value = detail.data
  activeBatchId.value = batchId
}

async function runPlan() {
  if (busy.value) return
  busy.value = true
  message.value = ''
  const outcome = await planBatch({
    productIds: selected.value.length ? selected.value : null,
    importBatchId: importBatchId.value || null,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.message
    plan.value = null
    return
  }
  error.value = ''
  plan.value = outcome.data
  message.value = `实际选择集合共 ${outcome.data.product_count} 款；提交前请确认范围。`
}

async function runSubmit() {
  if (busy.value || !plan.value) return
  busy.value = true
  message.value = ''
  const outcome = await submitBatch({
    productIds: selected.value.length ? selected.value : null,
    importBatchId: importBatchId.value || null,
    selectionDigest: plan.value.selection_digest,
    concurrencyBudget: budget.value,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.message
    return
  }
  error.value = ''
  state.value = outcome.data
  activeBatchId.value = outcome.data.batch?.batch_id ?? ''
  plan.value = null
  message.value = outcome.data.reused
    ? '已有同一来源的批次：复用，不重复启动。'
    : `已提交 ${outcome.data.summary.total} 款；超出并发预算的款继续排队。`
  await loadList()
}

async function runDispatch() {
  if (busy.value || !activeBatchId.value) return
  busy.value = true
  const outcome = await dispatchBatch({
    batchId: activeBatchId.value,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.message
    return
  }
  error.value = ''
  state.value = outcome.data
  message.value = `已推进 ${outcome.data.dispatched_product_ids?.length ?? 0} 款。`
}

async function runRetry() {
  if (busy.value || !activeBatchId.value || !retryableIds.value.length) return
  busy.value = true
  const outcome = await retryBatchItems({
    batchId: activeBatchId.value,
    productIds: retryableIds.value,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.message
    return
  }
  error.value = ''
  state.value = outcome.data
  message.value = `只重试了 ${outcome.data.retried_product_ids?.length ?? 0} 款；其他款未动。`
}

async function runCancel() {
  if (busy.value || !activeBatchId.value || !cancellableIds.value.length) return
  busy.value = true
  const outcome = await cancelBatchItems({
    batchId: activeBatchId.value,
    productIds: cancellableIds.value,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.message
    return
  }
  error.value = ''
  state.value = outcome.data
  message.value = `已取消 ${outcome.data.cancelled_product_ids?.length ?? 0} 款。`
}

watch(
  () => props.scopeId,
  () => {
    selected.value = []
    plan.value = null
    state.value = null
    activeBatchId.value = ''
    void loadList()
  },
  { immediate: true },
)
</script>

<template>
  <section class="batch-processing" data-testid="batch-processing-panel">
    <h4>按商品隔离批量执行与重试</h4>
    <p class="meta">
      提交前先展示实际选择集合：跨页勾选不会扩大范围；同一导入批次复用已有批次，不重复启动。
      等待人工的一款释放执行槽，不阻塞其他款；关闭浏览器不取消批次。
    </p>

    <div class="batch-products" data-testid="batch-product-picker">
      <p class="meta">显式勾选本次要处理的商品（{{ selected.length }} 款已选）：</p>
      <label v-for="product in products" :key="product.product_id" class="field">
        <input
          type="checkbox"
          :value="product.product_id"
          :checked="selected.includes(product.product_id)"
          @change="toggle(product.product_id)"
        />
        <span>{{ product.name ?? product.product_id }}（{{ product.product_id }}）</span>
      </label>
    </div>

    <label class="field">
      <span>或按导入批次（留空则使用勾选）</span>
      <input v-model="importBatchId" data-testid="batch-import-id" placeholder="导入批次标识" />
    </label>

    <label class="field">
      <span>并发预算</span>
      <input v-model.number="budget" type="number" min="1" max="8" data-testid="batch-budget" />
    </label>

    <div class="batch-actions">
      <button type="button" :disabled="busy" data-testid="batch-plan" @click="runPlan">
        展示实际选择集合
      </button>
      <button
        type="button"
        :disabled="busy || !plan"
        data-testid="batch-submit"
        @click="runSubmit"
      >
        提交批次
      </button>
      <button type="button" data-testid="batch-refresh" @click="loadList">刷新批次列表</button>
    </div>

    <p v-if="error" class="error" role="alert" data-testid="batch-error">{{ error }}</p>
    <p v-if="message" class="meta" data-testid="batch-message">{{ message }}</p>

    <div v-if="plan" class="batch-plan" data-testid="batch-plan-result">
      <p class="meta">
        实际选择集合（{{ plan.product_count }} 款 · {{ plan.source_label }}）：
      </p>
      <ul>
        <li v-for="productId in plan.product_ids" :key="productId">{{ productId }}</li>
      </ul>
      <p v-if="plan.excluded.length" class="error" data-testid="batch-plan-excluded">
        未纳入 {{ plan.excluded.length }} 项：{{ plan.excluded.map((row) => row.reason).join('、') }}
      </p>
      <p v-if="plan.would_reuse" class="meta" data-testid="batch-plan-reuse">
        已有同一来源的批次：提交后复用，不重复启动。
      </p>
    </div>

    <div v-if="batches.length" class="batch-list" data-testid="batch-list">
      <p class="meta">本范围的批次：</p>
      <ul>
        <li v-for="entry in batches" :key="entry.batch.batch_id">
          <button type="button" @click="loadBatch(entry.batch.batch_id)">
            {{ entry.batch.batch_id }} · {{ entry.status }} · 共 {{ entry.summary.total }} 款
          </button>
        </li>
      </ul>
    </div>

    <div v-if="summary" class="batch-summary" data-testid="batch-summary">
      <p class="meta">
        共 {{ summary.total }} 款 · 排队 {{ summary.queued }} · 执行中 {{ summary.running }} ·
        等待人工 {{ summary.waiting_human }} · 已完成 {{ summary.succeeded }} ·
        技术失败 {{ summary.technical_failed }} · 证据缺口 {{ summary.evidence_blocked }} ·
        已取消 {{ summary.cancelled }} · 可重试 {{ summary.retry_eligible }}
      </p>
      <p class="meta">
        执行槽：占用 {{ summary.slots_in_use }} / 预算 {{ state?.batch?.concurrency_budget ?? 0 }} ·
        空闲 {{ summary.slots_available }}
      </p>

      <div class="batch-actions">
        <button
          type="button"
          :disabled="busy || !summary.queued"
          data-testid="batch-dispatch"
          @click="runDispatch"
        >
          按预算推进排队款
        </button>
        <button
          type="button"
          :disabled="busy || !retryableIds.length"
          data-testid="batch-retry"
          @click="runRetry"
        >
          只重试选中的失败款（{{ retryableIds.length }}）
        </button>
        <button
          type="button"
          :disabled="busy || !cancellableIds.length"
          data-testid="batch-cancel"
          @click="runCancel"
        >
          显式取消未终结款（{{ cancellableIds.length }}）
        </button>
      </div>

      <table class="batch-items" data-testid="batch-items">
        <thead>
          <tr>
            <th>商品</th>
            <th>状态</th>
            <th>失败类别</th>
            <th>尝试</th>
            <th>剩余重试资格</th>
            <th>取消结果</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="item in items" :key="item.item_id" :data-product="item.product_id">
            <td>{{ item.product_id }}</td>
            <td>
              {{ item.status_label }}
              <span v-if="item.waiting_reason">（{{ item.waiting_reason }}）</span>
            </td>
            <td>{{ item.failure_label ?? '—' }}</td>
            <td>{{ item.attempt }} / {{ item.max_attempts }}</td>
            <td>
              <template v-if="item.retry_eligible">可重试，剩 {{ item.attempts_remaining }} 次</template>
              <template v-else>
                {{ RETRY_REASON_LABELS[item.retry_ineligible_reason ?? ''] ?? '不可重试' }}
              </template>
            </td>
            <td>{{ item.cancel_label ?? '—' }}</td>
          </tr>
        </tbody>
      </table>

      <details class="batch-history">
        <summary>批次历史（只追加）</summary>
        <ul>
          <li v-for="event in history" :key="event.event_id">
            {{ label(event.kind) }}
            <span v-if="event.product_id">· {{ event.product_id }}</span>
          </li>
        </ul>
      </details>
    </div>
  </section>
</template>

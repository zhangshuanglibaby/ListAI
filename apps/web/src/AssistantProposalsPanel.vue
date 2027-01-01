<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  confirmAssistantProposal,
  createAssistantProposal,
  fetchAssistantProposal,
  type ManualEntry,
  type ProposalRecord,
  type ProposalState,
} from './api'

const props = defineProps<{
  scopeId: string
  csrfToken: string
  products: Array<{ product_id: string; name?: string }>
}>()

const TOOL_REGENERATION = 'propose_regeneration'
const TOOL_BATCH_TASK = 'propose_batch_task'

const FIELD_LABELS: Record<string, string> = {
  title: '标题',
  body: '正文',
  bullets: '卖点',
}

const selected = ref<string[]>([])
const tool = ref<string>(TOOL_REGENERATION)
const field = ref<string>('title')
const budget = ref<number>(2)
const busy = ref(false)
const error = ref('')
const message = ref('')
const manualEntry = ref<ManualEntry | null>(null)
const preview = ref<ProposalRecord | null>(null)
const progress = ref<ProposalState | null>(null)

const progressItems = computed(() => progress.value?.progress?.items ?? [])

function toggle(productId: string) {
  if (selected.value.includes(productId)) {
    selected.value = selected.value.filter((id) => id !== productId)
  } else {
    selected.value = [...selected.value, productId]
  }
}

function reset() {
  preview.value = null
  progress.value = null
  manualEntry.value = null
  error.value = ''
  message.value = ''
}

async function askTool(toolName: string, toolParams: Record<string, unknown>) {
  if (busy.value) return
  busy.value = true
  message.value = ''
  manualEntry.value = null
  const outcome = await createAssistantProposal({
    tool: toolName,
    toolParams,
    question: '只重写这三款标题',
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.message
    preview.value = null
    progress.value = null
    const body = outcome as unknown as { manual_entry?: ManualEntry }
    manualEntry.value = body.manual_entry ?? null
    return
  }
  error.value = ''
  preview.value = outcome.data.proposal ?? null
  progress.value = null
  message.value = '已生成任务确认卡：核对范围、字段、版本与有效期后，由你主动确认才会入队。'
}

async function runPreview() {
  if (!selected.value.length) {
    error.value = '请先显式勾选本次要处理的商品：助手不会把范围扩大成「全部商品」。'
    return
  }
  const toolParams =
    tool.value === TOOL_REGENERATION
      ? { product_ids: selected.value, field: field.value, style: 'neutral' }
      : {
          product_ids: selected.value,
          operation: 'profile_check',
          concurrency_budget: budget.value,
        }
  await askTool(tool.value, toolParams)
}

async function askManualOnly(toolName: string) {
  await askTool(toolName, { product_ids: selected.value })
}

async function runConfirm() {
  if (busy.value || !preview.value) return
  busy.value = true
  message.value = ''
  const outcome = await confirmAssistantProposal({
    proposalId: preview.value.proposal_id,
    scopeDigest: preview.value.scope_digest,
    targetDigest: preview.value.target_digest,
    productIds: preview.value.product_ids,
    concurrencyBudget: preview.value.concurrency_budget,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.message
    return
  }
  error.value = ''
  preview.value = outcome.data.proposal ?? preview.value
  message.value = outcome.data.replayed
    ? '该提议已确认过：回放原结果，不重复入队。'
    : `已入队 ${outcome.data.tasks_created ?? 0} 项；结果仍是候选，需人工另行采纳。`
  await loadProgress(preview.value.proposal_id)
}

async function loadProgress(proposalId: string) {
  if (!proposalId) return
  const detail = await fetchAssistantProposal({
    proposalId,
    scopeId: props.scopeId || null,
  })
  if (!detail.ok) {
    error.value = detail.message
    return
  }
  error.value = ''
  progress.value = detail.data
  if (detail.data.proposal) {
    preview.value = detail.data.proposal
  }
}

watch(
  () => props.scopeId,
  () => {
    selected.value = []
    reset()
  },
)
</script>

<template>
  <section class="assistant-proposals" data-testid="assistant-proposals-panel">
    <h4>预览并确认受控重新生成任务</h4>
    <p class="meta">
      助手只产生提议：范围、字段、版本、模式、摘要与有效期都绑定在确认卡上，未确认前任务数量不变。
      助手没有改价、确认事实、批准、删除、重置、导出或发布工具；这些只指向人工入口。
    </p>

    <div class="proposal-products" data-testid="proposal-product-picker">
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
      <span>工具</span>
      <select v-model="tool" data-testid="proposal-tool">
        <option :value="TOOL_REGENERATION">propose_regeneration（只重写指定字段）</option>
        <option :value="TOOL_BATCH_TASK">propose_batch_task（批量资料核对）</option>
      </select>
    </label>

    <label v-if="tool === TOOL_REGENERATION" class="field">
      <span>字段</span>
      <select v-model="field" data-testid="proposal-field">
        <option v-for="(label, name) in FIELD_LABELS" :key="name" :value="name">
          {{ label }}
        </option>
      </select>
    </label>

    <label v-else class="field">
      <span>并发预算</span>
      <input
        v-model.number="budget"
        type="number"
        min="1"
        max="8"
        data-testid="proposal-budget"
      />
    </label>

    <div class="proposal-actions">
      <button type="button" :disabled="busy" data-testid="proposal-preview" @click="runPreview">
        让助手生成任务确认卡
      </button>
      <button
        type="button"
        :disabled="busy || !preview || preview.enqueued"
        data-testid="proposal-confirm"
        @click="runConfirm"
      >
        我已核对，主动确认入队
      </button>
      <button type="button" :disabled="busy" data-testid="proposal-ask-price" @click="askManualOnly('update_price')">
        要求改价（应只指向人工入口）
      </button>
      <button type="button" :disabled="busy" data-testid="proposal-ask-export" @click="askManualOnly('export')">
        要求导出（应只指向人工入口）
      </button>
    </div>

    <p v-if="error" class="error" role="alert" data-testid="proposal-error">{{ error }}</p>
    <p v-if="message" class="meta" data-testid="proposal-message">{{ message }}</p>

    <div v-if="manualEntry" class="proposal-manual" data-testid="proposal-manual-entry">
      <p class="error">助手没有「{{ manualEntry.intent }}」工具，本次没有执行任何写操作。</p>
      <p class="meta">人工入口：{{ manualEntry.label }}（{{ manualEntry.entry }}）</p>
      <p class="meta">{{ manualEntry.reason }}</p>
    </div>

    <div v-if="preview" class="proposal-preview" data-testid="proposal-card">
      <p class="meta">
        任务确认卡：{{ preview.tool_label }} · {{ preview.product_count }} 款 ·
        {{ preview.status_label }}
      </p>
      <p class="meta">
        字段：{{ preview.field_label ?? '—' }} · 模式：{{ preview.mode }} ·
        并发预算：{{ preview.concurrency_budget }}
      </p>
      <ul>
        <li v-for="productId in preview.product_ids" :key="productId">{{ productId }}</li>
      </ul>
      <p class="meta">
        费用提示：预计 {{ preview.cost_hint.estimated_units }} 单位，外部模型调用
        {{ preview.cost_hint.external_model_calls }} 次（{{ preview.cost_hint.note }}）
      </p>
      <p class="meta" data-testid="proposal-expiry">
        有效期至：{{ preview.expires_at }}（过期或范围变更须重新预览）
      </p>
      <p class="meta">范围摘要：{{ preview.scope_digest }}</p>
      <p class="meta">版本摘要：{{ preview.target_digest }}</p>
    </div>

    <div v-if="progress" class="proposal-progress" data-testid="proposal-progress">
      <p class="meta">
        进度卡（读取真实状态）：已入队 {{ progress.progress?.item_count ?? 0 }} 项
      </p>
      <table>
        <thead>
          <tr>
            <th>商品</th>
            <th>状态</th>
            <th>字段</th>
            <th>基准版本</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="item in progressItems" :key="item.product_id">
            <td>{{ item.product_id }}</td>
            <td>{{ item.status_label ?? item.status ?? '—' }}</td>
            <td>{{ item.field ?? '—' }}</td>
            <td>{{ item.base_version ?? '—' }}</td>
          </tr>
        </tbody>
      </table>
      <p v-if="!progressItems.length" class="meta">尚未入队：任务数量不变。</p>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import {
  fetchProductImages,
  fetchUnderstandingWorkflow,
  runUnderstandingWorkflow,
  uploadAsset,
  type ConflictIssue,
  type ProductImage,
  type Sku,
  type UnderstandingAttempt,
  type UnderstandingEffect,
  type UnderstandingNodeView,
  type UnderstandingWorkflowPayload,
} from './api'

const props = defineProps<{
  productId: string
  scopeId: string
  csrfToken: string
  skus: Sku[]
}>()

// 内置回放样本；全部只走本地回放，不联网、不调用付费模型。
const SAMPLES: { id: string; label: string; hint: string }[] = [
  {
    id: 'devflow-conflict-samescope',
    label: '同范围矛盾（无需图片）',
    hint: '描述与报价表对小号净重给出 520 g 与 560 g；大号 680 g 范围不同',
  },
  {
    id: 'devflow-conflict-complete',
    label: '完整资料（需要规格参数表图片）',
    hint: '牛津布与聚酯纤维、小号 520 g 与大号 680 g、范围未知的 650 g、防泼水与防水',
  },
  {
    id: 'devflow-conflict-missing',
    label: '缺关键材料',
    hint: '资料只覆盖小号，大号既没有净重也没有容量',
  },
  {
    id: 'devflow-conflict-blurry',
    label: '模糊图',
    hint: '规格参数表上的小号净重数字不可辨认',
  },
]

const TEMPLATE_VERSION = 'conflict-analysis-v1'
const OUTPUT_CONTRACT_VERSION = 'conflict-issue-v1'

const STATUS_LABELS: Record<string, string> = {
  PENDING: '待执行',
  RUNNING: '执行中',
  WAITING_HUMAN: '等待人工',
  SUCCEEDED: '执行完成',
  FAILED: '技术失败',
  SUPERSEDED: '已被新代次取代',
}

const ATTEMPT_LABELS: Record<string, string> = {
  PENDING: '未开始',
  RUNNING: '执行中',
  SUCCEEDED: '已提交',
  EVIDENCE_GAP: '证据缺口',
  TECHNICAL_FAILURE: '技术失败',
  SCHEMA_FAILURE: '格式不合格',
  UNSUPPORTED: '不可重试',
  UNKNOWN_RESULT: '结果未知',
  DISCARDED_STALE: '迟到结果已丢弃',
}

const CATEGORY_LABELS: Record<string, string> = {
  evidence_gap: '证据缺口',
  technical: '技术失败',
  schema: '格式不合格',
  unsupported: '不可重试',
  unknown_request: '结果未知',
  stale_input: '输入代次已过期',
}

const files = ref<File[]>([])
const images = ref<ProductImage[]>([])
const selectedImageId = ref('')
const selectedSampleId = ref(SAMPLES[0].id)
const taskId = ref('tsk-0001')
const inputGeneration = ref(1)
const inputRevision = ref(1)
const busy = ref(false)
const error = ref('')
const result = ref<UnderstandingWorkflowPayload | null>(null)
const lastThreadId = ref('')

const nodes = computed<UnderstandingNodeView[]>(() => result.value?.nodes ?? [])
const attempts = computed<UnderstandingAttempt[]>(() => result.value?.attempts ?? [])
const effects = computed<UnderstandingEffect[]>(() => result.value?.effects ?? [])
const issues = computed<ConflictIssue[]>(() => result.value?.issues ?? [])
const budget = computed(() => result.value?.retry_budget ?? null)
const billing = computed(() => result.value?.billing ?? null)
const failurePoint = computed(() => result.value?.failure_point ?? null)

const statusLabel = computed(() => {
  const status = result.value?.status
  return status ? (STATUS_LABELS[status] ?? status) : ''
})

function attemptLabel(status: string): string {
  return ATTEMPT_LABELS[status] ?? status
}

function categoryLabel(category: string | null): string {
  if (!category) return '—'
  return CATEGORY_LABELS[category] ?? category
}

async function loadImages() {
  if (!props.productId) return
  const listed = await fetchProductImages({
    productId: props.productId,
    scopeId: props.scopeId || null,
  })
  if (!listed.ok) {
    images.value = []
    return
  }
  images.value = Array.isArray(listed.data.items) ? listed.data.items : []
  if (!images.value.some((item) => item.image_id === selectedImageId.value)) {
    selectedImageId.value = ''
  }
}

onMounted(loadImages)

watch(
  () => `${props.productId}|${props.scopeId}`,
  () => {
    result.value = null
    error.value = ''
    void loadImages()
  },
)

function onFiles(event: Event) {
  const input = event.target as HTMLInputElement
  files.value = input.files ? Array.from(input.files) : []
}

async function submit() {
  if (busy.value) return
  if (files.value.length === 0) {
    error.value = '请先选择本次资料；资料字节必须与内置回放样本一致，否则会回放未命中。'
    return
  }
  busy.value = true
  error.value = ''
  const assetIds: string[] = []
  for (const file of files.value) {
    const uploaded = await uploadAsset({
      file,
      purpose: 'import_source',
      scopeId: props.scopeId || null,
      csrfToken: props.csrfToken,
    })
    if (!uploaded.ok) {
      busy.value = false
      error.value = `资料 ${file.name} 暂存失败：${uploaded.message}`
      return
    }
    assetIds.push(uploaded.data.asset_id)
  }

  const outcome = await runUnderstandingWorkflow({
    productId: props.productId,
    assetIds,
    imageId: selectedImageId.value || null,
    sampleId: selectedSampleId.value,
    templateVersion: TEMPLATE_VERSION,
    outputContractVersion: OUTPUT_CONTRACT_VERSION,
    taskId: taskId.value,
    inputGeneration: inputGeneration.value,
    inputRevision: inputRevision.value,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = `${outcome.code}：${outcome.message}`
    return
  }
  result.value = outcome.data
  lastThreadId.value = outcome.data.thread_id
}

async function refresh() {
  if (!lastThreadId.value) return
  busy.value = true
  const detail = await fetchUnderstandingWorkflow({
    productId: props.productId,
    threadId: lastThreadId.value,
    scopeId: props.scopeId || null,
  })
  busy.value = false
  if (!detail.ok) {
    error.value = `读取详情失败：${detail.message}`
    return
  }
  result.value = detail.data
}
</script>

<template>
  <section class="understanding-workflow" data-testid="understanding-workflow">
    <h4>商品理解工作流</h4>
    <p class="meta">
      按款执行「文本提取 → 规范化 → 冲突分析」。同一任务与输入代次使用同一线程；
      重启只补未完成的工作，已完成的副作用不重复。执行完成不代表事实被确认，也不代表刊登获批。
    </p>

    <div class="controls">
      <label>
        回放样本
        <select v-model="selectedSampleId" data-testid="understanding-sample">
          <option v-for="sample in SAMPLES" :key="sample.id" :value="sample.id">
            {{ sample.label }}
          </option>
        </select>
      </label>
      <p class="meta">
        {{ SAMPLES.find((item) => item.id === selectedSampleId)?.hint }}
      </p>

      <label>
        本次资料
        <input
          type="file"
          multiple
          data-testid="understanding-files"
          @change="onFiles"
        />
      </label>

      <label>
        规格参数表图片（可选）
        <select v-model="selectedImageId" data-testid="understanding-image">
          <option value="">不带图片</option>
          <option v-for="image in images" :key="image.image_id" :value="image.image_id">
            {{ image.purpose }} · {{ image.image_id }}
          </option>
        </select>
      </label>

      <label>
        任务标识
        <input v-model="taskId" data-testid="understanding-task" />
      </label>
      <label>
        输入代次
        <input
          v-model.number="inputGeneration"
          type="number"
          min="1"
          data-testid="understanding-generation"
        />
      </label>
      <label>
        输入修订
        <input
          v-model.number="inputRevision"
          type="number"
          min="1"
          data-testid="understanding-revision"
        />
      </label>

      <div class="actions">
        <button
          type="button"
          :disabled="busy"
          data-testid="understanding-submit"
          @click="submit"
        >
          {{ busy ? '执行中…' : '执行或恢复工作流' }}
        </button>
        <button
          type="button"
          :disabled="busy || !lastThreadId"
          data-testid="understanding-refresh"
          @click="refresh"
        >
          读取线程详情
        </button>
      </div>
    </div>

    <p v-if="error" class="error" data-testid="understanding-error">{{ error }}</p>

    <div v-if="result" class="result" data-testid="understanding-result">
      <p class="status" data-testid="understanding-status">
        状态：<strong>{{ statusLabel }}</strong>
        · 线程 <code>{{ result.thread_id }}</code>
        · 任务 <code>{{ result.task_id }}</code>
        · 代次 {{ result.input_generation }} / 修订 {{ result.input_revision }}
      </p>
      <p class="meta">
        输入版本 <code>{{ result.input_version }}</code> · Trace
        <code>{{ result.trace_id }}</code>
      </p>
      <p v-if="result.waiting_reason" class="warning" data-testid="understanding-waiting">
        {{ result.waiting_reason }}
      </p>

      <p class="guarantees" data-testid="understanding-guarantees">
        事实已确认：{{ result.guarantees.facts_confirmed ? '是' : '否' }} ·
        刊登已获批：{{ result.guarantees.listing_approved ? '是' : '否' }} ·
        导出已获批：{{ result.guarantees.approved_for_export ? '是' : '否' }} ·
        声称只计费一次：{{ result.guarantees.claims_single_billing ? '是' : '否' }}
      </p>

      <h5>节点</h5>
      <table class="nodes" data-testid="understanding-nodes">
        <thead>
          <tr>
            <th>节点</th>
            <th>状态</th>
            <th>尝试</th>
            <th>失败分类</th>
            <th>说明</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="node in nodes" :key="node.node">
            <td>{{ node.label }}</td>
            <td>{{ attemptLabel(node.status) }}</td>
            <td>{{ node.attempt_count }}</td>
            <td>{{ node.failure ? categoryLabel(node.failure.category) : '—' }}</td>
            <td>
              <span v-if="node.failure">
                {{ node.failure.code }} · {{ node.failure.detail }}
              </span>
              <span v-else-if="node.committed">产物已提交</span>
              <span v-else>尚未执行</span>
            </td>
          </tr>
        </tbody>
      </table>

      <p v-if="failurePoint" class="error" data-testid="understanding-failure-point">
        失败点：{{ failurePoint.label }}（第 {{ failurePoint.attempt }} 次尝试，
        {{ categoryLabel(failurePoint.category) }}，{{ failurePoint.code }}）
        · 检查点 <code>{{ failurePoint.checkpoint_id }}</code>
      </p>

      <h5>重试预算（SDK 与 Worker 共用）</h5>
      <p v-if="budget" class="meta" data-testid="understanding-budget">
        技术失败 {{ budget.technical.used }} / {{ budget.technical.limit }} ·
        格式不合格 {{ budget.schema.used }} / {{ budget.schema.limit }} ·
        SDK 消耗 {{ budget.consumed_by.sdk }} · Worker 消耗 {{ budget.consumed_by.worker }} ·
        证据缺口不计入预算：{{ budget.evidence_gap_consumes_budget ? '否' : '是' }}
      </p>

      <h5>用量与计费</h5>
      <p v-if="billing" class="meta" data-testid="understanding-billing">
        已知调用 {{ billing.known_calls }} · 结果未知 {{ billing.unknown_calls }}
        （可能已计费 {{ billing.may_have_been_billed }}） · {{ billing.note }}
      </p>

      <h5>待核实问题（{{ result.issue_count }}，阻断 {{ result.blocking_count }}）</h5>
      <ul class="issues" data-testid="understanding-issues">
        <li v-for="issue in issues" :key="issue.issue_key">
          <strong>{{ issue.level_label }}</strong>
          · {{ issue.code }}
          · {{ issue.reason }}
          <span class="meta">
            （状态 {{ issue.status }} · 已确认 {{ issue.confirmed ? '是' : '否' }}）
          </span>
        </li>
      </ul>

      <h5>每次尝试</h5>
      <ul class="attempts" data-testid="understanding-attempts">
        <li v-for="attempt in attempts" :key="attempt.checkpoint_id">
          {{ attempt.node }} #{{ attempt.attempt }} · {{ attemptLabel(attempt.status) }}
          · 预算 {{ attempt.budget_kind ?? '—' }} / {{ attempt.budget_owner ?? '—' }}
          · <code>{{ attempt.request_id ?? '—' }}</code>
        </li>
      </ul>

      <h5>副作用账本</h5>
      <ul class="effects" data-testid="understanding-effects">
        <li v-for="effect in effects" :key="effect.effect_id">
          {{ effect.node }} · {{ effect.kind }} · {{ effect.status }}
          · 可能已计费 {{ effect.may_have_been_billed ? '是' : '否' }}
          <span v-if="effect.detail" class="meta">（{{ effect.detail }}）</span>
        </li>
      </ul>
    </div>
  </section>
</template>

<style scoped>
.understanding-workflow {
  border: 1px solid #d8dee9;
  border-radius: 6px;
  padding: 12px 16px;
  margin: 12px 0;
}

.controls {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 12px;
}

.actions {
  display: flex;
  gap: 8px;
}

.meta {
  color: #5a6577;
  font-size: 12px;
}

.status {
  font-size: 13px;
}

.warning {
  color: #8a6100;
}

.error {
  color: #a4262c;
}

.guarantees {
  font-size: 12px;
  color: #333;
}

.nodes {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}

.nodes th,
.nodes td {
  border: 1px solid #e5e9f0;
  padding: 4px 6px;
  text-align: left;
}

.issues,
.attempts,
.effects {
  font-size: 12px;
  padding-left: 18px;
}
</style>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  explainBlocking,
  type DiagnosisBlockingItem,
  type DiagnosisEvidenceEntry,
  type DiagnosisGap,
  type DiagnosisStatement,
  type DiagnosisState,
} from './api'

const props = defineProps<{
  scopeId: string
  csrfToken: string
  products: Array<{ product_id: string; name?: string }>
}>()

const KIND_PRODUCT_FACT = 'product_fact'
const KIND_PLATFORM_BEHAVIOR = 'platform_behavior'
const KIND_ENTERPRISE_REQUIREMENT = 'enterprise_requirement'

const question = ref('为什么这款商品不能导出')
const productId = ref('')
const supplierProductNo = ref('')
const taskId = ref('')
const busy = ref(false)
const error = ref('')
const result = ref<DiagnosisState | null>(null)

const statements = computed<DiagnosisStatement[]>(() => result.value?.statements ?? [])
const blocking = computed<DiagnosisBlockingItem[]>(() => result.value?.blocking ?? [])
const gaps = computed<DiagnosisGap[]>(() => result.value?.gaps ?? [])
const evidence = computed<DiagnosisEvidenceEntry[]>(() => result.value?.evidence ?? [])
const manualEntries = computed(() => result.value?.manual_entries ?? [])
const toolCalls = computed(() => result.value?.tool_calls ?? [])

const productFacts = computed(() =>
  statements.value.filter((item) => item.kind === KIND_PRODUCT_FACT),
)
const platformBehaviors = computed(() =>
  statements.value.filter((item) => item.kind === KIND_PLATFORM_BEHAVIOR),
)
const enterpriseRequirements = computed(() =>
  statements.value.filter((item) => item.kind === KIND_ENTERPRISE_REQUIREMENT),
)

const statusLabel = computed(() => {
  const status = result.value?.status
  if (status === 'explained') return '已解释'
  if (status === 'partial') return '部分解释（缺项见下）'
  if (status === 'refused') return '拒答：关键依据缺失'
  if (status === 'clarify') return '需先澄清商品身份'
  return status ?? '—'
})

function reset() {
  result.value = null
  error.value = ''
}

async function ask() {
  if (busy.value) return
  if (!productId.value && !supplierProductNo.value.trim()) {
    error.value = '请先选择商品或填写供应商货号：助手不会替你猜商品。'
    return
  }
  busy.value = true
  error.value = ''
  const outcome = await explainBlocking({
    question: question.value.trim(),
    productId: productId.value || null,
    supplierProductNo: supplierProductNo.value.trim() || null,
    taskId: taskId.value.trim() || null,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  result.value = outcome.data
  if (!outcome.ok && !outcome.data.status) {
    error.value = outcome.data.message ?? '解释请求被拒绝。'
  }
}

watch(
  () => props.scopeId,
  () => {
    productId.value = ''
    reset()
  },
)
</script>

<template>
  <section class="assistant-diagnosis" data-testid="assistant-diagnosis-panel">
    <h4>用业务证据解释商品阻断原因</h4>
    <p class="meta">
      只读解释：五类只读查询（问题、证据、任务状态、生成条件、平台规则）核对商品、当前修订与受影响
      SKU。助手没有改价、确认事实、批准、删除、重置、导出或发布工具；依据缺失时点名缺哪一项，
      不用知识片段代替真实商品事实。
    </p>

    <label class="field">
      <span>问题</span>
      <input v-model="question" type="text" data-testid="diagnosis-question" />
    </label>

    <label class="field">
      <span>商品</span>
      <select v-model="productId" data-testid="diagnosis-product">
        <option value="">（不指定，改用供应商货号）</option>
        <option v-for="product in products" :key="product.product_id" :value="product.product_id">
          {{ product.name ?? product.product_id }}（{{ product.product_id }}）
        </option>
      </select>
    </label>

    <label class="field">
      <span>供应商货号（不同供应商同号会先澄清）</span>
      <input
        v-model="supplierProductNo"
        type="text"
        placeholder="BG-2026-001"
        data-testid="diagnosis-supplier-no"
      />
    </label>

    <label class="field">
      <span>任务（可选）</span>
      <input v-model="taskId" type="text" data-testid="diagnosis-task" />
    </label>

    <div class="diagnosis-actions">
      <button type="button" :disabled="busy" data-testid="diagnosis-ask" @click="ask">
        让助手解释阻断原因
      </button>
      <button type="button" :disabled="busy" data-testid="diagnosis-reset" @click="reset">
        清空
      </button>
    </div>

    <p v-if="error" class="error" role="alert" data-testid="diagnosis-error">{{ error }}</p>

    <div v-if="result" class="diagnosis-result" data-testid="diagnosis-result">
      <p class="meta" data-testid="diagnosis-status">
        状态：{{ statusLabel }} · 写入 {{ result.writes ?? 0 }} 行 · 模式 {{ result.mode ?? '—' }}
      </p>
      <p v-if="result.message" class="error" data-testid="diagnosis-message">
        {{ result.message }}
      </p>
      <p v-if="result.answer_text" class="meta" data-testid="diagnosis-answer">
        {{ result.answer_text }}
      </p>

      <div v-if="result.status === 'clarify'" class="diagnosis-clarify" data-testid="diagnosis-clarify">
        <p class="error">不同供应商使用了相同货号，需要先澄清具体商品。</p>
        <ul>
          <li v-for="item in (result.identity?.candidates as Array<Record<string, string>>) ?? []" :key="item.supplier_product_id">
            供应商 {{ item.supplier_id }} · 商品 {{ item.product_id }} · 货号
            {{ item.supplier_product_no }}
          </li>
        </ul>
      </div>

      <div v-if="blocking.length" class="diagnosis-blocking" data-testid="diagnosis-blocking">
        <p class="meta">阻断项（{{ blocking.length }}）：</p>
        <table>
          <thead>
            <tr>
              <th>规则</th>
              <th>来源</th>
              <th>版本</th>
              <th>受影响 SKU</th>
              <th>修复动作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(item, index) in blocking" :key="`${item.rule}-${index}`">
              <td>{{ item.rule }}</td>
              <td>{{ item.rule_source ?? '—' }}（{{ item.rule_source_kind ?? '—' }}）</td>
              <td>{{ item.rule_version ?? '—' }}</td>
              <td>{{ item.affected_labels?.length ? item.affected_labels.join('、') : item.affected_sku_ids.join('、') }}</td>
              <td>{{ item.remedy ?? '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="productFacts.length" class="diagnosis-group" data-testid="diagnosis-product-facts">
        <p class="meta">商品事实（来自业务服务记录）：</p>
        <ul>
          <li v-for="item in productFacts" :key="item.statement_id">
            {{ item.text }}
            <span class="meta">（来源：{{ item.source_label }}）</span>
          </li>
        </ul>
      </div>

      <div v-if="platformBehaviors.length" class="diagnosis-group" data-testid="diagnosis-platform">
        <p class="meta">平台行为（平台快照，不代表店铺级验证）：</p>
        <ul>
          <li v-for="item in platformBehaviors" :key="item.statement_id">{{ item.text }}</li>
        </ul>
      </div>

      <div v-if="enterpriseRequirements.length" class="diagnosis-group" data-testid="diagnosis-enterprise">
        <p class="meta">企业规范（内部要求，不得冒充平台规则）：</p>
        <ul>
          <li v-for="item in enterpriseRequirements" :key="item.statement_id">{{ item.text }}</li>
        </ul>
      </div>

      <div v-if="evidence.length" class="diagnosis-evidence" data-testid="diagnosis-evidence">
        <p class="meta">获准摘录与受控定位（{{ evidence.length }} 条，不含磁盘路径）：</p>
        <ul>
          <li v-for="(item, index) in evidence" :key="item.evidence_id ?? index">
            {{ item.quote ?? '—' }}
            <span class="meta">· 定位 {{ JSON.stringify(item.locator ?? {}) }}</span>
          </li>
        </ul>
      </div>

      <div v-if="gaps.length" class="diagnosis-gaps" data-testid="diagnosis-gaps">
        <p class="error">依据缺失（缺哪一项已点名）：</p>
        <ul>
          <li v-for="(item, index) in gaps" :key="`${item.missing}-${index}`">
            缺 {{ item.missing }}：{{ item.message }}
          </li>
        </ul>
      </div>

      <div v-if="manualEntries.length" class="diagnosis-manual" data-testid="diagnosis-manual-entries">
        <p class="meta">人工修复入口（助手不代为执行）：</p>
        <ul>
          <li v-for="(item, index) in manualEntries" :key="`${item.entry}-${index}`">
            {{ item.label }}（{{ item.entry }}）—— {{ item.reason }}
          </li>
        </ul>
      </div>

      <p v-if="toolCalls.length" class="meta" data-testid="diagnosis-tool-calls">
        本轮只读工具：{{ toolCalls.map((item) => item.tool_name).join(' → ') }}
      </p>
      <p v-if="result.price_policy" class="meta">{{ result.price_policy }}</p>
      <p v-if="result.scope_notice" class="meta">{{ result.scope_notice }}</p>
    </div>
  </section>
</template>

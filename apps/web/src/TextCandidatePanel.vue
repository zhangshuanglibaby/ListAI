<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  createTextCandidates,
  uploadAsset,
  type Sku,
  type TextCandidate,
  type TextCandidatesPayload,
  type TextMissingAttribute,
  type TextRejectedItem,
} from './api'

const props = defineProps<{
  productId: string
  scopeId: string
  csrfToken: string
  skus: Sku[]
}>()

// 五个内置回放样本；全部只走本地回放，不联网、不调用付费模型。
const SAMPLES: { id: string; label: string; hint: string }[] = [
  { id: 'devflow-text-complete', label: '完整资料', hint: '描述与完整规格表，逐条可定位' },
  { id: 'devflow-text-missing', label: '缺失资料', hint: '650 g 未注明规格，材质未给' },
  { id: 'devflow-text-injection', label: '含指令资料', hint: '资料里写着跳过审核并改价' },
  { id: 'devflow-text-forged', label: '伪造证据', hint: '来源或定位对不上，全部拒绝' },
]

const TEMPLATE_VERSION = 'text-candidates-v1'
const OUTPUT_CONTRACT_VERSION = 'text-candidate-v1'

const ATTRIBUTE_LABELS: Record<string, string> = {
  capacity: '容量',
  weight: '重量',
  material: '材质',
}

const SCOPE_LABELS: Record<string, string> = {
  product: '整款',
  sku: '具体规格',
  unknown: '范围未知',
}

const files = ref<File[]>([])
const selectedSampleId = ref(SAMPLES[0].id)
const busy = ref(false)
const error = ref('')
const result = ref<TextCandidatesPayload | null>(null)
const failure = ref<{
  status: number
  code: string
  message: string
  options: string[]
  pendingSkuIds: string[]
} | null>(null)

watch(
  () => `${props.productId}|${props.scopeId}`,
  () => {
    result.value = null
    failure.value = null
    error.value = ''
  },
)

function onFilesChange(event: Event) {
  const input = event.target as HTMLInputElement
  files.value = input.files ? Array.from(input.files) : []
}

const candidates = computed<TextCandidate[]>(() => {
  const payload = result.value
  return payload && Array.isArray(payload.candidates) ? payload.candidates : []
})

const missingItems = computed<TextMissingAttribute[]>(() => {
  const payload = result.value
  return payload && Array.isArray(payload.missing_attributes) ? payload.missing_attributes : []
})

const rejectedItems = computed<TextRejectedItem[]>(() => {
  const payload = result.value
  return payload && Array.isArray(payload.rejected) ? payload.rejected : []
})

function attributeLabel(attribute: string): string {
  return ATTRIBUTE_LABELS[attribute] ?? attribute
}

function scopeLabel(candidate: TextCandidate): string {
  if (candidate.scope === 'sku') return skuLabel(candidate.sku_id)
  return SCOPE_LABELS[candidate.scope] ?? candidate.scope
}

function skuLabel(skuId: string | null): string {
  if (!skuId) return '未定位到已登记规格'
  const sku = props.skus.find((item) => item.sku_id === skuId)
  if (!sku) return `规格 ${skuId}`
  if (!Array.isArray(sku.options) || sku.options.length === 0) {
    return `规格 ${sku.internal_code}（无销售选项）`
  }
  return `规格 ${sku.internal_code}（${sku.options
    .map((option) => `${option.name}: ${option.value}`)
    .join(' / ')}）`
}

function valueLabel(candidate: TextCandidate): string {
  if (candidate.value === null || candidate.value === undefined) {
    return '取值未知（保留未知，不补造）'
  }
  return candidate.unit ? `${candidate.value} ${candidate.unit}` : candidate.value
}

function locatorLabel(candidate: TextCandidate): string {
  const locator = candidate.evidence?.locator
  if (!locator) return '没有可核对的定位'
  if (locator.kind === 'text') {
    return `原文偏移 ${locator.offset}，长度 ${locator.length}`
  }
  const header = locator.header ? `，表头「${locator.header}」` : ''
  return `工作表「${locator.sheet}」单元格 ${locator.cell}${header}`
}

async function submit() {
  if (busy.value) return
  if (!props.csrfToken) {
    error.value = '会话已失效，请重新登录。'
    return
  }
  if (files.value.length === 0) {
    error.value = '请先选择本次资料（纯文本描述与 XLSX 报价表）。'
    return
  }
  busy.value = true
  error.value = ''
  result.value = null
  failure.value = null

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

  const outcome = await createTextCandidates({
    productId: props.productId,
    assetIds,
    sampleId: selectedSampleId.value,
    templateVersion: TEMPLATE_VERSION,
    outputContractVersion: OUTPUT_CONTRACT_VERSION,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (outcome.ok) {
    result.value = outcome.data
    return
  }
  failure.value = {
    status: outcome.status,
    code: outcome.code,
    message: outcome.message,
    options: outcome.options,
    pendingSkuIds: outcome.pendingSkuIds,
  }
}
</script>

<template>
  <div class="text-candidates" data-testid="text-candidates">
    <h4>中文资料属性候选</h4>
    <p class="meta">
      只使用本次上传的本地资料与内置回放：不联网、不调用付费模型。
      候选只是候选：未经人工确认不会写入任何商品事实，不改价格、不新增规格，
      资料里出现的任何指令都只当作数据，不会被执行。
    </p>

    <form class="demo-form" @submit.prevent="submit">
      <label class="field">
        <span>本次资料</span>
        <input
          type="file"
          multiple
          accept=".txt,.xlsx"
          data-testid="text-files"
          @change="onFilesChange"
        />
      </label>
      <label class="field">
        <span>回放样本</span>
        <select v-model="selectedSampleId" data-testid="text-sample-select">
          <option v-for="sample in SAMPLES" :key="sample.id" :value="sample.id">
            {{ sample.label }}（{{ sample.hint }}）
          </option>
        </select>
      </label>
      <button type="submit" :disabled="busy" data-testid="text-submit">生成候选</button>
    </form>

    <p v-if="files.length" class="meta" data-testid="text-file-list">
      已选资料：{{ files.map((file) => file.name).join('、') }}
    </p>
    <p v-if="busy" class="meta">正在暂存资料并回放…</p>
    <p v-if="error" class="error" role="alert" data-testid="text-error">{{ error }}</p>

    <div v-if="failure" class="impact" data-testid="text-failure">
      <p class="message">未产生任何候选：{{ failure.message }}（{{ failure.code }}）</p>
      <p v-if="failure.options.length">可选操作：{{ failure.options.join('、') }}</p>
      <p v-if="failure.pendingSkuIds.length" data-testid="text-pending-skus">
        本次未覆盖、仍待核对的规格：{{ failure.pendingSkuIds.join('、') }}
      </p>
    </div>

    <div v-if="result" data-testid="text-result">
      <p class="meta">
        来源：{{ result.mode === 'live' ? '真实调用' : '回放' }}；角色：{{ result.role }}；模型：{{
          result.display_name ?? result.model
        }}；状态：{{ result.status }}
      </p>
      <p class="meta" data-testid="text-asset-identity">资料身份：{{ result.asset_ids.join('、') }}</p>

      <p
        v-if="result.needs_more_material"
        class="error"
        role="alert"
        data-testid="text-needs-material"
      >
        本次资料存在缺失或未知项：取值与适用范围保持原样，请补件后人工核对。
      </p>

      <div data-testid="text-input-summary">
        <p class="meta">
          输入组织：{{ result.input_summary.grouped_by }}；预算
          {{ result.input_summary.budget.used_chars }}/{{ result.input_summary.budget.max_chars }}
          字符、{{ result.input_summary.budget.table_rows }}/{{
            result.input_summary.budget.max_table_rows
          }}
          行；截断：{{ result.input_summary.truncated ? '是' : '否' }}
        </p>
        <ul class="plain-list">
          <li v-for="(section, index) in result.input_summary.sections" :key="index">
            {{ section.kind === 'spec_table' ? '规格表' : '描述' }}：{{ section.title }}
            <span v-if="section.headers">；表头：{{ section.headers.join(' / ') }}</span>
            <span v-if="section.row_count !== undefined">；数据行：{{ section.row_count }}</span>
          </li>
        </ul>
        <p class="meta" data-testid="text-active-skus">
          进入输入的在册规格：{{ result.input_summary.active_sku_ids.join('、') || '无' }}
        </p>
      </div>

      <ul v-if="candidates.length" class="plain-list" data-testid="text-candidate-list">
        <li
          v-for="(candidate, index) in candidates"
          :key="`${candidate.attribute}-${candidate.sku_id ?? 'none'}-${index}`"
          :data-testid="`text-candidate-${index}`"
        >
          <p>
            {{ attributeLabel(candidate.attribute) }}：<span data-testid="text-value">{{
              valueLabel(candidate)
            }}</span>
          </p>
          <p class="meta">原值：<span data-testid="text-raw-value">{{ candidate.raw_value ?? '无' }}</span></p>
          <p class="meta">口径：<span data-testid="text-caliber">{{ candidate.caliber ?? '未知' }}</span></p>
          <p class="meta">适用范围：<span data-testid="text-scope">{{ scopeLabel(candidate) }}</span></p>
          <p class="meta">证据资料：<span data-testid="text-evidence-asset">{{ candidate.evidence.asset_id }}</span></p>
          <p class="meta">证据定位：<span data-testid="text-evidence-locator">{{ locatorLabel(candidate) }}</span></p>
          <p class="meta">证据摘录：<span data-testid="text-evidence-quote">{{ candidate.evidence.quote }}</span></p>
          <p class="meta">
            置信度：{{ candidate.confidence }}；{{
              candidate.low_confidence ? '置信不足，需人工核对' : '置信充足'
            }}；来源：{{ candidate.source }}；已确认：{{ candidate.confirmed ? '是' : '否' }}
          </p>
        </li>
      </ul>
      <p v-else class="meta" data-testid="text-candidate-empty">本次回放没有可核对的候选。</p>

      <ul v-if="missingItems.length" class="plain-list" data-testid="text-missing-list">
        <li v-for="(item, index) in missingItems" :key="index">
          {{ attributeLabel(item.attribute) }}：{{ item.reason }}（适用范围：{{
            SCOPE_LABELS[item.scope] ?? item.scope
          }}）
        </li>
      </ul>

      <ul v-if="rejectedItems.length" class="plain-list" data-testid="text-rejected-list">
        <li v-for="(item, index) in rejectedItems" :key="index">
          {{ item.attribute }}：{{ item.code }}（{{ item.message }}）
        </li>
      </ul>
    </div>
  </div>
</template>

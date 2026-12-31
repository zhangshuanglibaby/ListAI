<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import {
  createConflictAnalysis,
  fetchProductImages,
  uploadAsset,
  type ConflictAnalysisPayload,
  type ConflictCandidate,
  type ConflictComparison,
  type ConflictEvidence,
  type ConflictIssue,
  type ConflictRejectedItem,
  type ProductImage,
  type Sku,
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
    id: 'devflow-conflict-complete',
    label: '完整资料',
    hint: '牛津布与聚酯纤维、小号 520 g 与大号 680 g、范围未知的 650 g、防泼水与防水',
  },
  {
    id: 'devflow-conflict-samescope',
    label: '同范围矛盾',
    hint: '描述与报价表对小号净重给出 520 g 与 560 g；大号 680 g 范围不同',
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
  {
    id: 'devflow-conflict-illegal',
    label: '引用非法候选 ID',
    hint: '语义判断引用了本次不存在的候选，整条作废',
  },
  {
    id: 'devflow-conflict-invalid',
    label: '试图多数表决',
    hint: '夹具多出投票字段，输出整体丢弃',
  },
]

const TEMPLATE_VERSION = 'conflict-analysis-v1'
const OUTPUT_CONTRACT_VERSION = 'conflict-issue-v1'

const LEVEL_FILTERS: { id: string; label: string }[] = [
  { id: 'all', label: '全部' },
  { id: 'blocking', label: '阻断' },
  { id: 'warning', label: '警告' },
  { id: 'advisory', label: '建议' },
]

const files = ref<File[]>([])
const images = ref<ProductImage[]>([])
const selectedImageId = ref('')
const selectedSampleId = ref(SAMPLES[0].id)
const levelFilter = ref('all')
const busy = ref(false)
const error = ref('')
const result = ref<ConflictAnalysisPayload | null>(null)
const failure = ref<{
  status: number
  code: string
  message: string
  options: string[]
  pendingSkuIds: string[]
} | null>(null)

const issues = computed<ConflictIssue[]>(() => {
  const payload = result.value
  return payload && Array.isArray(payload.issues) ? payload.issues : []
})

const visibleIssues = computed<ConflictIssue[]>(() => {
  if (levelFilter.value === 'all') return issues.value
  return issues.value.filter((issue) => issue.level === levelFilter.value)
})

const candidates = computed<ConflictCandidate[]>(() => {
  const payload = result.value
  return payload && Array.isArray(payload.candidates) ? payload.candidates : []
})

const comparisons = computed<ConflictComparison[]>(() => {
  const payload = result.value
  return payload && Array.isArray(payload.comparisons) ? payload.comparisons : []
})

const rejectedItems = computed<ConflictRejectedItem[]>(() => {
  const payload = result.value
  return payload && Array.isArray(payload.rejected) ? payload.rejected : []
})

const selectedSample = computed(
  () => SAMPLES.find((sample) => sample.id === selectedSampleId.value) ?? SAMPLES[0],
)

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
    selectedImageId.value = images.value.length > 0 ? images.value[0].image_id : ''
  }
}

onMounted(loadImages)

watch(
  () => `${props.productId}|${props.scopeId}`,
  () => {
    result.value = null
    failure.value = null
    error.value = ''
    void loadImages()
  },
)

function onFilesChange(event: Event) {
  const input = event.target as HTMLInputElement
  files.value = input.files ? Array.from(input.files) : []
}

function skuLabel(skuId: string): string {
  const sku = props.skus.find((item) => item.sku_id === skuId)
  if (!sku) return `规格 ${skuId}`
  if (!Array.isArray(sku.options) || sku.options.length === 0) {
    return `规格 ${sku.internal_code}（无销售选项）`
  }
  return `规格 ${sku.internal_code}（${sku.options
    .map((option) => `${option.name}: ${option.value}`)
    .join(' / ')}）`
}

function skuListLabel(skuIds: string[]): string {
  if (skuIds.length === 0) return '不关联任何规格（范围未知或未分配）'
  return skuIds.map(skuLabel).join('、')
}

function candidateValueLabel(candidate: ConflictCandidate): string {
  return candidate.unit ? `${candidate.value} ${candidate.unit}` : candidate.value
}

function evidenceLabel(evidence: ConflictEvidence): string {
  const verified = evidence.verified ? '已在本机核对' : '回放摘录，未逐字核对'
  if (evidence.source_kind === 'image') {
    const region = evidence.region
      ? `区域 x=${evidence.region.x} y=${evidence.region.y} ${evidence.region.width}×${evidence.region.height}`
      : '无可信坐标，不伪造框选'
    return `图片 ${evidence.image_id ?? '无'}；${region}；${verified}`
  }
  const locator = evidence.locator
  if (!locator) return `摘录：${evidence.quote ?? '无'}；${verified}`
  if (locator.kind === 'text') {
    return `资料 ${evidence.asset_id ?? '无'}；原文偏移 ${locator.offset}，长度 ${locator.length}；${verified}`
  }
  const header = locator.header ? `，表头「${locator.header}」` : ''
  return `资料 ${evidence.asset_id ?? '无'}；工作表「${locator.sheet}」单元格 ${locator.cell}${header}；${verified}`
}

function locateLabel(issue: ConflictIssue): string {
  const parts: string[] = []
  if (issue.locate.cells.length) {
    parts.push(
      `表格 ${issue.locate.cells
        .map((cell) => `${cell.sheet}!${cell.cell}`)
        .join('、')}`,
    )
  }
  if (issue.locate.text_offsets.length) {
    parts.push(
      `原文偏移 ${issue.locate.text_offsets
        .map((offset) => `${offset.offset}+${offset.length}`)
        .join('、')}`,
    )
  }
  if (issue.locate.regions.length) {
    parts.push(`图片区域 ${issue.locate.regions.length} 处`)
  }
  if (parts.length === 0) return '本条没有可定位的证据坐标'
  return parts.join('；')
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

  const outcome = await createConflictAnalysis({
    productId: props.productId,
    assetIds,
    imageId: selectedImageId.value || null,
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
  <div class="conflict-analysis" data-testid="conflict-analysis">
    <h4>识别语义冲突并列出待核实问题</h4>
    <p class="meta">
      只使用本次上传的本地资料、可选的规格参数表图片与内置回放：不联网、不调用付费模型、不落库。
      先分清含义、口径与适用范围再判断是否冲突；模型只能引用本次真实存在的候选 ID 并给出理由，
      确认与取舍永远由人完成——每条问题的「已确认」恒为否。
    </p>

    <form class="demo-form" @submit.prevent="submit">
      <label class="field">
        <span>本次资料</span>
        <input
          type="file"
          multiple
          accept=".txt,.xlsx"
          data-testid="conflict-files"
          @change="onFilesChange"
        />
      </label>
      <label class="field">
        <span>规格参数表图片（可选）</span>
        <select v-model="selectedImageId" data-testid="conflict-image-select">
          <option value="">不附带图片</option>
          <option v-for="item in images" :key="item.image_id" :value="item.image_id">
            {{ item.original_filename }}（身份 {{ item.image_id }}）
          </option>
        </select>
      </label>
      <label class="field">
        <span>回放样本</span>
        <select v-model="selectedSampleId" data-testid="conflict-sample-select">
          <option v-for="sample in SAMPLES" :key="sample.id" :value="sample.id">
            {{ sample.label }}（{{ sample.hint }}）
          </option>
        </select>
      </label>
      <button type="submit" :disabled="busy" data-testid="conflict-submit">分析冲突</button>
    </form>

    <p class="meta" data-testid="conflict-sample-hint">当前样本：{{ selectedSample.label }}</p>
    <p v-if="files.length" class="meta" data-testid="conflict-file-list">
      已选资料：{{ files.map((file) => file.name).join('、') }}
    </p>
    <p v-if="busy" class="meta">正在暂存资料并回放…</p>
    <p v-if="error" class="error" role="alert" data-testid="conflict-error">{{ error }}</p>

    <div v-if="failure" class="impact" data-testid="conflict-failure">
      <p class="message">未产生任何问题：{{ failure.message }}（{{ failure.code }}）</p>
      <p v-if="failure.options.length">可选操作：{{ failure.options.join('、') }}</p>
      <p v-if="failure.pendingSkuIds.length" data-testid="conflict-pending-skus">
        本次未覆盖、仍待核对的规格：{{ failure.pendingSkuIds.join('、') }}
      </p>
    </div>

    <div v-if="result" data-testid="conflict-result">
      <p class="meta">
        来源：{{ result.mode === 'live' ? '真实调用' : '回放' }}；角色：{{ result.role }}；能力：{{
          result.capability
        }}；状态：{{ result.status }}；模型：{{ result.display_name ?? result.model ?? '无（确定性规则）' }}
      </p>
      <p class="meta" data-testid="conflict-asset-identity">
        资料身份：{{ result.asset_ids.join('、') }}；图片：{{ result.image_id ?? '无' }}
      </p>
      <p class="meta" data-testid="conflict-guarantees">
        自动确认：{{ result.guarantees.auto_confirm ? '是' : '否' }}；多数表决：{{
          result.guarantees.majority_vote ? '是' : '否'
        }}；静默丢弃证据：{{ result.guarantees.silent_evidence_drop ? '是' : '否' }}；范围扩大：{{
          result.scope_expansion
        }}
      </p>
      <p class="meta" data-testid="conflict-counts">
        候选 {{ result.candidates.length }} 条；对照 {{ result.comparisons.length }} 条；问题
        {{ result.issue_count }} 条（阻断 {{ result.blocking_count }} / 警告
        {{ result.warning_count }} / 建议 {{ result.advisory_count }}）
      </p>

      <p
        v-if="result.needs_more_material"
        class="error"
        role="alert"
        data-testid="conflict-needs-material"
      >
        本次存在阻断问题：必须先修复并重新分析，才可继续生成、审批与导出。
      </p>

      <div class="field" data-testid="conflict-level-filter">
        <span>按级别筛选</span>
        <button
          v-for="filter in LEVEL_FILTERS"
          :key="filter.id"
          type="button"
          :data-testid="`conflict-filter-${filter.id}`"
          :disabled="levelFilter === filter.id"
          @click="levelFilter = filter.id"
        >
          {{ filter.label }}
        </button>
      </div>

      <ul v-if="visibleIssues.length" class="plain-list" data-testid="conflict-issue-list">
        <li
          v-for="issue in visibleIssues"
          :id="`conflict-issue-${issue.issue_id}`"
          :key="issue.issue_id"
          :data-testid="`conflict-issue-${issue.issue_id}`"
        >
          <p>
            <span data-testid="conflict-issue-level">{{ issue.level_label }}</span>
            ｜<span data-testid="conflict-issue-category">{{ issue.category_label }}</span>
            ｜{{ issue.attribute_label ?? issue.attribute ?? '未指定属性' }}
            <span v-if="issue.caliber_label">（{{ issue.caliber_label }}）</span>
          </p>
          <p class="meta">
            问题身份：<span data-testid="conflict-issue-id">{{ issue.issue_id }}</span>；序号
            {{ issue.position }}；状态 {{ issue.status }}；已确认：{{
              issue.confirmed ? '是' : '否'
            }}
          </p>
          <p class="meta" data-testid="conflict-issue-rule">
            规则：{{ issue.rule }}（版本 {{ issue.rule_version }}，来源 {{ issue.rule_source }}，声明级别
            {{ issue.rule_declared_level }}）；本条级别：{{ issue.level_label }}；代码
            {{ issue.code }}
          </p>
          <p class="meta" data-testid="conflict-issue-skus">
            关联规格：{{ skuListLabel(issue.related_sku_ids) }}
          </p>
          <p class="meta" data-testid="conflict-issue-candidates">
            引用候选：{{ issue.candidate_ids.length ? issue.candidate_ids.join('、') : '无（规则推导）' }}
          </p>
          <p class="meta" data-testid="conflict-issue-reason">理由：{{ issue.reason }}</p>
          <p class="meta" data-testid="conflict-issue-remediation">修复动作：{{ issue.remediation }}</p>
          <p class="meta" data-testid="conflict-issue-recheck">复查：{{ issue.recheck }}</p>
          <p class="meta" data-testid="conflict-issue-locate">定位：{{ locateLabel(issue) }}</p>
          <ul v-if="issue.evidence.length" class="plain-list" data-testid="conflict-issue-evidence">
            <li v-for="(evidence, index) in issue.evidence" :key="index">
              <p class="meta">证据：{{ evidenceLabel(evidence) }}</p>
              <p class="meta">摘录：{{ evidence.quote ?? '无' }}</p>
            </li>
          </ul>
          <ul
            v-if="issue.knowledge_refs.length"
            class="plain-list"
            data-testid="conflict-issue-knowledge"
          >
            <li v-for="(ref, index) in issue.knowledge_refs" :key="index">
              <p class="meta">
                知识引用（非商品证据）：{{ ref.source }} {{ ref.version }} —— {{ ref.statement }}
              </p>
            </li>
          </ul>
        </li>
      </ul>
      <p v-else class="meta" data-testid="conflict-issue-empty">本次回放没有待核实问题。</p>

      <ul v-if="comparisons.length" class="plain-list" data-testid="conflict-comparison-list">
        <li
          v-for="comparison in comparisons"
          :key="comparison.comparison_id"
          :data-testid="`conflict-comparison-${comparison.judgment_id}`"
        >
          <p>
            <span data-testid="conflict-comparison-relation">{{ comparison.relation_label }}</span>
            ｜{{ comparison.attribute }}
          </p>
          <p class="meta">引用候选：{{ comparison.candidate_ids.join('、') }}</p>
          <p class="meta" data-testid="conflict-comparison-rationale">理由：{{ comparison.rationale }}</p>
          <ul v-if="comparison.evidence.length" class="plain-list">
            <li v-for="(evidence, index) in comparison.evidence" :key="index">
              <p class="meta">证据：{{ evidenceLabel(evidence) }}</p>
            </li>
          </ul>
          <ul v-if="comparison.knowledge_refs.length" class="plain-list">
            <li v-for="(ref, index) in comparison.knowledge_refs" :key="index">
              <p class="meta">
                知识引用（非商品证据）：{{ ref.source }} {{ ref.version }} —— {{ ref.statement }}
              </p>
            </li>
          </ul>
        </li>
      </ul>

      <ul v-if="candidates.length" class="plain-list" data-testid="conflict-candidate-list">
        <li
          v-for="candidate in candidates"
          :key="candidate.candidate_id"
          :data-testid="`conflict-candidate-${candidate.candidate_id}`"
        >
          <p>
            {{ candidate.label }}（{{ candidate.caliber_label }}）：
            <span data-testid="conflict-candidate-value">{{ candidateValueLabel(candidate) }}</span>
          </p>
          <p class="meta">
            候选 ID：<span data-testid="conflict-candidate-id">{{ candidate.candidate_id }}</span>
            ；类型：{{ candidate.kind === 'claim' ? '声明型' : '规范分组' }}；适用范围：{{
              candidate.scope_label
            }}
          </p>
          <p class="meta" data-testid="conflict-candidate-applicable">
            适用规格：{{ skuListLabel(candidate.applicable_sku_ids) }}
          </p>
          <p class="meta">
            证据 {{ candidate.evidence_count }} 条；来源 {{ candidate.source }}；已确认：{{
              candidate.confirmed ? '是' : '否'
            }}
          </p>
        </li>
      </ul>

      <ul v-if="result.coverage.length" class="plain-list" data-testid="conflict-coverage-list">
        <li v-for="entry in result.coverage" :key="entry.field_code">
          {{ entry.field_code }}（{{ entry.required ? '必填' : '非必填' }}，{{
            entry.applicable_level
          }}）：{{ entry.covered ? '已覆盖' : `缺 ${entry.missing_sku_ids.join('、')}` }}
        </li>
      </ul>

      <ul v-if="rejectedItems.length" class="plain-list" data-testid="conflict-rejected-list">
        <li v-for="(item, index) in rejectedItems" :key="index">
          {{ item.code }}（{{ item.message }}）{{ item.judgment_id ? `；判断 ${item.judgment_id}` : '' }}
        </li>
      </ul>
    </div>
  </div>
</template>

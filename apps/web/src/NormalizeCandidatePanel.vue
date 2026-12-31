<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import {
  createNormalizeCandidates,
  fetchProductImages,
  uploadAsset,
  type NormalizeCandidatesPayload,
  type NormalizeConflict,
  type NormalizeGroup,
  type NormalizeRejectedItem,
  type NormalizeSource,
  type ProductImage,
  type Sku,
} from './api'

const props = defineProps<{
  productId: string
  scopeId: string
  csrfToken: string
  skus: Sku[]
}>()

// 两个内置回放样本；全部只走本地回放，不联网、不调用付费模型。
const SAMPLES: { id: string; label: string; hint: string }[] = [
  {
    id: 'devflow-normalize-complete',
    label: '完整资料',
    hint: '描述、规格表与规格参数表图片，等价单位与不同口径并存',
  },
  {
    id: 'devflow-normalize-unknown',
    label: '范围未知资料',
    hint: '650 g 未注明规格，大号 30 L 只覆盖大号',
  },
]

const TEMPLATE_VERSION = 'normalize-candidates-v1'
const OUTPUT_CONTRACT_VERSION = 'normalize-candidate-v1'

const SOURCE_KIND_LABELS: Record<string, string> = {
  description_text: '文字描述',
  spec_table: '规格表',
  image: '详情图片',
}

const files = ref<File[]>([])
const images = ref<ProductImage[]>([])
const selectedImageId = ref('')
const selectedSampleId = ref(SAMPLES[0].id)
const busy = ref(false)
const error = ref('')
const result = ref<NormalizeCandidatesPayload | null>(null)
const failure = ref<{
  status: number
  code: string
  message: string
  options: string[]
  pendingSkuIds: string[]
} | null>(null)

const groups = computed<NormalizeGroup[]>(() => {
  const payload = result.value
  return payload && Array.isArray(payload.groups) ? payload.groups : []
})

const unconvertibleItems = computed<NormalizeSource[]>(() => {
  const payload = result.value
  return payload && Array.isArray(payload.unconvertible) ? payload.unconvertible : []
})

const conflictItems = computed<NormalizeConflict[]>(() => {
  const payload = result.value
  return payload && Array.isArray(payload.conflicts) ? payload.conflicts : []
})

const rejectedItems = computed<NormalizeRejectedItem[]>(() => {
  const payload = result.value
  return payload && Array.isArray(payload.rejected) ? payload.rejected : []
})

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

function applicableLabel(skuIds: string[]): string {
  if (skuIds.length === 0) return '不分配到任何规格（范围未知）'
  return skuIds.map(skuLabel).join('、')
}

function groupValueLabel(group: NormalizeGroup): string {
  return group.normalized_unit
    ? `${group.normalized_value} ${group.normalized_unit}`
    : group.normalized_value
}

function sourceValueLabel(source: NormalizeSource): string {
  const raw = source.raw_value ?? source.value ?? '无'
  return source.unit ? `${raw}（单位 ${source.unit}）` : raw
}

function conversionLabel(source: NormalizeSource): string {
  const conversion = source.conversion
  if (!conversion) return '无需换算'
  return `${conversion.from_value} ${conversion.from_unit} → ${conversion.result} ${
    conversion.to_unit
  }（系数 ${conversion.factor}，精度 ${conversion.precision}${conversion.rounded ? '，已舍入' : '，精确'}）`
}

function evidenceLabel(source: NormalizeSource): string {
  const evidence = source.evidence
  if (!evidence) return '没有可核对的证据'
  const verified = evidence.verified ? '已在本机核对' : '回放摘录，未逐字核对'
  if (evidence.source_kind === 'image') {
    const region = evidence.region
      ? `区域 x=${evidence.region.x} y=${evidence.region.y} ${evidence.region.width}×${evidence.region.height}`
      : '无可信坐标，不伪造框选'
    return `图片 ${evidence.image_id}；${region}；${verified}`
  }
  const locator = evidence.locator
  if (!locator) return `摘录：${evidence.quote}；${verified}`
  if (locator.kind === 'text') {
    return `资料 ${evidence.asset_id}；原文偏移 ${locator.offset}，长度 ${locator.length}；${verified}`
  }
  const header = locator.header ? `，表头「${locator.header}」` : ''
  return `资料 ${evidence.asset_id}；工作表「${locator.sheet}」单元格 ${locator.cell}${header}；${verified}`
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

  const outcome = await createNormalizeCandidates({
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
  <div class="normalize-candidates" data-testid="normalize-candidates">
    <h4>统一属性单位、口径与规格范围</h4>
    <p class="meta">
      只使用本次上传的本地资料、可选的规格参数表图片与内置回放：不联网、不调用付费模型、不落库。
      先分清含义、口径与适用范围再判断是否冲突：织物类型与纤维成分、净重与包装重量永不合并；
      范围未知的取值自成一组，不会被分配到整款或任何规格。
    </p>

    <form class="demo-form" @submit.prevent="submit">
      <label class="field">
        <span>本次资料</span>
        <input
          type="file"
          multiple
          accept=".txt,.xlsx"
          data-testid="normalize-files"
          @change="onFilesChange"
        />
      </label>
      <label class="field">
        <span>规格参数表图片（可选）</span>
        <select v-model="selectedImageId" data-testid="normalize-image-select">
          <option value="">不附带图片</option>
          <option v-for="item in images" :key="item.image_id" :value="item.image_id">
            {{ item.original_filename }}（身份 {{ item.image_id }}）
          </option>
        </select>
      </label>
      <label class="field">
        <span>回放样本</span>
        <select v-model="selectedSampleId" data-testid="normalize-sample-select">
          <option v-for="sample in SAMPLES" :key="sample.id" :value="sample.id">
            {{ sample.label }}（{{ sample.hint }}）
          </option>
        </select>
      </label>
      <button type="submit" :disabled="busy" data-testid="normalize-submit">统一口径</button>
    </form>

    <p v-if="files.length" class="meta" data-testid="normalize-file-list">
      已选资料：{{ files.map((file) => file.name).join('、') }}
    </p>
    <p v-if="busy" class="meta">正在暂存资料并回放…</p>
    <p v-if="error" class="error" role="alert" data-testid="normalize-error">{{ error }}</p>

    <div v-if="failure" class="impact" data-testid="normalize-failure">
      <p class="message">未产生任何分组：{{ failure.message }}（{{ failure.code }}）</p>
      <p v-if="failure.options.length">可选操作：{{ failure.options.join('、') }}</p>
      <p v-if="failure.pendingSkuIds.length" data-testid="normalize-pending-skus">
        本次未覆盖、仍待核对的规格：{{ failure.pendingSkuIds.join('、') }}
      </p>
    </div>

    <div v-if="result" data-testid="normalize-result">
      <p class="meta">
        来源：{{ result.mode === 'live' ? '真实调用' : '回放' }}；角色：{{ result.role }}；能力：{{
          result.capability
        }}；状态：{{ result.status }}；模型：{{ result.display_name ?? result.model ?? '无（确定性规则）' }}
      </p>
      <p class="meta" data-testid="normalize-asset-identity">
        资料身份：{{ result.asset_ids.join('、') }}；图片：{{ result.image_id ?? '无' }}
      </p>
      <p class="meta" data-testid="normalize-evidence-total">
        规范分组 {{ result.groups.length }} 组；原始证据 {{ result.evidence_total }} 条；单列
        {{ result.unconvertible.length }} 条；范围扩大：{{ result.scope_expansion }}
      </p>

      <p
        v-if="result.needs_more_material"
        class="error"
        role="alert"
        data-testid="normalize-needs-material"
      >
        本次存在范围未知或无法换算的取值：保持原样，请补件后人工核对。
      </p>

      <ul v-if="groups.length" class="plain-list" data-testid="normalize-group-list">
        <li
          v-for="group in groups"
          :key="group.group_id"
          :data-testid="`normalize-group-${group.group_id}`"
        >
          <p>
            {{ group.label }}（{{ group.caliber_label }}）：<span data-testid="normalize-group-value">{{
              groupValueLabel(group)
            }}</span>
          </p>
          <p class="meta">
            规范分组：<span data-testid="normalize-group-id">{{ group.group_id }}</span>；适用范围：{{
              group.scope_label
            }}
          </p>
          <p class="meta" data-testid="normalize-group-applicable">
            适用规格：{{ applicableLabel(group.applicable_sku_ids) }}
          </p>
          <p class="meta">
            来源 {{ group.source_count }} 条 / 证据 {{ group.evidence_count }} 条；已确认：{{
              group.confirmed ? '是' : '否'
            }}
          </p>
          <ul class="plain-list" data-testid="normalize-group-sources">
            <li v-for="(source, index) in group.sources" :key="`${source.evidence_key}-${index}`">
              <p class="meta">
                {{ SOURCE_KIND_LABELS[source.source_kind] ?? source.source_kind }}｜原值：{{
                  sourceValueLabel(source)
                }}
              </p>
              <p class="meta" data-testid="normalize-source-conversion">
                换算：{{ conversionLabel(source) }}
              </p>
              <p class="meta">口径：{{ source.declared_caliber ?? '未知' }}；声明属性：{{ source.declared_attribute }}</p>
              <p class="meta">证据：{{ evidenceLabel(source) }}</p>
              <p class="meta">摘录：{{ source.evidence?.quote ?? '无' }}</p>
              <p class="meta">
                置信度：{{ source.confidence }}；{{
                  source.low_confidence ? '置信不足，需人工核对' : '置信充足'
                }}
              </p>
            </li>
          </ul>
        </li>
      </ul>
      <p v-else class="meta" data-testid="normalize-group-empty">本次回放没有可核对的规范分组。</p>

      <ul v-if="unconvertibleItems.length" class="plain-list" data-testid="normalize-unconvertible-list">
        <li v-for="(item, index) in unconvertibleItems" :key="index">
          {{ item.attribute }}：{{ item.raw_value ?? item.value ?? '无' }}（{{ item.code }}）——{{
            item.message
          }}
        </li>
      </ul>

      <ul v-if="conflictItems.length" class="plain-list" data-testid="normalize-conflict-list">
        <li v-for="(item, index) in conflictItems" :key="index">
          {{ item.attribute }} / {{ item.caliber }}：{{ item.message }}；重叠规格：{{
            applicableLabel(item.overlapping_sku_ids)
          }}；规范值：{{ item.values.map((value) => value.normalized_value).join('、') }}
        </li>
      </ul>

      <ul v-if="rejectedItems.length" class="plain-list" data-testid="normalize-rejected-list">
        <li v-for="(item, index) in rejectedItems" :key="index">
          {{ item.attribute }}：{{ item.code }}（{{ item.message }}）
        </li>
      </ul>
    </div>
  </div>
</template>

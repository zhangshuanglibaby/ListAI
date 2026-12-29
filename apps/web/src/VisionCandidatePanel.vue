<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  assetContentUrl,
  createVisionCandidates,
  fetchProductImages,
  type ProductImage,
  type Sku,
  type VisionCandidate,
  type VisionCandidatesPayload,
  type VisionRejectedItem,
} from './api'

const props = defineProps<{
  productId: string
  scopeId: string
  csrfToken: string
  skus: Sku[]
}>()

// 三个内置回放样本：清晰表、模糊表与无坐标表；全部只走本地回放，不上传图片。
const SAMPLES: { id: string; label: string; hint: string }[] = [
  { id: 'devflow-vision-clear', label: '清晰规格表', hint: '数值可读且带可信区域' },
  { id: 'devflow-vision-blurry', label: '模糊规格表', hint: '数字无法辨认，保留未知' },
  { id: 'devflow-vision-nocoord', label: '无坐标规格表', hint: '只给摘录，不伪造框选' },
]

const TEMPLATE_VERSION = 'vision-candidates-v1'
const OUTPUT_CONTRACT_VERSION = 'vision-candidate-v1'

const ATTRIBUTE_LABELS: Record<string, string> = {
  capacity: '容量',
  weight: '重量',
}

const images = ref<ProductImage[]>([])
const loading = ref(false)
const error = ref('')
const busy = ref(false)
const selectedImageId = ref('')
const selectedSampleId = ref(SAMPLES[0].id)
const result = ref<VisionCandidatesPayload | null>(null)
const failure = ref<{ status: number; code: string; message: string; options: string[] } | null>(
  null,
)

async function load() {
  if (!props.productId) return
  loading.value = true
  error.value = ''
  const listed = await fetchProductImages({
    productId: props.productId,
    scopeId: props.scopeId || null,
  })
  loading.value = false
  if (!listed.ok) {
    images.value = []
    error.value = listed.message
    return
  }
  images.value = Array.isArray(listed.data.items) ? listed.data.items : []
  if (!images.value.some((item) => item.image_id === selectedImageId.value)) {
    selectedImageId.value = images.value.length > 0 ? images.value[0].image_id : ''
  }
}

watch(
  () => `${props.productId}|${props.scopeId}`,
  () => {
    result.value = null
    failure.value = null
    void load()
  },
  { immediate: true },
)

const selectedImage = computed<ProductImage | null>(
  () => images.value.find((item) => item.image_id === selectedImageId.value) ?? null,
)

// 原图只走受认证的同源内容流；没有任何公共图片地址。
const originalImageUrl = computed<string>(() =>
  selectedImage.value ? assetContentUrl(selectedImage.value.asset_id, props.scopeId || null) : '',
)
const originalImageName = computed<string>(() => selectedImage.value?.original_filename ?? '')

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

function attributeLabel(attribute: string): string {
  return ATTRIBUTE_LABELS[attribute] ?? attribute
}

function valueLabel(candidate: VisionCandidate): string {
  if (candidate.value === null || candidate.value === undefined) {
    return '未知（图片无法辨认，保留未知）'
  }
  return candidate.unit ? `${candidate.value} ${candidate.unit}` : candidate.value
}

function regionLabel(candidate: VisionCandidate): string {
  const region = candidate.evidence?.region
  if (!region) return '没有可信坐标：只展示原图与摘录，不伪造框选'
  return `区域 x=${region.x}，y=${region.y}，宽=${region.width}，高=${region.height}`
}

const candidates = computed<VisionCandidate[]>(() => {
  const payload = result.value
  return payload && Array.isArray(payload.candidates) ? payload.candidates : []
})

const rejectedItems = computed<VisionRejectedItem[]>(() => {
  const payload = result.value
  return payload && Array.isArray(payload.rejected) ? payload.rejected : []
})

async function submit() {
  if (busy.value) return
  if (!props.csrfToken) {
    error.value = '会话已失效，请重新登录。'
    return
  }
  if (!selectedImageId.value) {
    error.value = '请先选择一张已关联的商品图片。'
    return
  }
  busy.value = true
  error.value = ''
  result.value = null
  failure.value = null
  const outcome = await createVisionCandidates({
    productId: props.productId,
    imageId: selectedImageId.value,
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
  }
}
</script>

<template>
  <div class="vision-candidates" data-testid="vision-candidates">
    <h4>图片规格参数候选</h4>
    <p class="meta">
      只使用本地快照与内置回放：不联网、不上传图片、不生成任何公共图片地址。
      候选只是候选，未经人工确认不会写入任何商品事实，也不会新增任何规格。
    </p>

    <p v-if="loading" class="meta">正在读取图片关联…</p>
    <p v-else-if="error" class="error" role="alert" data-testid="vision-error">{{ error }}</p>
    <p v-else-if="images.length === 0" class="meta" data-testid="vision-images-empty">
      该商品还没有图片关联，请先在上方关联一张规格参数表图片。
    </p>

    <form v-else class="demo-form" @submit.prevent="submit">
      <label class="field">
        <span>原图</span>
        <select v-model="selectedImageId" data-testid="vision-image-select">
          <option v-for="item in images" :key="item.image_id" :value="item.image_id">
            {{ item.original_filename }}（身份 {{ item.image_id }}）
          </option>
        </select>
      </label>
      <label class="field">
        <span>回放样本</span>
        <select v-model="selectedSampleId" data-testid="vision-sample-select">
          <option v-for="sample in SAMPLES" :key="sample.id" :value="sample.id">
            {{ sample.label }}（{{ sample.hint }}）
          </option>
        </select>
      </label>
      <button type="submit" :disabled="busy" data-testid="vision-submit">生成候选</button>
    </form>

    <p v-if="busy" class="meta">正在回放…</p>

    <div v-if="failure" class="impact" data-testid="vision-failure">
      <p class="message">未产生任何候选：{{ failure.message }}（{{ failure.code }}）</p>
      <p v-if="failure.options.length">可选操作：{{ failure.options.join('、') }}</p>
    </div>

    <div v-if="result" data-testid="vision-result">
      <p class="meta">
        来源：{{ result.mode === 'live' ? '真实调用' : '回放' }}；角色：{{ result.role }}；模型：{{
          result.display_name ?? result.model
        }}；状态：{{ result.status }}
      </p>
      <p class="meta" data-testid="vision-image-identity">原图标识：{{ result.image_id }}</p>
      <p class="meta">
        本地快照：{{ result.input_summary?.local_snapshot ? '是' : '否' }}；公共图片地址：{{
          result.input_summary?.public_url ?? '无'
        }}
      </p>

      <p
        v-if="result.needs_more_material"
        class="error"
        role="alert"
        data-testid="vision-needs-material"
      >
        图片中的关键数字无法辨认：数值保留未知，请补件更清晰的规格参数表后人工核对。
      </p>

      <img
        v-if="originalImageUrl"
        :src="originalImageUrl"
        :alt="originalImageName"
        data-testid="vision-original-image"
      />

      <ul v-if="candidates.length" class="plain-list" data-testid="vision-candidate-list">
        <li
          v-for="(candidate, index) in candidates"
          :key="`${candidate.attribute}-${candidate.sku_id ?? 'none'}-${index}`"
          :data-testid="`vision-candidate-${index}`"
        >
          <p>
            {{ attributeLabel(candidate.attribute) }}：<span data-testid="vision-value">{{
              valueLabel(candidate)
            }}</span>
          </p>
          <p class="meta">定位规格：<span data-testid="vision-sku">{{ skuLabel(candidate.sku_id) }}</span></p>
          <p class="meta">证据摘录：<span data-testid="vision-evidence-text">{{ candidate.evidence.text }}</span></p>
          <p class="meta" data-testid="vision-region">{{ regionLabel(candidate) }}</p>
          <p class="meta">
            置信度：{{ candidate.confidence }}；{{
              candidate.low_confidence ? '置信不足，需人工核对' : '置信充足'
            }}；来源：{{ candidate.source }}；已确认：{{ candidate.confirmed ? '是' : '否' }}
          </p>
        </li>
      </ul>
      <p v-else class="meta" data-testid="vision-candidate-empty">本次回放没有可核对的候选。</p>

      <ul v-if="rejectedItems.length" class="plain-list" data-testid="vision-rejected-list">
        <li v-for="(item, index) in rejectedItems" :key="index">
          {{ item.attribute }}：{{ item.code }}（{{ item.message }}）
        </li>
      </ul>
    </div>
  </div>
</template>

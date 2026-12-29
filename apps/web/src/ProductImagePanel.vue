<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  assetContentUrl,
  createProductImageLink,
  deleteProductImageLink,
  fetchProductImages,
  uploadAsset,
  type ProductImage,
  type ProductImagePurpose,
  type ProductImageTargetType,
  type Sku,
} from './api'

const props = defineProps<{
  productId: string
  scopeId: string
  csrfToken: string
  skus: Sku[]
}>()

const PURPOSE_LABELS: Record<string, string> = {
  main: '主图',
  detail: '细节图',
  size_chart: '尺寸图',
}

const items = ref<ProductImage[]>([])
const loading = ref(false)
const error = ref('')
const message = ref('')
const busy = ref(false)
const selectedFile = ref<File | null>(null)
const fileInput = ref<HTMLInputElement | null>(null)
const purpose = ref<ProductImagePurpose>('main')
// 'product' 表示关联到款式本身，其余值为某个已登记规格的 sku_id。
const targetValue = ref('product')
// 错配或无法识别的素材留待核对，不静默丢弃。
const pendingReview = ref<{ code: string; message: string }[]>([])

async function load() {
  if (!props.productId) return
  loading.value = true
  error.value = ''
  const result = await fetchProductImages({
    productId: props.productId,
    scopeId: props.scopeId || null,
  })
  loading.value = false
  if (!result.ok) {
    items.value = []
    error.value = result.message
    return
  }
  items.value = Array.isArray(result.data.items) ? result.data.items : []
}

watch(
  () => `${props.productId}|${props.scopeId}`,
  () => {
    pendingReview.value = []
    message.value = ''
    void load()
  },
  { immediate: true },
)

function onFileChange(event: Event) {
  const target = event.target as HTMLInputElement | null
  selectedFile.value = target?.files && target.files.length > 0 ? target.files[0] : null
}

function skuLabel(skuId: string | null): string {
  if (!skuId) return '款式本身'
  const sku = props.skus.find((item) => item.sku_id === skuId)
  if (!sku) return `规格 ${skuId}`
  if (!Array.isArray(sku.options) || sku.options.length === 0) {
    return `规格 ${sku.internal_code}（无销售选项）`
  }
  return `规格 ${sku.internal_code}（${sku.options
    .map((option) => `${option.name}: ${option.value}`)
    .join(' / ')}）`
}

function purposeLabel(value: string): string {
  return PURPOSE_LABELS[value] ?? value
}

function dimensionLabel(item: ProductImage): string {
  if (item.width <= 0 || item.height <= 0) {
    return '尺寸未知（无法从素材辨认，保留未知）'
  }
  return `${item.width}×${item.height}`
}

function materialLabel(item: ProductImage): string {
  return item.is_thumbnail ? '缩略图（不得替代原始素材）' : '原始素材'
}

async function submitLink() {
  if (busy.value) return
  const file = selectedFile.value
  if (!file) {
    error.value = '请先选择本地图片文件。'
    return
  }
  if (!props.csrfToken) {
    error.value = '会话已失效，请重新登录。'
    return
  }
  const targetType: ProductImageTargetType =
    targetValue.value === 'product' ? 'product' : 'sku'
  const skuId = targetType === 'sku' ? targetValue.value : null
  if (targetType === 'sku' && !skuId) {
    error.value = '请选择要关联的规格。'
    return
  }

  busy.value = true
  error.value = ''
  message.value = ''
  const uploaded = await uploadAsset({
    file,
    purpose: 'import_source',
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  if (!uploaded.ok) {
    busy.value = false
    error.value = uploaded.message
    return
  }

  const outcome = await createProductImageLink({
    productId: props.productId,
    assetId: uploaded.data.asset_id,
    targetType,
    skuId,
    purpose: purpose.value,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.message
    pendingReview.value = [
      { code: outcome.code, message: outcome.message },
      ...pendingReview.value,
    ]
    return
  }
  message.value = '已关联；原图按身份从受控内容流读取，缩略图不替代原始素材。'
  selectedFile.value = null
  if (fileInput.value) {
    fileInput.value.value = ''
  }
  await load()
}

async function removeLink(imageId: string) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  message.value = ''
  const result = await deleteProductImageLink({
    imageId,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!result.ok) {
    error.value = result.message
    return
  }
  message.value = '已移除该关联；素材本身与其他关联不受影响。'
  await load()
}

const hasMainImage = computed(() =>
  items.value.some((item) => item.purpose === 'main' && item.target_type === 'product'),
)
const lowResolutionItems = computed(() =>
  items.value.filter((item) =>
    item.warnings.some((warning) => warning.code === 'LOW_RESOLUTION'),
  ),
)
const duplicateItems = computed(() =>
  items.value.filter((item) =>
    item.warnings.some((warning) => warning.code === 'DUPLICATE_IMAGE'),
  ),
)
const unknownDimensionItems = computed(() =>
  items.value.filter((item) => item.width <= 0 || item.height <= 0),
)
const skusWithoutImages = computed(() =>
  props.skus.filter(
    (sku) => !items.value.some((item) => item.sku_id === sku.sku_id),
  ),
)

const suggestions = computed<string[]>(() => {
  const list: string[] = []
  if (!hasMainImage.value) {
    list.push('该商品缺少主图，建议补件后再核对。')
  }
  if (lowResolutionItems.value.length > 0) {
    list.push(
      `有 ${lowResolutionItems.value.length} 张图片分辨率不足，建议补件更高分辨率的原图。`,
    )
  }
  if (duplicateItems.value.length > 0) {
    list.push(
      `有 ${duplicateItems.value.length} 条关联与已有图片内容相同，建议核对是否为重复关联。`,
    )
  }
  if (skusWithoutImages.value.length > 0) {
    list.push(
      `有 ${skusWithoutImages.value.length} 个已登记规格尚无图片，建议按需补件。`,
    )
  }
  return list
})
</script>

<template>
  <div class="product-images" data-testid="product-images">
    <h4>商品图片</h4>
    <p class="meta">
      图片先经本地资料暂存再关联到款式或已登记的规格；关联只登记关系，不会新增任何规格，
      预览只走受认证的同源内容流。
    </p>

    <form class="demo-form" @submit.prevent="submitLink">
      <label class="field">
        <span>选择本地图片</span>
        <input
          ref="fileInput"
          type="file"
          accept="image/png,image/jpeg"
          data-testid="product-image-file"
          @change="onFileChange"
        />
      </label>
      <label class="field">
        <span>用途</span>
        <select v-model="purpose" data-testid="product-image-purpose">
          <option value="main">主图</option>
          <option value="detail">细节图</option>
          <option value="size_chart">尺寸图</option>
        </select>
      </label>
      <label class="field">
        <span>关联范围</span>
        <select v-model="targetValue" data-testid="product-image-target">
          <option value="product">款式本身</option>
          <option v-for="sku in props.skus" :key="sku.sku_id" :value="sku.sku_id">
            {{ skuLabel(sku.sku_id) }}
          </option>
        </select>
      </label>
      <button type="submit" :disabled="busy" data-testid="product-image-submit">
        上传并关联
      </button>
    </form>

    <p v-if="busy" class="meta">正在处理…</p>
    <p v-if="error" class="error" role="alert" data-testid="product-image-error">
      {{ error }}
    </p>
    <p v-if="message" class="meta" data-testid="product-image-message">{{ message }}</p>

    <div v-if="pendingReview.length" class="impact" data-testid="product-image-pending">
      <p class="message">以下素材留待核对，未写入任何关联：</p>
      <ul class="plain-list">
        <li v-for="(item, index) in pendingReview" :key="index">
          {{ item.code }}：{{ item.message }}
        </li>
      </ul>
    </div>

    <div v-if="suggestions.length" class="impact" data-testid="product-image-suggestions">
      <p class="message">补件建议：</p>
      <ul class="plain-list">
        <li v-for="(text, index) in suggestions" :key="index">{{ text }}</li>
      </ul>
    </div>

    <p v-if="loading" class="meta">正在读取图片关联…</p>
    <p
      v-else-if="items.length === 0"
      class="meta"
      data-testid="product-images-empty"
    >
      该商品还没有任何图片关联。
    </p>
    <ul v-else class="plain-list" data-testid="product-images-list">
      <li
        v-for="item in items"
        :key="item.image_id"
        :data-testid="`product-image-${item.image_id}`"
      >
        <img
          :src="assetContentUrl(item.asset_id, props.scopeId)"
          :alt="item.original_filename"
          data-testid="product-image-preview"
        />
        <p class="meta">
          原文件名：<span data-testid="product-image-filename">{{
            item.original_filename
          }}</span>
        </p>
        <p class="meta">
          用途：<span data-testid="product-image-purpose-label">{{
            purposeLabel(item.purpose)
          }}</span>
        </p>
        <p class="meta">
          关联范围：<span data-testid="product-image-target-label">{{
            skuLabel(item.sku_id)
          }}</span>
        </p>
        <p class="meta">
          素材类型：<span data-testid="product-image-material">{{
            materialLabel(item)
          }}</span>
          ；素材身份：<span data-testid="product-image-asset">{{ item.asset_id }}</span>
        </p>
        <p class="meta">
          尺寸：<span data-testid="product-image-dimension">{{
            dimensionLabel(item)
          }}</span>
          ；内容摘要：<span data-testid="product-image-digest">{{ item.digest }}</span>
        </p>
        <ul
          v-if="item.warnings.length"
          class="plain-list"
          data-testid="product-image-warnings"
        >
          <li v-for="(warning, index) in item.warnings" :key="index">
            {{ warning.code }}：{{ warning.message }}
          </li>
        </ul>
        <button
          type="button"
          :disabled="busy"
          :data-testid="`product-image-remove-${item.image_id}`"
          @click="removeLink(item.image_id)"
        >
          移除关联
        </button>
      </li>
    </ul>

    <p v-if="unknownDimensionItems.length" class="meta" data-testid="product-image-unknown">
      有 {{ unknownDimensionItems.length }} 张图片无法辨认尺寸：尺寸保留未知，请补件后人工核对，
      不要据此填写任何商品事实。
    </p>
  </div>
</template>

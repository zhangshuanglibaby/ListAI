<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  requestLocalPreview,
  requestLocalPreviewSelection,
  type LocalPreviewProduct,
  type LocalPreviewSelectionResult,
  type LocalPreviewState,
  type LocalPreviewTarget,
} from './api'

const props = defineProps<{
  productId: string
  scopeId: string
  csrfToken: string
}>()

const busy = ref(false)
const error = ref('')
const message = ref('')
const state = ref<LocalPreviewState | null>(null)
const extraProductIds = ref('')
const selected = ref<Record<string, boolean>>({})
const ackNoImages = ref(false)
const receipt = ref<LocalPreviewSelectionResult | null>(null)

const notices = computed(() => state.value?.notices ?? null)
const products = computed<LocalPreviewProduct[]>(() => state.value?.products ?? [])
const excluded = computed(() => state.value?.excluded ?? [])
const counts = computed(() => state.value?.counts ?? null)
const confirmation = computed(() => state.value?.no_image_confirmation ?? null)

const targets = computed<LocalPreviewTarget[]>(() => {
  const ids = [props.productId, ...parseExtraIds()]
  const seen = new Set<string>()
  const out: LocalPreviewTarget[] = []
  for (const id of ids) {
    if (!id || seen.has(id)) continue
    seen.add(id)
    out.push({ product_id: id })
  }
  return out
})

const selectedProducts = computed(() =>
  products.value.filter((item) => item.eligible && selected.value[item.product_id]),
)

const canContinue = computed(
  () =>
    !!state.value &&
    selectedProducts.value.length > 0 &&
    ackNoImages.value &&
    !busy.value,
)

function parseExtraIds(): string[] {
  return extraProductIds.value
    .split(/[\s,，、]+/)
    .map((item) => item.trim())
    .filter((item) => item.length > 0)
}

function variantLabel(variant: LocalPreviewProduct['variants'][number]): string {
  const options = variant.options.map((option) => `${option.name}=${option.value}`).join(' / ')
  return options ? `${variant.sku_id}（${options}）` : variant.sku_id
}

async function load(): Promise<void> {
  if (busy.value || !targets.value.length) return
  busy.value = true
  message.value = ''
  receipt.value = null
  const outcome = await requestLocalPreview({
    targets: targets.value,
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
  const next: Record<string, boolean> = {}
  for (const item of outcome.data.products) {
    next[item.product_id] = false
  }
  selected.value = next
  ackNoImages.value = false
}

async function confirmSelection(): Promise<void> {
  if (!state.value || busy.value) return
  busy.value = true
  message.value = ''
  const selection = selectedProducts.value.map((item) => ({
    product_id: item.product_id,
    sku_ids: item.variant_sku_ids,
  }))
  const outcome = await requestLocalPreviewSelection({
    targets: targets.value,
    previewId: state.value.preview_id,
    previewDigest: state.value.preview_digest,
    selection,
    ackNoImages: ackNoImages.value,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.message
    receipt.value = null
    return
  }
  error.value = ''
  receipt.value = outcome.data
  message.value = outcome.data.message
}

watch(
  () => [props.productId, props.scopeId],
  () => {
    selected.value = {}
    ackNoImages.value = false
    receipt.value = null
    void load()
  },
  { immediate: true },
)
</script>

<template>
  <section class="local-preview" data-testid="local-preview-panel">
    <h4>本地模拟预览与整款导出预检</h4>

    <p class="notice" data-testid="local-preview-local-notice">
      {{ notices?.local_simulation ?? '本地模拟 · 非店铺页面' }}
    </p>
    <p class="notice" data-testid="local-preview-image-notice">
      {{ notices?.images ?? '仅预览，不随 CSV 导出' }}
    </p>
    <p class="meta">
      本面板只做本地校验与预览：不连接任何店铺、不生成任何导出文件。预检标识绑定目标版本、
      完整在册集合与排除项；上下文变化后必须重新预检。
    </p>

    <div class="form">
      <label class="grow">
        追加预检的商品标识（逗号或空格分隔）
        <input
          v-model="extraProductIds"
          type="text"
          data-testid="local-preview-extra"
          placeholder="例如 prd-0002 prd-0003"
        />
      </label>
      <button
        type="button"
        :disabled="busy"
        data-testid="local-preview-reload"
        @click="load"
      >
        重新预检
      </button>
    </div>

    <p v-if="error" class="error" data-testid="local-preview-error">{{ error }}</p>
    <p v-if="message" class="message" data-testid="local-preview-message">{{ message }}</p>

    <div v-if="state" class="summary" data-testid="local-preview-summary">
      <p class="meta">
        预检标识 {{ state.preview_id }} · 摘要 {{ state.preview_digest.slice(0, 16) }}… ·
        商品 {{ counts?.products ?? 0 }} · SKU {{ counts?.skus ?? 0 }} ·
        合格 {{ counts?.eligible_products ?? 0 }} 款 /
        {{ counts?.eligible_skus ?? 0 }} 个 SKU ·
        排除 {{ counts?.excluded_products ?? 0 }} 款 /
        {{ counts?.excluded_skus ?? 0 }} 个 SKU ·
        阻断 {{ counts?.blocking ?? 0 }} 条
      </p>
      <p class="meta">
        导出契约 {{ state.export_contract.version }} · 列：{{
          state.export_contract.columns.join('、')
        }}
        · 写文件：{{ state.export_contract.written ? '是' : '否' }} ·
        含图像列：{{ state.export_contract.image_columns.length ? '是' : '否' }}
      </p>
    </div>

    <div v-for="item in products" :key="item.product_id" class="product">
      <p class="meta">
        {{ item.product_id }} · {{ item.handle }} · 目标 v{{ item.target.revision_version ?? '—' }}
        （当前 v{{ item.current.revision_version ?? '—' }}）·
        {{ item.state_label }} · {{ item.eligible ? '合格' : '被排除' }} ·
        SKU {{ item.variant_count }} · 阻断 {{ item.blocking_count }}
      </p>

      <p v-if="item.content" class="content">
        标题：{{ item.content.title }}
        <br />
        正文：{{ item.content.body }}
      </p>

      <p class="meta">全部在册变体（任何一个都不会被省略）：</p>
      <ul class="plain-list" :data-testid="`local-preview-variants-${item.product_id}`">
        <li v-for="variant in item.variants" :key="variant.sku_id">
          {{ variantLabel(variant) }} · 售价 {{ variant.price ?? '—' }}
          {{ variant.currency ?? '' }} ·
          {{ variant.price_confirmed ? '已人工确认' : '未确认' }} ·
          文案覆盖：{{ variant.covered_by_copy ? '是' : '否' }} ·
          必填事实覆盖：{{ variant.required_facts_covered ? '是' : '否' }}
          <span v-if="variant.blocking" class="error">
            · 阻断：{{ variant.problems.map((problem) => problem.reason_label).join('、') }}
          </span>
        </li>
      </ul>

      <p class="meta">每个阻断来源：</p>
      <ul
        v-if="item.blocking.length"
        class="plain-list"
        :data-testid="`local-preview-blocking-${item.product_id}`"
      >
        <li v-for="(entry, index) in item.blocking" :key="index">
          {{ entry.source_label }}（{{ entry.source }}）· {{ entry.rule }}（{{
            entry.rule_source
          }}
          {{ entry.rule_version }}）· {{ entry.reason }}
          <span v-if="entry.sku_ids.length"> · 受影响 SKU：{{ entry.sku_ids.join('、') }}</span>
        </li>
      </ul>
      <p v-else class="meta">没有阻断来源。</p>

      <p class="meta">不导出字段：</p>
      <ul class="plain-list" :data-testid="`local-preview-non-exported-${item.product_id}`">
        <li v-for="entry in item.non_exported_fields" :key="entry.field">
          {{ entry.field }} · {{ entry.reason }}（{{ entry.rule }}）
        </li>
      </ul>

      <p class="meta">受控本地图片（{{ item.image_notice }}）：</p>
      <ul class="plain-list" :data-testid="`local-preview-images-${item.product_id}`">
        <li v-for="image in item.images" :key="image.image_id">
          <template v-if="image.available">
            {{ image.target_type }}{{ image.sku_id ? ` · ${image.sku_id}` : '' }} ·
            {{ image.purpose }} · {{ image.original_filename }} · {{ image.width }}×{{
              image.height
            }}
            · 受控读取入口 {{ image.content_path }}
            <img
              v-if="image.content_path"
              class="thumb"
              :src="image.content_path"
              :alt="image.original_filename ?? ''"
            />
          </template>
          <template v-else>{{ image.placeholder }}（{{ image.reason }}）</template>
        </li>
        <li v-for="(entry, index) in item.image_placeholders" :key="`ph-${index}`">
          {{ entry.placeholder }}
          <span v-if="entry.sku_id"> · {{ entry.sku_id }}</span>
          （{{ entry.reason }}）
        </li>
      </ul>

      <label v-if="item.eligible" class="pick">
        <input
          v-model="selected[item.product_id]"
          type="checkbox"
          :data-testid="`local-preview-pick-${item.product_id}`"
        />
        显式选择 {{ item.product_id }}（{{ item.variant_count }} 个 SKU 全部纳入）
      </label>
    </div>

    <div v-if="excluded.length" class="excluded" data-testid="local-preview-excluded">
      <p class="meta">被整款排除的商品及原因：</p>
      <ul class="plain-list">
        <li v-for="entry in excluded" :key="entry.product_id">
          {{ entry.product_id }} · 来源：{{ entry.sources.join('、') }} · 规则：{{
            entry.rules.join('、')
          }}
          · 受影响 SKU：{{ entry.sku_ids.length ? entry.sku_ids.join('、') : '—' }}
        </li>
      </ul>
    </div>

    <div v-if="confirmation" class="confirm" data-testid="local-preview-confirm">
      <p class="meta">
        无图确认：{{ confirmation.label }} · 本次共 {{ confirmation.image_count }} 张受控本地图片 ·
        CSV 含图片：{{ confirmation.csv_contains_images ? '是' : '否' }}
      </p>
      <label class="pick">
        <input
          v-model="ackNoImages"
          type="checkbox"
          data-testid="local-preview-ack-no-images"
        />
        {{ confirmation.label }}
      </label>
      <p v-if="!state?.eligible_product_ids.length" class="error">
        没有任何合格商品：不能继续，也不会创建空文件。
      </p>
      <p v-else-if="!selectedProducts.length" class="meta">
        还没有选择任何合格商品：未选不能继续。
      </p>
      <button
        type="button"
        :disabled="!canContinue"
        data-testid="local-preview-confirm-button"
        @click="confirmSelection"
      >
        确认合格子集与无图（不生成文件）
      </button>
    </div>

    <div v-if="receipt" class="receipt" data-testid="local-preview-receipt">
      <p class="meta">
        {{ receipt.status_label }} · 选择 {{ receipt.selection.product_count }} 款 /
        {{ receipt.selection.sku_count }} 个 SKU · 选择摘要
        {{ receipt.selection.selection_digest.slice(0, 16) }}… ·
        已写文件：{{ receipt.export_written ? '是' : '否' }} ·
        导出标识：{{ receipt.export_id ?? '—' }}
      </p>
      <p class="meta">
        最终状态「{{ receipt.final_status_label }}」只在真正导出并回读成功后使用。
      </p>
    </div>
  </section>
</template>

<style scoped>
.local-preview {
  border: 1px solid #e5e9f0;
  border-radius: 4px;
  padding: 12px;
  margin-bottom: 16px;
}

.notice {
  font-size: 13px;
  font-weight: 600;
  color: #1c5fb8;
}

.meta {
  font-size: 12px;
  color: #555;
}

.content {
  font-size: 12px;
  white-space: pre-wrap;
}

.error {
  color: #b3261e;
  font-size: 12px;
}

.message {
  color: #1c5fb8;
  font-size: 12px;
}

.form {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: flex-end;
  margin-bottom: 12px;
}

.grow {
  flex: 1 1 240px;
}

.summary,
.product,
.excluded,
.confirm,
.receipt {
  border: 1px solid #e5e9f0;
  border-radius: 4px;
  padding: 8px;
  margin-bottom: 12px;
}

.pick {
  display: block;
  font-size: 12px;
  margin: 8px 0;
}

.plain-list {
  list-style: none;
  padding-left: 0;
  font-size: 12px;
}

.thumb {
  display: block;
  max-width: 96px;
  max-height: 96px;
  margin-top: 4px;
}
</style>

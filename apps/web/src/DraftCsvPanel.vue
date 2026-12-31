<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  fetchDraftCsvExports,
  requestDraftCsvExport,
  requestLocalPreview,
  type DraftCsvExport,
  type LocalPreviewProduct,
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
const selected = ref<Record<string, boolean>>({})
const ackNoImages = ref(false)
const receipt = ref<DraftCsvExport | null>(null)
const history = ref<DraftCsvExport[]>([])

const notices = computed(() => state.value?.notices ?? null)
const products = computed<LocalPreviewProduct[]>(() => state.value?.products ?? [])
const excluded = computed(() => state.value?.excluded ?? [])

const targets = computed<LocalPreviewTarget[]>(() =>
  props.productId ? [{ product_id: props.productId }] : [],
)

const selectedProducts = computed(() =>
  products.value.filter((item) => item.eligible && selected.value[item.product_id]),
)

const canExport = computed(
  () =>
    !!state.value &&
    selectedProducts.value.length > 0 &&
    ackNoImages.value &&
    !busy.value,
)

function idempotencyKey(): string {
  const random = Math.random().toString(36).slice(2, 10)
  return `draft-csv-${props.productId}-${Date.now()}-${random}`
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

async function loadHistory(): Promise<void> {
  const outcome = await fetchDraftCsvExports({ scopeId: props.scopeId || null, limit: 10 })
  if (outcome.ok) {
    history.value = outcome.data.items
  }
}

async function submitExport(): Promise<void> {
  if (!state.value || busy.value) return
  busy.value = true
  message.value = ''
  const selection = selectedProducts.value.map((item) => ({
    product_id: item.product_id,
    sku_ids: item.variant_sku_ids,
  }))
  const outcome = await requestDraftCsvExport({
    targets: targets.value,
    previewId: state.value.preview_id,
    previewDigest: state.value.preview_digest,
    selection,
    ackNoImages: ackNoImages.value,
    idempotencyKey: idempotencyKey(),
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
  message.value = outcome.data.message ?? ''
  await loadHistory()
}

watch(
  () => [props.productId, props.scopeId],
  () => {
    selected.value = {}
    ackNoImages.value = false
    receipt.value = null
    void load()
    void loadHistory()
  },
  { immediate: true },
)
</script>

<template>
  <section class="draft-csv" data-testid="draft-csv-panel">
    <h4>按冻结清单生成私有无图草稿 CSV</h4>

    <p class="notice" data-testid="draft-csv-local-notice">
      {{ notices?.local_simulation ?? '本地模拟 · 非店铺页面' }}
    </p>
    <p class="notice" data-testid="draft-csv-image-notice">
      {{ notices?.images ?? '仅预览，不随 CSV 导出' }}
    </p>
    <p class="meta">
      本面板只写本地私有卷：不连接任何店铺、不写云对象存储、不拼公开图链、不发布到任何平台。
      导出必须消费当前预检摘要；预检后任何影响导出的变更都会让旧摘要失效。
      未通过回读校验前不提供下载入口。
    </p>

    <div class="form">
      <button type="button" :disabled="busy" data-testid="draft-csv-reload" @click="load">
        重新预检
      </button>
      <button
        type="button"
        :disabled="busy"
        data-testid="draft-csv-history-reload"
        @click="loadHistory"
      >
        刷新导出历史
      </button>
    </div>

    <p v-if="error" class="error" data-testid="draft-csv-error">{{ error }}</p>
    <p v-if="message" class="message" data-testid="draft-csv-message">{{ message }}</p>

    <div v-if="state" class="summary" data-testid="draft-csv-summary">
      <p class="meta">
        预检标识 {{ state.preview_id }} · 摘要 {{ state.preview_digest.slice(0, 16) }}… ·
        合格 {{ state.counts.eligible_products }} 款 / {{ state.counts.eligible_skus }} 个 SKU ·
        排除 {{ state.counts.excluded_products }} 款
      </p>
      <p class="meta">
        模板 {{ state.export_contract.version }} · 固定 {{ state.export_contract.columns.length }} 列：{{
          state.export_contract.columns.join('、')
        }}
      </p>
    </div>

    <div v-for="item in products" :key="item.product_id" class="product">
      <p class="meta">
        {{ item.product_id }} · {{ item.handle }} · 目标 v{{ item.target.revision_version ?? '—' }} ·
        {{ item.eligible ? '合格' : '被排除' }} · SKU {{ item.variant_count }} ·
        阻断 {{ item.blocking_count }}
      </p>
      <label v-if="item.eligible" class="pick">
        <input
          v-model="selected[item.product_id]"
          type="checkbox"
          :data-testid="`draft-csv-pick-${item.product_id}`"
        />
        显式纳入 {{ item.product_id }}（{{ item.variant_count }} 个 SKU 全部纳入，不漏变体）
      </label>
    </div>

    <div v-if="excluded.length" class="excluded" data-testid="draft-csv-excluded">
      <p class="meta">被整款排除、不会写进文件的商品：</p>
      <ul class="plain-list">
        <li v-for="entry in excluded" :key="entry.product_id">
          {{ entry.product_id }} · 来源：{{ entry.sources.join('、') }} · 规则：{{
            entry.rules.join('、')
          }}
        </li>
      </ul>
    </div>

    <div v-if="state" class="confirm" data-testid="draft-csv-confirm">
      <label class="pick">
        <input
          v-model="ackNoImages"
          type="checkbox"
          data-testid="draft-csv-ack-no-images"
        />
        {{ notices?.no_image_ack_label ?? '我已确认：本次导出不含任何图片' }}
      </label>
      <p v-if="!state.eligible_product_ids.length" class="error">
        没有任何合格商品：不会创建空文件。
      </p>
      <p v-else-if="!selectedProducts.length" class="meta">
        还没有显式选择任何合格商品：未选不能导出。
      </p>
      <button
        type="button"
        :disabled="!canExport"
        data-testid="draft-csv-submit"
        @click="submitExport"
      >
        生成私有无图草稿 CSV（仅本地校验）
      </button>
    </div>

    <div v-if="receipt" class="receipt" data-testid="draft-csv-receipt">
      <p class="meta">
        {{ receipt.status_label }} · 导出标识 {{ receipt.export_id }} ·
        {{ receipt.counts.products }} 款 / {{ receipt.counts.skus }} 个 SKU /
        {{ receipt.counts.rows }} 行
      </p>
      <p class="meta">
        模板 {{ receipt.template.version }} · 编码 {{ receipt.template.encoding }} ·
        文件摘要 {{ receipt.file.digest.slice(0, 16) }}… · {{ receipt.file.size_bytes }} 字节
      </p>
      <p class="meta">{{ receipt.notices.local_check }}</p>
      <p class="meta">{{ receipt.notices.no_download }}</p>
      <p class="meta">
        回读校验：{{ receipt.readback_verified ? '已通过' : '未执行' }} ·
        可下载：{{ receipt.download_available ? '是' : '否' }} ·
        最终状态「{{ receipt.notices.final_status_label }}」：
        {{ receipt.final_status_reached ? '已达成' : '未达成' }}
      </p>
      <p class="meta">冻结的纳入明细：</p>
      <ul class="plain-list">
        <li v-for="entry in receipt.included" :key="entry.product_id">
          {{ entry.product_id }} · {{ entry.handle }} · v{{ entry.revision_version ?? '—' }} ·
          {{ entry.row_count }} 行（首行 {{ entry.first_row }}）·
          SKU：{{ entry.sku_ids.join('、') }}
        </li>
      </ul>
    </div>

    <div v-if="history.length" class="history" data-testid="draft-csv-history">
      <p class="meta">导出历史（只读；不含任何磁盘地址）：</p>
      <ul class="plain-list">
        <li v-for="entry in history" :key="entry.export_id">
          {{ entry.export_id }} · {{ entry.status_label }} · {{ entry.counts.rows }} 行 ·
          摘要 {{ entry.file.digest.slice(0, 16) }}… ·
          可下载：{{ entry.download_available ? '是' : '否' }}
        </li>
      </ul>
    </div>
  </section>
</template>

<style scoped>
.draft-csv {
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

.summary,
.product,
.excluded,
.confirm,
.receipt,
.history {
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
</style>

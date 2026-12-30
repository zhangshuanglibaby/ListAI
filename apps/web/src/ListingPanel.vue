<script setup lang="ts">
import { ref, watch } from 'vue'
import {
  createListing,
  fetchListing,
  fetchListings,
  type ListingDetail,
  type ListingListItem,
  type ListingVariant,
} from './api'
import ListingPricePanel from './ListingPricePanel.vue'

const props = defineProps<{
  productId: string
  scopeId: string
  csrfToken: string
  productStatus: string
  // 当前在册 SKU 的标识集合：新增或归档后由父组件更新，用于提示核对变体集合。
  activeSkuIds: string[]
}>()

const LISTING_STATUS_LABEL: Record<string, string> = {
  DRAFT: '草稿',
}

const items = ref<ListingListItem[]>([])
const detail = ref<ListingDetail | null>(null)
const loading = ref(false)
const busy = ref(false)
const error = ref('')
const message = ref('')
let loadSeq = 0

function listingStatusLabel(status: string): string {
  return LISTING_STATUS_LABEL[status] ?? status
}

function variantOptionsLabel(variant: ListingVariant): string {
  if (!Array.isArray(variant.options) || variant.options.length === 0) {
    return '无销售选项（单一规格）'
  }
  return variant.options.map((option) => `${option.name}: ${option.value}`).join(' / ')
}

function priceLabel(price: string | null): string {
  // 草稿初始允许缺售价：缺失必须明确标注，不能显示为 0。
  return price === null || price === undefined || price === '' ? '售价缺失（待确认）' : price
}

async function load() {
  if (!props.productId) return
  const seq = ++loadSeq
  loading.value = true
  error.value = ''
  const result = await fetchListings({
    productId: props.productId,
    scopeId: props.scopeId || null,
  })
  if (seq !== loadSeq) return
  loading.value = false
  if (!result.ok) {
    items.value = []
    detail.value = null
    error.value = result.message
    return
  }
  items.value = Array.isArray(result.data.items) ? result.data.items : []
  detail.value = null
  const first = items.value[0]
  if (first) {
    await openDetail(first.listing_id)
  }
}

// 售价写入成功后重新读取服务端状态：界面不自行推断确认结果。
async function onPriceChanged() {
  message.value = ''
  await load()
}

async function openDetail(listingId: string) {
  const seq = ++loadSeq
  const result = await fetchListing(listingId, props.scopeId || null)
  if (seq !== loadSeq) return
  if (!result.ok) {
    detail.value = null
    error.value = result.message
    return
  }
  detail.value = result.data
}

async function submitCreate() {
  if (busy.value) return
  if (!props.csrfToken) {
    error.value = '会话已失效，请重新登录。'
    return
  }
  busy.value = true
  error.value = ''
  message.value = ''
  const result = await createListing({
    productId: props.productId,
    csrfToken: props.csrfToken,
    scopeId: props.scopeId || null,
  })
  busy.value = false
  if (!result.ok) {
    error.value = result.message
    // 重复创建被拒时重新读取服务端列表，避免界面停留在过期状态。
    await load()
    return
  }
  message.value = `已创建模拟美国站刊登草稿（handle ${result.data.handle}）。`
  await load()
}

watch(
  () => `${props.productId}|${props.scopeId}|${props.activeSkuIds.join(',')}`,
  () => {
    message.value = ''
    void load()
  },
  { immediate: true },
)
</script>

<template>
  <section class="listing-panel" data-testid="listing-panel">
    <h4>模拟美国站刊登</h4>
    <p class="meta">
      只面向固定的模拟美国市场与模拟渠道，不连接任何真实店铺，也不收集店铺域名、令牌或绑定凭据。
    </p>
    <p class="meta" data-testid="listing-product-status">
      商品档案状态：<strong>{{ productStatus }}</strong>（取自商品档案，与刊登状态分列）
    </p>

    <p v-if="loading" class="meta">正在读取刊登…</p>
    <p v-if="error" class="error" role="alert" data-testid="listing-error">{{ error }}</p>
    <p v-if="message" class="meta" data-testid="listing-message">{{ message }}</p>

    <button
      type="button"
      :disabled="busy || items.length > 0"
      data-testid="listing-create"
      @click="submitCreate"
    >
      {{ items.length > 0 ? '该商品已存在刊登草稿' : busy ? '创建中…' : '创建刊登草稿' }}
    </button>

    <ul v-if="items.length" class="plain-list" data-testid="listing-list">
      <li
        v-for="item in items"
        :key="item.listing_id"
        :data-testid="`listing-item-${item.listing_id}`"
      >
        刊登身份：<span data-testid="listing-id">{{ item.listing_id }}</span>；
        handle：<span data-testid="listing-handle">{{ item.handle }}</span>；
        市场：<span data-testid="listing-market">{{ item.market }}</span>；
        渠道：<span data-testid="listing-channel">{{ item.channel }}</span>；
        刊登状态：<span data-testid="listing-status">{{ listingStatusLabel(item.status) }}</span>；
        商品档案状态：<span data-testid="listing-item-product-status">{{
          item.product_status
        }}</span>；
        修订：<span data-testid="listing-revision">{{ item.revision }}</span>；
        售价：<span data-testid="listing-price">{{ priceLabel(item.price) }}</span>
        <p
          v-if="item.price_summary && !item.price_summary.price_complete"
          class="warning"
          data-testid="listing-price-blocking"
        >
          PRICE_REQUIRED 阻断：整款缺价，缺价 SKU：{{
            item.price_summary.missing_sku_ids.join('、')
          }}
        </p>
        <p v-if="item.variants_outdated" class="warning" data-testid="listing-variants-outdated">
          当前在册 SKU 集合与刊登快照不一致：请核对变体集合。快照不会被自动改写，也不会自动补建或删除变体。
        </p>
      </li>
    </ul>
    <p v-else class="meta" data-testid="listing-empty">该商品还没有刊登草稿。</p>

    <div v-if="detail" class="listing-detail" data-testid="listing-detail">
      <h5>刊登详情（创建时的变体快照）</h5>
      <p class="meta">
        handle：<span data-testid="listing-detail-handle">{{ detail.handle }}</span>；
        刊登状态：<span data-testid="listing-detail-status">{{
          listingStatusLabel(detail.status)
        }}</span>
      </p>
      <p
        v-if="detail.variant_check_required"
        class="warning"
        data-testid="listing-variant-check-required"
      >
        提示核对变体集合：当前在册 SKU 与快照不一致。历史快照保持不变，需人工核对后再处理。
      </p>
      <p v-else class="meta" data-testid="listing-variant-check-ok">
        当前在册 SKU 集合与快照一致。
      </p>
      <ul class="plain-list" data-testid="listing-variants">
        <li
          v-for="variant in detail.variants"
          :key="variant.sku_id"
          :data-testid="`listing-variant-${variant.sku_id}`"
        >
          SKU：<span data-testid="listing-variant-sku">{{ variant.sku_id }}</span>；
          销售选项：<span data-testid="listing-variant-options">{{
            variantOptionsLabel(variant)
          }}</span>
        </li>
      </ul>
      <p v-if="detail.variants.length === 0" class="meta" data-testid="listing-variants-empty">
        快照中没有任何变体。
      </p>

      <ListingPricePanel
        :listing-id="detail.listing_id"
        :scope-id="props.scopeId"
        :csrf-token="props.csrfToken"
        :revision="detail.revision"
        :summary="detail.price_summary ?? null"
        @changed="onPriceChanged"
      />
    </div>
  </section>
</template>

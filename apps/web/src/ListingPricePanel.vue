<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  confirmVariantPrices,
  previewVariantPrices,
  saveVariantPrices,
  type ListingDetail,
  type ListingPricePlan,
  type ListingPriceSummary,
  type ListingVariantPriceEntry,
} from './api'

const props = defineProps<{
  listingId: string
  scopeId: string
  csrfToken: string
  revision: number
  summary: ListingPriceSummary | null
}>()

// 美元金额：只接受正数、至多两位小数；空值一律按缺价处理，不默认零。
const USD_PATTERN = /^\d+(?:\.\d{1,2})?$/

const selected = ref<Record<string, boolean>>({})
const drafts = ref<Record<string, string>>({})
const plan = ref<ListingPricePlan | null>(null)
const busy = ref(false)
const error = ref('')
const message = ref('')

const entries = computed<ListingVariantPriceEntry[]>(() => props.summary?.variants ?? [])
const missingSkuIds = computed<string[]>(() => props.summary?.missing_sku_ids ?? [])
const priceComplete = computed<boolean>(() => props.summary?.price_complete ?? false)
const selectedSkuIds = computed<string[]>(() =>
  entries.value.filter((entry) => selected.value[entry.sku_id]).map((entry) => entry.sku_id),
)

function priceLabel(price: string | null): string {
  // 缺失必须明确标注，不能显示为 0。
  return price === null || price === undefined || price === '' ? '售价缺失（待确认）' : `${price} USD`
}

function stateLabel(entry: ListingVariantPriceEntry): string {
  if (entry.price === null) return '未保存金额'
  return entry.price_confirmed ? '已确认' : '已保存金额，待确认'
}

function optionsLabel(entry: ListingVariantPriceEntry): string {
  if (!Array.isArray(entry.options) || entry.options.length === 0) {
    return '无销售选项（单一规格）'
  }
  return entry.options.map((option) => `${option.name}: ${option.value}`).join(' / ')
}

function draftOf(skuId: string): string {
  return drafts.value[skuId] ?? ''
}

function isDraftValid(skuId: string): boolean {
  const value = draftOf(skuId).trim()
  if (!value) return false
  const parsed = Number(value)
  return USD_PATTERN.test(value) && Number.isFinite(parsed) && parsed > 0
}

function toggleAll(checked: boolean) {
  const next: Record<string, boolean> = {}
  for (const entry of entries.value) next[entry.sku_id] = checked
  selected.value = next
}

function selectedPrices(): { sku_id: string; price: string }[] {
  return selectedSkuIds.value.map((skuId) => ({
    sku_id: skuId,
    price: draftOf(skuId).trim(),
  }))
}

function resetPlan() {
  plan.value = null
  error.value = ''
  message.value = ''
}

function refresh() {
  const next: Record<string, string> = {}
  for (const entry of entries.value) next[entry.sku_id] = entry.price ?? ''
  drafts.value = next
  selected.value = {}
  resetPlan()
}

watch(() => `${props.listingId}|${props.revision}`, refresh, { immediate: true })

async function runPreview() {
  if (busy.value) return
  if (!props.csrfToken) {
    error.value = '会话已失效，请重新登录。'
    return
  }
  const isSave = selectedSkuIds.value.some((skuId) => draftOf(skuId).trim())
  const mode: 'save' | 'confirm' = isSave ? 'save' : 'confirm'
  if (mode === 'save' && selectedSkuIds.value.some((skuId) => !isDraftValid(skuId))) {
    error.value = '美元售价必须是正数、至多两位小数；空值不能放行。'
    return
  }
  busy.value = true
  error.value = ''
  message.value = ''
  const result = await previewVariantPrices({
    listingId: props.listingId,
    csrfToken: props.csrfToken,
    scopeId: props.scopeId || null,
    mode,
    expectedRevision: props.revision,
    prices: mode === 'save' ? selectedPrices() : [],
    skuIds: mode === 'confirm' ? selectedSkuIds.value : [],
  })
  busy.value = false
  if (!result.ok) {
    plan.value = null
    error.value = result.message
    return
  }
  plan.value = result.data
}

async function applyPlan() {
  if (busy.value || !plan.value) return
  if (!props.csrfToken) {
    error.value = '会话已失效，请重新登录。'
    return
  }
  busy.value = true
  error.value = ''
  const current = plan.value
  const result =
    current.mode === 'save'
      ? await saveVariantPrices({
          listingId: props.listingId,
          csrfToken: props.csrfToken,
          scopeId: props.scopeId || null,
          expectedRevision: props.revision,
          prices: current.targets.map((target) => ({
            sku_id: target.sku_id,
            price: target.new_price,
          })),
        })
      : await confirmVariantPrices({
          listingId: props.listingId,
          csrfToken: props.csrfToken,
          scopeId: props.scopeId || null,
          expectedRevision: props.revision,
          skuIds: current.targets.map((target) => target.sku_id),
        })
  busy.value = false
  if (!result.ok) {
    error.value = result.message
    return
  }
  applyResult(result.data, current.mode)
}

function applyResult(data: ListingDetail, mode: 'save' | 'confirm') {
  plan.value = null
  message.value =
    mode === 'save'
      ? '已保存金额；保存不等于确认，金额变更后必须重新确认。'
      : '已确认所选变体的美元售价。'
  // 交由父组件重新读取服务端状态，界面不自行推断。
  emit('changed', data)
}

const emit = defineEmits<{ (event: 'changed', detail: ListingDetail): void }>()
</script>

<template>
  <section class="listing-price-panel" data-testid="listing-price-panel">
    <h5>变体美元售价</h5>
    <p class="meta">
      只接受人工录入的美元金额（USD，正数、至多两位小数）；不从人民币采购价换算，也不随供货变更自动改动。
    </p>

    <p
      v-if="!priceComplete"
      class="warning"
      data-testid="listing-price-blocking"
    >
      PRICE_REQUIRED 阻断：整款尚未确认全部售价，缺价 SKU：
      <span data-testid="listing-price-missing">{{ missingSkuIds.join('、') }}</span>
    </p>
    <p v-else class="meta" data-testid="listing-price-complete">
      整款全部变体售价已确认。
    </p>

    <p v-if="error" class="error" role="alert" data-testid="listing-price-error">{{ error }}</p>
    <p v-if="message" class="meta" data-testid="listing-price-message">{{ message }}</p>

    <div v-if="entries.length" class="price-actions">
      <button type="button" data-testid="listing-price-select-all" @click="toggleAll(true)">
        全选
      </button>
      <button type="button" data-testid="listing-price-clear" @click="toggleAll(false)">
        取消全选
      </button>
      <button
        type="button"
        :disabled="busy || selectedSkuIds.length === 0"
        data-testid="listing-price-preview"
        @click="runPreview"
      >
        {{ busy ? '处理中…' : '预览批量操作' }}
      </button>
    </div>

    <ul v-if="entries.length" class="plain-list" data-testid="listing-price-variants">
      <li
        v-for="entry in entries"
        :key="entry.sku_id"
        :data-testid="`listing-price-variant-${entry.sku_id}`"
      >
        <label>
          <input
            type="checkbox"
            :checked="selected[entry.sku_id] === true"
            :data-testid="`listing-price-select-${entry.sku_id}`"
            @change="selected[entry.sku_id] = !selected[entry.sku_id]"
          />
          SKU：<span data-testid="listing-price-sku">{{ entry.sku_id }}</span>
        </label>
        ；销售选项：<span>{{ optionsLabel(entry) }}</span>
        ；当前金额：<span data-testid="listing-price-current">{{ priceLabel(entry.price) }}</span>
        ；状态：<span data-testid="listing-price-state">{{ stateLabel(entry) }}</span>
        <span v-if="entry.confirmed_by" data-testid="listing-price-confirmed-by">
          ；确认人：{{ entry.confirmed_by }}
        </span>
        <span v-if="entry.confirmed_at" data-testid="listing-price-confirmed-at">
          ；确认时间：{{ entry.confirmed_at }}
        </span>
        <span v-if="entry.confirmed_revision" data-testid="listing-price-confirmed-revision">
          ；确认版本：{{ entry.confirmed_revision }}
        </span>
        <input
          type="text"
          inputmode="decimal"
          placeholder="美元金额，例如 19.99"
          :value="draftOf(entry.sku_id)"
          :data-testid="`listing-price-input-${entry.sku_id}`"
          @input="drafts[entry.sku_id] = ($event.target as HTMLInputElement).value"
        />
      </li>
    </ul>
    <p v-else class="meta" data-testid="listing-price-empty">该刊登没有可定价的变体。</p>

    <div v-if="plan" class="price-plan" data-testid="listing-price-plan">
      <p class="meta" data-testid="listing-price-plan-summary">
        批量{{ plan.mode === 'save' ? '保存金额' : '确认售价' }}：目标
        <strong data-testid="listing-price-plan-target-count">{{ plan.target_count }}</strong>
        条，其中发生变更
        <strong data-testid="listing-price-plan-changed-count">{{ plan.changed_count }}</strong>
        条；币种 {{ plan.currency }}。
      </p>
      <p v-if="plan.stale" class="warning" data-testid="listing-price-plan-stale">
        页面版本已过期，请重新读取刊登后再操作。
      </p>
      <ul class="plain-list" data-testid="listing-price-plan-targets">
        <li
          v-for="target in plan.targets"
          :key="target.sku_id"
          :data-testid="`listing-price-plan-target-${target.sku_id}`"
        >
          SKU：<span>{{ target.sku_id }}</span>
          ；旧值：<span data-testid="listing-price-plan-old">{{
            target.old_price === null ? '（无）' : target.old_price
          }}</span>
          ；新值：<span data-testid="listing-price-plan-new">{{ target.new_price }}</span>
          <span v-if="target.requires_reconfirm" class="warning" data-testid="listing-price-plan-reconfirm">
            ；金额变更，需重新确认
          </span>
        </li>
      </ul>
      <p class="meta" data-testid="listing-price-plan-untouched">
        未选变体不受影响：{{ plan.untouched_sku_ids.length }} 条。
      </p>
      <button
        type="button"
        :disabled="busy || plan.stale === true"
        data-testid="listing-price-apply"
        @click="applyPlan"
      >
        {{ plan.mode === 'save' ? '确认保存金额' : '确认售价决定' }}
      </button>
      <button type="button" data-testid="listing-price-cancel" @click="resetPlan">取消</button>
    </div>
  </section>
</template>

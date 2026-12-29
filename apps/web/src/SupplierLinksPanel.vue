<script setup lang="ts">
import { ref, watch } from 'vue'
import {
  createOfferRevision,
  createSupplierProduct,
  createSupplierSku,
  fetchOfferRevisions,
  fetchSupplierProducts,
  fetchSupplierSkus,
  type OfferRevision,
  type Product,
  type SourceOption,
  type Supplier,
  type SupplierProduct,
  type SupplierSku,
} from './api'

const props = defineProps<{
  scopeId: string
  csrfToken: string
  suppliers: Supplier[]
  products: Product[]
}>()

const items = ref<SupplierProduct[]>([])
const loading = ref(false)
const busy = ref(false)
const error = ref('')
const message = ref('')

const filterSupplierId = ref('')
const filterProductId = ref('')
const newSupplierId = ref('')
const newProductId = ref('')
const newSupplierProductNo = ref('')

const selectedProductId = ref('')
const skus = ref<SupplierSku[]>([])
const skuLoading = ref(false)
const skuError = ref('')
const newExternalCode = ref('')
const newOptionName = ref('Color')
const newOptionValue = ref('')

const revisionsBySku = ref<Record<string, OfferRevision[]>>({})
const revisionPrice = ref<Record<string, string>>({})
const revisionStockMode = ref<Record<string, 'unknown' | 'zero' | 'known'>>({})
const revisionStockValue = ref<Record<string, string>>({})
const revisionError = ref<Record<string, string>>({})

function supplierName(supplierId: string): string {
  return props.suppliers.find((item) => item.supplier_id === supplierId)?.name ?? supplierId
}

function productLabel(productId: string): string {
  const product = props.products.find((item) => item.product_id === productId)
  return product ? `${product.name}（${product.internal_code}）` : productId
}

function stockLabel(stock: number | null): string {
  return stock === null ? '未知' : stock === 0 ? '零' : String(stock)
}

function optionsLabel(options: SourceOption[]): string {
  if (!Array.isArray(options) || options.length === 0) return '无来源选项'
  return options.map((option) => `${option.name}: ${option.value}`).join(' / ')
}

async function loadProducts() {
  loading.value = true
  error.value = ''
  const result = await fetchSupplierProducts({
    scopeId: props.scopeId || null,
    supplierId: filterSupplierId.value || null,
    productId: filterProductId.value || null,
  })
  loading.value = false
  if (!result.ok) {
    items.value = []
    error.value = result.message
    return
  }
  items.value = Array.isArray(result.data.items) ? result.data.items : []
}

async function submitCreateProduct() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  message.value = ''
  const result = await createSupplierProduct({
    supplierId: newSupplierId.value,
    supplierProductNo: newSupplierProductNo.value.trim(),
    productId: newProductId.value,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!result.ok) {
    error.value = result.message
    return
  }
  newSupplierProductNo.value = ''
  message.value = `已关联货源 ${result.data.supplier_product_no}（${result.data.supplier_product_id}）。`
  await loadProducts()
}

async function loadSkus(supplierProductId: string) {
  selectedProductId.value = supplierProductId
  skuLoading.value = true
  skuError.value = ''
  const result = await fetchSupplierSkus({
    supplierProductId,
    scopeId: props.scopeId || null,
  })
  skuLoading.value = false
  if (!result.ok) {
    skus.value = []
    skuError.value = result.message
    return
  }
  skus.value = Array.isArray(result.data.items) ? result.data.items : []
  await Promise.all(skus.value.map((sku) => loadRevisions(sku.supplier_sku_id)))
}

async function loadRevisions(supplierSkuId: string) {
  const result = await fetchOfferRevisions({
    supplierSkuId,
    scopeId: props.scopeId || null,
  })
  if (!result.ok) {
    revisionError.value = { ...revisionError.value, [supplierSkuId]: result.message }
    return
  }
  revisionsBySku.value = {
    ...revisionsBySku.value,
    [supplierSkuId]: Array.isArray(result.data.items) ? result.data.items : [],
  }
}

async function submitCreateSku() {
  if (busy.value || !selectedProductId.value) return
  busy.value = true
  skuError.value = ''
  const options: SourceOption[] = []
  if (newOptionName.value.trim() && newOptionValue.value.trim()) {
    options.push({
      name: newOptionName.value.trim(),
      value: newOptionValue.value.trim(),
    })
  }
  const externalCode = newExternalCode.value.trim() || null
  const result = await createSupplierSku({
    supplierProductId: selectedProductId.value,
    externalCode,
    sourceOptions: options,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!result.ok) {
    skuError.value = result.message
    return
  }
  newExternalCode.value = ''
  newOptionValue.value = ''
  await loadSkus(selectedProductId.value)
}

async function submitRevision(sku: SupplierSku) {
  if (busy.value) return
  const price = (revisionPrice.value[sku.supplier_sku_id] ?? '').trim()
  const mode = revisionStockMode.value[sku.supplier_sku_id] ?? 'unknown'
  const stock =
    mode === 'zero'
      ? 0
      : mode === 'known'
        ? Number.parseInt(revisionStockValue.value[sku.supplier_sku_id] ?? '', 10)
        : null
  if (mode === 'known' && (!Number.isFinite(stock) || (stock ?? -1) < 0)) {
    revisionError.value = {
      ...revisionError.value,
      [sku.supplier_sku_id]: '库存必须为非负整数。',
    }
    return
  }
  busy.value = true
  revisionError.value = { ...revisionError.value, [sku.supplier_sku_id]: '' }
  const result = await createOfferRevision({
    supplierSkuId: sku.supplier_sku_id,
    price,
    stock,
    expectedRevision: sku.revision,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!result.ok) {
    revisionError.value = {
      ...revisionError.value,
      [sku.supplier_sku_id]: result.message,
    }
    return
  }
  revisionPrice.value = { ...revisionPrice.value, [sku.supplier_sku_id]: '' }
  await loadSkus(selectedProductId.value)
}

watch(
  () => props.scopeId,
  () => {
    selectedProductId.value = ''
    skus.value = []
    revisionsBySku.value = {}
    message.value = ''
    void loadProducts()
  },
  { immediate: true },
)
</script>

<template>
  <div class="supplier-links" data-testid="supplier-links-panel">
    <h3>货源关联与供货修订</h3>
    <p class="meta">
      按供应商与货号关联内部商品；采购价固定按人民币记录，库存区分未知、为零与未提供，供货变动只追加修订。
    </p>

    <form class="supplier-form" @submit.prevent="submitCreateProduct">
      <label class="field">
        <span>供应商</span>
        <select v-model="newSupplierId" data-testid="supplier-link-supplier">
          <option value="">选择供应商</option>
          <option v-for="item in suppliers" :key="item.supplier_id" :value="item.supplier_id">
            {{ item.name }}（{{ item.supplier_id }}）
          </option>
        </select>
      </label>
      <label class="field">
        <span>供应商货号</span>
        <input
          v-model="newSupplierProductNo"
          type="text"
          data-testid="supplier-link-no"
          placeholder="例如：BG-2026-001"
        />
      </label>
      <label class="field">
        <span>关联内部商品</span>
        <select v-model="newProductId" data-testid="supplier-link-product">
          <option value="">选择内部商品</option>
          <option v-for="item in products" :key="item.product_id" :value="item.product_id">
            {{ item.name }}（{{ item.internal_code }}）
          </option>
        </select>
      </label>
      <button
        type="submit"
        :disabled="busy || !newSupplierId || !newProductId || !newSupplierProductNo.trim()"
        data-testid="supplier-link-create"
      >
        关联货源
      </button>
    </form>

    <form class="supplier-form" @submit.prevent="loadProducts">
      <label class="field">
        <span>按货源过滤</span>
        <select v-model="filterSupplierId" data-testid="supplier-link-filter-supplier">
          <option value="">全部供应商</option>
          <option v-for="item in suppliers" :key="item.supplier_id" :value="item.supplier_id">
            {{ item.name }}
          </option>
        </select>
      </label>
      <label class="field">
        <span>按内部商品过滤</span>
        <select v-model="filterProductId" data-testid="supplier-link-filter-product">
          <option value="">全部商品</option>
          <option v-for="item in products" :key="item.product_id" :value="item.product_id">
            {{ item.name }}（{{ item.internal_code }}）
          </option>
        </select>
      </label>
      <button type="submit" :disabled="loading" data-testid="supplier-link-search">查询</button>
    </form>

    <p v-if="error" class="error" role="alert" data-testid="supplier-link-error">{{ error }}</p>
    <p v-if="message" class="meta" data-testid="supplier-link-message">{{ message }}</p>
    <p v-if="loading" class="meta">正在读取货源关联…</p>
    <p v-else-if="items.length === 0" class="meta" data-testid="supplier-link-empty">
      当前条件下没有货源关联。
    </p>
    <ul v-else class="supplier-list" data-testid="supplier-link-list">
      <li
        v-for="item in items"
        :key="item.supplier_product_id"
        class="supplier-item"
        :data-testid="'supplier-link-item-' + item.supplier_product_id"
      >
        <p class="supplier-title">
          <span class="supplier-name" data-testid="supplier-link-no-display">
            {{ item.supplier_product_no }}
          </span>
          <span class="meta">修订 {{ item.revision }}</span>
        </p>
        <p class="meta">供应商：{{ supplierName(item.supplier_id) }}</p>
        <p class="meta">关联内部商品：{{ productLabel(item.product_id) }}</p>
        <div class="supplier-actions">
          <button
            type="button"
            :data-testid="'supplier-link-skus-' + item.supplier_product_id"
            @click="loadSkus(item.supplier_product_id)"
          >
            查看货源规格与历史
          </button>
        </div>
      </li>
    </ul>

    <div v-if="selectedProductId" class="supplier-editor" data-testid="supplier-sku-panel">
      <h4>货源规格</h4>
      <form class="supplier-form" @submit.prevent="submitCreateSku">
        <label class="field">
          <span>外码（缺失需人工核实）</span>
          <input v-model="newExternalCode" type="text" data-testid="supplier-sku-code" />
        </label>
        <label class="field">
          <span>来源选项名称</span>
          <input v-model="newOptionName" type="text" data-testid="supplier-sku-option-name" />
        </label>
        <label class="field">
          <span>来源选项值</span>
          <input v-model="newOptionValue" type="text" data-testid="supplier-sku-option-value" />
        </label>
        <button type="submit" :disabled="busy" data-testid="supplier-sku-create">登记规格</button>
      </form>
      <p v-if="skuError" class="error" role="alert" data-testid="supplier-sku-error">
        {{ skuError }}
      </p>
      <p v-if="skuLoading" class="meta">正在读取货源规格…</p>
      <p v-else-if="skus.length === 0" class="meta" data-testid="supplier-sku-empty">
        尚未登记任何货源规格，不据此猜测规格或库存。
      </p>
      <ul v-else class="plain-list" data-testid="supplier-sku-list">
        <li
          v-for="sku in skus"
          :key="sku.supplier_sku_id"
          :data-testid="'supplier-sku-' + sku.supplier_sku_id"
        >
          <p>
            外码：{{ sku.external_code ?? '缺失' }}；来源选项：{{ optionsLabel(sku.source_options) }}；
            修订：{{ sku.revision }}
            <span
              v-if="sku.manual_verification_required"
              class="badge"
              data-testid="supplier-sku-manual-verification"
            >
              需人工核实
            </span>
          </p>
          <p class="meta">
            人民币采购价与库存历史：
            <span v-if="(revisionsBySku[sku.supplier_sku_id] ?? []).length === 0">
              未提供
            </span>
          </p>
          <ul v-if="(revisionsBySku[sku.supplier_sku_id] ?? []).length" class="plain-list">
            <li
              v-for="revision in revisionsBySku[sku.supplier_sku_id]"
              :key="revision.offer_revision_id"
              :data-testid="'offer-revision-' + revision.offer_revision_id"
            >
              修订 {{ revision.revision }}：￥{{ revision.price }} {{ revision.currency }}；
              库存<span :data-testid="'offer-stock-' + revision.offer_revision_id">
                {{ stockLabel(revision.stock) }}
              </span>
            </li>
          </ul>
          <form
            class="supplier-form"
            @submit.prevent="submitRevision(sku)"
          >
            <label class="field">
              <span>采购价（CNY）</span>
              <input
                v-model="revisionPrice[sku.supplier_sku_id]"
                type="text"
                :data-testid="'offer-price-' + sku.supplier_sku_id"
                placeholder="例如：38.00"
              />
            </label>
            <label class="field">
              <span>库存含义</span>
              <select
                v-model="revisionStockMode[sku.supplier_sku_id]"
                :data-testid="'offer-stock-mode-' + sku.supplier_sku_id"
              >
                <option value="unknown">未知</option>
                <option value="zero">零</option>
                <option value="known">具体件数</option>
              </select>
            </label>
            <label
              v-if="revisionStockMode[sku.supplier_sku_id] === 'known'"
              class="field"
            >
              <span>库存件数</span>
              <input
                v-model="revisionStockValue[sku.supplier_sku_id]"
                type="number"
                min="0"
                :data-testid="'offer-stock-value-' + sku.supplier_sku_id"
              />
            </label>
            <button
              type="submit"
              :disabled="busy"
              :data-testid="'offer-revision-submit-' + sku.supplier_sku_id"
            >
              追加供货修订
            </button>
          </form>
          <p
            v-if="revisionError[sku.supplier_sku_id]"
            class="error"
            role="alert"
            :data-testid="'offer-error-' + sku.supplier_sku_id"
          >
            {{ revisionError[sku.supplier_sku_id] }}
          </p>
        </li>
      </ul>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  cancelZipImageImport,
  confirmZipImageImport,
  fetchZipImageImportCatalogue,
  previewZipImageImport,
  type ZipImageImportCatalogue,
  type ZipImageImportEntry,
  type ZipImageImportPlan,
  type ZipImageImportResult,
  type Product,
} from './api'

const props = defineProps<{
  scopeId: string
  csrfToken: string
  products: Product[]
}>()

interface TargetChoice {
  productId: string
  skuId: string | null
}

const catalogue = ref<ZipImageImportCatalogue | null>(null)
const selectedFile = ref<File | null>(null)
const supplierId = ref('')
const plan = ref<ZipImageImportPlan | null>(null)
const result = ref<ZipImageImportResult | null>(null)
const choices = ref<Record<string, TargetChoice>>({})
const busy = ref(false)
const message = ref('')

const entries = computed<ZipImageImportEntry[]>(() => plan.value?.entries ?? [])
const rejectedEntries = computed(() => plan.value?.rejected_entries ?? [])
const duplicateFilenames = computed(() => plan.value?.issues.duplicate_filenames ?? [])
const ambiguous = computed(() => plan.value?.issues.ambiguous ?? [])
const orphans = computed(() => plan.value?.issues.orphans ?? [])
const duplicateContents = computed(() => plan.value?.issues.duplicate_contents ?? [])

const selections = computed(() =>
  entries.value
    .filter((entry) => choices.value[entry.entry_id] !== undefined)
    .map((entry) => {
      const choice = choices.value[entry.entry_id]
      return {
        entry_id: entry.entry_id,
        product_id: choice.productId,
        sku_id: choice.skuId,
      }
    }),
)

function levelLabel(entry: ZipImageImportEntry): string {
  if (entry.level === 'spec') {
    return '规格级候选（仍需显式确认）'
  }
  if (entry.level === 'style') {
    return '款式级候选（仍需显式确认）'
  }
  return '未解析：必须由操作员显式给出目标'
}

function issueLabel(issue: string): string {
  const labels: Record<string, string> = {
    DUPLICATE_FILENAME: '同名',
    AMBIGUOUS: '歧义',
    ORPHAN: '孤立',
    DUPLICATE_CONTENT: '重复',
  }
  return labels[issue] ?? issue
}

// 候选款式来自匹配清单；清单里没有候选（孤立或同号多款）时，操作员仍可显式
// 指定范围内已存在的款式 —— 这是显式确认，不是猜配，模块也绝不会因此新增规格。
function productOptions(entry: ZipImageImportEntry) {
  const seen = new Set<string>()
  const options: { product_id: string; label: string }[] = []
  for (const candidate of entry.product_candidates) {
    if (seen.has(candidate.product_id)) {
      continue
    }
    seen.add(candidate.product_id)
    options.push({
      product_id: candidate.product_id,
      label: `货号 ${candidate.supplier_product_no} · 商品 ${candidate.product_id}`,
    })
  }
  for (const product of props.products) {
    if (seen.has(product.product_id)) {
      continue
    }
    seen.add(product.product_id)
    options.push({
      product_id: product.product_id,
      label: `${product.name}（${product.product_id}，非清单候选）`,
    })
  }
  return options
}

function specOptions(entry: ZipImageImportEntry) {
  return entry.spec_candidates
}

function onFileChange(event: Event): void {
  const input = event.target as HTMLInputElement
  selectedFile.value = input.files && input.files.length > 0 ? input.files[0] : null
}

function chooseProduct(entry: ZipImageImportEntry, productId: string): void {
  if (!productId) {
    delete choices.value[entry.entry_id]
    return
  }
  choices.value[entry.entry_id] = { productId, skuId: null }
}

function chooseSku(entry: ZipImageImportEntry, skuId: string): void {
  const current = choices.value[entry.entry_id]
  if (!current) {
    return
  }
  choices.value[entry.entry_id] = {
    productId: current.productId,
    skuId: skuId === '' ? null : skuId,
  }
}

function selectedProductId(entry: ZipImageImportEntry): string {
  return choices.value[entry.entry_id]?.productId ?? ''
}

function selectedSkuId(entry: ZipImageImportEntry): string {
  return choices.value[entry.entry_id]?.skuId ?? ''
}

async function loadCatalogue(): Promise<void> {
  const outcome = await fetchZipImageImportCatalogue()
  if (outcome.ok) {
    catalogue.value = outcome.data
  }
}

async function runPreview(): Promise<void> {
  if (!selectedFile.value) {
    message.value = '请先选择本地图片包（ZIP）。'
    return
  }
  busy.value = true
  message.value = ''
  result.value = null
  try {
    const outcome = await previewZipImageImport({
      file: selectedFile.value,
      scopeId: props.scopeId,
      supplierId: supplierId.value.trim() || null,
      csrfToken: props.csrfToken,
    })
    if (!outcome.ok) {
      message.value = outcome.message
      return
    }
    plan.value = outcome.data
    // 换包即作废旧选择：确认只接受本次清单里的显式目标。
    choices.value = {}
    message.value = '预检完成：未建立任何关联；必须逐条显式给出目标后才能确认。'
  } finally {
    busy.value = false
  }
}

async function runConfirm(): Promise<void> {
  if (!plan.value) {
    return
  }
  if (selections.value.length === 0) {
    message.value = '确认必须至少显式选择一条并给出目标款式。'
    return
  }
  busy.value = true
  message.value = ''
  try {
    const outcome = await confirmZipImageImport({
      runId: plan.value.run_id,
      selections: selections.value,
      expectedRevision: plan.value.revision,
      scopeId: props.scopeId,
      csrfToken: props.csrfToken,
    })
    if (!outcome.ok) {
      message.value = outcome.message
      return
    }
    result.value = outcome.data
    message.value = '已在本地建立图片关联；这只是本地校验，不代表导入任何店铺。'
  } finally {
    busy.value = false
  }
}

async function runCancel(): Promise<void> {
  if (!plan.value) {
    return
  }
  busy.value = true
  message.value = ''
  try {
    const outcome = await cancelZipImageImport({
      runId: plan.value.run_id,
      scopeId: props.scopeId,
      csrfToken: props.csrfToken,
    })
    if (!outcome.ok) {
      message.value = outcome.message
      return
    }
    result.value = outcome.data
    plan.value = null
    choices.value = {}
    message.value = '已取消：只回收本次运行新建且未被引用的暂存内容。'
  } finally {
    busy.value = false
  }
}

void loadCatalogue()
</script>

<template>
  <section class="card" data-testid="zip-image-import-panel">
    <span class="label">图片包导入</span>
    <h2>按货号批量导入 ZIP 图片</h2>
    <p class="meta">
      只在本地私有目录解包与暂存：不接入任何店铺、云对象存储或平台发布，也不生成公开图片链接。
      预检不建立任何关联，也不新增任何规格。
    </p>

    <div class="form-row">
      <label>
        本地图片包（ZIP）
        <input type="file" accept=".zip" data-testid="zip-file" @change="onFileChange" />
      </label>
      <label>
        供应商（可选；留空则按整个范围核对货号）
        <input
          v-model="supplierId"
          type="text"
          data-testid="zip-supplier"
          placeholder="sup-..."
        />
      </label>
      <button type="button" :disabled="busy" data-testid="zip-preview" @click="runPreview">
        预检
      </button>
    </div>

    <p v-if="catalogue?.note" class="meta" data-testid="zip-catalogue-note">
      {{ catalogue.note }}
    </p>
    <p v-if="message" class="message" data-testid="zip-message">{{ message }}</p>

    <div v-if="plan" data-testid="zip-plan">
      <p class="meta" data-testid="zip-counts">
        条目 {{ plan.counts.entries }}（款式级 {{ plan.counts.matched_style }}、规格级
        {{ plan.counts.matched_spec }}、未解析 {{ plan.counts.unresolved }}）；逐条拒绝
        {{ plan.counts.rejected_entries }}；同名 {{ plan.counts.duplicate_filenames }}、歧义
        {{ plan.counts.ambiguous }}、孤立 {{ plan.counts.orphans }}、重复
        {{ plan.counts.duplicate_contents }}。
      </p>

      <ul v-if="rejectedEntries.length" class="plain-list" data-testid="zip-rejected">
        <li v-for="(item, index) in rejectedEntries" :key="index">
          拒绝：{{ item.archive_name }} —— [{{ item.reason }}] {{ item.reason_label }}
        </li>
      </ul>

      <ul v-if="duplicateFilenames.length" class="plain-list" data-testid="zip-duplicate-filenames">
        <li v-for="(item, index) in duplicateFilenames" :key="index">
          同名：{{ item.original_filename }} —— {{ item.message }}（{{
            (item.entry_ids ?? []).join('、')
          }}）
        </li>
      </ul>

      <ul v-if="ambiguous.length" class="plain-list" data-testid="zip-ambiguous">
        <li v-for="(item, index) in ambiguous" :key="index">
          歧义：{{ item.original_filename }} —— [{{ item.reason }}] {{ item.reason_label }}；
          {{ item.message }}
        </li>
      </ul>

      <ul v-if="orphans.length" class="plain-list" data-testid="zip-orphans">
        <li v-for="(item, index) in orphans" :key="index">
          孤立：{{ item.original_filename }} —— [{{ item.reason }}] {{ item.reason_label }}；
          {{ item.message }}
        </li>
      </ul>

      <ul v-if="duplicateContents.length" class="plain-list" data-testid="zip-duplicate-contents">
        <li v-for="(item, index) in duplicateContents" :key="index">
          重复：{{ item.message }}（{{ (item.entry_ids ?? []).join('、') }}）
        </li>
      </ul>

      <ul class="plain-list" data-testid="zip-entries">
        <li v-for="entry in entries" :key="entry.entry_id" :data-testid="`zip-entry-${entry.entry_id}`">
          <p>
            {{ entry.archive_name }}；{{ levelLabel(entry) }}；尺寸 {{ entry.width }}×{{
              entry.height
            }}
            <span v-if="!entry.dimensions_known">（尺寸未知）</span>
            <span v-for="(issue, index) in entry.issues" :key="index" class="warning">
              [{{ issueLabel(issue) }}]
            </span>
          </p>
          <div class="form-row">
            <label>
              目标款式（显式选择）
              <select
                :value="selectedProductId(entry)"
                :data-testid="`zip-product-${entry.entry_id}`"
                @change="chooseProduct(entry, ($event.target as HTMLSelectElement).value)"
              >
                <option value="">不关联</option>
                <option
                  v-for="candidate in productOptions(entry)"
                  :key="candidate.product_id"
                  :value="candidate.product_id"
                >
                  {{ candidate.label }}
                </option>
              </select>
            </label>
            <label v-if="selectedProductId(entry)">
              目标规格（显式选择；留空表示款式级）
              <select
                :value="selectedSkuId(entry)"
                :data-testid="`zip-sku-${entry.entry_id}`"
                @change="chooseSku(entry, ($event.target as HTMLSelectElement).value)"
              >
                <option value="">款式级</option>
                <option
                  v-for="spec in specOptions(entry)"
                  :key="spec.sku_id"
                  :value="spec.sku_id"
                >
                  {{ spec.external_code ?? spec.internal_code }}（{{ spec.sku_id }}）
                </option>
              </select>
            </label>
          </div>
        </li>
      </ul>

      <div class="form-row">
        <button
          type="button"
          :disabled="busy || selections.length === 0"
          data-testid="zip-confirm"
          @click="runConfirm"
        >
          确认建立关联（{{ selections.length }}）
        </button>
        <button type="button" :disabled="busy" data-testid="zip-cancel" @click="runCancel">
          取消并回收本次暂存
        </button>
      </div>
    </div>

    <div v-if="result" data-testid="zip-result">
      <p class="meta" data-testid="zip-result-status">状态：{{ result.status }}</p>
      <ul v-if="result.linked?.length" class="plain-list" data-testid="zip-linked">
        <li v-for="item in result.linked" :key="item.image_id">
          条目 {{ item.entry_id }} → 商品 {{ item.product_id
          }}<span v-if="item.sku_id"> / 规格 {{ item.sku_id }}</span>；图片 {{ item.image_id }}
          <span v-for="(warning, index) in item.warnings" :key="index" class="warning">
            [{{ warning.code }}]
          </span>
        </li>
      </ul>
      <p class="meta" data-testid="zip-result-note">{{ result.note }}</p>
    </div>
  </section>
</template>

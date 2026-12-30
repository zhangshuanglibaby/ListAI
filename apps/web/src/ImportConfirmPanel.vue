<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  confirmImport,
  loadDemoSample,
  previewImport,
  type DemoSampleLoaded,
  type ImportConfirmResult,
  type ImportGroup,
  type ImportPlan,
  type ImportPreview,
} from './api'

const props = defineProps<{ scopeId: string; csrfToken: string }>()

interface SupplierItem {
  supplier_id: string
  name: string
  status: string
}

const STATUS_LABELS: Record<string, string> = {
  new: '新增',
  suspected_duplicate: '疑似重复',
  changed: '变更',
}

const suppliers = ref<SupplierItem[]>([])
const supplierId = ref('')
const assetIdsText = ref('')
const mode = ref<'incremental' | 'full'>('incremental')
const preview = ref<ImportPreview | null>(null)
const selected = ref<Record<string, boolean>>({})
const result = ref<ImportConfirmResult | null>(null)
const busy = ref(false)
const message = ref('')
const demoId = ref('')
const loadedSample = ref<DemoSampleLoaded | null>(null)

const plan = computed<ImportPlan | null>(() => preview.value?.plan ?? null)
const groups = computed<ImportGroup[]>(() => plan.value?.groups ?? [])
const selectedProductNos = computed<string[]>(() =>
  groups.value
    .filter((group) => selected.value[group.supplier_product_no] === true)
    .map((group) => group.supplier_product_no),
)
// 身份未核实的款式留在暂存区：不能被确认。
const selectedStaged = computed<ImportGroup[]>(() =>
  groups.value.filter(
    (group) =>
      selected.value[group.supplier_product_no] === true && !group.identity_verified,
  ),
)

function statusLabel(status: string): string {
  return STATUS_LABELS[status] ?? status
}

function parsedAssetIds(): string[] {
  return assetIdsText.value
    .split(/[\s,，]+/)
    .map((item) => item.trim())
    .filter((item) => item.length > 0)
}

function optionsLabel(options: { name: string; value: string }[]): string {
  if (!options.length) {
    return '无销售选项（单一规格）'
  }
  return options.map((option) => `${option.name}: ${option.value}`).join(' / ')
}

function priceLabel(price: string | null): string {
  // 缺失必须明确标注，不能显示为 0。
  return price === null || price === '' ? '采购价缺失' : `${price} CNY`
}

async function loadSuppliers(): Promise<void> {
  const response = await fetch(
    `/api/v1/suppliers?status=all&scope_id=${encodeURIComponent(props.scopeId)}`,
    { credentials: 'same-origin', cache: 'no-store' },
  )
  if (!response.ok) {
    message.value = '读取供应商失败，请确认已登录。'
    return
  }
  const payload = (await response.json()) as { items?: SupplierItem[] }
  suppliers.value = payload.items ?? []
}

async function runPreview(): Promise<void> {
  const assetIds = parsedAssetIds()
  if (!supplierId.value || assetIds.length === 0) {
    message.value = '请先选择供应商并填写至少一份已上传的本地资料标识。'
    return
  }
  busy.value = true
  message.value = ''
  result.value = null
  try {
    const outcome = await previewImport({
      supplierId: supplierId.value,
      assetIds,
      mode: mode.value,
      scopeId: props.scopeId,
      csrfToken: props.csrfToken,
    })
    if (!outcome.ok) {
      message.value = outcome.message
      return
    }
    preview.value = outcome.data
    // 预检完成后旧选择作废：更换文件、映射或上下文都会使旧预检失效。
    selected.value = {}
    message.value = '预检完成：预检不创建任何商品；SKU_IDENTITY 歧义留在暂存区。'
  } finally {
    busy.value = false
  }
}

async function runConfirm(): Promise<void> {
  if (!preview.value) {
    return
  }
  if (selectedProductNos.value.length === 0) {
    message.value = '确认导入必须至少明确选择一个款式。'
    return
  }
  if (selectedStaged.value.length > 0) {
    message.value = '所选款式存在未核实的身份歧义，必须留在暂存区，不能确认。'
    return
  }
  busy.value = true
  message.value = ''
  try {
    const outcome = await confirmImport({
      previewId: preview.value.preview_id,
      expectedRevision: preview.value.revision,
      productNos: selectedProductNos.value,
      scopeId: props.scopeId,
      csrfToken: props.csrfToken,
    })
    if (!outcome.ok) {
      message.value = outcome.message
      return
    }
    result.value = outcome.data
    message.value = '已确认并入队；处理结果必须从任务记录读取。'
  } finally {
    busy.value = false
  }
}

async function runLoadSample(scenario: string): Promise<void> {
  if (!demoId.value.trim()) {
    message.value = '请先填写演示实例标识（demo_id）。'
    return
  }
  busy.value = true
  message.value = ''
  try {
    const outcome = await loadDemoSample({
      demoId: demoId.value.trim(),
      scenario,
      csrfToken: props.csrfToken,
    })
    if (!outcome.ok) {
      message.value = outcome.message
      return
    }
    loadedSample.value = outcome.data
    supplierId.value = outcome.data.supplier_id
    assetIdsText.value = outcome.data.assets.map((item) => item.asset_id).join(', ')
    preview.value = null
    result.value = null
    selected.value = {}
    message.value = `已载入 ${scenario} 款样例到该演示实例范围；样例只是导入输入，不代表任何商品已创建。`
  } finally {
    busy.value = false
  }
}

void loadSuppliers()
</script>

<template>
  <section class="card" data-testid="import-confirm-panel">
    <span class="label">导入确认</span>
    <h2>五步商品导入 · 预检与确认</h2>
    <p class="meta">
      预检只读：按货号分组报价、图片与说明，不创建任何商品。确认只纳入明确选择且身份已核实的完整款式。
    </p>

    <div class="form-row">
      <label>
        演示实例标识（demo_id）
        <input v-model="demoId" type="text" data-testid="confirm-demo-id" placeholder="demo-..." />
      </label>
      <button type="button" :disabled="busy" data-testid="confirm-load-a" @click="runLoadSample('A')">
        载入 A 款样例（五规格重量争议）
      </button>
      <button type="button" :disabled="busy" data-testid="confirm-load-b" @click="runLoadSample('B')">
        载入 B 款样例（资料完整）
      </button>
    </div>

    <div class="form-row">
      <label>
        供应商
        <select v-model="supplierId" data-testid="confirm-supplier">
          <option value="">请选择供应商</option>
          <option v-for="item in suppliers" :key="item.supplier_id" :value="item.supplier_id">
            {{ item.name }}（{{ item.status }}）
          </option>
        </select>
      </label>
      <label>
        本地资料标识（asset_id，可多份，逗号或空格分隔）
        <input v-model="assetIdsText" type="text" data-testid="confirm-assets" placeholder="ast-..., ast-..." />
      </label>
      <label>
        模式
        <select v-model="mode" data-testid="confirm-mode">
          <option value="incremental">incremental</option>
          <option value="full">full</option>
        </select>
      </label>
      <button type="button" :disabled="busy" data-testid="confirm-preview" @click="runPreview">
        预检
      </button>
    </div>

    <p v-if="message" class="message" data-testid="confirm-message">{{ message }}</p>

    <div v-if="plan" data-testid="confirm-plan">
      <p class="meta" data-testid="confirm-counts">
        款式 {{ plan.counts.groups }}（新增 {{ plan.counts.new }}、疑似重复
        {{ plan.counts.suspected_duplicate }}、变更 {{ plan.counts.changed }}）；规格
        {{ plan.counts.specs }}；暂存 {{ plan.counts.staged }}；缺货号
        {{ plan.counts.missing_product_no }}；未匹配资料 {{ plan.counts.unmatched_assets }}。
      </p>

      <ul v-if="plan.unmatched_assets.length" class="plain-list" data-testid="confirm-unmatched">
        <li v-for="(item, index) in plan.unmatched_assets" :key="index">
          未匹配资料：{{ item.original_filename }}（{{ item.role }}）—— 不猜配到任何款式
        </li>
      </ul>

      <ul v-if="plan.missing_product_no.length" class="plain-list" data-testid="confirm-missing-no">
        <li v-for="(item, index) in plan.missing_product_no" :key="index">
          缺货号：工作表 {{ item.sheet }} 第 {{ item.row }} 行
        </li>
      </ul>

      <ul class="plain-list" data-testid="confirm-groups">
        <li
          v-for="group in groups"
          :key="group.supplier_product_no"
          :data-testid="`confirm-group-${group.supplier_product_no}`"
        >
          <label>
            <input
              type="checkbox"
              :checked="selected[group.supplier_product_no] === true"
              :data-testid="`confirm-select-${group.supplier_product_no}`"
              @change="
                selected[group.supplier_product_no] = !selected[group.supplier_product_no]
              "
            />
            货号：<span data-testid="confirm-product-no">{{ group.supplier_product_no }}</span>
          </label>
          ；名称：<span>{{ group.product_name }}</span>
          ；状态：<span data-testid="confirm-status">{{ statusLabel(group.status) }}</span>
          ；规格数：<span data-testid="confirm-spec-count">{{ group.spec_count }}</span>
          ；图片 {{ group.image_count }}、说明 {{ group.note_count }}
          <p v-if="!group.identity_verified" class="warning" data-testid="confirm-staged">
            SKU_IDENTITY 阻断：身份未核实，留在暂存区，不能确认。
            <span v-for="(item, index) in group.staging" :key="index">
              [{{ item.reason }}] 第 {{ item.row }} 行：{{ item.message }}；
            </span>
          </p>
          <p v-if="group.missing_combinations.length" class="meta" data-testid="confirm-gap">
            理论组合缺行（只提示，不补建）：
            <span v-for="(item, index) in group.missing_combinations" :key="index">
              {{ item.color }} / {{ item.size }}；
            </span>
          </p>
          <ul class="plain-list" :data-testid="`confirm-specs-${group.supplier_product_no}`">
            <li v-for="entry in group.specs" :key="`${entry.sheet}-${entry.row}`">
              第 {{ entry.row }} 行；规格编码：{{ entry.spec_code ?? '（缺外码，需人工核实）' }}；选项：{{
                optionsLabel(entry.options)
              }}；{{ priceLabel(entry.price) }}；库存：{{ entry.stock ?? '未知' }}
            </li>
          </ul>
        </li>
      </ul>

      <button
        type="button"
        :disabled="busy || selectedProductNos.length === 0 || selectedStaged.length > 0"
        data-testid="confirm-submit"
        @click="runConfirm"
      >
        确认导入所选款式（{{ selectedProductNos.length }}）
      </button>
    </div>

    <div v-if="result" data-testid="confirm-result">
      <p class="meta" data-testid="confirm-batch">
        批次：{{ result.batch_id }}；已确认 {{ result.counts.confirmed }}、重复
        {{ result.counts.duplicate }}、失败 {{ result.counts.failed }}。
      </p>
      <ul v-if="result.items.length" class="plain-list" data-testid="confirm-items">
        <li v-for="item in result.items" :key="item.supplier_product_no">
          货号 {{ item.supplier_product_no }}；商品 {{ item.product_id }}；任务
          {{ item.task_id }}；规格 {{ item.sku_count }}
        </li>
      </ul>
      <ul v-if="result.duplicates.length" class="plain-list" data-testid="confirm-duplicates">
        <li v-for="item in result.duplicates" :key="item.supplier_product_no">
          重复资料：货号 {{ item.supplier_product_no }}（展示原结果，不重复建档）
        </li>
      </ul>
      <ul v-if="result.failed.length" class="plain-list" data-testid="confirm-failed">
        <li v-for="item in result.failed" :key="item.supplier_product_no">
          失败：货号 {{ item.supplier_product_no }}；原因 [{{ item.reason }}] {{ item.message }}
          <span v-if="item.residual.length">；残留：{{ item.residual.join('、') }}</span>
        </li>
      </ul>
      <p class="meta" data-testid="confirm-result-note">{{ result.note }}</p>
    </div>
  </section>
</template>

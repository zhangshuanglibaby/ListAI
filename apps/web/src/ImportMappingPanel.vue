<script setup lang="ts">
import { computed, reactive, ref } from 'vue'

const props = defineProps<{ scopeId: string; csrfToken: string }>()

interface SupplierItem {
  supplier_id: string
  name: string
  status: string
}

interface HeaderCell {
  column: number
  raw_header: string
  target_field: string | null
  decision: string
  confirmed: boolean
}

interface SampleCell {
  coordinate: string
  column: number
  raw_value: string | number | null
}

interface SheetPayload {
  name: string
  header_row: number
  headers: HeaderCell[]
  sample_rows: { row: number; cells: SampleCell[] }[]
}

interface PreviewPayload {
  preview_id: string
  revision: number
  supplier_id: string
  asset_id: string
  mode: string
  header_fingerprint: string
  sheets: SheetPayload[]
  pending_items: { code: string; column?: number; message: string }[]
  mapping_suggestions: { column: number; raw_header: string; target_field: string }[]
  template: {
    template_id: string | null
    version: number | null
    applied: boolean
    missing_columns: string[]
    added_columns: string[]
    renamed_columns: { from: string; to: string }[]
  }
}

const STANDARD_FIELDS: { code: string; label: string }[] = [
  { code: 'product_name', label: '货品名称 product_name' },
  { code: 'supplier_sku_code', label: '货号 supplier_sku_code' },
  { code: 'spec_code', label: '规格编码 spec_code' },
  { code: 'option_color', label: '颜色 option_color' },
  { code: 'option_size', label: '尺码 option_size' },
  { code: 'supplier_purchase_price', label: '拿货价 supplier_purchase_price' },
  { code: 'retail_price_usd', label: '建议零售价 retail_price_usd' },
  { code: 'stock_quantity', label: '库存 stock_quantity' },
]

const DECISION_LABELS: Record<string, string> = {
  rule: '规则命中',
  template: '模板复用',
  manual: '人工决定',
  ambiguous: '歧义待定',
  unrecognized: '未识别',
}

const suppliers = ref<SupplierItem[]>([])
const supplierId = ref('')
const assetId = ref('')
const mode = ref<'incremental' | 'full'>('incremental')
const preview = ref<PreviewPayload | null>(null)
const message = ref('')
const busy = ref(false)
const savedTemplate = ref<{ template_id: string; version: number } | null>(null)
// 尚未提交给预览的人工决定；键与后端一致：工作表名!原始表头。
const manual = reactive<Record<string, string | null>>({})

interface AiSuggestion {
  column: number
  raw_header: string
  target_field: string | null
  confidence: number
  low_confidence: boolean
  source: string
  confirmed: boolean
}

interface AiRejected {
  raw_header: string
  code: string
  message: string
}

// AI 建议只放在本地状态里：未经人工接受或纠正，不得写入预览结果或模板。
const aiSuggestions = ref<AiSuggestion[]>([])
const aiRejected = ref<AiRejected[]>([])
const suggestMessage = ref('')

function sheetOf(rawHeader: string): string {
  if (!preview.value) {
    return ''
  }
  for (const sheet of preview.value.sheets) {
    for (const header of sheet.headers) {
      if (header.raw_header === rawHeader) {
        return sheet.name
      }
    }
  }
  return ''
}

async function requestSuggestions(): Promise<void> {
  if (!preview.value) {
    return
  }
  busy.value = true
  suggestMessage.value = ''
  try {
    const response = await fetch('/api/v1/imports/mapping-suggestions', {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        accept: 'application/json',
        'Idempotency-Key': idemKey(),
        'X-CSRF-Token': props.csrfToken,
      },
      credentials: 'same-origin',
      cache: 'no-store',
      body: JSON.stringify({
        preview_id: preview.value.preview_id,
        sample_id: 'devflow-suggest-sample',
        template_version: 'table-header-mapping-v1',
        output_contract_version: 'mapping-suggestion-v1',
        scope_id: props.scopeId,
      }),
    })
    const payload = (await response.json()) as {
      suggestions?: AiSuggestion[]
      rejected?: AiRejected[]
      code?: string
      message?: string
    }
    if (!response.ok) {
      aiSuggestions.value = []
      aiRejected.value = []
      suggestMessage.value =
        payload.code === 'REPLAY_MISS' || payload.code === 'OUTPUT_INVALID'
          ? '没有可用的建议，已退回手动映射，导入不受影响。'
          : (payload.message ?? '获取建议失败，请手动映射。')
      return
    }
    aiSuggestions.value = payload.suggestions ?? []
    aiRejected.value = payload.rejected ?? []
    suggestMessage.value = '建议仅供参考：人工接受或纠正后才会写入模板。'
  } catch {
    aiSuggestions.value = []
    aiRejected.value = []
    suggestMessage.value = '无法连接本地服务，请手动映射。'
  } finally {
    busy.value = false
  }
}

function suggestionKey(item: AiSuggestion): string {
  return `${sheetOf(item.raw_header)}!${item.raw_header}`
}

// 建议必须逐条处理（接受、纠正或明确不采用）后才能保存模板；
// 未经人工处理的建议既不写入预览结果，也不写入模板。
const pendingSuggestions = computed(() =>
  aiSuggestions.value.filter((item) => manual[suggestionKey(item)] === undefined),
)

function acceptSuggestion(item: AiSuggestion): void {
  if (!item.target_field) {
    return
  }
  const key = suggestionKey(item)
  if (key.startsWith('!')) {
    return
  }
  manual[key] = item.target_field
}

function dismissSuggestion(item: AiSuggestion): void {
  const key = suggestionKey(item)
  if (key.startsWith('!')) {
    return
  }
  manual[key] = ''
}

function suggestionState(item: AiSuggestion): string {
  const chosen = manual[suggestionKey(item)]
  if (chosen === undefined) {
    return '待人工处理'
  }
  if (chosen === '') {
    return '人工选择：不映射'
  }
  return chosen === item.target_field ? '已接受为人工决定' : '已纠正为人工决定'
}

// 统一用「工作表名!原始表头」定位，与后端的键规则一致；
// 同一工作表内的重复表头共用一个键，由后端按列做重复映射校验并拒绝。
function entryKey(sheetName: string, header: HeaderCell): string {
  return `${sheetName}!${header.raw_header}`
}

// 已确认的人工决定来自预览结果，尚未提交的来自 manual。
const manualCount = computed(() => {
  let count = Object.keys(manual).length
  if (preview.value) {
    for (const sheet of preview.value.sheets) {
      for (const header of sheet.headers) {
        if (header.decision === 'manual') {
          count += 1
        }
      }
    }
  }
  return count
})

// 同一工作表内重复出现的原始表头：共用一个映射键。
function duplicateHeaders(sheet: SheetPayload): string[] {
  const counts = new Map<string, number>()
  for (const header of sheet.headers) {
    counts.set(header.raw_header, (counts.get(header.raw_header) ?? 0) + 1)
  }
  const names: string[] = []
  counts.forEach((total, name) => {
    if (total > 1) {
      names.push(name)
    }
  })
  return names
}

function idemKey(): string {
  const source = globalThis.crypto
  if (source && typeof source.randomUUID === 'function') {
    return source.randomUUID()
  }
  return `idem-${Date.now()}-${Math.random().toString(16).slice(2)}`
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

function mappingBody(): Record<string, string | null> {
  const body: Record<string, string | null> = {}
  for (const [key, value] of Object.entries(manual)) {
    body[key] = value === '' ? null : value
  }
  return body
}

async function runPreview(): Promise<void> {
  if (!supplierId.value || !assetId.value) {
    message.value = '请先选择供应商并填写已上传的本地资料标识。'
    return
  }
  busy.value = true
  message.value = ''
  savedTemplate.value = null
  try {
    const response = await fetch('/api/v1/imports/preview', {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        accept: 'application/json',
        'Idempotency-Key': idemKey(),
        'X-CSRF-Token': props.csrfToken,
      },
      credentials: 'same-origin',
      cache: 'no-store',
      body: JSON.stringify({
        supplier_id: supplierId.value,
        asset_ids: [assetId.value],
        mapping: mappingBody(),
        mode: mode.value,
        scope_id: props.scopeId,
      }),
    })
    const payload = (await response.json()) as PreviewPayload & { message?: string }
    if (!response.ok) {
      message.value = payload.message ?? '预览失败，请检查映射后重试。'
      return
    }
    preview.value = payload
    for (const key of Object.keys(manual)) {
      delete manual[key]
    }
    aiSuggestions.value = []
    aiRejected.value = []
    suggestMessage.value = ''
    message.value = '预览完成：映射阶段不会创建任何商品。'
  } catch {
    message.value = '无法连接本地服务，请确认服务已启动后重试。'
  } finally {
    busy.value = false
  }
}

async function saveTemplate(): Promise<void> {
  if (!preview.value) {
    return
  }
  if (pendingSuggestions.value.length > 0) {
    message.value = '还有 AI 建议待人工处理：接受、纠正或明确不采用后才能保存模板。'
    return
  }
  const mapping: Record<string, string | null> = {}
  for (const sheet of preview.value.sheets) {
    for (const header of sheet.headers) {
      const key = entryKey(sheet.name, header)
      const chosen = manual[key]
      mapping[key] = chosen === undefined ? header.target_field : chosen === '' ? null : chosen
    }
  }
  busy.value = true
  message.value = ''
  try {
    const response = await fetch(
      `/api/v1/suppliers/${encodeURIComponent(preview.value.supplier_id)}/mapping-templates`,
      {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          accept: 'application/json',
          'Idempotency-Key': idemKey(),
          'X-CSRF-Token': props.csrfToken,
        },
        credentials: 'same-origin',
        cache: 'no-store',
        body: JSON.stringify({ preview_id: preview.value.preview_id, mapping }),
      },
    )
    const payload = (await response.json()) as { template_id?: string; version?: number; message?: string }
    if (!response.ok) {
      message.value = payload.message ?? '保存模板失败，关键列必须已映射。'
      return
    }
    savedTemplate.value = { template_id: payload.template_id ?? '', version: payload.version ?? 0 }
    message.value = '模板已保存为本地校验结果，可再次预览复用。'
  } catch {
    message.value = '无法连接本地服务，请确认服务已启动后重试。'
  } finally {
    busy.value = false
  }
}

function decisionLabel(decision: string): string {
  return DECISION_LABELS[decision] ?? decision
}

function cellText(value: string | number | null): string {
  if (value === null) {
    return '（空）'
  }
  return String(value)
}

void loadSuppliers()
</script>

<template>
  <section class="card" data-testid="import-mapping-panel">
    <span class="label">导入映射</span>
    <h2>报价表字段映射</h2>
    <p class="meta">映射阶段只做本地校验，不创建任何正式商品。</p>

    <div class="form-row">
      <label>
        供应商
        <select v-model="supplierId" data-testid="mapping-supplier">
          <option value="">请选择供应商</option>
          <option v-for="item in suppliers" :key="item.supplier_id" :value="item.supplier_id">
            {{ item.name }}（{{ item.status }}）
          </option>
        </select>
      </label>
      <label>
        本地资料标识（asset_id）
        <input v-model="assetId" type="text" data-testid="mapping-asset" placeholder="ast-..." />
      </label>
      <label>
        模式
        <select v-model="mode" data-testid="mapping-mode">
          <option value="incremental">incremental</option>
          <option value="full">full</option>
        </select>
      </label>
      <button type="button" data-testid="mapping-preview" :disabled="busy" @click="runPreview">
        预览报价表
      </button>
    </div>

    <p v-if="message" class="message" data-testid="mapping-message">{{ message }}</p>

    <div v-if="preview">
      <p class="meta" data-testid="mapping-fingerprint">表头指纹：{{ preview.header_fingerprint }}</p>

      <div data-testid="mapping-template">
        <p v-if="preview.template.applied">
          已复用模板 {{ preview.template.template_id }}（版本 {{ preview.template.version }}）
        </p>
        <p v-else>没有可复用模板，需要重新确认。</p>
        <p v-if="preview.template.missing_columns.length">
          缺列：{{ preview.template.missing_columns.join('、') }}
        </p>
        <p v-if="preview.template.added_columns.length">
          新增列：{{ preview.template.added_columns.join('、') }}
        </p>
        <p v-if="preview.template.renamed_columns.length">
          改名列：
          <span v-for="(item, index) in preview.template.renamed_columns" :key="index">
            {{ item.from }} → {{ item.to }}；
          </span>
        </p>
      </div>

      <ul v-if="preview.pending_items.length" class="plain-list" data-testid="mapping-pending">
        <li v-for="(item, index) in preview.pending_items" :key="index">
          [{{ item.code }}]{{ item.column ? ' 第 ' + item.column + ' 列：' : ' ' }}{{ item.message }}
        </li>
      </ul>

      <div data-testid="mapping-rule-block">
        <p class="meta">规则命中（未确认）</p>
        <ul v-if="preview.mapping_suggestions.length" class="plain-list" data-testid="mapping-suggestions">
          <li v-for="(item, index) in preview.mapping_suggestions" :key="index">
            第 {{ item.column }} 列「{{ item.raw_header }}」→ {{ item.target_field }}（规则命中，未确认）
          </li>
        </ul>
        <p v-else class="meta">本次没有规则命中的列。</p>
      </div>

      <div class="ai-block" data-testid="mapping-ai">
        <p class="meta">AI 建议（未确认，需人工接受或纠正）</p>
        <button
          type="button"
          :disabled="busy"
          data-testid="mapping-ai-request"
          @click="requestSuggestions"
        >
          获取未识别表头的 AI 建议
        </button>
        <p v-if="suggestMessage" data-testid="mapping-ai-message">{{ suggestMessage }}</p>
        <ul v-if="aiSuggestions.length" class="plain-list" data-testid="mapping-ai-suggestions">
          <li v-for="(item, index) in aiSuggestions" :key="index">
            第 {{ item.column }} 列「{{ item.raw_header }}」→ {{ item.target_field }}（来源：AI 建议，置信度
            {{ item.confidence }}，{{ item.low_confidence ? '置信不足，需人工确认' : '置信充足' }}，未确认；
            {{ suggestionState(item) }}）
            <button
              type="button"
              :data-testid="'mapping-ai-accept-' + item.column"
              @click="acceptSuggestion(item)"
            >
              接受为人工决定
            </button>
            <button
              type="button"
              :data-testid="'mapping-ai-dismiss-' + item.column"
              @click="dismissSuggestion(item)"
            >
              不采用
            </button>
          </li>
        </ul>
        <p v-if="pendingSuggestions.length" data-testid="mapping-ai-pending">
          还有 {{ pendingSuggestions.length }} 条 AI 建议待人工处理：接受、纠正或明确不采用后才能保存模板。
        </p>
        <ul v-if="aiRejected.length" class="plain-list" data-testid="mapping-ai-rejected">
          <li v-for="(item, index) in aiRejected" :key="index">
            「{{ item.raw_header }}」已拒绝：[{{ item.code }}] {{ item.message }}
          </li>
        </ul>
      </div>

      <div v-for="sheet in preview.sheets" :key="sheet.name" class="sheet-block">
        <h3>工作表：{{ sheet.name }}（表头行 {{ sheet.header_row }}）</h3>
        <p
          v-if="duplicateHeaders(sheet).length"
          class="message"
          data-testid="mapping-duplicate-headers"
        >
          同一工作表内重复的原始表头：{{ duplicateHeaders(sheet).join('、') }}；这些列共用一个映射键，
          映射到同一标准字段会被拒绝。
        </p>
        <table class="plain-table" data-testid="mapping-headers">
          <thead>
            <tr>
              <th>列号</th>
              <th>原始表头</th>
              <th>匹配方式</th>
              <th>确认状态</th>
              <th>标准字段（人工决定）</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="header in sheet.headers" :key="header.column">
              <td>{{ header.column }}</td>
              <td>{{ header.raw_header }}</td>
              <td :data-testid="'decision-' + header.column">{{ decisionLabel(header.decision) }}</td>
              <td>{{ header.confirmed ? '已确认' : '未确认' }}</td>
              <td>
                <select
                  :data-testid="'field-select-' + header.column"
                  :value="manual[entryKey(sheet.name, header)] ?? header.target_field ?? ''"
                  @change="
                    manual[entryKey(sheet.name, header)] = ($event.target as HTMLSelectElement).value
                  "
                >
                  <option value="">（不映射）</option>
                  <option v-for="field in STANDARD_FIELDS" :key="field.code" :value="field.code">
                    {{ field.label }}
                  </option>
                </select>
              </td>
            </tr>
          </tbody>
        </table>

        <h4>样例行</h4>
        <table class="plain-table" data-testid="mapping-samples">
          <thead>
            <tr>
              <th v-for="header in sheet.headers" :key="header.column">{{ header.raw_header }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in sheet.sample_rows" :key="row.row">
              <td v-for="cell in row.cells" :key="cell.coordinate">
                {{ cellText(cell.raw_value) }}
                <span class="meta">{{ cell.coordinate }}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <button
        type="button"
        data-testid="mapping-save"
        :disabled="busy || pendingSuggestions.length > 0"
        @click="saveTemplate"
      >
        保存为供应商模板
      </button>
      <p v-if="savedTemplate" class="message" data-testid="mapping-saved">
        模板 {{ savedTemplate.template_id }} 版本 {{ savedTemplate.version }}
      </p>
      <p class="meta">人工决定数：{{ manualCount }}</p>
    </div>
  </section>
</template>

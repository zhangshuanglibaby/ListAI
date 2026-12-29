<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  fetchAttributeDraft,
  fetchAttributeTemplate,
  putAttributeDraft,
  type AttributeDraft,
  type AttributeDraftValue,
  type AttributeFieldError,
  type AttributeTemplate,
  type AttributeTemplateField,
} from './api'

const props = defineProps<{
  productId: string
  scopeId: string
  csrfToken: string
}>()

const DEFINITION_LABELS: Record<string, string> = {
  FABRIC_TYPE: '织物类型（款式面料）',
  FIBER_CONTENT: '纤维成分（面料组成）',
  NET: '净重（不含包装）',
  PACKAGED: '包装重量（含包装）',
  CAPACITY: '容量',
}

const template = ref<AttributeTemplate | null>(null)
const draft = ref<AttributeDraft | null>(null)
const valuesByCode = ref<Record<string, string>>({})
const unitsByCode = ref<Record<string, string>>({})
const loading = ref(false)
const busy = ref(false)
const error = ref('')
const message = ref('')
const fieldErrors = ref<AttributeFieldError[]>([])
let loadSeq = 0

const fixedFields = computed(() =>
  (template.value?.fields ?? []).filter((field) => field.applicable_level === 'product'),
)
const dynamicFields = computed(() =>
  (template.value?.fields ?? []).filter((field) => field.applicable_level === 'sku'),
)
const missingCodes = computed(() => new Set(draft.value?.missing_required ?? []))
const errorByField = computed(() => {
  const map: Record<string, string> = {}
  for (const item of fieldErrors.value) {
    if (item.field) {
      map[item.field] = `${item.code}：${item.message}`
    }
  }
  return map
})
const savedByCode = computed(() => {
  const map: Record<string, AttributeDraftValue> = {}
  for (const item of draft.value?.values ?? []) {
    map[item.attribute_code] = item
  }
  return map
})

function definitionLabel(code: string): string {
  return DEFINITION_LABELS[code] ?? code
}

function savedValueLabel(code: string): string {
  const item = savedByCode.value[code]
  if (!item || item.value === null || item.value === undefined || item.value === '') {
    return '未填写'
  }
  const unit = typeof item.unit === 'string' && item.unit.trim() ? ` ${item.unit.trim()}` : ''
  return `${String(item.value)}${unit}`
}

// 单位必须人工选择；绝不预设 allowed_units[0]，避免猜测并改写历史输入。
function resetInputs() {
  const nextValues: Record<string, string> = {}
  const nextUnits: Record<string, string> = {}
  for (const field of template.value?.fields ?? []) {
    nextValues[field.attribute_code] = ''
    nextUnits[field.attribute_code] = ''
  }
  valuesByCode.value = nextValues
  unitsByCode.value = nextUnits
}

function applyDraftValues(items: AttributeDraftValue[]) {
  resetInputs()
  for (const item of items) {
    const code = typeof item.attribute_code === 'string' ? item.attribute_code : ''
    if (!code) continue
    if (item.value !== null && item.value !== undefined) {
      valuesByCode.value = { ...valuesByCode.value, [code]: String(item.value) }
    }
    // 仅当草稿确实保存了字符串单位时才回显；缺单位保持空白，不猜测、不改写历史值。
    if (typeof item.unit === 'string' && item.unit.trim()) {
      unitsByCode.value = { ...unitsByCode.value, [code]: item.unit.trim() }
    }
  }
}

async function load() {
  if (!props.productId) return
  const seq = ++loadSeq
  loading.value = true
  error.value = ''
  fieldErrors.value = []
  const templateResult = await fetchAttributeTemplate()
  if (seq !== loadSeq) return
  if (!templateResult.ok) {
    loading.value = false
    template.value = null
    draft.value = null
    error.value = templateResult.message
    return
  }
  template.value = templateResult.data
  const draftResult = await fetchAttributeDraft({
    productId: props.productId,
    scopeId: props.scopeId || null,
  })
  if (seq !== loadSeq) return
  loading.value = false
  if (!draftResult.ok) {
    draft.value = null
    if (draftResult.status !== 404) {
      error.value = draftResult.message
    }
    resetInputs()
    return
  }
  draft.value = draftResult.data
  applyDraftValues(Array.isArray(draftResult.data.values) ? draftResult.data.values : [])
}

function unitOptions(field: AttributeTemplateField): string[] {
  return Array.isArray(field.allowed_units) ? field.allowed_units : []
}

function enumOptions(field: AttributeTemplateField): string[] {
  return Array.isArray(field.enum_values) ? field.enum_values : []
}

async function submitDraft() {
  if (busy.value || !template.value) return
  const values: AttributeDraftValue[] = []
  for (const field of template.value.fields) {
    const raw = (valuesByCode.value[field.attribute_code] ?? '').trim()
    if (!raw) continue
    const item: AttributeDraftValue = {
      attribute_code: field.attribute_code,
      value: null,
    }
    if (field.value_type === 'enum') {
      item.value = raw
    } else {
      const parsed = Number(raw)
      item.value = Number.isFinite(parsed) ? parsed : raw
      const unit = (unitsByCode.value[field.attribute_code] ?? '').trim()
      // 未选单位时省略 unit，不猜测默认单位；由服务端将该字段标为不完整。
      if (unit) item.unit = unit
    }
    values.push(item)
  }
  const body: {
    template_version: string
    expected_revision?: number
    values: AttributeDraftValue[]
  } = {
    template_version: template.value.template_version,
    values,
  }
  if (draft.value) {
    body.expected_revision = draft.value.revision
  }
  busy.value = true
  error.value = ''
  message.value = ''
  fieldErrors.value = []
  const result = await putAttributeDraft({
    productId: props.productId,
    scopeId: props.scopeId || null,
    body,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!result.ok) {
    error.value = result.message
    fieldErrors.value = result.field_errors
    return
  }
  draft.value = result.data
  applyDraftValues(result.data.values)
  message.value =
    result.data.status === 'COMPLETE'
      ? '草稿已保存（完整）；草稿不是已确认事实。'
      : `草稿已保存但不完整，缺失字段：${result.data.missing_required.join('、')}。`
}

watch(
  () => `${props.productId}|${props.scopeId}`,
  () => {
    message.value = ''
    void load()
  },
  { immediate: true },
)
</script>

<template>
  <section class="attribute-draft" data-testid="attribute-draft-panel">
    <h4>背包属性草稿</h4>
    <p class="meta">
      草稿仅用于填写与核对，不是已确认事实；不会改变商品档案状态或生成刊登内容。
    </p>
    <p v-if="template" class="meta">
      模板：<span data-testid="attribute-template-id">{{ template.template_id }}</span>；
      版本：<span data-testid="attribute-template-version">{{ template.template_version }}</span>
    </p>
    <p v-if="loading" class="meta">正在读取模板与草稿…</p>
    <p v-if="error" class="error" data-testid="attribute-draft-error">{{ error }}</p>
    <p v-if="message" class="meta" data-testid="attribute-draft-message">{{ message }}</p>

    <div v-if="draft" class="attribute-draft-state" data-testid="attribute-draft-state">
      <p>
        草稿状态：<strong data-testid="attribute-draft-status">{{ draft.status }}</strong>；
        模板版本：<span data-testid="attribute-draft-template-version">{{ draft.template_version }}</span>；
        修订：<span data-testid="attribute-draft-revision">{{ draft.revision }}</span>
      </p>
      <p v-if="draft.status === 'INCOMPLETE'" class="warning" data-testid="attribute-incomplete">
        内容不完整，缺失或未确定口径的字段：
        <span
          v-for="code in draft.missing_required"
          :key="code"
          :data-testid="`attribute-missing-${code}`"
        >{{ code }} </span>
      </p>
      <p class="meta" data-testid="attribute-draft-values">
        已保存草稿原值：
        <span v-for="field in template?.fields ?? []" :key="field.attribute_code">
          {{ field.attribute_code }}={{ savedValueLabel(field.attribute_code) }}；
        </span>
      </p>
    </div>

    <template v-if="template">
      <div data-testid="attribute-fixed-fields">
        <h5>固定字段（适用款式 / product）</h5>
        <div
          v-for="field in fixedFields"
          :key="field.attribute_code"
          class="attribute-field"
          :data-testid="`attribute-field-${field.attribute_code}`"
        >
          <label>
            <span>{{ field.attribute_code }}</span>
            <span v-if="field.required" class="required">必填</span>
            <span>口径：{{ definitionLabel(field.definition) }}</span>
            <span>层级：{{ field.applicable_level }}</span>
            <span>允许单位：{{ unitOptions(field).join('、') || '无' }}</span>
            <span>枚举：{{ enumOptions(field).join(' / ') || '无' }}</span>
          </label>
          <select v-model="valuesByCode[field.attribute_code]">
            <option value="">未填写</option>
            <option v-for="option in enumOptions(field)" :key="option" :value="option">
              {{ option }}
            </option>
          </select>
          <p
            v-if="missingCodes.has(field.attribute_code)"
            class="warning"
            :data-testid="`attribute-missing-input-${field.attribute_code}`"
          >
            缺失：请填写该必填材料，不填零或猜测。
          </p>
          <p
            v-if="errorByField[field.attribute_code]"
            class="error"
            :data-testid="`attribute-field-error-${field.attribute_code}`"
          >
            {{ errorByField[field.attribute_code] }}
          </p>
        </div>
      </div>

      <div data-testid="attribute-dynamic-fields">
        <h5>动态属性（适用规格 / sku）</h5>
        <div
          v-for="field in dynamicFields"
          :key="field.attribute_code"
          class="attribute-field"
          :data-testid="`attribute-field-${field.attribute_code}`"
        >
          <label>
            <span>{{ field.attribute_code }}</span>
            <span v-if="field.required" class="required">必填</span>
            <span v-else>选填</span>
            <span>口径：{{ definitionLabel(field.definition) }}</span>
            <span>层级：{{ field.applicable_level }}</span>
            <span>允许单位：{{ unitOptions(field).join('、') || '无' }}</span>
          </label>
          <div class="attribute-inputs">
            <input
              v-model="valuesByCode[field.attribute_code]"
              type="number"
              step="any"
              placeholder="未填写"
            />
            <select v-model="unitsByCode[field.attribute_code]">
              <option value="">请选择单位</option>
              <option v-for="unit in unitOptions(field)" :key="unit" :value="unit">
                {{ unit }}
              </option>
            </select>
          </div>
          <p
            v-if="missingCodes.has(field.attribute_code)"
            class="warning"
            :data-testid="`attribute-missing-input-${field.attribute_code}`"
          >
            缺失：需填写数值与单位，不补零或猜测单位。
          </p>
          <p
            v-if="errorByField[field.attribute_code]"
            class="error"
            :data-testid="`attribute-field-error-${field.attribute_code}`"
          >
            {{ errorByField[field.attribute_code] }}
          </p>
        </div>
      </div>

      <button type="button" :disabled="busy" data-testid="attribute-save-draft" @click="submitDraft">
        {{ busy ? '保存中…' : '保存属性草稿' }}
      </button>
    </template>
  </section>
</template>

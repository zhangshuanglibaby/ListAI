<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  diffImport,
  reimport,
  type AttributeObservationInput,
  type ReimportDiffResult,
  type ReimportResult,
  type ReimportStyle,
  type ReimportUpdateScope,
} from './api'

const props = defineProps<{ scopeId: string; csrfToken: string }>()

const CLASS_LABELS: Record<string, string> = {
  full: '全量',
  incremental: '增量',
  new: '新增（走确认导入）',
}

const ACTION_LABELS: Record<string, string> = {
  same: '无变化',
  supply_change: '供货变更',
  unmatched_new: '既有档案之外',
  identity_conflict: '身份冲突',
}

const previewId = ref('')
const expectedRevision = ref(1)
const productNosText = ref('')
const updateScope = ref<ReimportUpdateScope>('none')
const observations = ref<AttributeObservationInput[]>([])
const diff = ref<ReimportDiffResult | null>(null)
const result = ref<ReimportResult | null>(null)
const busy = ref(false)
const message = ref('')

const plan = computed(() => diff.value?.diff ?? null)
const styles = computed<ReimportStyle[]>(() => plan.value?.styles ?? [])

const selectedProductNos = computed<string[]>(() =>
  productNosText.value
    .split(/[\s,，]+/)
    .map((item) => item.trim())
    .filter((item) => item.length > 0),
)

const stagedStyles = computed<ReimportStyle[]>(() =>
  styles.value.filter((style) => !style.identity_verified),
)

function classLabel(value: string): string {
  return CLASS_LABELS[value] ?? value
}

function actionLabel(value: string): string {
  return ACTION_LABELS[value] ?? value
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

function changeLabel(change: { field: string; old: unknown; new: unknown }): string {
  const field = change.field === 'supplier_purchase_price' ? '采购价' : '库存'
  return `${field} ${String(change.old ?? '缺失')} → ${String(change.new ?? '缺失')}`
}

function addObservation(): void {
  observations.value = [
    ...observations.value,
    {
      supplier_product_no: '',
      spec_code: null,
      options: [],
      attribute_code: 'net_weight',
      value: '',
      unit: 'g',
      asset_id: null,
      locator: null,
    },
  ]
}

function removeObservation(index: number): void {
  observations.value = observations.value.filter((_, position) => position !== index)
}

async function runDiff(): Promise<void> {
  if (!previewId.value.trim()) {
    message.value = '请先填写预检标识（preview_id）。'
    return
  }
  busy.value = true
  message.value = ''
  result.value = null
  try {
    const outcome = await diffImport({
      previewId: previewId.value.trim(),
      expectedRevision: expectedRevision.value,
      productNos: selectedProductNos.value,
      attributeObservations: observations.value,
      scopeId: props.scopeId,
      csrfToken: props.csrfToken,
    })
    if (!outcome.ok) {
      message.value = outcome.message
      return
    }
    diff.value = outcome.data
    message.value = '差异核对完成：只读，不创建或修改任何记录。'
  } finally {
    busy.value = false
  }
}

async function runReimport(): Promise<void> {
  if (!diff.value) {
    return
  }
  if (selectedProductNos.value.length === 0) {
    message.value = '再次导入必须至少明确选择一个款式。'
    return
  }
  busy.value = true
  message.value = ''
  try {
    const outcome = await reimport({
      previewId: diff.value.preview_id,
      expectedRevision: diff.value.revision,
      productNos: selectedProductNos.value,
      updateScope: updateScope.value,
      attributeObservations: observations.value,
      scopeId: props.scopeId,
      csrfToken: props.csrfToken,
    })
    if (!outcome.ok) {
      message.value = outcome.message
      return
    }
    result.value = outcome.data
    message.value = outcome.data.file_duplicate
      ? '相同资料已再次导入过：展示原结果，不重复建档、不排任务。'
      : '再次导入已应用：不新建商品、不新建 SKU、不排任务。'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section class="card" data-testid="reimport-diff-panel">
    <span class="label">再次导入</span>
    <h2>重复识别与增量更新</h2>
    <p class="meta">
      差异核对只读。再次导入只做更新：不新建商品、不新建 SKU、不排任务；缺少旧 SKU
      只提示，身份冲突留在暂存区，不自动合并或删除。
    </p>

    <div class="form-row">
      <label>
        预检标识（preview_id）
        <input v-model="previewId" type="text" data-testid="reimport-preview-id" placeholder="prv-..." />
      </label>
      <label>
        预检修订
        <input
          v-model.number="expectedRevision"
          type="number"
          min="1"
          data-testid="reimport-revision"
        />
      </label>
      <label>
        货号（可多个，逗号或空格分隔；留空核对全部）
        <input v-model="productNosText" type="text" data-testid="reimport-product-nos" placeholder="BG-2026-001" />
      </label>
      <button type="button" :disabled="busy" data-testid="reimport-diff" @click="runDiff">
        核对差异
      </button>
    </div>

    <div class="form-row">
      <label>
        更新范围
        <select v-model="updateScope" data-testid="reimport-update-scope">
          <option value="none">none（只核对）</option>
          <option value="supply">supply（仅供货修订）</option>
          <option value="attributes">attributes（仅属性证据）</option>
          <option value="all">all（供货修订 + 属性证据）</option>
        </select>
      </label>
      <button type="button" :disabled="busy" data-testid="reimport-add-observation" @click="addObservation">
        添加属性观测
      </button>
    </div>

    <ul v-if="observations.length" class="plain-list" data-testid="reimport-observations">
      <li v-for="(item, index) in observations" :key="index">
        <label>
          货号
          <input v-model="item.supplier_product_no" type="text" :data-testid="`reimport-obs-no-${index}`" />
        </label>
        <label>
          规格编码（可空）
          <input v-model="item.spec_code" type="text" :data-testid="`reimport-obs-code-${index}`" />
        </label>
        <label>
          属性代码
          <input v-model="item.attribute_code" type="text" :data-testid="`reimport-obs-attr-${index}`" />
        </label>
        <label>
          取值
          <input v-model="item.value" type="text" :data-testid="`reimport-obs-value-${index}`" />
        </label>
        <label>
          单位
          <input v-model="item.unit" type="text" :data-testid="`reimport-obs-unit-${index}`" />
        </label>
        <label>
          证据定位
          <input v-model="item.locator" type="text" :data-testid="`reimport-obs-locator-${index}`" />
        </label>
        <button type="button" :data-testid="`reimport-obs-remove-${index}`" @click="removeObservation(index)">
          移除
        </button>
      </li>
    </ul>

    <p v-if="message" class="message" data-testid="reimport-message">{{ message }}</p>

    <div v-if="plan" data-testid="reimport-plan">
      <p class="meta" data-testid="reimport-counts">
        整体：{{ classLabel(plan.classification) }}；款式 {{ plan.counts.styles }}（全量
        {{ plan.counts.full }}、增量 {{ plan.counts.incremental }}、新增
        {{ plan.counts.new }}）；规格 {{ plan.counts.specs }}；供货变更
        {{ plan.counts.supply_changes }}；缺旧 SKU {{ plan.counts.missing_old_sku }}；暂存
        {{ plan.counts.staged }}；属性冲突 {{ plan.counts.attribute_conflicts }}。
      </p>
      <p class="meta" data-testid="reimport-digest">资料内容摘要：{{ diff?.materials_digest }}</p>

      <ul class="plain-list" data-testid="reimport-styles">
        <li
          v-for="style in styles"
          :key="style.supplier_product_no"
          :data-testid="`reimport-style-${style.supplier_product_no}`"
        >
          货号：<span data-testid="reimport-product-no">{{ style.supplier_product_no }}</span>
          ；名称：{{ style.product_name }}；范围：<span data-testid="reimport-class">{{
            classLabel(style.classification)
          }}</span>
          ；规格数：{{ style.spec_count }}；覆盖既有 {{ style.coverage.matched }}/{{
            style.coverage.existing_specs
          }}

          <p v-if="!style.identity_verified" class="warning" data-testid="reimport-staged">
            SKU_IDENTITY 阻断：身份未核实，留在暂存区，不自动合并或删除。
            <span v-for="(item, index) in style.staging" :key="index">
              [{{ item.reason }}] 第 {{ item.row }} 行：{{ item.message }}；
            </span>
          </p>

          <ul class="plain-list" :data-testid="`reimport-specs-${style.supplier_product_no}`">
            <li v-for="spec in style.specs" :key="`${spec.sheet}-${spec.row}`">
              第 {{ spec.row }} 行；规格编码：{{ spec.spec_code ?? '（缺外码，需人工核实）' }}；选项：{{
                optionsLabel(spec.options)
              }}；{{ priceLabel(spec.price) }}；库存：{{ spec.stock ?? '未知' }}；动作：<span
                data-testid="reimport-action"
                >{{ actionLabel(spec.action) }}</span
              >
              <span v-if="spec.changes.length" data-testid="reimport-changes">
                ；变更：
                <span v-for="(change, index) in spec.changes" :key="index">
                  {{ changeLabel(change) }}；
                </span>
              </span>
            </li>
          </ul>

          <ul
            v-if="style.missing_existing_specs.length"
            class="plain-list"
            :data-testid="`reimport-missing-${style.supplier_product_no}`"
          >
            <li v-for="item in style.missing_existing_specs" :key="item.supplier_sku_id">
              缺少旧 SKU（只提示，不删除）：{{ item.external_code ?? '（缺外码）' }}；选项：{{
                optionsLabel(item.options)
              }}
            </li>
          </ul>

          <ul
            v-if="style.attribute_conflicts.length"
            class="plain-list"
            :data-testid="`reimport-conflicts-${style.supplier_product_no}`"
          >
            <li v-for="(conflict, index) in style.attribute_conflicts" :key="index">
              属性冲突：{{ conflict.attribute_code }}；新证据
              {{ conflict.incoming.value }} {{ conflict.incoming.unit }}；已有
              {{ conflict.existing?.value ?? '（无）' }} {{ conflict.existing?.unit ?? '' }}；受影响属性：{{
                conflict.affected_attributes.join('、')
              }}；{{ conflict.requires_review ? '等待复核，不自动覆盖' : conflict.message }}
            </li>
          </ul>

          <p class="meta" data-testid="reimport-regeneration">
            再生成：{{ style.regeneration.triggered ? '已触发' : '未触发' }}（{{
              style.regeneration.reason
            }}）
          </p>
        </li>
      </ul>

      <button
        type="button"
        :disabled="busy || selectedProductNos.length === 0 || stagedStyles.length > 0"
        data-testid="reimport-submit"
        @click="runReimport"
      >
        按所选范围应用（{{ selectedProductNos.length }}）
      </button>
    </div>

    <div v-if="result" data-testid="reimport-result">
      <p class="meta" data-testid="reimport-result-summary">
        批次：{{ result.batch_id ?? '（无：本次没有写入）' }}；范围：{{ result.update_scope }}；文件重复：{{
          result.file_duplicate ? '是' : '否'
        }}；供货修订 {{ result.counts.offer_revisions }}、属性证据
        {{ result.counts.observations }}、待复核 {{ result.counts.pending_review }}、提示
        {{ result.counts.hints }}、既有档案之外 {{ result.counts.unmatched }}、失败
        {{ result.counts.failed }}、任务 {{ result.counts.tasks }}。
      </p>

      <ul v-if="result.applied.offer_revisions.length" class="plain-list" data-testid="reimport-applied-revisions">
        <li v-for="item in result.applied.offer_revisions" :key="item.offer_revision_id">
          货号 {{ item.supplier_product_no }}；修订 {{ item.revision }}；
          <span v-for="(change, index) in item.changes" :key="index">
            {{ changeLabel(change) }}；
          </span>
        </li>
      </ul>

      <ul v-if="result.applied.observations.length" class="plain-list" data-testid="reimport-applied-observations">
        <li v-for="item in result.applied.observations" :key="item.observation_id">
          属性 {{ item.attribute_code }} = {{ item.value }} {{ item.unit }}；状态：{{ item.status }}
        </li>
      </ul>

      <ul v-if="result.pending_review.length" class="plain-list" data-testid="reimport-pending">
        <li v-for="(item, index) in result.pending_review" :key="index">
          等待复核：{{ item.attribute_code }}；新证据 {{ item.incoming.value }}
          {{ item.incoming.unit }}；已有 {{ item.existing?.value ?? '（无）' }}；两份证据都保留，不自动覆盖。
        </li>
      </ul>

      <ul v-if="result.hints.length" class="plain-list" data-testid="reimport-hints">
        <li v-for="(item, index) in result.hints" :key="index">
          提示：{{ item.message }}（{{ item.external_code ?? '（缺外码）' }}）
        </li>
      </ul>

      <ul v-if="result.unmatched.length" class="plain-list" data-testid="reimport-unmatched">
        <li v-for="(item, index) in result.unmatched" :key="index">
          既有档案之外：第 {{ item.row }} 行 {{ item.spec_code ?? '（缺外码）' }} —— {{ item.message }}
        </li>
      </ul>

      <ul v-if="result.failed.length" class="plain-list" data-testid="reimport-failed">
        <li v-for="(item, index) in result.failed" :key="index">
          失败：货号 {{ item.supplier_product_no }}；[{{ item.reason }}] {{ item.message }}
        </li>
      </ul>

      <p class="meta" data-testid="reimport-result-note">{{ result.note }}</p>
    </div>
  </section>
</template>

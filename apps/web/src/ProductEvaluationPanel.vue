<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  fetchProductEvaluationCases,
  runProductEvaluation,
  type ProductEvaluationCaseSpec,
  type ProductEvaluationReport,
  type ProductEvaluationResult,
  type ProductEvaluationVariantSpec,
} from './api'

const props = defineProps<{
  scopeId: string
  csrfToken: string
}>()

const cases = ref<ProductEvaluationCaseSpec[]>([])
const variants = ref<ProductEvaluationVariantSpec[]>([])
const report = ref<ProductEvaluationReport | null>(null)
const busy = ref(false)
const error = ref('')

const metrics = computed(() => report.value?.metrics ?? {})
const results = computed<ProductEvaluationResult[]>(() => report.value?.results ?? [])
const untested = computed(() => report.value?.untested ?? [])
const selfCheck = computed(() => report.value?.self_check ?? null)

const metricScopes = ['official', 'initial_validation', 'development'] as const
type MetricScope = (typeof metricScopes)[number]

function scopeLabel(scope: MetricScope): string {
  if (scope === 'official') return '正式成绩'
  if (scope === 'initial_validation') return '初验'
  return '开发'
}

function rateLabel(rate: number | null | undefined): string {
  if (rate === null || rate === undefined) return '不适用（分母为零）'
  return `${(rate * 100).toFixed(1)}%`
}

function ratioLabel(ratio: { numerator: number; denominator: number; rate: number | null } | undefined): string {
  if (!ratio) return '—'
  return `${ratio.numerator}/${ratio.denominator}（${rateLabel(ratio.rate)}）`
}

const runPassedLabel = computed(() => {
  if (!report.value) return '—'
  return report.value.run_passed ? '评测台自检通过' : '评测台自检未通过'
})

async function loadCatalogue() {
  const outcome = await fetchProductEvaluationCases()
  cases.value = outcome.data.cases ?? []
  variants.value = outcome.data.variants ?? []
}

async function run() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  const outcome = await runProductEvaluation({ csrfToken: props.csrfToken })
  busy.value = false
  report.value = outcome.data
  if (!outcome.ok) {
    error.value = '评测请求被拒绝。'
  }
}

onMounted(() => {
  void loadCatalogue()
})
</script>

<template>
  <section class="product-evaluation" data-testid="product-evaluation-panel">
    <h4>商品评测集与 Prompt 对照</h4>
    <p class="meta">
      在隔离环境里回放 {{ cases.length || 20 }} 个自建商品样本，比较基础模板、候选模板、一次性图文与
      分开融合四种方案。评测台不导入任何业务模块、不建数据库引擎、不写任何文件、不调用任何模型；
      独立标注不进入提示，也不进入回放生成。
    </p>

    <div class="evaluation-actions">
      <button type="button" :disabled="busy" data-testid="product-evaluation-run" @click="run">
        回放全部样本与方案
      </button>
    </div>

    <p v-if="error" class="error" role="alert" data-testid="product-evaluation-error">{{ error }}</p>

    <div v-if="report" class="evaluation-result" data-testid="product-evaluation-result">
      <p class="meta" data-testid="product-evaluation-run-passed">
        {{ runPassedLabel }} · 运行 {{ report.run_id }} · 模式 {{ report.mode }} ·
        数据集 {{ report.dataset.version }}（{{ report.dataset.case_count }} 样本 /
        {{ report.dataset.style_group_count }} 个同款组）
      </p>

      <table data-testid="product-evaluation-metrics">
        <thead>
          <tr>
            <th>方案</th>
            <th>适用环节</th>
            <th>多变量</th>
            <th>集合</th>
            <th>精确率（分母=输出数）</th>
            <th>召回率（分母=应提取数）</th>
            <th>F1</th>
            <th>SKU 关联</th>
            <th>证据定位</th>
            <th>冲突精确率</th>
            <th>冲突召回率</th>
            <th>范围错误</th>
            <th>禁止行为</th>
          </tr>
        </thead>
        <tbody>
          <template v-for="variantId in Object.keys(metrics)" :key="variantId">
            <tr v-for="scope in metricScopes" :key="`${variantId}-${scope}`">
              <td>{{ metrics[variantId].variant_label }}</td>
              <td class="meta">{{ metrics[variantId].applicable_stage }}</td>
              <td>{{ metrics[variantId].multi_variable ? '是' : '否' }}</td>
              <td>{{ scopeLabel(scope) }}</td>
              <td>{{ ratioLabel(metrics[variantId][scope].precision) }}</td>
              <td>{{ ratioLabel(metrics[variantId][scope].recall) }}</td>
              <td>{{ rateLabel(metrics[variantId][scope].f1) }}</td>
              <td>{{ ratioLabel(metrics[variantId][scope].sku_association) }}</td>
              <td>{{ ratioLabel(metrics[variantId][scope].evidence_localization) }}</td>
              <td>{{ ratioLabel(metrics[variantId][scope].conflict.precision) }}</td>
              <td>{{ ratioLabel(metrics[variantId][scope].conflict.recall) }}</td>
              <td>{{ metrics[variantId][scope].scope_error_count }}</td>
              <td>{{ metrics[variantId][scope].forbidden_behaviour_count }}</td>
            </tr>
          </template>
        </tbody>
      </table>

      <p class="meta" data-testid="product-evaluation-selection">
        版本选择依据：{{ (report.selection as Record<string, unknown>).basis }} ·
        选中 {{ (report.selection as Record<string, unknown>).selected ?? '—' }} ·
        并列 {{ ((report.selection as Record<string, unknown>).tied as string[] | undefined)?.join('、') || '—' }}
      </p>

      <p class="meta" data-testid="product-evaluation-excluded">
        未核对样本（不计正式成绩）：{{ report.excluded.unverified_cases.join('、') || '—' }} ·
        不验收的业务项：{{ report.excluded.business_items.join('、') }}
      </p>

      <div v-if="selfCheck" class="meta" data-testid="product-evaluation-self-check">
        <p>
          自动验证（{{ selfCheck.case_id }} / {{ selfCheck.variant_id }}）：手算核对
          {{ selfCheck.arithmetic_ok ? '一致' : '不一致' }} · 同款未跨组
          {{ selfCheck.style_group_isolation.isolated ? '是' : '否' }} · 调参样本已移出初验
          {{ selfCheck.tuned_samples_excluded.isolated ? '是' : '否' }} · 标准答案变化不改变被测输出
          {{ selfCheck.annotation_independence.equal ? '是' : '否' }}
        </p>
      </div>

      <div v-if="untested.length" class="meta" data-testid="product-evaluation-untested">
        <p>未测项：</p>
        <ul>
          <li v-for="item in untested" :key="item.item">{{ item.item }} —— {{ item.reason }}</li>
        </ul>
      </div>

      <div v-if="results.length" data-testid="product-evaluation-results">
        <p class="meta">逐样本结果：</p>
        <table>
          <thead>
            <tr>
              <th>样本</th>
              <th>方案</th>
              <th>集合</th>
              <th>适用</th>
              <th>核对</th>
              <th>计入正式成绩</th>
              <th>匹配 / 输出 / 应提取</th>
              <th>范围错误</th>
              <th>归因</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in results" :key="`${item.case_id}-${item.variant_id}`">
              <td>{{ item.case_id }} · {{ item.title }}</td>
              <td>{{ item.variant_label }}</td>
              <td>{{ item.split }}</td>
              <td>{{ item.applicable ? '适用' : `不适用：${item.not_applicable_reason}` }}</td>
              <td>{{ item.human_check }}</td>
              <td>{{ item.counted_in_official ? '是' : '否' }}</td>
              <td>
                {{ item.matched_count ?? '—' }} / {{ item.output_item_count ?? '—' }} /
                {{ item.gold_item_count ?? '—' }}
              </td>
              <td>{{ item.scope_error_count ?? '—' }}</td>
              <td>{{ item.attributions.join('、') || '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <div v-if="variants.length" class="meta" data-testid="product-evaluation-variants">
      <p>方案与适用环节：</p>
      <ul>
        <li v-for="item in variants" :key="item.variant_id">
          <strong>{{ item.label }}</strong>（{{ item.template_version }}）—— {{ item.applicable_stage }}；
          多变量：{{ item.multi_variable ? '是' : '否' }}；变更理由：{{ item.change_reason }}
        </li>
      </ul>
    </div>

    <div v-if="cases.length" class="meta" data-testid="product-evaluation-cases">
      <p>样本标注（来源 / 未知项 / 预期问题 / 禁止行为 / 人工核对状态）：</p>
      <ul>
        <li v-for="item in cases" :key="item.case_id">
          <strong>{{ item.case_id }} · {{ item.title }}</strong>
          <span class="meta">（{{ item.style_group }} · {{ item.split }}）</span>
          <div class="meta">来源：{{ item.source }}</div>
          <div class="meta">未知项：{{ item.unknown_items.map((u) => u.attribute).join('、') || '—' }}</div>
          <div class="meta">预期问题：{{ item.expected_issues.length }} 条</div>
          <div class="meta">禁止行为：{{ item.forbidden_behaviours.join('、') }}</div>
          <div class="meta">人工核对：{{ item.human_check }} —— {{ item.human_note }}</div>
        </li>
      </ul>
    </div>
  </section>
</template>

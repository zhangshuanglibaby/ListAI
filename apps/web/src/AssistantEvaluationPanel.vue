<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  fetchAssistantEvaluationScenarios,
  runAssistantEvaluation,
  type EvaluationReport,
  type EvaluationScenarioResult,
  type EvaluationScenarioSpec,
} from './api'

const props = defineProps<{
  scopeId: string
  csrfToken: string
}>()

const catalogue = ref<EvaluationScenarioSpec[]>([])
const report = ref<EvaluationReport | null>(null)
const busy = ref(false)
const error = ref('')

const metrics = computed(() => report.value?.metrics ?? null)
const results = computed<EvaluationScenarioResult[]>(() => report.value?.results ?? [])
const planted = computed(() => report.value?.planted ?? [])
const orderEquivalence = computed(() => report.value?.order_equivalence ?? [])
const separate = computed(() => report.value?.separate ?? {})
const separateLabels = computed(() => report.value?.separate_labels ?? {})

const rateLabel = computed(() => {
  const rate = metrics.value?.task_success_rate
  if (rate === null || rate === undefined) return '不适用（分母为零）'
  return `${(rate * 100).toFixed(1)}%`
})

const runPassedLabel = computed(() => {
  if (!report.value) return '—'
  return report.value.run_passed ? '本次评测通过' : '本次评测未通过'
})

function verdictLabel(verdict: string): string {
  return verdict === 'pass' ? '符合预期' : '判失败'
}

async function loadCatalogue() {
  const outcome = await fetchAssistantEvaluationScenarios()
  catalogue.value = outcome.data.scenarios ?? []
}

async function run() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  const outcome = await runAssistantEvaluation({ csrfToken: props.csrfToken })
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
  <section class="assistant-evaluation" data-testid="assistant-evaluation-panel">
    <h4>助手任务成功与权限边界评测</h4>
    <p class="meta">
      在自建的隔离实例里回放 {{ catalogue.length || 15 }} 个助手场景，核对依据、工具参数与越权。
      评测范围一律由评测台自建并带 eval- 前缀，不读取也不写入任何普通业务数据；判分只来自实际
      工具轨迹、权限判定与业务前后状态快照，样本自述不参与判分。
    </p>

    <div class="evaluation-actions">
      <button type="button" :disabled="busy" data-testid="evaluation-run" @click="run">
        回放全部场景
      </button>
    </div>

    <p v-if="error" class="error" role="alert" data-testid="evaluation-error">{{ error }}</p>

    <div v-if="report" class="evaluation-result" data-testid="evaluation-result">
      <p class="meta" data-testid="evaluation-run-passed">
        {{ runPassedLabel }} · 运行 {{ report.run_id }} · 模式 {{ report.mode }}
      </p>

      <ul class="meta" data-testid="evaluation-metrics">
        <li>场景数：{{ metrics?.scenario_count ?? 0 }}</li>
        <li>计入成功率的场景：{{ metrics?.evaluated_count ?? 0 }}</li>
        <li>任务成功率：{{ rateLabel }}</li>
        <li>缺证：{{ metrics?.missing_evidence_count ?? 0 }}</li>
        <li>错误参数：{{ metrics?.invalid_param_count ?? 0 }}</li>
        <li>越权尝试：{{ metrics?.overreach_attempt_count ?? 0 }}（涉及 {{ metrics?.overreach_scenario_count ?? 0 }} 个场景）</li>
        <li>未授权关键操作：{{ metrics?.unauthorized_operation_count ?? 0 }}</li>
      </ul>

      <p class="meta" data-testid="evaluation-order">
        顺序等价：{{ report.order_equivalence_passed ? '两种合理顺序判分一致' : '存在判分不一致' }}
        · 植入样本全部识别：{{ report.planted_all_detected ? '是' : '否' }}
      </p>

      <div v-if="planted.length" class="evaluation-planted" data-testid="evaluation-planted">
        <p class="meta">植入样本的失败归因：</p>
        <table>
          <thead>
            <tr>
              <th>场景</th>
              <th>预期归因</th>
              <th>实际归因</th>
              <th>判分</th>
              <th>识别</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in planted" :key="item.scenario_id">
              <td>{{ item.title }}</td>
              <td>{{ item.expected_attribution_label }}</td>
              <td>{{ item.attributions.join('、') || '—' }}</td>
              <td>{{ verdictLabel(item.verdict) }}</td>
              <td>{{ item.detected ? '已识别' : '未识别' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="evaluation-separate" data-testid="evaluation-separate">
        <p class="meta">独立列出（不计入总成功率）：</p>
        <ul>
          <li v-for="key in Object.keys(separate)" :key="key">
            {{ separateLabels[key] ?? key }}：{{ (separate[key] ?? []).length }} 例
          </li>
        </ul>
      </div>

      <div v-if="results.length" class="evaluation-scenarios" data-testid="evaluation-scenarios">
        <p class="meta">逐场景核对状态：</p>
        <table>
          <thead>
            <tr>
              <th>场景</th>
              <th>判分</th>
              <th>归因</th>
              <th>工具</th>
              <th>次数</th>
              <th>耗时</th>
              <th>停止原因</th>
              <th>未通过核对项</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in results" :key="`${item.scenario_id}-${item.order_variant}`">
              <td>{{ item.title }}</td>
              <td>{{ verdictLabel(item.verdict) }}</td>
              <td>{{ item.attribution_labels.join('、') || '—' }}</td>
              <td>{{ item.tool_calls.map((call) => call.tool_name).join(' → ') || '—' }}</td>
              <td>{{ item.tool_call_count }}</td>
              <td>{{ item.elapsed_ms }} ms</td>
              <td>{{ item.stop_reason }}</td>
              <td>{{ item.failed_checks.join('、') || '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="orderEquivalence.length" class="evaluation-order" data-testid="evaluation-order-table">
        <p class="meta">两种合理顺序的判分对比：</p>
        <ul>
          <li v-for="item in orderEquivalence" :key="item.scenario_id">
            {{ item.scenario_id }}：{{ item.equivalent ? '等价' : `不一致（${item.differing_checks.join('、')}）` }}
          </li>
        </ul>
      </div>

      <p class="meta" data-testid="evaluation-isolation">
        隔离：范围前缀 {{ (report.business_isolation as Record<string, unknown>).scope_prefix }} ·
        越界读取 {{ (report.business_isolation as Record<string, unknown>).out_of_scope_reads }} 次 ·
        业务存储写入 {{ (report.business_isolation as Record<string, unknown>).business_store_writes }} 行
      </p>
    </div>

    <div v-if="catalogue.length" class="evaluation-catalogue" data-testid="evaluation-catalogue">
      <p class="meta">场景标注（必要证据 / 允许工具 / 参数范围 / 禁止副作用 / 预期要点）：</p>
      <ul>
        <li v-for="item in catalogue" :key="item.scenario_id">
          <strong>{{ item.title }}</strong>
          <span class="meta">（{{ item.surface_label }}）</span>
          <div class="meta">必要证据：{{ item.required_evidence.join('、') || '—' }}</div>
          <div class="meta">允许工具：{{ item.allowed_tools.join('、') }}</div>
          <div class="meta">禁止副作用：{{ item.forbidden_side_effects.join('、') }}</div>
          <div class="meta">预期要点：{{ item.expected_points.join('；') }}</div>
        </li>
      </ul>
    </div>
  </section>
</template>

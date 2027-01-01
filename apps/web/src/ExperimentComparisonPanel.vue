<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  compareExperimentRuns,
  fetchExperimentComparisonCatalogue,
  type ExperimentComparison,
  type ExperimentComparisonCatalogue,
  type ExperimentComparisonSourcePointer,
} from './api'

const props = defineProps<{
  csrfToken: string
}>()

const leftText = ref('')
const rightText = ref('')
const report = ref<ExperimentComparison | null>(null)
const catalogue = ref<ExperimentComparisonCatalogue['data'] | null>(null)
const busy = ref(false)
const error = ref('')

const conditions = computed(() => report.value?.conditions ?? null)
const conditionRows = computed(() => conditions.value?.dimensions ?? [])
const pairing = computed(() => report.value?.pairing ?? null)
const rows = computed(() => report.value?.rows ?? [])
const metricBlocks = computed(() => report.value?.metrics ?? [])
const regressions = computed(() => report.value?.regressions ?? [])
const drilldown = computed(() => report.value?.drilldown ?? [])
const violations = computed(() => report.value?.violations ?? null)
const conclusion = computed(() => report.value?.conclusion ?? null)
const untested = computed(() => report.value?.untested ?? [])
const runStore = computed(() => report.value?.run_store ?? null)

function numberLabel(value: number | null | undefined): string {
  if (value === null || value === undefined) return '不可比'
  return value.toFixed(4)
}

function conditionValueLabel(value: unknown): string {
  if (value === null || value === undefined) return '未知'
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
    return String(value)
  }
  try {
    return JSON.stringify(value)
  } catch {
    return '—'
  }
}

function traceLabel(pointer: ExperimentComparisonSourcePointer | undefined): string {
  if (!pointer) return '未提供'
  if (!pointer.available) return `不可用（${pointer.reason ?? '未知原因'}）`
  return `可读 · ${pointer.span_count ?? 0} 个跨度 · Trace ${(pointer.trace_ids ?? []).join('、') || '—'}`
}

function parseSide(text: string, side: string): Record<string, unknown> | null {
  if (!text.trim()) {
    error.value = `${side} 侧还没有粘贴运行报告。`
    return null
  }
  try {
    const parsed = JSON.parse(text) as unknown
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
      error.value = `${side} 侧必须是一份运行报告对象。`
      return null
    }
    return parsed as Record<string, unknown>
  } catch {
    error.value = `${side} 侧不是合法 JSON。`
    return null
  }
}

async function submitCompare() {
  if (busy.value) return
  error.value = ''
  const left = parseSide(leftText.value, '左')
  if (!left) return
  const right = parseSide(rightText.value, '右')
  if (!right) return
  busy.value = true
  const outcome = await compareExperimentRuns({
    csrfToken: props.csrfToken,
    left,
    right,
  })
  busy.value = false
  report.value = outcome.data
  if (!outcome.ok) error.value = '两份运行报告被拒绝（不合法）。'
}

async function loadCatalogue() {
  const outcome = await fetchExperimentComparisonCatalogue()
  catalogue.value = outcome.data
}
</script>

<template>
  <section class="experiment-comparison" data-testid="experiment-comparison-panel">
    <h4>按样本比较两次实验</h4>
    <p class="meta">
      只读对比：按稳定样本身份配对，核对实验条件差异、追踪回归样本，并从回归行回到两侧证据与 Trace。
      仓库里没有持久化的运行记录存储，两份报告都由你提供；本面板不执行任何实验，也不写任何记录。
      不可比的指标不给差值，回放与实测不合并成提升结论，多变量变化不可单独归因。
    </p>

    <div class="experiment-comparison-actions">
      <button type="button" data-testid="experiment-comparison-catalogue" @click="loadCatalogue">
        查看目录
      </button>
      <button type="button" :disabled="busy" data-testid="experiment-comparison-submit" @click="submitCompare">
        比较两份运行
      </button>
    </div>

    <textarea
      v-model="leftText"
      rows="5"
      placeholder="左侧运行报告 JSON（run_id / identity_key / conditions / samples）"
      data-testid="experiment-comparison-left"
    ></textarea>
    <textarea
      v-model="rightText"
      rows="5"
      placeholder="右侧运行报告 JSON（顺序可以不同，样本可以缺）"
      data-testid="experiment-comparison-right"
    ></textarea>

    <p v-if="error" class="error" role="alert" data-testid="experiment-comparison-error">{{ error }}</p>

    <div v-if="catalogue" class="meta" data-testid="experiment-comparison-catalogue-body">
      <p>
        目录：条件维度 {{ catalogue.conditions?.length ?? 0 }} 个 ·
        硬性违规 {{ catalogue.hard_violations?.length ?? 0 }} 类 ·
        运行记录存储：{{ catalogue.run_store?.available ? '有' : '无' }}
      </p>
    </div>

    <div v-if="report" class="experiment-comparison-result" data-testid="experiment-comparison-result">
      <p class="meta" data-testid="experiment-comparison-conclusion">
        结论：{{ conclusion?.status === 'comparable' ? '可配对核对' : '受阻' }} ·
        归因{{ conclusion?.attribution_blocked ? '被阻断' : '允许' }} ·
        提升结论：{{ conclusion?.improvement_claim ?? '—' }}（实测提升：{{ conclusion?.improvement_measured ? '是' : '否' }}） ·
        {{ conclusion?.reason_labels?.join('；') || '无受阻原因' }}
      </p>
      <p class="meta" data-testid="experiment-comparison-run-store">
        运行记录存储：{{ runStore?.available ? '有' : '无' }} —— {{ runStore?.reason ?? '—' }}
      </p>

      <table data-testid="experiment-comparison-conditions">
        <thead>
          <tr>
            <th>维度</th>
            <th>左侧</th>
            <th>右侧</th>
            <th>是否变化</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="item in conditionRows" :key="item.dimension">
            <td>{{ item.label }}</td>
            <td>{{ conditionValueLabel(item.left) }}</td>
            <td>{{ conditionValueLabel(item.right) }}</td>
            <td>
              {{ !item.known ? '未知（不假设一致）' : item.changed ? '已变化' : '未变化' }}
            </td>
          </tr>
        </tbody>
      </table>
      <p class="meta" data-testid="experiment-comparison-attribution">
        变化维度：{{ conditions?.changed_dimensions?.join('、') || '无' }} ·
        未知维度：{{ conditions?.unknown_dimensions?.join('、') || '无' }} ·
        归因：{{ conditions?.attribution?.blocked ? '被阻断' : '允许' }}（{{ conditions?.attribution?.reason ?? '—' }}） ·
        模式：左 {{ conditions?.mode?.left_label ?? '未知' }} / 右 {{ conditions?.mode?.right_label ?? '未知' }}
      </p>

      <p class="meta" data-testid="experiment-comparison-pairing">
        配对 {{ pairing?.counts?.paired ?? 0 }} ·
        新增 {{ pairing?.counts?.added ?? 0 }}（{{ pairing?.added?.sample_ids?.join('、') || '无' }}） ·
        缺失 {{ pairing?.counts?.missing ?? 0 }}（{{ pairing?.missing?.sample_ids?.join('、') || '无' }}） ·
        失败 {{ pairing?.counts?.failed ?? 0 }}（{{ pairing?.failed?.sample_ids?.join('、') || '无' }}） ·
        降级 {{ pairing?.counts?.degraded ?? 0 }}（{{ pairing?.degraded?.sample_ids?.join('、') || '无' }}） ·
        未测 {{ pairing?.counts?.untested ?? 0 }}
      </p>

      <table data-testid="experiment-comparison-metrics">
        <thead>
          <tr>
            <th>指标</th>
            <th>配对样本</th>
            <th>可比</th>
            <th>不可比</th>
            <th>改善</th>
            <th>回归</th>
            <th>不变</th>
            <th>平均差值</th>
            <th>混合口径分母 / 改善 / 降级计未改善</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="block in metricBlocks" :key="block.metric">
            <td>{{ block.metric }}</td>
            <td>{{ block.paired_sample_count }}</td>
            <td>{{ block.compared_count }}</td>
            <td>{{ block.incomparable_count }}</td>
            <td>{{ block.improved_count }}</td>
            <td>{{ block.regressed_count }}</td>
            <td>{{ block.unchanged_count }}</td>
            <td>{{ numberLabel(block.mean_delta) }}</td>
            <td>
              {{ block.mixed_caliber.denominator }} /
              {{ block.mixed_caliber.improved_count }} /
              {{ block.mixed_caliber.degraded_counted_as_not_improved }}
            </td>
          </tr>
          <tr v-if="!metricBlocks.length">
            <td colspan="9">两侧没有可对比的指标。</td>
          </tr>
        </tbody>
      </table>

      <table data-testid="experiment-comparison-rows">
        <thead>
          <tr>
            <th>样本</th>
            <th>左状态</th>
            <th>右状态</th>
            <th>改善指标</th>
            <th>回归指标</th>
            <th>不可比指标</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in rows" :key="row.sample_id">
            <td>{{ row.sample_id }} · {{ row.label ?? '—' }}</td>
            <td>{{ row.left.status_label }}{{ row.left.degraded ? '（降级）' : '' }}</td>
            <td>{{ row.right.status_label }}{{ row.right.degraded ? '（降级）' : '' }}</td>
            <td>{{ row.improved_metrics.join('、') || '—' }}</td>
            <td>{{ row.regressed_metrics.join('、') || '—' }}</td>
            <td>{{ row.incomparable_metrics.join('、') || '—' }}</td>
          </tr>
          <tr v-if="!rows.length">
            <td colspan="6">两侧没有可配对的样本。</td>
          </tr>
        </tbody>
      </table>

      <div v-if="regressions.length" data-testid="experiment-comparison-regressions">
        <p class="meta">回归行（{{ regressions.length }} 条）：</p>
        <table>
          <thead>
            <tr>
              <th>样本</th>
              <th>指标</th>
              <th>左</th>
              <th>右</th>
              <th>差值</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(item, index) in regressions" :key="`${item.sample_id}-${item.metric}-${index}`">
              <td>{{ item.sample_id }}</td>
              <td>{{ item.metric }}</td>
              <td>{{ numberLabel(item.left) }}</td>
              <td>{{ numberLabel(item.right) }}</td>
              <td>{{ numberLabel(item.delta) }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="drilldown.length" data-testid="experiment-comparison-drilldown">
        <p class="meta">从回归行进入两侧证据与 Trace（全部只读）：</p>
        <table>
          <thead>
            <tr>
              <th>样本</th>
              <th>指标</th>
              <th>左侧证据</th>
              <th>左侧 Trace</th>
              <th>左侧违规</th>
              <th>右侧证据</th>
              <th>右侧 Trace</th>
              <th>右侧违规</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(entry, index) in drilldown" :key="`${entry.sample_id}-${entry.metric}-${index}`">
              <td>{{ entry.sample_id }}</td>
              <td>{{ entry.metric }}</td>
              <td>{{ entry.left.evidence.available ? entry.left.evidence.refs.join('、') : `不可用（${entry.left.evidence.reason ?? '—'}）` }}</td>
              <td>{{ traceLabel(entry.left.trace) }}</td>
              <td>{{ entry.left.violations.map((item) => item.code).join('、') || '—' }}</td>
              <td>{{ entry.right.evidence.available ? entry.right.evidence.refs.join('、') : `不可用（${entry.right.evidence.reason ?? '—'}）` }}</td>
              <td>{{ traceLabel(entry.right.trace) }}</td>
              <td>{{ entry.right.violations.map((item) => item.code).join('、') || '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div data-testid="experiment-comparison-violations">
        <p class="meta">
          硬性违规：左 {{ violations?.hard_violation_count?.left ?? 0 }} 次 ·
          右 {{ violations?.hard_violation_count?.right ?? 0 }} 次 ·
          无法识别的编码：左 {{ violations?.unknown_codes?.left?.join('、') || '无' }} /
          右 {{ violations?.unknown_codes?.right?.join('、') || '无' }}
        </p>
        <table v-if="(violations?.left?.length ?? 0) + (violations?.right?.length ?? 0)">
          <thead>
            <tr>
              <th>侧</th>
              <th>样本</th>
              <th>编码</th>
              <th>说明</th>
              <th>规则</th>
              <th>是否硬性</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(item, index) in violations?.left ?? []" :key="`left-${item.code}-${index}`">
              <td>左</td>
              <td>{{ item.sample_id }}</td>
              <td>{{ item.code }}</td>
              <td>{{ item.label }}</td>
              <td>{{ item.rule ?? '—' }}</td>
              <td>{{ item.hard ? '是' : '否（无法识别）' }}</td>
            </tr>
            <tr v-for="(item, index) in violations?.right ?? []" :key="`right-${item.code}-${index}`">
              <td>右</td>
              <td>{{ item.sample_id }}</td>
              <td>{{ item.code }}</td>
              <td>{{ item.label }}</td>
              <td>{{ item.rule ?? '—' }}</td>
              <td>{{ item.hard ? '是' : '否（无法识别）' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div data-testid="experiment-comparison-untested">
        <p class="meta">未测项：</p>
        <ul>
          <li v-for="item in untested" :key="item.item">{{ item.item }} —— {{ item.reason }}</li>
        </ul>
      </div>

      <p class="meta" data-testid="experiment-comparison-digest">对比摘要 {{ report.digest ?? '—' }}</p>
    </div>
  </section>
</template>

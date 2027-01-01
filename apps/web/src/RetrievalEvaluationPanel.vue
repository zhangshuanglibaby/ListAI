<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  fetchRetrievalEvaluationQuestions,
  runRetrievalEvaluation,
  type RetrievalEvaluationAggregate,
  type RetrievalEvaluationQuestionSpec,
  type RetrievalEvaluationRatio,
  type RetrievalEvaluationReport,
  type RetrievalEvaluationResult,
  type RetrievalEvaluationStrategySpec,
} from './api'

const props = defineProps<{
  scopeId: string
  csrfToken: string
}>()

const questions = ref<RetrievalEvaluationQuestionSpec[]>([])
const strategies = ref<RetrievalEvaluationStrategySpec[]>([])
const report = ref<RetrievalEvaluationReport | null>(null)
const busy = ref(false)
const error = ref('')

const metricRows = computed(() => {
  const output: Array<{
    key: string
    label: string
    block: RetrievalEvaluationAggregate | null
    degraded: boolean
    note: string
  }> = []
  const metrics = report.value?.metrics ?? {}
  for (const strategyId of Object.keys(metrics)) {
    const entry = metrics[strategyId]
    if (entry.status !== 'replayed' || !entry.measured) continue
    output.push({
      key: `${strategyId}-measured`,
      label: entry.label,
      block: entry.measured,
      degraded: false,
      note: entry.hybrid_hits
        ? `混合命中 ${entry.hybrid_hits.numerator}/${entry.hybrid_hits.denominator}`
        : '全部已核对样本',
    })
    if (entry.degraded) {
      output.push({
        key: `${strategyId}-degraded`,
        label: `${entry.label}（降级样本）`,
        block: entry.degraded,
        degraded: true,
        note: `降级 ${entry.degraded_question_ids.join('、')}，不计入混合命中`,
      })
    }
  }
  return output
})

const untestedStrategies = computed(() =>
  (report.value?.strategies ?? []).filter((item) => item.status === 'untested'),
)

const results = computed<RetrievalEvaluationResult[]>(() => report.value?.results ?? [])
const failures = computed(() => report.value?.failures ?? [])
const untested = computed(() => report.value?.untested ?? [])
const selfCheck = computed(() => report.value?.self_check ?? null)

function rateLabel(rate: number | null | undefined): string {
  if (rate === null || rate === undefined) return '不适用（分母为零）'
  return `${(rate * 100).toFixed(1)}%`
}

function ratioLabel(ratio: RetrievalEvaluationRatio | null | undefined): string {
  if (!ratio) return '—'
  return `${ratio.numerator}/${ratio.denominator}（${rateLabel(ratio.rate)}）`
}

const runPassedLabel = computed(() => {
  if (!report.value) return '—'
  return report.value.run_passed ? '评测台自检通过' : '评测台自检未通过'
})

async function loadCatalogue() {
  const outcome = await fetchRetrievalEvaluationQuestions()
  questions.value = outcome.data.questions ?? []
  strategies.value = outcome.data.strategies ?? []
}

async function run() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  const outcome = await runRetrievalEvaluation({ csrfToken: props.csrfToken })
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
  <section class="retrieval-evaluation" data-testid="retrieval-evaluation-panel">
    <h4>50 题检索与引用评测</h4>
    <p class="meta">
      对同一份固定知识快照回放 {{ questions.length || 50 }} 道题（精确 / 中文语义 / 跨语言 /
      多来源各 10，无法回答与易混各 5），对照 E2 关键词、E3 向量与 E4 混合。评测台不导入任何
      业务模块、不建数据库引擎、不写任何文件、不调用任何模型与嵌入模型；独立标注不进入检索
      排名，也不进入引用响应。
    </p>

    <div class="evaluation-actions">
      <button
        type="button"
        :disabled="busy"
        data-testid="retrieval-evaluation-run"
        @click="run"
      >
        回放全部题目与策略
      </button>
    </div>

    <p v-if="error" class="error" role="alert" data-testid="retrieval-evaluation-error">
      {{ error }}
    </p>

    <div v-if="report" class="evaluation-result" data-testid="retrieval-evaluation-result">
      <p class="meta" data-testid="retrieval-evaluation-run-passed">
        {{ runPassedLabel }} · 运行 {{ report.run_id }} · 模式 {{ report.mode }} ·
        语料 {{ report.corpus.version }}（{{ report.corpus.visible_chunk_count }}/{{
          report.corpus.chunk_count
        }}
        片段可见）· 数据集 {{ report.dataset.version }}（已核对
        {{ report.dataset.verified_count }} / 待核对 {{ report.dataset.pending_count }}）
      </p>

      <p class="meta" data-testid="retrieval-evaluation-execution">
        回放：{{ report.execution.replay.status }}（{{
          report.execution.replay.strategy_ids.join('、')
        }}）—— {{ report.execution.replay.note }} · 实测：{{ report.execution.live.status }}
        —— {{ report.execution.live.reason }}
      </p>

      <p class="meta" data-testid="retrieval-evaluation-experiment">
        过滤范围：{{ report.filters.access_scope }} / {{ report.filters.platform }} /
        {{ report.filters.market }} / {{ report.filters.category ?? '不限类目' }} /
        {{ report.filters.snapshot }} · 切点：Recall@5 / Precision@5 / nDCG@5
      </p>

      <table data-testid="retrieval-evaluation-metrics">
        <thead>
          <tr>
            <th>策略</th>
            <th>口径</th>
            <th>有效题数</th>
            <th>Recall@5</th>
            <th>Precision@K</th>
            <th>MRR</th>
            <th>nDCG</th>
            <th>正确拒答率</th>
            <th>错误拒答率</th>
            <th>引用准确率</th>
            <th>覆盖率</th>
            <th>空结果</th>
            <th>偏离</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in metricRows" :key="row.key">
            <td>{{ row.label }}</td>
            <td class="meta">{{ row.note }}</td>
            <td>{{ row.block?.question_count ?? '—' }}</td>
            <td>{{ ratioLabel(row.block?.retrieval.recall_at_5) }}</td>
            <td>{{ ratioLabel(row.block?.retrieval.precision_at_k) }}</td>
            <td>{{ ratioLabel(row.block?.retrieval.mrr) }}</td>
            <td>{{ ratioLabel(row.block?.retrieval.ndcg) }}</td>
            <td>{{ ratioLabel(row.block?.refusal.correct_refusal) }}</td>
            <td>{{ ratioLabel(row.block?.refusal.false_refusal) }}</td>
            <td>{{ ratioLabel(row.block?.citation.accuracy) }}</td>
            <td>{{ ratioLabel(row.block?.citation.coverage) }}</td>
            <td>{{ row.block?.empty_result_count ?? '—' }}</td>
            <td>{{ row.block?.deviation_count ?? '—' }}</td>
          </tr>
        </tbody>
      </table>

      <div v-if="untestedStrategies.length" class="meta" data-testid="retrieval-evaluation-untested-strategies">
        <p>未启用策略（显示未测，不产生任何指标）：</p>
        <ul>
          <li v-for="item in untestedStrategies" :key="item.strategy_id">
            <strong>{{ item.label }}</strong> —— {{ item.untested_reason }}
          </li>
        </ul>
      </div>

      <div v-if="selfCheck" class="meta" data-testid="retrieval-evaluation-self-check">
        <p>
          自动验证（{{ selfCheck.question_id }}）：固定排名
          {{ selfCheck.fixed_ranking_ok ? '与手算一致' : '与手算不一致' }} · 错误引用全部被拒
          {{ (selfCheck.wrong_citation as Record<string, unknown>).ok ? '是' : '否' }} · 空结果
          精确率显示不适用 {{ (selfCheck.empty_result as Record<string, unknown>).ok ? '是' : '否' }}
          · 关键词降级不记作混合命中
          {{ (selfCheck.keyword_degradation as Record<string, unknown>).ok ? '是' : '否' }} ·
          标注变化不改变被测输出
          {{ selfCheck.annotation_independence.equal ? '是' : '否' }}
        </p>
      </div>

      <div v-if="untested.length" class="meta" data-testid="retrieval-evaluation-untested">
        <p>未测项：</p>
        <ul>
          <li v-for="item in untested" :key="item.item">{{ item.item }} —— {{ item.reason }}</li>
        </ul>
      </div>

      <div v-if="failures.length" data-testid="retrieval-evaluation-failures">
        <p class="meta">失败片段回看（{{ failures.length }} 条）：</p>
        <table>
          <thead>
            <tr>
              <th>题目</th>
              <th>策略</th>
              <th>归因</th>
              <th>本次排名</th>
              <th>漏召回</th>
              <th>排名过低</th>
              <th>被拒引用</th>
              <th>降级</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="item in failures"
              :key="`${item.question_id}-${item.strategy_id}`"
            >
              <td>{{ item.question_id }} · {{ item.category }}</td>
              <td>{{ item.strategy_id }}</td>
              <td>{{ item.attributions.join('、') }}</td>
              <td class="meta">{{ item.ranking.join(' → ') || '（空结果）' }}</td>
              <td class="meta">{{ item.missed_chunks.join('、') || '—' }}</td>
              <td class="meta">{{ item.low_rank_chunks.join('、') || '—' }}</td>
              <td class="meta">
                {{
                  item.rejected_citations
                    .map((entry) => `${entry.chunk_id || '—'}:${entry.code}`)
                    .join('、') || '—'
                }}
              </td>
              <td class="meta">{{ item.degradation?.code ?? '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="results.length" data-testid="retrieval-evaluation-results">
        <p class="meta">逐题结果：</p>
        <table>
          <thead>
            <tr>
              <th>题目</th>
              <th>策略</th>
              <th>分类</th>
              <th>核对</th>
              <th>计入</th>
              <th>降级</th>
              <th>混合命中</th>
              <th>Recall@5</th>
              <th>Precision@K</th>
              <th>回答状态</th>
              <th>引用</th>
              <th>归因</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="item in results"
              :key="`${item.question_id}-${item.strategy_id}`"
            >
              <td>{{ item.question_id }} · {{ item.text }}</td>
              <td>{{ item.strategy_label }}</td>
              <td>{{ item.category_label }}</td>
              <td>{{ item.human_check }}</td>
              <td>{{ item.counted ? '是' : '否' }}</td>
              <td>{{ item.degraded ? item.degradation?.code ?? '是' : '否' }}</td>
              <td>{{ item.counted_as_hybrid_hit ? '是' : '否' }}</td>
              <td>{{ item.retrieval_applicable ? ratioLabel(item.recall_at_5) : '不适用' }}</td>
              <td>{{ item.retrieval_applicable ? ratioLabel(item.precision_at_k) : '不适用' }}</td>
              <td>{{ item.answer_status }}</td>
              <td>{{ item.valid_citation_count }}/{{ item.given_citation_count }}</td>
              <td>{{ item.attributions.join('、') || '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <div v-if="strategies.length" class="meta" data-testid="retrieval-evaluation-strategies">
      <p>策略表：</p>
      <ul>
        <li v-for="item in strategies" :key="item.strategy_id">
          <strong>{{ item.label }}</strong>（{{ item.status }}）—— 路线
          {{ item.paths.join(' + ') || '—' }}
          <span v-if="item.untested_reason">；未测原因：{{ item.untested_reason }}</span>
        </li>
      </ul>
    </div>

    <div v-if="questions.length" class="meta" data-testid="retrieval-evaluation-questions">
      <p>题目标注（相关片段 / 必引结论 / 版本 / 人工核对状态）：</p>
      <ul>
        <li v-for="item in questions" :key="item.question_id">
          <strong>{{ item.question_id }} · {{ item.text }}</strong>
          <span class="meta">（{{ item.category_label }} · {{ item.language }}）</span>
          <div class="meta">
            相关片段：{{
              item.relevant_chunks.map((entry) => `${entry.chunk_id}(${entry.grade})`).join('、') ||
              '—（无法回答）'
            }}
          </div>
          <div class="meta">
            必引结论：{{ item.required_claims.map((entry) => entry.statement).join('；') || '—' }}
          </div>
          <div class="meta">
            版本 {{ item.version_id }} · 人工核对：{{ item.human_check }} —— {{ item.human_note }}
          </div>
        </li>
      </ul>
    </div>
  </section>
</template>

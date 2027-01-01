<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  fetchLocalTrace,
  fetchLocalTraceHealth,
  type LocalTraceAttempt,
  type LocalTraceReport,
  type Product,
} from './api'

const props = defineProps<{
  scopeId: string
  csrfToken: string
  products: Product[]
}>()

const selectedProductId = ref('')
const report = ref<LocalTraceReport | null>(null)
const health = ref<Record<string, unknown> | null>(null)
const busy = ref(false)
const error = ref('')

const attempts = computed<LocalTraceAttempt[]>(() => report.value?.attempts ?? [])
const modelAttempts = computed<LocalTraceAttempt[]>(() => report.value?.model_attempts ?? [])
const evidence = computed(() => report.value?.evidence ?? [])
const decisions = computed(() => report.value?.reviews.decisions ?? [])
const facts = computed(() => report.value?.reviews.facts ?? [])
const waits = computed(() => report.value?.pause.waits ?? [])
const sources = computed(() => report.value?.sources ?? [])
const untested = computed(() => report.value?.untested ?? [])
const redactionEntries = computed(() => {
  const categories = report.value?.redaction.categories ?? {}
  const labels = report.value?.redaction.labels ?? {}
  return Object.keys(categories).map((key) => ({
    key,
    label: labels[key] ?? key,
    count: categories[key] ?? 0,
  }))
})

function durationLabel(value: number | null | undefined): string {
  if (value === null || value === undefined) return '未知'
  return `${value} ms`
}

function amountLabel(cost: { amount: string | null; currency: string | null; price_date: string | null }): string {
  if (cost.amount === null || cost.amount === undefined) return '未知（不填零）'
  return `${cost.amount} ${cost.currency ?? ''}（价格日期 ${cost.price_date ?? '未知'}）`
}

function usageLabel(usage: { prompt_tokens: number | null; completion_tokens: number | null; cached_tokens: number | null }): string {
  const parts = [usage.prompt_tokens, usage.completion_tokens, usage.cached_tokens]
  if (parts.every((item) => item === null || item === undefined)) return '未知（不填零）'
  return `输入 ${usage.prompt_tokens ?? '未知'} / 输出 ${usage.completion_tokens ?? '未知'} / 缓存 ${usage.cached_tokens ?? '未知'}`
}

async function load() {
  if (busy.value) return
  if (!selectedProductId.value) {
    error.value = '请先选择一款商品。'
    return
  }
  busy.value = true
  error.value = ''
  const outcome = await fetchLocalTrace({ productId: selectedProductId.value })
  busy.value = false
  report.value = outcome.data
  if (!outcome.ok) {
    error.value = '追踪报告读取被拒绝。'
  }
}

async function loadHealth() {
  const outcome = await fetchLocalTraceHealth()
  health.value = outcome.data
}
</script>

<template>
  <section class="local-tracing" data-testid="local-tracing-panel">
    <h4>追踪单款执行与模型用量</h4>
    <p class="meta">
      按业务标识与父 Trace 串联批次、运行、步骤、模型、审核与恢复。追踪台只读业务记录、只写自己的表；
      追踪故障不改变任何业务决定。墙钟按时间区间并集计算，不累加并行时长；缺单价或缺用量标未知，不填零。
    </p>

    <div class="tracing-actions">
      <select v-model="selectedProductId" data-testid="local-tracing-product">
        <option value="">选择商品</option>
        <option v-for="item in props.products" :key="item.product_id" :value="item.product_id">
          {{ item.internal_code }} · {{ item.name }}
        </option>
      </select>
      <button type="button" :disabled="busy" data-testid="local-tracing-load" @click="load">
        读取追踪报告
      </button>
      <button type="button" data-testid="local-tracing-health" @click="loadHealth">
        查看追踪自检
      </button>
    </div>

    <p v-if="error" class="error" role="alert" data-testid="local-tracing-error">{{ error }}</p>

    <div v-if="health" class="meta" data-testid="local-tracing-health-body">
      <p>
        诊断输出：{{ (health.diagnostics as Record<string, unknown> | undefined)?.diagnostics_enabled ? '开启' : '关闭' }} ·
        失败计数 {{ (health.diagnostics as Record<string, unknown> | undefined)?.failure_count ?? 0 }} ·
        最近错误码 {{ (health.diagnostics as Record<string, unknown> | undefined)?.last_error_code ?? '—' }}
      </p>
    </div>

    <div v-if="report" class="tracing-result" data-testid="local-tracing-result">
      <p class="meta" data-testid="local-tracing-identity">
        范围 {{ report.scope_id }} · 商品 {{ report.product_id }} ·
        批次 {{ report.identity.batch_ids.join('、') || '—' }} ·
        任务 {{ report.identity.task_ids.join('、') || '—' }} ·
        线程 {{ report.identity.thread_ids.join('、') || '—' }} ·
        Trace {{ report.identity.trace_ids.join('、') || '—' }} ·
        输入代次 {{ report.identity.input_generations.join('、') || '—' }}
      </p>

      <p class="meta" data-testid="local-tracing-pause">
        暂停原因：{{ report.pause.latest_waiting_reason ?? '—' }} ·
        等待状态 {{ report.pause.latest_status ?? '—' }} ·
        等待记录 {{ waits.length }} 条
      </p>

      <table data-testid="local-tracing-time">
        <thead>
          <tr>
            <th>墙钟（区间并集）</th>
            <th>处理</th>
            <th>排队</th>
            <th>人工等待</th>
            <th>各跨度时长之和</th>
            <th>并行重叠</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <td>{{ durationLabel(report.time.wall_clock_ms) }}</td>
            <td>{{ durationLabel(report.time.processing_ms) }}</td>
            <td>{{ durationLabel(report.time.queue_ms) }}</td>
            <td>{{ durationLabel(report.time.human_wait_ms) }}</td>
            <td>{{ durationLabel(report.time.span_duration_sum_ms) }}</td>
            <td>{{ durationLabel(report.time.parallel_overlap_ms) }}</td>
          </tr>
        </tbody>
      </table>
      <p class="meta">{{ report.time.note }}</p>

      <table data-testid="local-tracing-cost">
        <thead>
          <tr>
            <th>费用类别</th>
            <th>币种</th>
            <th>价格日期</th>
            <th>金额</th>
            <th>尝试数</th>
            <th>每成功款均值</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="group in report.delivery.groups" :key="`${group.kind}-${group.currency}-${group.price_date}`">
            <td>{{ group.kind_label }}</td>
            <td>{{ group.currency ?? '—' }}</td>
            <td>{{ group.price_date ?? '—' }}</td>
            <td>{{ group.amount ?? '未知（不填零）' }}</td>
            <td>{{ group.attempt_count }}</td>
            <td>{{ group.average_per_succeeded_product ?? '不计算' }}</td>
          </tr>
          <tr v-if="!report.delivery.groups.length">
            <td colspan="6">没有已知费用；未知尝试 {{ report.cost.unknown_attempt_count }} 次，回放 {{ report.cost.replay_attempt_count }} 次。</td>
          </tr>
        </tbody>
      </table>
      <p class="meta" data-testid="local-tracing-delivery">
        成功款 {{ report.delivery.succeeded_products }} · 失败款 {{ report.delivery.failed_products }} ·
        未知费用 {{ report.delivery.unknown_attempt_count }} 笔 ·
        均值：{{ report.delivery.average_computed ? '已计算' : report.delivery.average_not_computed_reason }}
      </p>

      <div v-if="evidence.length" data-testid="local-tracing-evidence">
        <p class="meta">证据定位（只留定位与业务取值，不留原文引用）：</p>
        <table>
          <thead>
            <tr>
              <th>候选</th>
              <th>属性</th>
              <th>口径</th>
              <th>范围</th>
              <th>取值</th>
              <th>来源</th>
              <th>原文引用</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in evidence" :key="item.evidence_id">
              <td>{{ item.candidate_id }}</td>
              <td>{{ item.attribute }}</td>
              <td>{{ item.caliber }}</td>
              <td>{{ item.scope }}</td>
              <td>{{ item.value }} {{ item.unit ?? '' }}</td>
              <td>{{ item.source_kind ?? '—' }} · {{ item.asset_id ?? item.image_id ?? '—' }}</td>
              <td>{{ item.quote_recorded ? '已记录' : '未记录' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="modelAttempts.length" data-testid="local-tracing-model-attempts">
        <p class="meta">模型尝试（按尝试汇总；可获模型版本缺失时标未知）：</p>
        <table>
          <thead>
            <tr>
              <th>尝试</th>
              <th>状态</th>
              <th>结束原因</th>
              <th>请求标识</th>
              <th>模型 / 版本</th>
              <th>模板摘要</th>
              <th>Schema 摘要</th>
              <th>用量</th>
              <th>费用</th>
              <th>可重试范围</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in modelAttempts" :key="`${item.span_id}-${item.attempt}`">
              <td>{{ item.attempt }}</td>
              <td>{{ item.status_label ?? item.status }}</td>
              <td>{{ item.finish_reason ?? item.error_code ?? '—' }}</td>
              <td>{{ item.request_id ?? '—' }}</td>
              <td>{{ item.model ?? '—' }} / {{ item.model_version_known ? item.model_version : '未知' }}</td>
              <td>{{ item.template_digest ? item.template_digest.slice(0, 12) : '—' }}</td>
              <td>{{ item.schema_digest ? item.schema_digest.slice(0, 12) : '—' }}</td>
              <td>{{ usageLabel(item.usage) }}</td>
              <td>{{ item.cost.kind_label ?? '—' }} · {{ amountLabel(item.cost) }}</td>
              <td>
                {{ item.retry_scope.retryable ? `可重试，剩余 ${item.retry_scope.remaining}` : '不重试' }}
                <span class="meta">{{ item.retry_scope.reason ?? '' }}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="attempts.length" data-testid="local-tracing-attempts">
        <p class="meta">全部尝试（步骤与模型）：</p>
        <table>
          <thead>
            <tr>
              <th>跨度</th>
              <th>种类</th>
              <th>尝试</th>
              <th>状态</th>
              <th>开始</th>
              <th>结束</th>
              <th>时长</th>
              <th>时间归属</th>
              <th>来源</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in attempts" :key="`${item.span_id}-${item.attempt}`">
              <td>{{ item.name }}</td>
              <td>{{ item.kind }}</td>
              <td>{{ item.attempt }}</td>
              <td>{{ item.status_label ?? item.status }}</td>
              <td>{{ item.started_at ?? '—' }}</td>
              <td>{{ item.ended_at ?? '—' }}</td>
              <td>{{ durationLabel(item.duration_ms) }}</td>
              <td>{{ item.wait_kind ?? '—' }}</td>
              <td>{{ item.source ?? '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="decisions.length || facts.length" data-testid="local-tracing-reviews">
        <p class="meta">人工决定与事实修订（理由只留摘要）：</p>
        <table>
          <thead>
            <tr>
              <th>决定</th>
              <th>问题</th>
              <th>候选</th>
              <th>期望修订 → 结果修订</th>
              <th>事实</th>
              <th>理由摘要</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in decisions" :key="item.decision_id ?? item.issue_key ?? ''">
              <td>{{ item.decision }}</td>
              <td>{{ item.issue_key }}</td>
              <td>{{ item.candidate_id ?? '—' }}</td>
              <td>{{ item.expected_revision ?? '—' }} → {{ item.result_revision ?? '—' }}</td>
              <td>{{ item.fact_id ?? '—' }}</td>
              <td>{{ item.reason_present ? (item.reason_digest ?? '').slice(0, 12) : '无' }}</td>
            </tr>
          </tbody>
        </table>
        <table v-if="facts.length">
          <thead>
            <tr>
              <th>事实</th>
              <th>修订</th>
              <th>属性</th>
              <th>口径</th>
              <th>范围</th>
              <th>取值</th>
              <th>已确认</th>
              <th>决定</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in facts" :key="item.fact_id ?? ''">
              <td>{{ item.fact_id }}</td>
              <td>{{ item.revision ?? '—' }}</td>
              <td>{{ item.attribute }}</td>
              <td>{{ item.caliber }}</td>
              <td>{{ item.scope }}</td>
              <td>{{ item.value }} {{ item.unit ?? '' }}</td>
              <td>{{ item.confirmed ? '是' : '否' }}</td>
              <td>{{ item.decision_id ?? '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="meta" data-testid="local-tracing-redaction">
        <p>脱敏计数（记录里不留密钥、原始报价、文件内容、会话与模型隐藏推理）：</p>
        <ul>
          <li v-for="item in redactionEntries" :key="item.key">{{ item.label }}：{{ item.count }}</li>
        </ul>
      </div>

      <div class="meta" data-testid="local-tracing-sources">
        <p>来源可用性（不可用只影响该来源，不影响整份报告）：</p>
        <ul>
          <li v-for="item in sources" :key="item.name">
            {{ item.name }} —— {{ item.available ? '可用' : `不可用：${item.reason}` }}
          </li>
        </ul>
      </div>

      <div v-if="untested.length" class="meta" data-testid="local-tracing-untested">
        <p>未测项：</p>
        <ul>
          <li v-for="item in untested" :key="item.item">{{ item.item }} —— {{ item.reason }}</li>
        </ul>
      </div>
    </div>
  </section>
</template>

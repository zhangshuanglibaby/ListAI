<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  buildExperimentReport,
  fetchExperimentReport,
  fetchExperimentReportCatalogue,
  type ExperimentReport,
  type ExperimentReportCatalogue,
  type Product,
} from './api'

const props = defineProps<{
  scopeId: string
  csrfToken: string
  products: Product[]
}>()

const report = ref<ExperimentReport | null>(null)
const catalogue = ref<ExperimentReportCatalogue['data'] | null>(null)
const selectedProductId = ref('')
const importText = ref('')
const busy = ref(false)
const error = ref('')

const checkItems = computed(() => report.value?.acceptance?.items ?? [])
const violations = computed(() => report.value?.violations?.found ?? [])
const claimItems = computed(() => report.value?.claims?.items ?? [])
const targets = computed(() => report.value?.targets ?? [])
const locatorEntries = computed(() => report.value?.locator?.entries ?? [])
const untested = computed(() => report.value?.untested ?? [])
const costGroups = computed(() => report.value?.cost?.groups ?? [])
const delivery = computed(() => report.value?.cost?.delivery ?? null)
const latency = computed(() => report.value?.latency ?? null)
const verdict = computed(() => report.value?.verdict ?? null)
const auxiliary = computed(() => report.value?.auxiliary_scoring ?? null)

const acceptanceDenominator = computed(() => {
  const counts = report.value?.acceptance?.counts
  if (!counts) return '—'
  return `未跑 ${counts.untested} · 通过 ${counts.passed} · 失败 ${counts.failed}`
})

function ratioLabel(value: number | null | undefined): string {
  if (value === null || value === undefined) return '未测'
  return `${(value * 100).toFixed(1)}%`
}

function msLabel(value: number | null | undefined): string {
  if (value === null || value === undefined) return '未测'
  return `${value} ms`
}

function sourceLabel(pointer: { available: boolean; reason: string | null } | undefined): string {
  if (!pointer) return '未提供'
  return pointer.available ? '可读' : `不可用（${pointer.reason ?? '未知原因'}）`
}

async function loadDefault() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  const outcome = await fetchExperimentReport({
    scopeId: props.scopeId,
    productId: selectedProductId.value || null,
  })
  busy.value = false
  report.value = outcome.data
  if (!outcome.ok) error.value = '实验报告读取被拒绝。'
}

async function loadCatalogue() {
  const outcome = await fetchExperimentReportCatalogue()
  catalogue.value = outcome.data
}

async function submitImport() {
  if (busy.value) return
  let parsed: Record<string, unknown> = {}
  if (importText.value.trim()) {
    try {
      parsed = JSON.parse(importText.value) as Record<string, unknown>
    } catch {
      error.value = '导入的运行记录不是合法 JSON。'
      return
    }
  }
  busy.value = true
  error.value = ''
  const outcome = await buildExperimentReport({
    csrfToken: props.csrfToken,
    checks: (parsed.checks as Array<Record<string, unknown>> | undefined) ?? null,
    claims: (parsed.claims as Array<Record<string, unknown>> | undefined) ?? null,
    facts: (parsed.facts as Array<Record<string, unknown>> | undefined) ?? null,
    skuRegistry: (parsed.sku_registry as Record<string, string[]> | undefined) ?? null,
    attempts: (parsed.attempts as Array<Record<string, unknown>> | undefined) ?? null,
    delivery: (parsed.delivery as Record<string, unknown> | undefined) ?? null,
    latencySamples: (parsed.latency_samples as number[] | undefined) ?? null,
    exportIds: (parsed.export_ids as string[] | undefined) ?? null,
    scopeId: props.scopeId,
    productId: selectedProductId.value || null,
  })
  busy.value = false
  report.value = outcome.data
  if (!outcome.ok) error.value = '导入的运行记录被拒绝（不合法）。'
}
</script>

<template>
  <section class="experiment-report" data-testid="experiment-report-panel">
    <h4>实验报告与业务验收结果</h4>
    <p class="meta">
      只读汇总验收用例与故障演练的运行记录、声明与事实的确定性核对、四个评测台与追踪台的公开报告面。
      任一硬性违规即整体不通过；目标值不是实测值；未执行的显示未测；可选模型辅助评分本轮未授权。
    </p>

    <div class="experiment-report-actions">
      <select v-model="selectedProductId" data-testid="experiment-report-product">
        <option value="">不定位商品</option>
        <option v-for="item in props.products" :key="item.product_id" :value="item.product_id">
          {{ item.internal_code }} · {{ item.name }}
        </option>
      </select>
      <button type="button" :disabled="busy" data-testid="experiment-report-load" @click="loadDefault">
        读取默认报告
      </button>
      <button type="button" data-testid="experiment-report-catalogue" @click="loadCatalogue">
        查看目录
      </button>
    </div>

    <textarea
      v-model="importText"
      rows="4"
      placeholder="可选：粘贴一份运行记录 JSON（checks / claims / facts / sku_registry / attempts / delivery / latency_samples）"
      data-testid="experiment-report-import"
    ></textarea>
    <button type="button" :disabled="busy" data-testid="experiment-report-submit" @click="submitImport">
      导入并核对
    </button>

    <p v-if="error" class="error" role="alert" data-testid="experiment-report-error">{{ error }}</p>

    <div v-if="catalogue" class="meta" data-testid="experiment-report-catalogue-body">
      <p>
        目录：验收用例与故障演练 {{ catalogue.acceptance?.length ?? 0 }} 条 ·
        硬性违规 {{ catalogue.hard_violations?.length ?? 0 }} 类 ·
        优化目标 {{ catalogue.targets?.length ?? 0 }} 项（目标值不是实测值）
      </p>
    </div>

    <div v-if="report" class="experiment-report-result" data-testid="experiment-report-result">
      <p class="meta" data-testid="experiment-report-verdict">
        整体结论：{{ verdict?.status_label ?? '—' }} ·
        硬性违规 {{ verdict?.hard_violation_count ?? 0 }} 次 ·
        {{ verdict?.reasons?.join('；') ?? '—' }}
      </p>
      <p class="meta" data-testid="experiment-report-denominator">
        分母：{{ acceptanceDenominator }} ·
        声明 {{ report.claims?.denominators?.total ?? 0 }} 条（客观 {{ report.claims?.denominators?.objective ?? 0 }}，高风险 {{ report.claims?.denominators?.high_risk ?? 0 }}）
      </p>

      <table data-testid="experiment-report-acceptance">
        <thead>
          <tr>
            <th>编号</th>
            <th>类型</th>
            <th>操作</th>
            <th>必须观察到</th>
            <th>状态</th>
            <th>观察</th>
            <th>违规</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="item in checkItems" :key="item.check_id">
            <td>{{ item.check_id }}</td>
            <td>{{ item.kind_label }}</td>
            <td>{{ item.title }}</td>
            <td>{{ item.must_observe }}</td>
            <td>{{ item.status_label }}</td>
            <td>{{ item.observed ?? '—' }}</td>
            <td>{{ item.violations.join('、') || '—' }}</td>
          </tr>
        </tbody>
      </table>

      <div v-if="violations.length" data-testid="experiment-report-violations">
        <p class="meta">硬性违规（任一出现即整体不通过）：</p>
        <table>
          <thead>
            <tr>
              <th>编码</th>
              <th>说明</th>
              <th>规则</th>
              <th>来源</th>
              <th>定位</th>
              <th>细节</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(item, index) in violations" :key="`${item.code}-${index}`">
              <td>{{ item.code }}</td>
              <td>{{ item.label }}</td>
              <td>{{ item.rule }}</td>
              <td>{{ item.source }}</td>
              <td>{{ item.check_id ?? item.claim_id ?? '—' }}</td>
              <td>{{ item.detail ?? '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else class="meta" data-testid="experiment-report-no-violations">
        本次记录里没有硬性违规；无法识别的违规编码：{{ report.violations?.unknown_violation_codes?.join('、') || '无' }}
      </p>

      <div v-if="claimItems.length" data-testid="experiment-report-claims">
        <p class="meta">声明分类（确定性检查；辅助评分未授权）：</p>
        <table>
          <thead>
            <tr>
              <th>声明</th>
              <th>风险</th>
              <th>分类</th>
              <th>引用事实</th>
              <th>理由</th>
              <th>辅助评分</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in claimItems" :key="item.claim_id">
              <td>{{ item.statement ?? item.claim_id }}</td>
              <td>{{ item.risk }}</td>
              <td>{{ item.classification_label }}</td>
              <td>{{ item.fact_ids.join('、') || '—' }}</td>
              <td>{{ item.reasons.join('；') }}</td>
              <td>{{ item.auxiliary_score_status }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="locatorEntries.length" data-testid="experiment-report-locator">
        <p class="meta">从错误声明跳回对应事实与历史 Trace：</p>
        <table>
          <thead>
            <tr>
              <th>声明</th>
              <th>分类</th>
              <th>对应事实</th>
              <th>缺失事实</th>
              <th>Trace</th>
              <th>导出记录</th>
              <th>回读报告</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="entry in locatorEntries" :key="entry.claim_id">
              <td>{{ entry.claim_id }}</td>
              <td>{{ entry.classification_label }}</td>
              <td>
                <span v-for="fact in entry.facts" :key="fact.fact_id">
                  {{ fact.fact_id }}（{{ fact.attribute ?? '—' }}={{ fact.value ?? '—' }}，范围 {{ fact.scope }}，{{ fact.confirmed ? '已确认' : '未确认' }}）
                </span>
              </td>
              <td>{{ entry.missing_fact_ids.join('、') || '—' }}</td>
              <td>{{ sourceLabel(entry.trace) }}</td>
              <td>{{ sourceLabel(entry.downloads) }}</td>
              <td>{{ entry.readbacks.length ? entry.readbacks.map(sourceLabel).join('；') : '未提供导出标识' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <table data-testid="experiment-report-targets">
        <thead>
          <tr>
            <th>指标</th>
            <th>目标值（不是实测值）</th>
            <th>实测</th>
            <th>分子 / 分母</th>
            <th>来源</th>
          </tr>
        </thead>
        <tbody>
          <template v-for="target in targets" :key="target.metric">
            <tr v-if="!target.measured.length">
              <td>{{ target.label }}</td>
              <td>{{ ratioLabel(target.target_value) }}</td>
              <td>未测</td>
              <td>—</td>
              <td>{{ target.measured_reason ?? '—' }}</td>
            </tr>
            <tr
              v-for="(entry, index) in target.measured"
              :key="`${target.metric}-${index}`"
            >
              <td>{{ target.label }}</td>
              <td>{{ ratioLabel(target.target_value) }}</td>
              <td>{{ entry.status === 'measured' ? ratioLabel(entry.value) : '未测' }}</td>
              <td>{{ entry.numerator ?? '—' }} / {{ entry.denominator ?? '—' }}</td>
              <td>{{ entry.source }} · {{ entry.variant_id ?? entry.strategy_id ?? '—' }} · {{ entry.split ?? '—' }}</td>
            </tr>
          </template>
        </tbody>
      </table>

      <table data-testid="experiment-report-cost">
        <thead>
          <tr>
            <th>费用类别</th>
            <th>币种</th>
            <th>价格日期</th>
            <th>金额</th>
            <th>尝试数</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="group in costGroups" :key="`${group.kind}-${group.currency}-${group.price_date}`">
            <td>{{ group.kind_label }}</td>
            <td>{{ group.currency ?? '—' }}</td>
            <td>{{ group.price_date ?? '—' }}</td>
            <td>{{ group.amount ?? '未知（不填零）' }}</td>
            <td>{{ group.attempt_count }}</td>
          </tr>
          <tr v-if="!costGroups.length">
            <td colspan="5">
              没有已知费用；未知尝试 {{ report.cost?.unknown_attempt_count ?? 0 }} 次，回放 {{ report.cost?.replay_attempt_count ?? 0 }} 次。
            </td>
          </tr>
        </tbody>
      </table>
      <p class="meta" data-testid="experiment-report-delivery">
        成功款 {{ delivery?.succeeded_products ?? 0 }} · 失败款 {{ delivery?.failed_products ?? 0 }} ·
        未知费用 {{ delivery?.unknown_attempt_count ?? 0 }} 笔 ·
        每成功款均值：{{ delivery?.average_computed ? '已计算' : delivery?.average_not_computed_reason ?? '—' }}
      </p>
      <p class="meta" data-testid="experiment-report-latency">
        延迟 P50 {{ msLabel(latency?.p50_ms) }} · P95 {{ msLabel(latency?.p95_ms) }} ·
        样本 {{ latency?.sample_count ?? 0 }} 个 · {{ latency?.reason ?? latency?.method ?? '—' }}
      </p>
      <p class="meta" data-testid="experiment-report-revisions">
        人工修订：{{ report.human_revisions?.available ? `${report.human_revisions.decision_count} 条` : `未测（${report.human_revisions?.reason ?? '—'}）` }}
      </p>
      <p class="meta" data-testid="experiment-report-auxiliary">
        可选模型辅助评分（{{ auxiliary?.model ?? '—' }}）：{{ auxiliary?.status ?? '—' }} ·
        授权 {{ auxiliary?.authorized ? '是' : '否' }} · 写工具 {{ (auxiliary?.write_tools as string[] | undefined)?.length ?? 0 }} 个 ·
        人工抽检 {{ auxiliary?.human_spot_check ?? '—' }} ·
        能否代替确定性检查：{{ auxiliary?.replaces_deterministic_checks ? '能' : '不能' }}
      </p>

      <div data-testid="experiment-report-untested">
        <p class="meta">未测项：</p>
        <ul>
          <li v-for="item in untested" :key="item.item">{{ item.item }} —— {{ item.reason }}</li>
        </ul>
      </div>

      <p class="meta" data-testid="experiment-report-digest">
        独立数据集摘要 {{ report.independent_digest ?? '—' }} · 报告摘要 {{ report.digest ?? '—' }}
      </p>
    </div>
  </section>
</template>

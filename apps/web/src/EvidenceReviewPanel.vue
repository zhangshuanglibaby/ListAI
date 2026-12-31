<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  fetchEvidenceReviewQueue,
  fetchEvidenceReviewWorkspace,
  openEvidenceReviewSession,
  submitEvidenceReviewDecision,
  type EvidenceReviewDecisionResult,
  type EvidenceReviewQueue,
  type EvidenceReviewWorkspace,
  type ReviewCandidateView,
  type ReviewEvidenceEntry,
  type ReviewFilters,
  type ReviewIssueState,
  type ReviewUnsubmittedDraft,
} from './api'

const props = defineProps<{
  productId: string
  scopeId: string
  csrfToken: string
  skus: unknown[]
  threadId?: string
}>()

const DECISION_LABELS: Record<string, string> = {
  accept: '采纳',
  correct: '修正',
  wait: '等待补充',
  reject: '驳回',
  dismiss: '忽略',
  recheck: '复查',
}

const threadId = ref(props.threadId ?? '')
const busy = ref(false)
const error = ref('')
const message = ref('')
const queue = ref<EvidenceReviewQueue | null>(null)
const workspace = ref<EvidenceReviewWorkspace | null>(null)
const selectedIssueKey = ref('')
const selectedCandidateId = ref('')

// 筛选：处理后保持不变，并用于定位下一项。
const levelFilter = ref('')
const categoryFilter = ref('')
const statusFilter = ref('')

// 决定表单
const decision = ref('accept')
const reason = ref('')
const correctedValue = ref('')
const correctedUnit = ref('')
const correctedCaliber = ref('')
const correctedScope = ref('')
const recheckPassed = ref<'' | 'true' | 'false'>('')

// 旧页冲突时保留的未提交内容
const draft = ref<ReviewUnsubmittedDraft | null>(null)
const staleRevision = ref<number | null>(null)
const lastResult = ref<EvidenceReviewDecisionResult | null>(null)

// 窄屏可折叠
const evidenceOpen = ref(true)
const candidatesOpen = ref(true)
const issuesOpen = ref(true)

const filters = computed<ReviewFilters>(() => ({
  level: levelFilter.value || null,
  category: categoryFilter.value || null,
  product_id: props.productId || null,
  status: statusFilter.value || null,
}))

const evidenceColumn = computed<ReviewEvidenceEntry[]>(
  () => workspace.value?.columns.evidence ?? [],
)
const candidateColumn = computed<ReviewCandidateView[]>(
  () => workspace.value?.columns.candidates ?? [],
)
const issueColumn = computed<ReviewIssueState[]>(
  () => workspace.value?.columns.issues ?? [],
)
const queueItems = computed<ReviewIssueState[]>(() => queue.value?.items ?? [])
const currentIssue = computed<ReviewIssueState | null>(() => {
  const key = selectedIssueKey.value
  if (!key) return null
  return issueColumn.value.find((item) => item.issue_key === key) ?? null
})
const revision = computed(() => workspace.value?.profile.revision ?? 0)
const focus = computed(() => workspace.value?.focus ?? null)

function applyDraft(source: ReviewUnsubmittedDraft) {
  // 旧页冲突：未提交内容必须保留，用户可以在最新修订上重新提交。
  draft.value = source
  if (typeof source.decision === 'string') decision.value = source.decision
  if (typeof source.reason === 'string') reason.value = source.reason
  if (typeof source.corrected_value === 'string') correctedValue.value = source.corrected_value
  if (typeof source.corrected_unit === 'string') correctedUnit.value = source.corrected_unit
  if (typeof source.corrected_caliber === 'string') {
    correctedCaliber.value = source.corrected_caliber
  }
  if (typeof source.corrected_scope === 'string') correctedScope.value = source.corrected_scope
  if (source.recheck_passed === true) recheckPassed.value = 'true'
  if (source.recheck_passed === false) recheckPassed.value = 'false'
}

async function loadQueue() {
  const listed = await fetchEvidenceReviewQueue({
    scopeId: props.scopeId || null,
    level: levelFilter.value || null,
    category: categoryFilter.value || null,
    productId: props.productId || null,
    status: statusFilter.value || null,
  })
  if (!listed.ok) {
    queue.value = null
    return
  }
  queue.value = listed.data
}

async function loadWorkspace() {
  if (!threadId.value) {
    error.value = '请先填写 #21 工作流线程标识。'
    return
  }
  busy.value = true
  const detail = await fetchEvidenceReviewWorkspace({
    productId: props.productId,
    threadId: threadId.value,
    scopeId: props.scopeId || null,
    issueKey: selectedIssueKey.value || null,
    candidateId: selectedCandidateId.value || null,
    level: levelFilter.value || null,
    category: categoryFilter.value || null,
    status: statusFilter.value || null,
  })
  busy.value = false
  if (!detail.ok) {
    error.value = `读取证据工作区失败：${detail.message}`
    return
  }
  workspace.value = detail.data
  if (!selectedCandidateId.value && detail.data.focus) {
    selectedCandidateId.value = detail.data.focus.candidate_id
  }
}

async function openSession() {
  if (busy.value) return
  if (!threadId.value) {
    error.value = '请先填写 #21 工作流线程标识。'
    return
  }
  busy.value = true
  error.value = ''
  const outcome = await openEvidenceReviewSession({
    productId: props.productId,
    threadId: threadId.value,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = `${outcome.code}：${outcome.message}`
    return
  }
  message.value = `已登记 ${outcome.data.opened_count} 条待核实问题。`
  await loadQueue()
  await loadWorkspace()
}

async function refresh() {
  if (busy.value) return
  error.value = ''
  await loadQueue()
  await loadWorkspace()
}

async function selectIssue(issueKey: string) {
  selectedIssueKey.value = issueKey
  selectedCandidateId.value = ''
  await loadWorkspace()
}

async function selectCandidate(candidateId: string) {
  selectedCandidateId.value = candidateId
  await loadWorkspace()
}

async function submit() {
  if (busy.value) return
  if (!selectedIssueKey.value) {
    error.value = '请先在右栏选择一条待核实问题。'
    return
  }
  if (!reason.value.trim()) {
    error.value = '每条决定都必须记录理由。'
    return
  }
  busy.value = true
  error.value = ''
  message.value = ''
  const outcome = await submitEvidenceReviewDecision({
    productId: props.productId,
    threadId: threadId.value,
    issueKey: selectedIssueKey.value,
    decision: decision.value,
    reason: reason.value,
    expectedRevision: revision.value,
    candidateId: selectedCandidateId.value || null,
    correctedValue: correctedValue.value || null,
    correctedUnit: correctedUnit.value || null,
    correctedCaliber: correctedCaliber.value || null,
    correctedScope: correctedScope.value || null,
    recheckPassed:
      recheckPassed.value === '' ? null : recheckPassed.value === 'true' ? true : false,
    filters: filters.value,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    if (outcome.code === 'STALE_REVISION') {
      // 旧页写入冲突：保留未提交内容，不清空表单。
      staleRevision.value = outcome.currentRevision ?? null
      if (outcome.unsubmitted) applyDraft(outcome.unsubmitted)
      error.value = `${outcome.message}（最新修订 ${outcome.currentRevision ?? '未知'}，本页内容未提交且已保留）`
      return
    }
    error.value = `${outcome.code}：${outcome.message}`
    return
  }
  draft.value = null
  staleRevision.value = null
  lastResult.value = outcome.data
  message.value = `${outcome.data.decision_label}已保存：问题状态 ${outcome.data.issue?.status_label ?? '—'}，档案修订 ${outcome.data.revision}。`
  // 审核后保持筛选并定位下一项。
  await loadQueue()
  selectedIssueKey.value = outcome.data.next?.issue_key ?? ''
  selectedCandidateId.value = ''
  reason.value = ''
  correctedValue.value = ''
  correctedUnit.value = ''
  correctedCaliber.value = ''
  correctedScope.value = ''
  recheckPassed.value = ''
  await loadWorkspace()
}

watch(
  () => `${props.productId}|${props.scopeId}`,
  () => {
    workspace.value = null
    queue.value = null
    selectedIssueKey.value = ''
    selectedCandidateId.value = ''
    error.value = ''
    message.value = ''
    draft.value = null
    staleRevision.value = null
  },
)

watch(
  () => props.threadId,
  (value) => {
    if (value) threadId.value = value
  },
)
</script>

<template>
  <section class="evidence-review" data-testid="evidence-review">
    <h4>证据工作区</h4>
    <p class="meta">
      左栏用单元格高亮或图片标注定位证据，中栏展示候选值与生效范围，右栏展示问题与可执行操作。
      确认只能由人完成：机器、模型与工作流都不会替你确认任何事实。
    </p>

    <div class="controls">
      <label>
        工作流线程标识
        <input v-model="threadId" data-testid="review-thread" />
      </label>
      <div class="actions">
        <button
          type="button"
          :disabled="busy"
          data-testid="review-open-session"
          @click="openSession"
        >
          登记待核实问题
        </button>
        <button
          type="button"
          :disabled="busy"
          data-testid="review-refresh"
          @click="refresh"
        >
          刷新工作区
        </button>
      </div>
    </div>

    <div class="filters" data-testid="review-filters">
      <label>
        级别
        <select v-model="levelFilter" data-testid="review-filter-level">
          <option value="">全部级别</option>
          <option value="blocking">阻断</option>
          <option value="warning">警告</option>
          <option value="advisory">建议</option>
        </select>
      </label>
      <label>
        类型
        <select v-model="categoryFilter" data-testid="review-filter-category">
          <option value="">全部类型</option>
          <option
            v-for="item in queue?.categories ?? []"
            :key="item.category"
            :value="item.category"
          >
            {{ item.label }}
          </option>
        </select>
      </label>
      <label>
        状态
        <select v-model="statusFilter" data-testid="review-filter-status">
          <option value="">全部状态</option>
          <option
            v-for="item in queue?.statuses ?? []"
            :key="item.status"
            :value="item.status"
          >
            {{ item.label }}
          </option>
        </select>
      </label>
      <p class="meta" data-testid="review-counts">
        待审 {{ queue?.counts.open ?? 0 }} · 阻断 {{ queue?.counts.blocking_open ?? 0 }} ·
        已确认事实 {{ queue?.counts.confirmed_facts ?? 0 }} ·
        待复核事实 {{ queue?.counts.facts_needing_recheck ?? 0 }}
      </p>
    </div>

    <p v-if="error" class="error" role="alert" data-testid="review-error">{{ error }}</p>
    <p v-if="message" class="meta" data-testid="review-message">{{ message }}</p>

    <div v-if="draft" class="draft" data-testid="review-draft">
      <p class="warning">本页已过期，未提交内容已保留：</p>
      <p class="meta">
        决定 {{ DECISION_LABELS[draft.decision ?? ''] ?? draft.decision }} ·
        修正值 {{ draft.corrected_value ?? '—' }} {{ draft.corrected_unit ?? '' }} ·
        口径 {{ draft.corrected_caliber ?? '—' }} · 理由 {{ draft.reason ?? '—' }}
      </p>
      <p v-if="staleRevision !== null" class="meta">服务端最新修订：{{ staleRevision }}</p>
    </div>

    <div v-if="workspace" class="result" data-testid="review-result">
      <p class="status" data-testid="review-profile">
        档案状态：<strong>{{ workspace.profile.profile_status_label }}</strong>
        · 修订 {{ workspace.profile.revision }}
        · 线程 <code>{{ workspace.thread_id }}</code>
      </p>
      <p class="guarantees" data-testid="review-guarantees">
        事实已确认：{{ workspace.guarantees.facts_confirmed ? '是' : '否' }} ·
        自动确认：{{ workspace.guarantees.auto_confirm ? '是' : '否' }} ·
        机器可确认：{{ workspace.guarantees.machine_may_confirm ? '是' : '否' }} ·
        刊登已获批：{{ workspace.guarantees.listing_approved ? '是' : '否' }} ·
        导出已获批：{{ workspace.guarantees.approved_for_export ? '是' : '否' }}
      </p>

      <div class="columns" data-testid="review-columns">
        <!-- 左栏：证据 -->
        <div class="column" data-testid="review-column-evidence">
          <button
            type="button"
            class="collapse"
            data-testid="review-toggle-evidence"
            @click="evidenceOpen = !evidenceOpen"
          >
            证据（{{ evidenceColumn.length }}）{{ evidenceOpen ? '▾' : '▸' }}
          </button>
          <ul v-if="evidenceOpen" class="plain-list">
            <li v-for="item in evidenceColumn" :key="item.evidence_id">
              <strong>{{ item.role === 'focus' ? '选定规格' : '对照' }}</strong>
              · {{ item.source_kind ?? '—' }}
              <span v-if="item.locator" class="meta">
                · 定位 {{ JSON.stringify(item.locator) }}
              </span>
              <span v-if="item.region_available" class="meta">
                · 图片区域 {{ JSON.stringify(item.region) }}
              </span>
              <span v-else class="meta">· 无图片坐标，显示原图与证据文字</span>
              <span v-if="item.quote" class="meta">· 「{{ item.quote }}」</span>
            </li>
          </ul>
        </div>

        <!-- 中栏：候选 -->
        <div class="column" data-testid="review-column-candidates">
          <button
            type="button"
            class="collapse"
            data-testid="review-toggle-candidates"
            @click="candidatesOpen = !candidatesOpen"
          >
            候选（{{ candidateColumn.length }}）{{ candidatesOpen ? '▾' : '▸' }}
          </button>
          <ul v-if="candidatesOpen" class="plain-list">
            <li v-for="item in candidateColumn" :key="item.candidate_id">
              <button
                type="button"
                class="link"
                :data-testid="`review-candidate-${item.candidate_id}`"
                @click="selectCandidate(item.candidate_id)"
              >
                {{ item.label ?? item.attribute }} · {{ item.value }}{{ item.unit ?? '' }}
              </button>
              <span class="meta">
                · 口径 {{ item.caliber_label ?? item.caliber }} · 范围
                {{ item.scope_label ?? item.scope }} ·
                {{ item.role === 'focus' ? '选定规格' : '仅作对照' }} ·
                已确认 {{ item.confirmed ? '是' : '否' }}
              </span>
            </li>
          </ul>
        </div>

        <!-- 右栏：问题与可执行操作 -->
        <div class="column" data-testid="review-column-issues">
          <button
            type="button"
            class="collapse"
            data-testid="review-toggle-issues"
            @click="issuesOpen = !issuesOpen"
          >
            问题（{{ issueColumn.length }}）{{ issuesOpen ? '▾' : '▸' }}
          </button>
          <ul v-if="issuesOpen" class="plain-list">
            <li v-for="item in issueColumn" :key="item.issue_key">
              <button
                type="button"
                class="link"
                :data-testid="`review-issue-${item.issue_key}`"
                @click="selectIssue(item.issue_key)"
              >
                {{ item.level_label }} · {{ item.code }}
              </button>
              <span class="meta">
                · {{ item.status_label }} · 第 {{ item.occurrence }} 次出现 ·
                {{ item.blocking ? '阻断' : '非阻断' }}
              </span>
              <p class="meta">{{ item.issue_reason }}</p>
            </li>
          </ul>
        </div>
      </div>

      <p v-if="focus" class="meta" data-testid="review-focus">
        选定规格：{{ focus.label ?? focus.attribute }} {{ focus.value }}{{ focus.unit ?? '' }}
        · 口径 {{ focus.caliber_label ?? focus.caliber }} · 范围
        {{ focus.scope_label ?? focus.scope }} · 适用 SKU {{ focus.applicable_sku_ids.join('、') || '—' }}
        · 对照候选 {{ focus.contrast_candidate_ids.length }} 个
      </p>

      <div class="decision" data-testid="review-decision-form">
        <h5>保存决定</h5>
        <p v-if="currentIssue" class="meta" data-testid="review-current-issue">
          当前问题：{{ currentIssue.level_label }} · {{ currentIssue.code }} ·
          {{ currentIssue.status_label }} · 复查要求：{{ currentIssue.recheck ?? '—' }}
        </p>
        <label>
          决定
          <select v-model="decision" data-testid="review-decision">
            <option v-for="key in workspace.decisions_available" :key="key" :value="key">
              {{ DECISION_LABELS[key] ?? key }}
            </option>
          </select>
        </label>
        <label v-if="decision === 'correct'">
          修正取值
          <input v-model="correctedValue" data-testid="review-corrected-value" />
        </label>
        <label v-if="decision === 'correct'">
          修正单位
          <input v-model="correctedUnit" data-testid="review-corrected-unit" />
        </label>
        <label v-if="decision === 'correct'">
          修正口径
          <input v-model="correctedCaliber" data-testid="review-corrected-caliber" />
        </label>
        <label v-if="decision === 'correct'">
          修正适用范围
          <input v-model="correctedScope" data-testid="review-corrected-scope" />
        </label>
        <label v-if="decision === 'recheck'">
          复查结论
          <select v-model="recheckPassed" data-testid="review-recheck">
            <option value="">请选择</option>
            <option value="true">通过</option>
            <option value="false">不通过</option>
          </select>
        </label>
        <label>
          理由（必填）
          <textarea v-model="reason" rows="2" data-testid="review-reason"></textarea>
        </label>
        <p class="meta">等待补充不等于解决；阻断项只能通过复查消除；可忽略的警告必须写理由。</p>
        <button
          type="button"
          :disabled="busy || !selectedIssueKey"
          data-testid="review-submit"
          @click="submit"
        >
          {{ busy ? '保存中…' : '保存决定' }}
        </button>
      </div>

      <div v-if="lastResult" class="last" data-testid="review-last">
        <p class="meta">
          上次决定：{{ lastResult.decision_label }} ·
          {{ lastResult.applied ? '已生效' : '重放，未重复生效' }} ·
          修订 {{ lastResult.previous_revision }} → {{ lastResult.revision }} ·
          剩余待审 {{ lastResult.remaining }}
        </p>
        <p v-if="lastResult.fact" class="meta" data-testid="review-last-fact">
          已确认事实：{{ lastResult.fact.attribute }} / {{ lastResult.fact.caliber_label }} /
          {{ lastResult.fact.value }}{{ lastResult.fact.unit ?? '' }} ·
          范围 {{ lastResult.fact.scope_label }}
        </p>
        <p v-if="lastResult.resume_intent" class="meta">
          待恢复意图：{{ lastResult.resume_intent.status }} · {{ lastResult.resume_intent.reason }}
        </p>
      </div>

      <h5>已确认事实（{{ workspace.facts.length }}）</h5>
      <ul class="plain-list" data-testid="review-facts">
        <li v-for="fact in workspace.facts" :key="fact.fact_id">
          {{ fact.attribute }} · {{ fact.caliber_label }} · {{ fact.value }}{{ fact.unit ?? '' }}
          · 范围 {{ fact.scope_label }} · 已确认 {{ fact.confirmed ? '是' : '否' }}
          <span v-if="fact.needs_recheck" class="warning">· 待复核</span>
        </li>
      </ul>
    </div>
  </section>
</template>

<style scoped>
.evidence-review {
  border: 1px solid #d8dee9;
  border-radius: 6px;
  padding: 12px 16px;
  margin: 12px 0;
}

.controls,
.filters,
.decision {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 12px;
}

.filters {
  flex-direction: row;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 12px;
}

.actions {
  display: flex;
  gap: 8px;
}

.meta {
  color: #5a6577;
  font-size: 12px;
}

.status {
  font-size: 13px;
}

.warning {
  color: #8a6100;
}

.error {
  color: #a4262c;
}

.guarantees {
  font-size: 12px;
  color: #333;
}

.draft {
  border: 1px dashed #c9a227;
  border-radius: 4px;
  padding: 8px;
  margin-bottom: 12px;
}

.columns {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

.column {
  border: 1px solid #e5e9f0;
  border-radius: 4px;
  padding: 8px;
  min-width: 0;
}

.collapse {
  background: none;
  border: none;
  padding: 0;
  font-weight: 600;
  cursor: pointer;
  text-align: left;
}

.link {
  background: none;
  border: none;
  padding: 0;
  color: #1c5fb8;
  cursor: pointer;
  text-align: left;
}

.plain-list {
  list-style: none;
  padding-left: 0;
  font-size: 12px;
}

/* 窄屏：证据面板可折叠，三栏改为单列。 */
@media (max-width: 900px) {
  .columns {
    grid-template-columns: 1fr;
  }
}
</style>

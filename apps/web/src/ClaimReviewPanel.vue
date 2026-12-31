<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  fetchClaimReviewState,
  submitClaimReviewDecision,
  type ClaimReviewCheck,
  type ClaimReviewFinding,
  type ClaimReviewRecord,
  type ClaimReviewState,
  type ClaimReviewVerification,
} from './api'

const props = defineProps<{
  productId: string
  scopeId: string
  csrfToken: string
  skus: unknown[]
  listingId?: string
}>()

const busy = ref(false)
const error = ref('')
const message = ref('')
const state = ref<ClaimReviewState | null>(null)
const selectedVersion = ref<number | null>(null)
const returnReason = ref('')
const warningReasons = ref<Record<string, string>>({})

const review = computed<ClaimReviewVerification | null>(() => state.value?.review ?? null)
const records = computed<ClaimReviewRecord[]>(() => state.value?.records ?? [])
const queue = computed(() => state.value?.queue ?? null)
const guarantees = computed(() => state.value?.guarantees ?? null)
const rules = computed(() => state.value?.rules ?? [])

const blockingFindings = computed<ClaimReviewFinding[]>(() => review.value?.blocking ?? [])
const warningFindings = computed<ClaimReviewFinding[]>(() => review.value?.warnings ?? [])
const advisoryFindings = computed<ClaimReviewFinding[]>(() => review.value?.advisories ?? [])
const checks = computed<ClaimReviewCheck[]>(() => review.value?.checks ?? [])

const canApprove = computed(
  () =>
    !!review.value &&
    review.value.blocking_count === 0 &&
    review.value.required_checks_passed,
)

function checkLabel(check: ClaimReviewCheck): string {
  return `${check.label} · ${check.passed ? '通过' : '未通过'} · ${check.rule}（${check.rule_source} ${check.rule_version}）`
}

function itemText(item: Record<string, unknown>): string {
  const parts: string[] = []
  for (const [key, value] of Object.entries(item)) {
    if (value === null || value === undefined || value === '') continue
    parts.push(`${key}=${Array.isArray(value) ? value.join('/') : String(value)}`)
  }
  return parts.join(' · ')
}

async function load(): Promise<void> {
  if (!props.productId) return
  const listed = await fetchClaimReviewState({
    productId: props.productId,
    revisionVersion: selectedVersion.value,
    listingId: props.listingId ?? null,
    scopeId: props.scopeId || null,
  })
  if (!listed.ok) {
    error.value = listed.message
    return
  }
  error.value = ''
  state.value = listed.data
  const versions = listed.data.queue.items.map((item) => item.version)
  if (selectedVersion.value === null && versions.length) {
    selectedVersion.value = versions[versions.length - 1]
  }
  const next: Record<string, string> = {}
  for (const item of listed.data.review?.warnings ?? []) {
    next[item.finding_id] = warningReasons.value[item.finding_id] ?? ''
  }
  warningReasons.value = next
}

async function submit(decision: 'submit' | 'return' | 'approve'): Promise<void> {
  if (busy.value || !review.value) return
  busy.value = true
  message.value = ''
  const outcome = await submitClaimReviewDecision({
    productId: props.productId,
    decision,
    expectedVersion: review.value.current_version ?? review.value.revision.version,
    revisionVersion: review.value.revision.version,
    listingId: props.listingId ?? null,
    scopeId: props.scopeId || null,
    reason: decision === 'return' ? returnReason.value : null,
    warningReasons: decision === 'approve' ? warningReasons.value : null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.message
    // 服务端拒绝时原样回显核验结论：阻断项、失败的必检与缺理由的警告。
    if (outcome.review) {
      state.value = state.value ? { ...state.value, review: outcome.review } : state.value
    }
    return
  }
  error.value = ''
  message.value = outcome.data.replayed
    ? '同一决定重放：返回原记录，未产生第二条审批记录。'
    : `已记录：${outcome.data.record.decision_label}`
  returnReason.value = ''
  await load()
}

watch(
  () => [props.productId, props.scopeId, props.listingId],
  () => {
    selectedVersion.value = null
    void load()
  },
  { immediate: true },
)

watch(selectedVersion, () => {
  void load()
})
</script>

<template>
  <section class="claim-review" data-testid="claim-review-panel">
    <h4>声明核验与审批</h4>
    <p class="meta">
      逐条查看标题、正文和卖点中的声明及依据；修正阻断问题后，对指定刊登版本提交、退回或批准。
      批准绑定当前事实、刊登、规则版本和完整变体集合，任一变化后旧批准失效。
    </p>

    <p v-if="error" class="error" data-testid="claim-review-error">{{ error }}</p>
    <p v-if="message" class="message" data-testid="claim-review-message">{{ message }}</p>

    <div v-if="queue" class="queue" data-testid="claim-review-queue">
      <p class="meta">列表状态（待更新 / 待审 / 合格）：</p>
      <ul class="plain-list">
        <li v-for="item in queue.items" :key="item.revision_id">
          v{{ item.version }} · {{ item.state_label }}
          <span v-if="item.approval_currency && !item.approval_currency.current">
            · 漂移维度：{{ item.approval_currency.drift_dimensions.join('、') }}
          </span>
        </li>
        <li v-if="!queue.items.length" class="meta">还没有可审的修订版本。</li>
      </ul>
    </div>

    <div v-if="review" class="verification" data-testid="claim-review-verification">
      <p class="meta">
        被审版本 v{{ review.revision.version }}（当前 v{{ review.current_version ?? '—' }}）·
        事实修订 {{ review.context.fact_revision }} · 刊登修订
        {{ review.context.listing_revision }} · 规则集 {{ review.context.rule_set_version }} ·
        阻断 {{ review.blocking_count }} · 警告 {{ review.warning_count }} · 建议
        {{ review.advisory_count }} · 评分 {{ review.score }}（仅影响建议）
      </p>

      <div class="form">
        <label>
          审哪一版
          <select v-model.number="selectedVersion" data-testid="claim-review-version">
            <option
              v-for="item in queue?.items ?? []"
              :key="item.revision_id"
              :value="item.version"
            >
              v{{ item.version }}
            </option>
          </select>
        </label>
        <button type="button" :disabled="busy" data-testid="claim-review-reload" @click="load">
          重新核验
        </button>
      </div>

      <p class="meta">程序核对（必检失败不能靠评分放行）：</p>
      <ul class="plain-list" data-testid="claim-review-checks">
        <li v-for="check in checks" :key="check.check">
          {{ checkLabel(check) }}
          <ul v-if="!check.passed && check.items.length" class="plain-list">
            <li v-for="(item, index) in check.items" :key="index">
              {{ itemText(item as Record<string, unknown>) }}
            </li>
          </ul>
        </li>
      </ul>

      <p class="meta">语义核验（保留片段、事实 ID 与理由）：</p>
      <ul class="plain-list" data-testid="claim-review-findings">
        <li v-for="item in review.findings" :key="item.finding_id">
          {{ item.field_label }} #{{ item.position }} · {{ item.classification_label }} ·
          {{ item.level_label }} · {{ item.rule }}（{{ item.rule_source }}
          {{ item.rule_version }}）
          <br />
          片段：「{{ item.text }}」
          <br />
          事实 ID：{{ item.fact_ids.length ? item.fact_ids.join('、') : '—' }}
          <br />
          理由：{{ item.reason }}
        </li>
      </ul>

      <div v-if="warningFindings.length" class="warnings" data-testid="claim-review-warnings">
        <p class="meta">警告必须记录理由后才能继续：</p>
        <div v-for="item in warningFindings" :key="item.finding_id" class="statement">
          <p class="meta">{{ item.finding_id }} · {{ item.reason }}</p>
          <textarea
            v-model="warningReasons[item.finding_id]"
            rows="2"
            :data-testid="`claim-review-warning-reason-${item.finding_id}`"
          ></textarea>
        </div>
      </div>

      <p v-if="blockingFindings.length" class="error" data-testid="claim-review-blocking">
        存在 {{ blockingFindings.length }} 条阻断项：后端会拒绝批准，修正后重新核验。
      </p>
      <p v-if="advisoryFindings.length" class="meta">
        {{ advisoryFindings.length }} 条建议（COPY_STYLE）：可跳过，不影响放行。
      </p>

      <div class="form">
        <button
          type="button"
          :disabled="busy"
          data-testid="claim-review-submit"
          @click="submit('submit')"
        >
          提交核验
        </button>
        <button
          type="button"
          :disabled="busy"
          data-testid="claim-review-approve"
          @click="submit('approve')"
        >
          批准
        </button>
      </div>
      <p v-if="!canApprove" class="meta" data-testid="claim-review-approve-note">
        当前存在阻断项或必检未通过：批准按钮只是提示，后端同样会拒绝。
      </p>

      <div class="form">
        <label class="grow">
          退回原因（退回必须记录）
          <input
            v-model="returnReason"
            type="text"
            data-testid="claim-review-return-reason"
          />
        </label>
        <button
          type="button"
          :disabled="busy"
          data-testid="claim-review-return"
          @click="submit('return')"
        >
          退回
        </button>
      </div>
    </div>

    <p class="meta">规则来源与版本（可查）：</p>
    <ul class="plain-list" data-testid="claim-review-rules">
      <li v-for="rule in rules" :key="rule.rule">
        {{ rule.rule }} · {{ rule.source }} · {{ rule.version }} · {{ rule.declared_level_label }} ·
        {{ rule.summary }}
      </li>
    </ul>

    <p class="meta">审批记录（只追加，旧审记录保留）：</p>
    <ul class="plain-list" data-testid="claim-review-records">
      <li v-for="item in records" :key="item.review_id">
        v{{ item.revision_version }} · {{ item.decision_label }} · 批准：{{
          item.approved ? '是' : '否'
        }}
        · 阻断 {{ item.blocking_count }} / 警告 {{ item.warning_count }} ·
        {{ item.reason ?? '—' }} · {{ item.created_at ?? '' }}
      </li>
      <li v-if="!records.length" class="meta">还没有审批记录。</li>
    </ul>

    <p v-if="guarantees" class="meta" data-testid="claim-review-guarantees">
      机器可批准：{{ guarantees.machine_may_approve ? '允许' : '禁止' }} · 机器可确认事实：{{
        guarantees.machine_may_confirm ? '允许' : '禁止'
      }}
      · 后端拒绝绕过阻断：{{ guarantees.backend_refuses_blocked_approval ? '是' : '否' }} ·
      评分可放行阻断：{{ guarantees.score_cannot_clear_blocking ? '否' : '是' }} ·
      记录只追加：{{ guarantees.records_append_only ? '是' : '否' }} · 可导出批准：{{
        guarantees.approved_for_export ? '是' : '否'
      }}
    </p>
  </section>
</template>

<style scoped>
.claim-review {
  border: 1px solid #e5e9f0;
  border-radius: 4px;
  padding: 12px;
  margin-bottom: 16px;
}

.meta {
  font-size: 12px;
  color: #555;
}

.error {
  color: #b3261e;
  font-size: 12px;
}

.message {
  color: #1c5fb8;
  font-size: 12px;
}

.form {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: flex-end;
  margin-bottom: 12px;
}

.grow {
  flex: 1 1 240px;
}

.queue,
.verification,
.warnings {
  border: 1px solid #e5e9f0;
  border-radius: 4px;
  padding: 8px;
  margin-bottom: 12px;
}

.statement {
  margin-bottom: 8px;
}

.statement textarea {
  width: 100%;
  font-size: 12px;
}

.plain-list {
  list-style: none;
  padding-left: 0;
  font-size: 12px;
}
</style>

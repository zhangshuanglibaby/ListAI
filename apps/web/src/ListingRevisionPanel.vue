<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  compareListingRevisions,
  decideListingRevisionCandidate,
  editListingRevision,
  fetchListingGenerationState,
  fetchListingRevisionState,
  requestListingRevisionRegeneration,
  runListingRevisionRegeneration,
  seedListingRevision,
  type ListingRevision,
  type ListingRevisionCandidate,
  type ListingRevisionCompare,
  type ListingRevisionStatement,
  type ListingRevisionState,
} from './api'

const props = defineProps<{
  productId: string
  scopeId: string
  csrfToken: string
  skus: unknown[]
  listingId?: string
}>()

const FIELD_LABELS: Record<string, string> = {
  title: '标题',
  body: '正文',
  bullets: '卖点',
}

const EVENT_LABELS: Record<string, string> = {
  revision_created: '建立手稿',
  manual_edit_applied: '人工逐字段编辑',
  regeneration_requested: '重生成已受理',
  regeneration_resolved: '候选已就绪',
  regeneration_rejected: '候选越界或残缺，已拒绝',
  regeneration_failed: '重生成执行失败',
  regeneration_stale: '迟到候选作废',
  candidate_adopted: '采纳候选并产生新修订',
  candidate_discarded: '未采纳，手稿保留',
  candidate_conflict: '并发冲突，草稿保留',
}

const EDITABLE_FIELDS = ['title', 'body', 'bullets'] as const
type EditableField = (typeof EDITABLE_FIELDS)[number]

const busy = ref(false)
const error = ref('')
const message = ref('')
const state = ref<ListingRevisionState | null>(null)
const draftId = ref('')
const editField = ref<EditableField>('bullets')
const editStatements = ref<ListingRevisionStatement[]>([])
const regenField = ref<EditableField>('title')
const regenStyle = ref('neutral')
const leftVersion = ref<number | null>(null)
const rightVersion = ref<number | null>(null)
const compared = ref<ListingRevisionCompare | null>(null)

const revisions = computed<ListingRevision[]>(() => state.value?.revisions ?? [])
const current = computed<ListingRevision | null>(() => state.value?.current_revision ?? null)
const candidates = computed<ListingRevisionCandidate[]>(() => state.value?.candidates ?? [])
const history = computed(() => state.value?.history ?? [])
const guarantees = computed(() => state.value?.guarantees ?? null)

const queuedCandidates = computed(() =>
  candidates.value.filter((item) => item.status === 'QUEUED'),
)
const readyCandidates = computed(() =>
  candidates.value.filter((item) => item.status === 'CANDIDATE'),
)

function fieldLabel(field: string): string {
  return FIELD_LABELS[field] ?? field
}

function eventLabel(kind: string): string {
  return EVENT_LABELS[kind] ?? kind
}

function sourceOf(revision: ListingRevision | null, field: string): string {
  const source = revision?.field_sources?.[field]
  return source ? `${source.source_label} · 事实修订 ${source.fact_revision}` : '—'
}

function loadEditor(): void {
  const revision = current.value
  if (!revision) {
    editStatements.value = []
    return
  }
  const block = revision.fields.find((item) => item.field === editField.value)
  editStatements.value = (block?.statements ?? []).map((item) => ({ ...item }))
}

async function load(): Promise<void> {
  if (!props.productId) return
  const listed = await fetchListingRevisionState({
    productId: props.productId,
    listingId: props.listingId ?? null,
    scopeId: props.scopeId || null,
  })
  if (!listed.ok) {
    error.value = listed.message
    return
  }
  error.value = ''
  state.value = listed.data
  const versions = listed.data.revisions.map((item) => item.version)
  if (versions.length) {
    leftVersion.value = versions[0]
    rightVersion.value = versions[versions.length - 1]
  }
  loadEditor()

  const drafts = await fetchListingGenerationState({
    productId: props.productId,
    listingId: props.listingId ?? null,
    scopeId: props.scopeId || null,
  })
  if (drafts.ok) {
    draftId.value = drafts.data.current_draft?.draft_id ?? ''
  }
}

async function submitSeed(): Promise<void> {
  if (busy.value || !draftId.value) return
  busy.value = true
  message.value = ''
  const outcome = await seedListingRevision({
    productId: props.productId,
    draftId: draftId.value,
    listingId: props.listingId ?? null,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.message
    return
  }
  error.value = ''
  message.value = '已从待核验候选版本建立第一版手稿；编辑不等于批准。'
  await load()
}

async function submitEdit(): Promise<void> {
  const revision = current.value
  if (busy.value || !revision) return
  busy.value = true
  message.value = ''
  const outcome = await editListingRevision({
    productId: props.productId,
    expectedVersion: revision.version,
    edits: [{ field: editField.value, statements: editStatements.value }],
    listingId: props.listingId ?? null,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.draftPreserved
      ? `${outcome.message}（草稿已保留，当前版本 v${outcome.currentVersion ?? revision.version}）`
      : outcome.message
    await load()
    return
  }
  error.value = ''
  message.value = `已产生新修订 v${outcome.data.revision?.version ?? ''}：只更新${fieldLabel(editField.value)}。`
  await load()
}

async function submitRegeneration(): Promise<void> {
  const revision = current.value
  if (busy.value || !revision) return
  busy.value = true
  message.value = ''
  const outcome = await requestListingRevisionRegeneration({
    productId: props.productId,
    field: regenField.value,
    style: regenStyle.value,
    expectedVersion: revision.version,
    listingId: props.listingId ?? null,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.message
    await load()
    return
  }
  error.value = ''
  message.value = `已受理：只重新生成${fieldLabel(regenField.value)}，结果只显示候选差异，不自动采纳。`
  await load()
}

async function submitRun(candidateId: string): Promise<void> {
  if (busy.value) return
  busy.value = true
  message.value = ''
  const outcome = await runListingRevisionRegeneration({
    productId: props.productId,
    candidateId,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.message
    await load()
    return
  }
  error.value = ''
  message.value = outcome.data.usable
    ? '候选已就绪：当前手稿未被改写，请决定采纳或拒绝。'
    : '候选不可用：当前手稿原样保留。'
  await load()
}

async function submitDecision(
  candidateId: string,
  decision: 'adopt' | 'reject',
): Promise<void> {
  const revision = current.value
  if (busy.value || !revision) return
  busy.value = true
  message.value = ''
  const outcome = await decideListingRevisionCandidate({
    productId: props.productId,
    candidateId,
    decision,
    expectedVersion: revision.version,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.draftPreserved
      ? `${outcome.message}（草稿已保留）`
      : outcome.message
    await load()
    return
  }
  error.value = ''
  message.value =
    decision === 'adopt'
      ? `已采纳并产生新修订 v${outcome.data.revision?.version ?? ''}：只更新指定字段。`
      : '未采纳：当前手稿原样保留。'
  await load()
}

async function submitCompare(): Promise<void> {
  if (leftVersion.value === null || rightVersion.value === null) return
  const outcome = await compareListingRevisions({
    productId: props.productId,
    leftVersion: leftVersion.value,
    rightVersion: rightVersion.value,
    listingId: props.listingId ?? null,
    scopeId: props.scopeId || null,
  })
  if (!outcome.ok) {
    error.value = outcome.message
    compared.value = null
    return
  }
  error.value = ''
  compared.value = outcome.data
}

watch(
  () => [props.productId, props.scopeId, props.listingId],
  () => {
    void load()
  },
  { immediate: true },
)

watch(editField, () => {
  loadEditor()
})
</script>

<template>
  <section class="listing-revision" data-testid="listing-revision-panel">
    <h4>逐字段编辑、重生成与比较版本</h4>
    <p class="meta">
      编辑不等于批准：每次编辑或采纳都产生新修订，历史修订只读；只改英文内容，不改中文货源资料、
      已确认事实、SKU 与金额。重生成必须过同一套越界校验，候选不自动生效。
    </p>

    <p v-if="error" class="error" data-testid="listing-revision-error">{{ error }}</p>
    <p v-if="message" class="message" data-testid="listing-revision-message">{{ message }}</p>

    <div v-if="!current" class="form">
      <button
        type="button"
        :disabled="busy || !draftId"
        data-testid="listing-revision-seed"
        @click="submitSeed"
      >
        从待核验候选版本建立手稿
      </button>
      <span class="meta">
        {{ draftId ? `候选版本 ${draftId}` : '还没有可用的待核验候选版本' }}
      </span>
    </div>

    <div v-if="current" class="revision" data-testid="listing-revision-current">
      <p>
        当前手稿 v{{ current.version }}：<strong>{{ current.source_label }}</strong> ·
        父版本 {{ current.parent_version ?? '—' }} · 事实修订 {{ current.fact_revision }} ·
        {{ current.created_at ?? '' }}
      </p>
      <p class="meta">标题：{{ current.content.title }}</p>
      <p class="meta">正文：{{ current.content.body }}</p>
      <ul class="plain-list" data-testid="listing-revision-bullets">
        <li v-for="(bullet, index) in current.content.bullets" :key="index">{{ bullet }}</li>
      </ul>
      <p class="meta" data-testid="listing-revision-approval">
        已批准：{{ current.approved ? '是' : '否' }} · 刊登已批准：{{
          current.listing_approved ? '是' : '否'
        }}
        · 可导出：{{ current.approved_for_export ? '是' : '否' }} · 历史只读：{{
          current.read_only ? '是' : '否'
        }}
      </p>
      <ul class="plain-list" data-testid="listing-revision-field-sources">
        <li v-for="field in EDITABLE_FIELDS" :key="field">
          {{ fieldLabel(field) }} · {{ sourceOf(current, field) }}
        </li>
      </ul>
    </div>

    <div v-if="current" class="editor" data-testid="listing-revision-editor">
      <p class="meta">逐字段编辑（只改英文措辞，引用与适用范围保持不变）：</p>
      <div class="form">
        <label>
          字段
          <select v-model="editField" data-testid="listing-revision-edit-field">
            <option v-for="field in EDITABLE_FIELDS" :key="field" :value="field">
              {{ fieldLabel(field) }}
            </option>
          </select>
        </label>
        <button
          type="button"
          :disabled="busy || !editStatements.length"
          data-testid="listing-revision-edit-submit"
          @click="submitEdit"
        >
          保存为新修订
        </button>
      </div>
      <div
        v-for="(statement, index) in editStatements"
        :key="index"
        class="statement"
        :data-testid="`listing-revision-statement-${index}`"
      >
        <textarea v-model="statement.text" rows="2" />
        <p class="meta">
          引用事实 {{ statement.fact_ids.join(', ') }} ·
          {{ statement.applies_to_kind === 'sku' ? statement.applies_to_sku_ids.join(',') : '整款' }}
        </p>
      </div>
    </div>

    <div v-if="current" class="regeneration" data-testid="listing-revision-regeneration">
      <p class="meta">选择单个字段重新生成（异步受理，结果只显示候选差异）：</p>
      <div class="form">
        <label>
          字段
          <select v-model="regenField" data-testid="listing-revision-regen-field">
            <option v-for="field in EDITABLE_FIELDS" :key="field" :value="field">
              {{ fieldLabel(field) }}
            </option>
          </select>
        </label>
        <label>
          风格
          <select v-model="regenStyle" data-testid="listing-revision-regen-style">
            <option value="neutral">neutral</option>
          </select>
        </label>
        <button
          type="button"
          :disabled="busy"
          data-testid="listing-revision-regen-submit"
          @click="submitRegeneration"
        >
          申请重生成
        </button>
      </div>

      <ul class="plain-list" data-testid="listing-revision-candidates">
        <li v-for="item in candidates" :key="item.candidate_id">
          {{ fieldLabel(item.field) }} · {{ item.status_label }} · 基准 v{{ item.base_version }}
          <button
            v-if="item.status === 'QUEUED'"
            type="button"
            :disabled="busy"
            :data-testid="`listing-revision-run-${item.candidate_id}`"
            @click="submitRun(item.candidate_id)"
          >
            执行回放
          </button>
          <span v-if="item.status === 'CANDIDATE'">
            <button
              type="button"
              :disabled="busy"
              :data-testid="`listing-revision-adopt-${item.candidate_id}`"
              @click="submitDecision(item.candidate_id, 'adopt')"
            >
              采纳
            </button>
            <button
              type="button"
              :disabled="busy"
              :data-testid="`listing-revision-reject-${item.candidate_id}`"
              @click="submitDecision(item.candidate_id, 'reject')"
            >
              拒绝
            </button>
          </span>
          <p v-if="item.diff" class="meta" :data-testid="`listing-revision-diff-${item.candidate_id}`">
            候选差异（仅{{ fieldLabel(item.field) }}）：当前「{{ item.diff.current_text }}」→ 候选「{{
              item.diff.candidate_text
            }}」· 有变化：{{ item.diff.changed ? '是' : '否' }}
          </p>
          <p v-if="item.rejected_reason" class="meta">{{ item.rejected_reason }}</p>
          <p v-if="item.failure_code" class="meta">
            {{ item.failure_code }} · {{ item.failure_message ?? '' }}
          </p>
        </li>
        <li v-if="!candidates.length" class="meta">还没有重生成候选。</li>
      </ul>
      <p v-if="queuedCandidates.length" class="meta">
        已受理 {{ queuedCandidates.length }} 条，等待执行；当前手稿未被改写。
      </p>
      <p v-if="readyCandidates.length" class="meta">
        {{ readyCandidates.length }} 条候选等待人工决定；未采纳、拒绝或失败都保留当前手稿。
      </p>
    </div>

    <div v-if="revisions.length > 1" class="compare" data-testid="listing-revision-compare">
      <p class="meta">逐字段比较历史与当前版本：</p>
      <div class="form">
        <label>
          左
          <select v-model.number="leftVersion" data-testid="listing-revision-left">
            <option v-for="item in revisions" :key="item.revision_id" :value="item.version">
              v{{ item.version }}
            </option>
          </select>
        </label>
        <label>
          右
          <select v-model.number="rightVersion" data-testid="listing-revision-right">
            <option v-for="item in revisions" :key="item.revision_id" :value="item.version">
              v{{ item.version }}
            </option>
          </select>
        </label>
        <button
          type="button"
          data-testid="listing-revision-compare-submit"
          @click="submitCompare"
        >
          比较
        </button>
      </div>
      <div v-if="compared" data-testid="listing-revision-compare-result">
        <p class="meta">
          v{{ compared.left.version }}（{{ compared.left.source_label }}，事实修订
          {{ compared.left.fact_revision }}）→ v{{ compared.right.version }}（{{
            compared.right.source_label
          }}，事实修订 {{ compared.right.fact_revision }}）· 变体未变：{{
            compared.variants_unchanged ? '是' : '否'
          }}
          · 金额未变：{{ compared.amounts_unchanged ? '是' : '否' }}
        </p>
        <ul class="plain-list">
          <li v-for="item in compared.fields" :key="item.field">
            {{ item.field_label }} · 有变化：{{ item.changed ? '是' : '否' }} ·
            左「{{ item.left.text }}」→ 右「{{ item.right.text }}」
          </li>
        </ul>
      </div>
    </div>

    <ul class="plain-list" data-testid="listing-revision-revisions">
      <li v-for="item in revisions" :key="item.revision_id">
        v{{ item.version }} · {{ item.source_label }} · 父版本 {{ item.parent_version ?? '—' }} ·
        事实修订 {{ item.fact_revision }} · {{ item.created_at ?? '' }}
      </li>
      <li v-if="!revisions.length" class="meta">还没有手稿。</li>
    </ul>

    <ul class="plain-list" data-testid="listing-revision-history">
      <li v-for="item in history" :key="item.event_id">
        {{ eventLabel(item.kind) }} · {{ item.created_at ?? '' }}
      </li>
      <li v-if="!history.length" class="meta">还没有编辑历史。</li>
    </ul>

    <p v-if="guarantees" class="meta" data-testid="listing-revision-guarantees">
      自动确认：{{ guarantees.auto_confirm ? '允许' : '禁止' }} · 自动批准：{{
        guarantees.auto_approve ? '允许' : '禁止'
      }}
      · 编辑即批准：{{ guarantees.edit_is_approval ? '是' : '否' }} · 历史只读：{{
        guarantees.history_read_only ? '是' : '否'
      }}
      · 可改 SKU：{{ guarantees.may_change_sku ? '是' : '否' }} · 可改价格：{{
        guarantees.may_change_price ? '是' : '否'
      }}
      · 可改中文货源资料：{{ guarantees.may_change_chinese_source ? '是' : '否' }}
    </p>
  </section>
</template>

<style scoped>
.listing-revision {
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

.revision,
.editor,
.regeneration,
.compare {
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

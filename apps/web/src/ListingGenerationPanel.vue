<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  fetchListingGenerationImpact,
  fetchListingGenerationState,
  generateListingDraft,
  markListingGenerationImpact,
  type ListingGenerationCitation,
  type ListingGenerationDraft,
  type ListingGenerationImpact,
  type ListingGenerationImpactResult,
  type ListingGenerationResult,
  type ListingGenerationState,
} from './api'

const props = defineProps<{
  productId: string
  scopeId: string
  csrfToken: string
  skus: unknown[]
  listingId?: string
  threadId?: string
}>()

const EVENT_LABELS: Record<string, string> = {
  draft_generated: '生成待核验候选版本',
  draft_rejected: '越界或残缺，已拒绝',
  draft_superseded: '旧候选版本被取代',
  impact_marked: '标出受影响的刊登与字段',
  supply_change_recorded: '记录供货变动（不改内容）',
  generation_aborted: '生成中止',
}

const FIELD_LABELS: Record<string, string> = {
  title: '标题',
  body: '正文',
  bullets: '卖点',
}

const busy = ref(false)
const error = ref('')
const message = ref('')
const state = ref<ListingGenerationState | null>(null)
const impact = ref<ListingGenerationImpactResult | null>(null)
const lastResult = ref<ListingGenerationResult | null>(null)

const drafts = computed<ListingGenerationDraft[]>(() => state.value?.drafts ?? [])
const current = computed<ListingGenerationDraft | null>(
  () => state.value?.current_draft ?? null,
)
const history = computed(() => state.value?.history ?? [])
const guarantees = computed(() => state.value?.guarantees ?? null)
const impacts = computed<ListingGenerationImpact[]>(() => impact.value?.impacts ?? [])
const affectedListings = computed(() => impact.value?.affected_listings ?? [])
const violations = computed(() => lastResult.value?.violations ?? [])
const excluded = computed(() => lastResult.value?.excluded_facts ?? [])

function label(kind: string): string {
  return EVENT_LABELS[kind] ?? kind
}

function fieldLabel(field: string): string {
  return FIELD_LABELS[field] ?? field
}

function citationsOf(draft: ListingGenerationDraft | null): ListingGenerationCitation[] {
  return draft?.citations ?? []
}

async function load() {
  if (!props.productId) return
  const listed = await fetchListingGenerationState({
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

  const marked = await fetchListingGenerationImpact({
    productId: props.productId,
    listingId: props.listingId ?? null,
    scopeId: props.scopeId || null,
  })
  if (marked.ok) {
    impact.value = marked.data
  }
}

async function submitGenerate() {
  if (busy.value) return
  busy.value = true
  message.value = ''
  const outcome = await generateListingDraft({
    productId: props.productId,
    listingId: props.listingId ?? null,
    threadId: props.threadId ?? null,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.message
    return
  }
  error.value = ''
  lastResult.value = outcome.data
  message.value = outcome.data.usable
    ? '已生成待核验候选版本：未获批，仍需人工审核。'
    : '越界引用或残缺结构：已拒绝，不作为可用结果。'
  await load()
}

async function submitImpact() {
  if (busy.value) return
  busy.value = true
  message.value = ''
  const outcome = await markListingGenerationImpact({
    productId: props.productId,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.message
    return
  }
  error.value = ''
  impact.value = outcome.data
  message.value = outcome.data.affected_listings.length
    ? '已标出受影响的刊登与字段；旧稿原样保留并标记待更新。'
    : '没有受影响的刊登；纯供货变动不改写任何内容。'
  await load()
}

watch(
  () => [props.productId, props.scopeId, props.listingId, props.threadId],
  () => {
    void load()
  },
  { immediate: true },
)
</script>

<template>
  <section class="listing-generation" data-testid="listing-generation-panel">
    <h4>依据已确认事实生成英文刊登稿</h4>
    <p class="meta">
      输入只能是人工已确认的事实；产物是待核验候选版本，生成不等于获批。
      机器不会确认事实、不会批准、不会改 SKU 或价格；采购报价与未核实的营销承诺不进生成输入。
    </p>

    <p v-if="error" class="error" data-testid="listing-generation-error">{{ error }}</p>
    <p v-if="message" class="message" data-testid="listing-generation-message">
      {{ message }}
    </p>

    <div class="form">
      <button
        type="button"
        :disabled="busy || !productId"
        data-testid="listing-generation-generate"
        @click="submitGenerate"
      >
        生成候选版本
      </button>
      <button
        type="button"
        :disabled="busy || !productId"
        data-testid="listing-generation-impact"
        @click="submitImpact"
      >
        标出受影响的刊登与字段
      </button>
      <button type="button" :disabled="busy" data-testid="listing-generation-refresh" @click="load">
        刷新
      </button>
    </div>

    <div v-if="violations.length" class="rejected" data-testid="listing-generation-violations">
      <p class="meta">本次结果不可用，校验未通过：</p>
      <ul class="plain-list">
        <li v-for="(item, index) in violations" :key="index">
          {{ item.code }} · {{ item.message }}
        </li>
      </ul>
    </div>

    <div v-if="current" class="draft" data-testid="listing-generation-current">
      <p>
        当前候选版本 v{{ current.version }}：<strong>{{ current.status_label }}</strong> ·
        事实修订 {{ current.fact_revision }} · 模板 {{ current.attribute_template_version }} /
        {{ current.prompt_template_version }}
      </p>
      <p class="meta">
        标题：{{ current.content.title }}
      </p>
      <p class="meta">正文：{{ current.content.body }}</p>
      <ul class="plain-list" data-testid="listing-generation-bullets">
        <li v-for="(bullet, index) in current.content.bullets" :key="index">{{ bullet }}</li>
        <li v-if="!current.content.bullets.length" class="meta">还没有卖点。</li>
      </ul>
      <p class="meta" data-testid="listing-generation-approval">
        已批准：{{ current.approved ? '是' : '否' }} · 刊登已批准：{{
          current.listing_approved ? '是' : '否'
        }}
        · 可导出：{{ current.approved_for_export ? '是' : '否' }}
      </p>
      <ul class="plain-list" data-testid="listing-generation-citations">
        <li v-for="item in citationsOf(current)" :key="item.citation_id">
          {{ fieldLabel(item.field) }} · 事实 {{ item.fact_id }}（修订 {{ item.fact_revision }}）·
          {{ item.attribute }}/{{ item.caliber }} · {{ item.scope_key }} ·
          {{ item.applies_to_kind === 'sku' ? item.applies_to_sku_ids.join(',') : '整款' }}
        </li>
        <li v-if="!citationsOf(current).length" class="meta">还没有逐条引用。</li>
      </ul>
    </div>

    <ul class="plain-list" data-testid="listing-generation-drafts">
      <li v-for="item in drafts" :key="item.draft_id">
        v{{ item.version }} · {{ item.status_label }} · 可用：{{ item.usable ? '是' : '否' }}
      </li>
      <li v-if="!drafts.length" class="meta">还没有候选版本。</li>
    </ul>

    <div v-if="affectedListings.length" class="impact" data-testid="listing-generation-affected">
      <p class="meta">受影响的刊登与字段（旧稿保留并标记待更新，内容不重写）：</p>
      <ul class="plain-list">
        <li v-for="item in affectedListings" :key="item.listing_id">
          {{ item.listing_id }} · {{ item.affected_fields.map(fieldLabel).join('、') }} · 内容已重写：{{
            item.content_rewritten ? '是' : '否'
          }}
        </li>
      </ul>
    </div>

    <ul class="plain-list" data-testid="listing-generation-impacts">
      <li v-for="item in impacts" :key="item.impact_id">
        {{ fieldLabel(item.field) }} · {{ item.attribute }}/{{ item.caliber }} · {{ item.reason }}
      </li>
      <li v-if="!impacts.length" class="meta">还没有受影响标记。</li>
    </ul>

    <ul v-if="excluded.length" class="plain-list" data-testid="listing-generation-excluded">
      <li v-for="item in excluded" :key="item.fact_id">
        未进入生成输入：{{ item.attribute }}/{{ item.caliber }} = {{ item.value
        }}{{ item.unit ?? '' }} · {{ item.reason }}
      </li>
    </ul>

    <ul class="plain-list" data-testid="listing-generation-history">
      <li v-for="item in history" :key="item.event_id">
        {{ label(item.kind) }} · {{ item.created_at ?? '' }}
      </li>
      <li v-if="!history.length" class="meta">还没有生成历史。</li>
    </ul>

    <p v-if="guarantees" class="meta" data-testid="listing-generation-guarantees">
      自动确认：{{ guarantees.auto_confirm ? '允许' : '禁止' }} · 自动批准：{{
        guarantees.auto_approve ? '允许' : '禁止'
      }}
      · 可改 SKU：{{ guarantees.may_change_sku ? '是' : '否' }} · 可改价格：{{
        guarantees.may_change_price ? '是' : '否'
      }}
      · 传采购报价：{{ guarantees.passes_purchase_quote ? '是' : '否' }}
    </p>
  </section>
</template>

<style scoped>
.listing-generation {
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

.draft,
.impact,
.rejected {
  border: 1px solid #e5e9f0;
  border-radius: 4px;
  padding: 8px;
  margin-bottom: 12px;
}

.plain-list {
  list-style: none;
  padding-left: 0;
  font-size: 12px;
}
</style>

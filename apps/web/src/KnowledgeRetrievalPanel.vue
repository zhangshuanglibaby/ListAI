<script setup lang="ts">
import { ref, watch } from 'vue'
import {
  searchKnowledgeByKeyword,
  type KeywordRetrievalPayload,
  type RetrievalCandidate,
} from './api'

const props = defineProps<{
  scopeId: string
}>()

const SOURCE_LABEL: Record<string, string> = {
  platform_snapshot: '平台快照（不代表店铺级验证）',
  enterprise_spec: '企业规范（不得冒充平台规则）',
  domain_terms: '领域术语（不替代原始商品证据）',
}

const REASON_LABEL: Record<string, string> = {
  RULE_NUMBER_EXACT: '规则编号精确命中',
  RULE_NUMBER_IN_CONTENT: '正文包含规则编号',
  TERM_EXACT: '术语字段精确命中',
  FIELD_NAME_EXACT: '精确字段名命中',
  PHRASE_MATCH: '问题短语命中',
  BILINGUAL_MATCH: '补充的双语术语命中',
  TOKEN_MATCH: '关键词命中',
  SECTION_MATCH: '父章节命中',
}

const question = ref('')
const accessScope = ref('')
const platform = ref('')
const market = ref('')
const category = ref('')
const snapshotVersionId = ref('')

const loading = ref(false)
const error = ref('')
const result = ref<KeywordRetrievalPayload | null>(null)

function sourceLabel(sourceType: string): string {
  return SOURCE_LABEL[sourceType] ?? sourceType
}

function reasonLabel(code: string): string {
  return REASON_LABEL[code] ?? code
}

function candidateKey(candidate: RetrievalCandidate): string {
  return `${candidate.document_id}-${candidate.version_id}-${candidate.chunk_id}`
}

async function submitSearch() {
  const text = question.value.trim()
  if (!text) {
    error.value = '请填写要检索的问题或术语。'
    return
  }
  loading.value = true
  error.value = ''
  const response = await searchKnowledgeByKeyword({
    question: text,
    scopeId: props.scopeId || null,
    accessScope: accessScope.value.trim() || null,
    platform: platform.value.trim() || null,
    market: market.value.trim() || null,
    category: category.value.trim() || null,
    // 历史复盘必须显式给出旧快照版本；留空只检索激活版本。
    snapshotVersionId: snapshotVersionId.value.trim() || null,
  })
  loading.value = false
  if (!response.ok) {
    result.value = null
    error.value = response.message
    return
  }
  result.value = response.data
}

watch(
  () => props.scopeId,
  () => {
    result.value = null
    error.value = ''
  },
)
</script>

<template>
  <div class="knowledge-retrieval" data-testid="retrieval-panel">
    <h3>知识检索调试</h3>
    <p class="meta">
      用中文术语、英文字段名或规则编号查找有出处的片段。检索前先过滤数据范围、授权范围、有效版本、平台、市场与类目；未标注的适用通用规范保留；历史复盘必须显式指定旧快照版本。文档变化只提示复查执行规则，不改程序校验逻辑。
    </p>

    <form class="supplier-form" @submit.prevent="submitSearch">
      <label class="field">
        <span>问题或术语</span>
        <input
          v-model="question"
          type="text"
          placeholder="例如：在线商店可见性 / Published on online store"
          data-testid="retrieval-question"
        />
      </label>
      <label class="field">
        <span>授权范围（可选）</span>
        <input v-model="accessScope" type="text" data-testid="retrieval-access-scope" />
      </label>
      <label class="field">
        <span>平台（可选）</span>
        <input v-model="platform" type="text" data-testid="retrieval-platform" />
      </label>
      <label class="field">
        <span>市场（可选）</span>
        <input v-model="market" type="text" data-testid="retrieval-market" />
      </label>
      <label class="field">
        <span>类目（可选）</span>
        <input v-model="category" type="text" data-testid="retrieval-category" />
      </label>
      <label class="field">
        <span>旧快照版本（历史复盘时必填）</span>
        <input
          v-model="snapshotVersionId"
          type="text"
          data-testid="retrieval-snapshot"
        />
      </label>
      <button type="submit" :disabled="loading" data-testid="retrieval-search">
        检索
      </button>
    </form>

    <p v-if="error" class="error" role="alert" data-testid="retrieval-error">{{ error }}</p>
    <p v-if="loading" class="meta">正在检索…</p>

    <div v-if="result" data-testid="retrieval-result">
      <p class="meta" data-testid="retrieval-original-question">
        原问题：{{ result.question }}
      </p>
      <p class="meta" data-testid="retrieval-expanded-terms">
        补充的双语术语：{{ result.expanded_terms.join('、') || '—' }}
      </p>
      <p class="meta">
        过滤：范围 {{ result.filters.scope_id }}；授权范围 {{ result.filters.access_scope }}；平台
        {{ result.filters.platform ?? '—' }}；市场 {{ result.filters.market ?? '—' }}；类目
        {{ result.filters.category ?? '—' }}；版本
        {{ result.filters.snapshot_version_id ?? '激活版本' }}
      </p>
      <p class="meta">
        命中 {{ result.total_matched }} 条，最多展示 {{ result.candidate_limit }} 条。
      </p>

      <ul v-if="result.notices.length" class="plain-list" data-testid="retrieval-notices">
        <li v-for="(notice, index) in result.notices" :key="index">
          {{ notice.message }}（文档 {{ notice.document_id ?? '—' }}）
        </li>
      </ul>

      <p v-if="result.candidates.length === 0" class="meta" data-testid="retrieval-empty">
        当前条件下没有命中任何片段。
      </p>

      <ul v-else class="plain-list" data-testid="retrieval-candidates">
        <li
          v-for="candidate in result.candidates"
          :key="candidateKey(candidate)"
          :data-testid="'retrieval-candidate-' + candidate.rank"
        >
          <p>
            排名 {{ candidate.rank }}；父章节：{{ candidate.parent_section }}；规则编号：{{
              candidate.rule_number ?? '—'
            }}；术语：{{ candidate.term ?? '—' }}
          </p>
          <p class="meta">
            文档：{{ candidate.document_title ?? candidate.document_id }}（{{
              candidate.document_id
            }}）；版本：{{ candidate.version_label ?? candidate.version_id }}；来源：{{
              sourceLabel(candidate.source_type)
            }}；来源地址（仅标注）：{{ candidate.source_url ?? '—' }}
          </p>
          <pre data-testid="retrieval-candidate-content">{{ candidate.content }}</pre>
          <ul class="plain-list" data-testid="retrieval-candidate-reasons">
            <li v-for="(reason, index) in candidate.match_reasons" :key="index">
              {{ reasonLabel(reason.code) }}：{{ reason.detail }}
            </li>
          </ul>
        </li>
      </ul>
    </div>
  </div>
</template>

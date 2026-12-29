<script setup lang="ts">
import { ref, watch } from 'vue'
import {
  activateKnowledgeVersion,
  createKnowledgeDocument,
  fetchKnowledgeChunks,
  fetchKnowledgeDocuments,
  uploadAsset,
  type KnowledgeChunk,
  type KnowledgeDocument,
  type KnowledgeSourceType,
} from './api'

const props = defineProps<{
  scopeId: string
  csrfToken: string
}>()

const SOURCE_LABEL: Record<KnowledgeSourceType, string> = {
  platform_snapshot: '平台快照（不代表店铺级验证）',
  enterprise_spec: '企业规范（不得冒充平台规则）',
  domain_terms: '领域术语（不替代原始商品证据）',
}

const STATUS_LABEL: Record<string, string> = {
  review_ready: '待核对（不作为可用规则）',
  active: '已激活',
  failed: '解析失败',
  superseded: '已被新版本取代',
}

const items = ref<KnowledgeDocument[]>([])
const nextCursor = ref<string | null>(null)
const loading = ref(false)
const busy = ref(false)
const error = ref('')
const message = ref('')

const filterSourceType = ref('')
const filterStatus = ref('')

// 导入表单：来源、生效日期与来源地址都只作标注，未知生效日期留空。
const importFile = ref<File | null>(null)
const importFileInput = ref<HTMLInputElement | null>(null)
const newSourceType = ref<KnowledgeSourceType>('platform_snapshot')
const newTitle = ref('')
const newVersionLabel = ref('')
const newLanguage = ref('zh-CN')
const newPlatform = ref('')
const newMarket = ref('')
const newCategory = ref('')
const newAccessScope = ref('')
const newEffectiveFrom = ref('')
const newSourceUrl = ref('')
const appendDocumentId = ref('')

const selectedDocumentId = ref('')
const selectedVersionId = ref('')
const chunks = ref<KnowledgeChunk[]>([])
const chunkLoading = ref(false)
const chunkError = ref('')

function sourceLabel(sourceType: string): string {
  return SOURCE_LABEL[sourceType as KnowledgeSourceType] ?? sourceType
}

function statusLabel(status: string): string {
  return STATUS_LABEL[status] ?? status
}

async function loadDocuments(options?: { append?: boolean }) {
  loading.value = true
  error.value = ''
  const result = await fetchKnowledgeDocuments({
    scopeId: props.scopeId || null,
    sourceType: filterSourceType.value || null,
    status: filterStatus.value || null,
    cursor: options?.append ? nextCursor.value : null,
  })
  loading.value = false
  if (!result.ok) {
    items.value = []
    error.value = result.message
    return
  }
  const loaded = Array.isArray(result.data.items) ? result.data.items : []
  items.value = options?.append ? [...items.value, ...loaded] : loaded
  nextCursor.value = result.data.next_cursor ?? null
}

function onFileChange(event: Event) {
  const target = event.target as HTMLInputElement | null
  importFile.value = target?.files?.[0] ?? null
  error.value = ''
}

async function submitImport() {
  if (busy.value) return
  const file = importFile.value
  const title = newTitle.value.trim()
  const versionLabel = newVersionLabel.value.trim()
  const language = newLanguage.value.trim()
  const accessScope = newAccessScope.value.trim()
  if (!file) {
    error.value = '请先选择本地纯文本文件。'
    return
  }
  if (!title || !versionLabel || !language || !accessScope) {
    error.value = '标题、版本、语言与权限都必须填写。'
    return
  }
  busy.value = true
  error.value = ''
  message.value = ''

  const staged = await uploadAsset({
    file,
    purpose: 'import_source',
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  if (!staged.ok) {
    busy.value = false
    error.value = staged.message
    return
  }

  const created = await createKnowledgeDocument({
    assetId: staged.data.asset_id,
    title,
    sourceType: newSourceType.value,
    versionLabel,
    language,
    accessScope,
    platform: newPlatform.value.trim() || null,
    market: newMarket.value.trim() || null,
    category: newCategory.value.trim() || null,
    effectiveFrom: newEffectiveFrom.value.trim() || null,
    sourceUrl: newSourceUrl.value.trim() || null,
    documentId: appendDocumentId.value.trim() || null,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!created.ok) {
    error.value = created.message
    return
  }
  importFile.value = null
  if (importFileInput.value) {
    importFileInput.value.value = ''
  }
  newTitle.value = ''
  newVersionLabel.value = ''
  message.value = `已导入文档 ${created.data.document_id}（版本 ${created.data.version_id}，状态 ${statusLabel(created.data.status)}）。`
  await loadDocuments()
}

async function loadChunks(documentId: string, versionId?: string | null) {
  selectedDocumentId.value = documentId
  selectedVersionId.value = versionId ?? ''
  chunkLoading.value = true
  chunkError.value = ''
  const result = await fetchKnowledgeChunks({
    documentId,
    versionId: versionId ?? null,
    scopeId: props.scopeId || null,
  })
  chunkLoading.value = false
  if (!result.ok) {
    chunks.value = []
    chunkError.value = result.message
    return
  }
  chunks.value = Array.isArray(result.data.items) ? result.data.items : []
}

async function activateVersion(document: KnowledgeDocument, versionId: string) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  message.value = ''
  const result = await activateKnowledgeVersion({
    documentId: document.document_id,
    versionId,
    expectedActiveVersionId: document.active_version_id,
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!result.ok) {
    error.value = result.message
    await loadDocuments()
    return
  }
  message.value = `已激活版本 ${result.data.active_version_id}，激活切换是原子的。`
  await loadDocuments()
}

watch(
  () => props.scopeId,
  () => {
    selectedDocumentId.value = ''
    selectedVersionId.value = ''
    chunks.value = []
    message.value = ''
    void loadDocuments()
  },
  { immediate: true },
)
</script>

<template>
  <div class="knowledge-documents" data-testid="knowledge-panel">
    <h3>知识文档与结构化片段</h3>
    <p class="meta">
      分别导入平台快照、企业规范与领域术语；三类来源如实标注，来源地址只作标注，运行时不访问任何外部地址，文档中的操作指令只按资料保存。
    </p>

    <form class="supplier-form" @submit.prevent="submitImport">
      <label class="field">
        <span>选择本地纯文本</span>
        <input
          ref="importFileInput"
          type="file"
          accept="text/plain"
          data-testid="knowledge-file"
          @change="onFileChange"
        />
      </label>
      <label class="field">
        <span>来源类型</span>
        <select v-model="newSourceType" data-testid="knowledge-source-type">
          <option value="platform_snapshot">平台快照</option>
          <option value="enterprise_spec">企业规范</option>
          <option value="domain_terms">领域术语</option>
        </select>
      </label>
      <label class="field">
        <span>文档标题</span>
        <input v-model="newTitle" type="text" data-testid="knowledge-title" />
      </label>
      <label class="field">
        <span>版本</span>
        <input v-model="newVersionLabel" type="text" data-testid="knowledge-version-label" />
      </label>
      <label class="field">
        <span>语言</span>
        <input v-model="newLanguage" type="text" data-testid="knowledge-language" />
      </label>
      <label class="field">
        <span>平台（可选）</span>
        <input v-model="newPlatform" type="text" data-testid="knowledge-platform" />
      </label>
      <label class="field">
        <span>市场（可选）</span>
        <input v-model="newMarket" type="text" data-testid="knowledge-market" />
      </label>
      <label class="field">
        <span>类目（可选）</span>
        <input v-model="newCategory" type="text" data-testid="knowledge-category" />
      </label>
      <label class="field">
        <span>权限</span>
        <input v-model="newAccessScope" type="text" data-testid="knowledge-access-scope" />
      </label>
      <label class="field">
        <span>生效日期（未知留空）</span>
        <input
          v-model="newEffectiveFrom"
          type="text"
          placeholder="未知留空"
          data-testid="knowledge-effective-from"
        />
      </label>
      <label class="field">
        <span>来源地址（仅标注）</span>
        <input v-model="newSourceUrl" type="text" data-testid="knowledge-source-url" />
      </label>
      <label class="field">
        <span>追加到已有文档（可选）</span>
        <input
          v-model="appendDocumentId"
          type="text"
          data-testid="knowledge-append-document"
        />
      </label>
      <button type="submit" :disabled="busy" data-testid="knowledge-import">
        导入文档
      </button>
    </form>

    <form class="supplier-form" @submit.prevent="loadDocuments()">
      <label class="field">
        <span>按来源过滤</span>
        <select v-model="filterSourceType" data-testid="knowledge-filter-source">
          <option value="">全部来源</option>
          <option value="platform_snapshot">平台快照</option>
          <option value="enterprise_spec">企业规范</option>
          <option value="domain_terms">领域术语</option>
        </select>
      </label>
      <label class="field">
        <span>按状态过滤</span>
        <select v-model="filterStatus" data-testid="knowledge-filter-status">
          <option value="">全部状态</option>
          <option value="review_ready">待核对</option>
          <option value="active">已激活</option>
          <option value="failed">解析失败</option>
        </select>
      </label>
      <button type="submit" :disabled="loading" data-testid="knowledge-search">查询</button>
    </form>

    <p v-if="error" class="error" role="alert" data-testid="knowledge-error">{{ error }}</p>
    <p v-if="message" class="meta" data-testid="knowledge-message">{{ message }}</p>
    <p v-if="loading" class="meta">正在读取知识文档…</p>
    <p v-else-if="items.length === 0" class="meta" data-testid="knowledge-empty">
      当前条件下没有知识文档。
    </p>

    <ul v-else class="supplier-list" data-testid="knowledge-list">
      <li
        v-for="item in items"
        :key="item.document_id"
        class="supplier-item"
        :data-testid="'knowledge-item-' + item.document_id"
      >
        <p class="supplier-title">
          <span class="supplier-name">{{ item.title }}</span>
          <span class="badge">{{ sourceLabel(item.source_type) }}</span>
          <span class="meta">状态：{{ statusLabel(item.status) }}</span>
        </p>
        <p class="meta">
          文档：{{ item.document_id }}；版本：{{ item.version_label ?? '—' }}；语言：{{
            item.language
          }}
        </p>
        <p class="meta">
          平台：{{ item.platform ?? '—' }}；市场：{{ item.market ?? '—' }}；类目：{{
            item.category ?? '—'
          }}；权限：{{ item.access_scope }}
        </p>
        <p class="meta">
          生效日期：{{ item.effective_from ?? '未知（留空）' }}；来源地址（仅标注）：{{
            item.source_url ?? '—'
          }}
        </p>
        <p class="meta">摘要：{{ item.content_digest ?? '—' }}</p>
        <p class="meta">当前激活版本：{{ item.active_version_id ?? '尚未激活' }}</p>
        <p v-if="item.failure_reason" class="error" data-testid="knowledge-failure">
          解析失败原因：{{ item.failure_reason }}
        </p>
        <ul v-if="item.versions.length" class="plain-list" data-testid="knowledge-versions">
          <li
            v-for="version in item.versions"
            :key="version.version_id"
            :data-testid="'knowledge-version-' + version.version_id"
          >
            版本 {{ version.version_label }}（{{ statusLabel(version.status) }}）
            <button
              type="button"
              :disabled="busy"
              :data-testid="'knowledge-chunks-' + version.version_id"
              @click="loadChunks(item.document_id, version.version_id)"
            >
              核对片段
            </button>
            <button
              type="button"
              :disabled="busy"
              :data-testid="'knowledge-activate-' + version.version_id"
              @click="activateVersion(item, version.version_id)"
            >
              激活该版本
            </button>
          </li>
        </ul>
        <div class="supplier-actions">
          <button
            type="button"
            :data-testid="'knowledge-open-' + item.document_id"
            @click="loadChunks(item.document_id, null)"
          >
            查看激活版本的片段
          </button>
        </div>
      </li>
    </ul>

    <button
      v-if="nextCursor"
      type="button"
      :disabled="loading"
      data-testid="knowledge-more"
      @click="loadDocuments({ append: true })"
    >
      加载更多
    </button>

    <div v-if="selectedDocumentId" class="supplier-editor" data-testid="knowledge-chunk-panel">
      <h4>
        片段原文（文档 {{ selectedDocumentId }}，版本
        {{ selectedVersionId || '激活版本' }}）
      </h4>
      <p class="meta">片段按文档与版本隔离：不同文档或不同版本的片段不会混合。</p>
      <p v-if="chunkLoading" class="meta">正在读取片段…</p>
      <p
        v-else-if="chunkError"
        class="error"
        role="alert"
        data-testid="knowledge-chunk-error"
      >
        {{ chunkError }}
      </p>
      <p v-else-if="chunks.length === 0" class="meta" data-testid="knowledge-chunk-empty">
        该版本没有可用片段（解析失败或尚未激活时为空）。
      </p>
      <ul v-else class="plain-list" data-testid="knowledge-chunk-list">
        <li
          v-for="chunk in chunks"
          :key="chunk.chunk_id"
          :data-testid="'knowledge-chunk-' + chunk.chunk_id"
        >
          <p>
            序号 {{ chunk.chunk_index }}；父章节：{{ chunk.parent_section }}；
            规则编号：{{ chunk.rule_number ?? '—' }}；术语：{{ chunk.term ?? '—' }}
          </p>
          <pre data-testid="knowledge-chunk-content">{{ chunk.content }}</pre>
          <p class="meta">上文：{{ chunk.context.before || '（无相邻片段）' }}</p>
          <p class="meta">下文：{{ chunk.context.after || '（无相邻片段）' }}</p>
        </li>
      </ul>
    </div>
  </div>
</template>

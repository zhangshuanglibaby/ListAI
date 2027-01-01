<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  downloadVerifiedExport,
  fetchDownloadHistory,
  fetchExportReadback,
  requestExportReadback,
  type DownloadRecord,
  type ReadbackState,
} from './api'

const props = defineProps<{
  productId: string
  scopeId: string
  csrfToken: string
}>()

const busy = ref(false)
const error = ref('')
const message = ref('')
const state = ref<ReadbackState | null>(null)
const history = ref<DownloadRecord[]>([])
const pendingExportId = ref('')

const notices = computed(() => state.value?.notices ?? null)
const readbacks = computed(() => state.value?.readbacks ?? [])
const delivery = computed(() => state.value?.delivery ?? null)
const canDeliver = computed(
  () => !!state.value && !state.value.readback_verified && !busy.value,
)

function idempotencyKey(): string {
  const random = Math.random().toString(36).slice(2, 10)
  return `readback-${pendingExportId.value}-${Date.now()}-${random}`
}

async function load(): Promise<void> {
  if (!pendingExportId.value) return
  const outcome = await fetchExportReadback({
    exportId: pendingExportId.value,
    scopeId: props.scopeId || null,
  })
  if (!outcome.ok) {
    error.value = outcome.message
    state.value = null
    return
  }
  error.value = ''
  state.value = outcome.data
}

async function loadHistory(): Promise<void> {
  const outcome = await fetchDownloadHistory({ scopeId: props.scopeId || null, limit: 10 })
  if (outcome.ok) {
    history.value = outcome.data.items
  }
}

async function submitReadback(): Promise<void> {
  if (!pendingExportId.value || busy.value) return
  busy.value = true
  message.value = ''
  const outcome = await requestExportReadback({
    exportId: pendingExportId.value,
    idempotencyKey: idempotencyKey(),
    scopeId: props.scopeId || null,
    csrfToken: props.csrfToken,
  })
  busy.value = false
  if (!outcome.ok) {
    error.value = outcome.message
    message.value = ''
    await load()
    return
  }
  error.value = ''
  message.value = outcome.data.message ?? ''
  await load()
  await loadHistory()
}

async function download(exportId: string): Promise<void> {
  const outcome = await downloadVerifiedExport({
    exportId,
    scopeId: props.scopeId || null,
  })
  if (!outcome.ok) {
    error.value = outcome.message
    return
  }
  error.value = ''
  const url = URL.createObjectURL(outcome.blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = outcome.filename
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  URL.revokeObjectURL(url)
}

watch(
  () => [props.productId, props.scopeId],
  () => {
    state.value = null
    error.value = ''
    message.value = ''
    void loadHistory()
  },
  { immediate: true },
)
</script>

<template>
  <section class="verified-download" data-testid="verified-download-panel">
    <h4>回读校验、历史下载与失败恢复</h4>

    <p class="notice" data-testid="verified-download-local-notice">
      {{ notices?.local_simulation ?? '本地模拟 · 非店铺页面' }}
    </p>
    <p class="notice" data-testid="verified-download-check-notice">
      {{ notices?.local_check ?? '本地校验：仅覆盖所选字段、版本与项目规则' }}
    </p>
    <p class="meta">
      本面板只读本地私有卷：回读重新读取字节、重算文件摘要、重新解析、重新跑整款闸门，
      并用同一个渲染器重算期望行逐列比对；交付前重查批准与版本。
      缺件、摘要不符、校验失败或改名后登记失败时都不提供下载。
      全程零 Shopify、对象存储与真实模型请求。
    </p>

    <div class="form">
      <label class="pick">
        导出标识
        <input
          v-model="pendingExportId"
          type="text"
          data-testid="verified-download-export-id"
          placeholder="exp-…"
        />
      </label>
      <button type="button" :disabled="busy" data-testid="verified-download-load" @click="load">
        读取回读报告
      </button>
      <button
        type="button"
        :disabled="busy"
        data-testid="verified-download-history-reload"
        @click="loadHistory"
      >
        刷新下载历史
      </button>
    </div>

    <p v-if="error" class="error" data-testid="verified-download-error">{{ error }}</p>
    <p v-if="message" class="message" data-testid="verified-download-message">{{ message }}</p>

    <div v-if="state" class="summary" data-testid="verified-download-summary">
      <p class="meta">
        {{ state.status_label }} · 导出 {{ state.export_id }} ·
        {{ state.counts.products }} 款 / {{ state.counts.skus }} 个 SKU / {{ state.counts.rows }} 行
      </p>
      <p class="meta">
        模板 {{ state.template.version }} · 编码 {{ state.template.encoding }} ·
        文件摘要 {{ state.file.digest.slice(0, 16) }}… · {{ state.file.size_bytes }} 字节
      </p>
      <p class="meta">
        回读校验：{{ state.readback_verified ? '已通过' : '未通过' }} ·
        可下载：{{ state.download_available ? '是' : '否' }} ·
        状态：{{ state.state ?? '—' }}
      </p>
      <p class="meta">{{ notices?.no_external ?? '全程零 Shopify、对象存储与真实模型请求' }}</p>

      <div v-if="state.excluded.length" class="excluded" data-testid="verified-download-excluded">
        <p class="meta">被整款排除、不会写进文件的商品：</p>
        <ul class="plain-list">
          <li v-for="entry in state.excluded" :key="String(entry.product_id)">
            {{ entry.product_id }} · 来源：{{
              (entry.sources as string[] | undefined)?.join('、') ?? '—'
            }}
          </li>
        </ul>
      </div>

      <button
        type="button"
        :disabled="!canDeliver"
        data-testid="verified-download-submit"
        @click="submitReadback"
      >
        执行回读校验并登记成功（仅本地校验）
      </button>

      <button
        v-if="state.download_available"
        type="button"
        data-testid="verified-download-download"
        @click="download(state.export_id)"
      >
        下载已登记成功的无图草稿
      </button>
    </div>

    <div v-if="readbacks.length" class="reports" data-testid="verified-download-reports">
      <p class="meta">回读报告（只读；不含任何磁盘地址）：</p>
      <div v-for="report in readbacks" :key="report.readback_id" class="report">
        <p class="meta">
          {{ report.readback_id }} · {{ report.outcome === 'verified' ? '通过' : '未通过' }} ·
          {{ report.created_at ?? '—' }}
        </p>
        <ul class="plain-list">
          <li v-for="check in report.report.checks ?? []" :key="check.check">
            {{ check.passed ? '✓' : '✗' }} {{ check.check }} · {{ check.rule }} · {{ check.detail }}
          </li>
        </ul>
      </div>
    </div>

    <div v-if="delivery" class="delivery" data-testid="verified-download-delivery">
      <p class="meta">
        成功记录 {{ delivery.download_id }} · {{ delivery.status_label }} ·
        {{ delivery.state_label }}
      </p>
      <p class="meta">
        当时的模板 {{ delivery.template.version }} · 文件摘要
        {{ delivery.file.digest.slice(0, 16) }}… · {{ delivery.counts.rows }} 行
      </p>
    </div>

    <div v-if="history.length" class="history" data-testid="verified-download-history">
      <p class="meta">
        成功下载历史（EXPORTED 只表示当前已批版本有成功记录；历史版本仍可下载）：
      </p>
      <ul class="plain-list">
        <li v-for="entry in history" :key="entry.download_id">
          {{ entry.export_id }} · {{ entry.state_label }} · {{ entry.counts.rows }} 行 ·
          摘要 {{ entry.file.digest.slice(0, 16) }}…
          <button
            type="button"
            data-testid="verified-download-history-download"
            @click="download(entry.export_id)"
          >
            下载
          </button>
        </li>
      </ul>
    </div>
  </section>
</template>

<style scoped>
.verified-download {
  border: 1px solid #e5e9f0;
  border-radius: 4px;
  padding: 12px;
  margin-bottom: 16px;
}

.notice {
  font-size: 13px;
  font-weight: 600;
  color: #1c5fb8;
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

.summary,
.excluded,
.reports,
.report,
.delivery,
.history {
  border: 1px solid #e5e9f0;
  border-radius: 4px;
  padding: 8px;
  margin-bottom: 12px;
}

.pick {
  display: block;
  font-size: 12px;
  margin: 8px 0;
}

.plain-list {
  list-style: none;
  padding-left: 0;
  font-size: 12px;
}
</style>

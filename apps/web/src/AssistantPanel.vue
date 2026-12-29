<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import {
  createAssistantTurn,
  fetchAssistantTurn,
  openAssistantEvents,
  type AssistantCard,
  type AssistantContext,
  type AssistantListCardItem,
  type AssistantTurn,
} from './api'

const props = defineProps<{
  scopeId: string
  scopeName: string
  selectedProductId: string
  selectedProductRevision: number | null
  csrfToken: string
}>()

const emit = defineEmits<{ (e: 'close'): void }>()

const SAMPLES = [
  { id: 'devflow-assistant-duplicate-name', label: '同名商品澄清' },
  { id: 'devflow-assistant-detail', label: '当前选择详情' },
  { id: 'devflow-assistant-empty', label: '空结果检索' },
  { id: 'devflow-assistant-out-of-scope', label: '越界商品' },
  { id: 'devflow-assistant-injection', label: '指令性商品文字' },
  { id: 'devflow-assistant-no-progress', label: '重复无进展查询' },
] as const

const ALLOWED_CARD_TYPES = new Set(['product_list', 'product_detail'])
const ALLOWED_SOURCE_TOOLS = new Set(['search_products', 'get_product_detail'])
const TERMINAL_STATUSES = new Set(['completed', 'failed', 'stopped'])

const question = ref('')
const sampleId = ref<string>(SAMPLES[0].id)
const useContext = ref(true)
const busy = ref(false)
const error = ref('')
const options = ref<string[]>([])
const turn = ref<AssistantTurn | null>(null)
const cards = ref<AssistantCard[]>([])
const streamText = ref('')
const streamDone = ref(false)
const disconnected = ref(false)
const lastEventId = ref(0)

let source: EventSource | null = null
let activeTurnId = ''

const contextLabel = computed(() => {
  if (!useContext.value) return '已清除（本次提问不携带当前选择）'
  if (!props.selectedProductId) return '未选择商品（可在商品页勾选后提问）'
  const revision = props.selectedProductRevision
  return revision
    ? `${props.selectedProductId} · 修订 ${revision}`
    : props.selectedProductId
})

function closeStream(): void {
  if (source) {
    source.close()
    source = null
  }
}

function parseEvent(raw: string): {
  id: number
  type: string
  payload: Record<string, unknown>
} | null {
  try {
    const parsed = JSON.parse(raw) as Record<string, unknown>
    if (typeof parsed.id !== 'number' || typeof parsed.type !== 'string') return null
    return {
      id: parsed.id,
      type: parsed.type,
      payload:
        parsed.payload && typeof parsed.payload === 'object'
          ? (parsed.payload as Record<string, unknown>)
          : {},
    }
  } catch {
    return null
  }
}

function isListPayload(payload: AssistantCard['payload']): payload is {
  items: AssistantListCardItem[]
  next_cursor: string | null
} {
  return (
    Array.isArray((payload as { items?: unknown }).items) &&
    'next_cursor' in payload
  )
}

function detailPayload(card: AssistantCard): {
  product_id: string
  name: string
  internal_code: string
  archive_status: string
  revision: number
} | null {
  if (card.card_type !== 'product_detail') return null
  const payload = card.payload as {
    product_id?: unknown
    name?: unknown
    internal_code?: unknown
    archive_status?: unknown
    revision?: unknown
  }
  if (
    typeof payload.product_id !== 'string' ||
    typeof payload.name !== 'string' ||
    typeof payload.internal_code !== 'string' ||
    typeof payload.archive_status !== 'string' ||
    typeof payload.revision !== 'number'
  ) {
    return null
  }
  return {
    product_id: payload.product_id,
    name: payload.name,
    internal_code: payload.internal_code,
    archive_status: payload.archive_status,
    revision: payload.revision,
  }
}

function isValidCard(value: unknown): value is AssistantCard {
  if (!value || typeof value !== 'object') return false
  const card = value as Record<string, unknown>
  return (
    typeof card.card_type === 'string' &&
    ALLOWED_CARD_TYPES.has(card.card_type) &&
    typeof card.source_tool === 'string' &&
    ALLOWED_SOURCE_TOOLS.has(card.source_tool) &&
    typeof card.resource_id === 'string' &&
    card.payload !== null &&
    typeof card.payload === 'object'
  )
}

async function reloadStoredTurn(
  turnId: string,
  syncStream: boolean,
): Promise<boolean> {
  const result = await fetchAssistantTurn(turnId, props.scopeId || null)
  if (!result.ok || !result.data) {
    disconnected.value = true
    error.value = `${result.message} 可点击「读取已存回复」重试，不会重复提交模型请求。`
    return false
  }
  turn.value = result.data
  cards.value = result.data.cards.filter(isValidCard)
  if (syncStream) {
    streamText.value = result.data.answer_text
  }
  return true
}

function openStream(turnId: string): void {
  closeStream()
  const opened = openAssistantEvents(turnId, props.scopeId || null)
  if (!opened) {
    void reloadStoredTurn(turnId, true).then(() => {
      if (turn.value && TERMINAL_STATUSES.has(turn.value.status)) {
        streamDone.value = true
        disconnected.value = false
      }
    })
    return
  }
  source = opened

  const handle = (eventType: string) => (rawEvent: Event) => {
    if (turnId !== activeTurnId) return
    const parsed = parseEvent(String((rawEvent as MessageEvent).data ?? ''))
    if (!parsed || parsed.id <= lastEventId.value || parsed.type !== eventType) return
    lastEventId.value = parsed.id
    if (parsed.type === 'answer_delta') {
      const delta = parsed.payload.delta
      if (typeof delta === 'string') {
        streamText.value += delta
      }
      return
    }
    if (parsed.type === 'card_ready') {
      if (isValidCard(parsed.payload.card)) {
        const card = parsed.payload.card
        const exists = cards.value.some(
          (item) =>
            item.card_type === card.card_type &&
            item.resource_id === card.resource_id &&
            item.source_tool === card.source_tool,
        )
        if (!exists) cards.value = [...cards.value, card]
      }
      return
    }
    if (parsed.type === 'completed' || parsed.type === 'failed') {
      streamDone.value = true
      disconnected.value = false
      closeStream()
      void reloadStoredTurn(turnId, true).then(() => {
        if (parsed.type === 'failed') {
          error.value = '本轮助手查询未完成，已保留已存记录；请更换样本或由人工核对。'
        }
      })
    }
  }

  opened.addEventListener('answer_delta', handle('answer_delta'))
  opened.addEventListener('card_ready', handle('card_ready'))
  opened.addEventListener('completed', handle('completed'))
  opened.addEventListener('failed', handle('failed'))
  opened.onerror = () => {
    if (turnId !== activeTurnId || streamDone.value) return
    closeStream()
    void reloadStoredTurn(turnId, true).then(() => {
      if (turn.value && TERMINAL_STATUSES.has(turn.value.status)) {
        // 服务端下发终态事件后关闭连接是正常结束，不是断线。
        streamDone.value = true
        disconnected.value = false
        return
      }
      disconnected.value = true
      error.value =
        '事件流已中断，当前轮次仍在服务端保存。可点击「读取已存回复」继续查看，不会重复提交模型请求。'
    })
  }
}

async function submit(): Promise<void> {
  if (busy.value) return
  const text = question.value.trim()
  if (!text) {
    error.value = '请先输入要查询的问题。'
    return
  }
  if (!props.csrfToken) {
    error.value = '会话校验令牌不可用，请刷新页面后重试。'
    return
  }

  busy.value = true
  error.value = ''
  options.value = []
  closeStream()
  // 每轮开始都清空流式文本与卡片，避免历史事件重放造成重复渲染。
  streamText.value = ''
  cards.value = []
  turn.value = null
  lastEventId.value = 0
  streamDone.value = false
  disconnected.value = false

  const context: AssistantContext = useContext.value && props.selectedProductId
    ? { selected_product_id: props.selectedProductId }
    : {}
  const outcome = await createAssistantTurn(
    {
      question: text,
      sample_id: sampleId.value,
      mode: 'replay',
      context,
      scope_id: props.scopeId || null,
    },
    props.csrfToken,
  )
  if (!outcome.ok) {
    busy.value = false
    error.value = outcome.message
    options.value = outcome.options
    return
  }

  activeTurnId = outcome.data.turn_id
  await reloadStoredTurn(activeTurnId, false)
  busy.value = false
  openStream(activeTurnId)
}

async function readStoredReply(): Promise<void> {
  const id = turn.value?.turn_id || activeTurnId
  if (!id) return
  closeStream()
  streamDone.value = true
  const ok = await reloadStoredTurn(id, true)
  if (ok) {
    disconnected.value = false
    error.value = ''
  }
}

function clearContext(): void {
  useContext.value = false
  turn.value = null
  cards.value = []
  streamText.value = ''
  error.value = ''
  options.value = []
  disconnected.value = false
  streamDone.value = false
  closeStream()
}

function restoreContext(): void {
  useContext.value = true
}

onBeforeUnmount(() => {
  closeStream()
})
</script>

<template>
  <section class="card assistant" data-testid="assistant-panel">
    <div class="assistant-head">
      <span class="label">全局助手 · 只读查询</span>
      <button type="button" data-testid="assistant-close" @click="emit('close')">
        收起助手
      </button>
    </div>
    <p class="meta">
      角色：Doubao-Seed-Evolving；仅回放模式，只读工具 search_products 与 get_product_detail。
    </p>
    <div class="assistant-context" data-testid="assistant-context">
      <p>
        当前范围：{{ props.scopeName || props.scopeId || '未选择' }}
        <span v-if="props.scopeId">（{{ props.scopeId }}）</span>
      </p>
      <p>
        当前选择：<strong>{{ contextLabel }}</strong>
        <span class="meta"> · 来源：当前页面选择</span>
      </p>
      <div class="assistant-context-actions">
        <button
          type="button"
          data-testid="assistant-clear-context"
          :disabled="!useContext"
          @click="clearContext"
        >
          清除上下文
        </button>
        <button
          v-if="!useContext"
          type="button"
          data-testid="assistant-restore-context"
          @click="restoreContext"
        >
          恢复当前选择
        </button>
      </div>
    </div>

    <div class="assistant-form">
      <label>
        回放样本
        <select v-model="sampleId" data-testid="assistant-sample">
          <option v-for="item in SAMPLES" :key="item.id" :value="item.id">
            {{ item.label }}（{{ item.id }}）
          </option>
        </select>
      </label>
      <label>
        问题
        <textarea
          v-model="question"
          rows="2"
          data-testid="assistant-question"
          placeholder="例如：帮我查一下这款双肩背包"
        />
      </label>
      <button
        type="button"
        data-testid="assistant-submit"
        :disabled="busy"
        @click="submit"
      >
        {{ busy ? '查询中…' : '询问助手' }}
      </button>
    </div>

    <p v-if="error" class="error" role="alert" data-testid="assistant-error">
      {{ error }}
      <span v-if="options.length">下一步：{{ options.join(' / ') }}</span>
    </p>
    <p
      v-if="disconnected"
      class="error"
      role="status"
      data-testid="assistant-disconnected"
    >
      事件流已中断。已保存的回复仍可读取，不会重复提交模型请求。
      <button type="button" data-testid="assistant-read-stored" @click="readStoredReply">
        读取已存回复
      </button>
    </p>

    <div v-if="turn" class="assistant-result" data-testid="assistant-result">
      <p class="meta">
        轮次：{{ turn.turn_id }} · 版本 {{ turn.revision }} · 状态 {{ turn.status }}
        · 停止原因 {{ turn.stop_reason || '—' }} · 来源 {{ turn.role }} / {{ turn.mode }}
        · Trace {{ turn.trace_id }}
      </p>
      <p v-if="turn.context.selected_product_id" class="meta">
        依据商品：{{ turn.context.selected_product_id }}（本轮以请求时的选择为准）
      </p>
      <p class="message" data-testid="assistant-answer">
        {{ streamText || turn.answer_text }}
      </p>
      <p v-if="!turn.answer_text && !cards.length" class="meta">
        本轮没有生成答复或卡片；请更换样本或核对当前范围后重试。
      </p>

      <div class="assistant-cards" data-testid="assistant-cards">
        <div
          v-for="(card, index) in cards"
          :key="`${card.card_type}-${card.resource_id}-${index}`"
          class="assistant-card"
          :data-testid="`assistant-card-${card.card_type}`"
        >
          <p class="meta">
            受控卡片：{{ card.card_type }} · 来源 {{ card.source_tool }} ·
            资源 {{ card.resource_id }} · 修订 {{ card.revision }} · Trace {{ card.trace_id }}
          </p>
          <template v-if="card.card_type === 'product_list' && isListPayload(card.payload)">
            <ul>
              <li v-for="item in card.payload.items" :key="item.product_id">
                {{ item.name }}（{{ item.internal_code }} · {{ item.archive_status }} ·
                {{ item.product_id }}）
              </li>
            </ul>
            <p v-if="card.payload.next_cursor" class="meta">还有下一页，请缩小范围后重新查询。</p>
          </template>
          <template v-else-if="card.card_type === 'product_detail' && detailPayload(card)">
            <p>
              {{ detailPayload(card)?.name }} ·
              {{ detailPayload(card)?.internal_code }} ·
              {{ detailPayload(card)?.archive_status }} ·
              修订 {{ detailPayload(card)?.revision }} ·
              {{ detailPayload(card)?.product_id }}
            </p>
          </template>
        </div>
      </div>
      <p class="meta">
        工具调用 {{ turn.tool_call_count }} 次 · 模型调用 {{ turn.model_call_count }} 次 ·
        耗时 {{ turn.elapsed_ms }} ms · 费用状态 {{ turn.cost_state }}
      </p>
    </div>
  </section>
</template>

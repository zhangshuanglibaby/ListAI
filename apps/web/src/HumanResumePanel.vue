<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  coordinateHumanResume,
  fetchHumanResumeState,
  holdForHumanResume,
  type HumanResumeEvent,
  type HumanResumeRequestRecord,
  type HumanResumeResult,
  type HumanResumeState,
  type HumanResumeWait,
} from './api'

const props = defineProps<{
  productId: string
  scopeId: string
  csrfToken: string
  skus: unknown[]
  taskId?: string
  threadId?: string
}>()

const EVENT_LABELS: Record<string, string> = {
  wait_entered: '进入人工等待',
  lease_released: '释放租约与执行槽',
  resume_requested: '受理恢复请求',
  resume_enqueued: '以原线程重新入队',
  resume_still_waiting: '继续等待',
  resume_rejected: '明确拒绝',
  resume_failed: '入队失败（可重试）',
  path_stopped: '旧路径已停止',
}

const taskId = ref(props.taskId ?? '')
const threadId = ref(props.threadId ?? '')
const decisionId = ref('')
const checkpointId = ref('')
const waitingReason = ref('关键证据待审，等待人工核实。')
const currentInputVersion = ref('')

const busy = ref(false)
const error = ref('')
const message = ref('')
const state = ref<HumanResumeState | null>(null)
const lastResult = ref<HumanResumeResult | null>(null)

const waits = computed<HumanResumeWait[]>(() => state.value?.waits ?? [])
const requests = computed<HumanResumeRequestRecord[]>(() => state.value?.requests ?? [])
const history = computed<HumanResumeEvent[]>(() => state.value?.history ?? [])
const guarantees = computed(() => state.value?.guarantees ?? null)
const currentWait = computed<HumanResumeWait | null>(() => {
  const key = threadId.value
  if (!key) return waits.value[0] ?? null
  return waits.value.find((item) => item.thread_id === key) ?? null
})
const pending = computed(() => lastResult.value?.pending ?? null)

function label(kind: string): string {
  return EVENT_LABELS[kind] ?? kind
}

async function load() {
  if (!props.productId) return
  const listed = await fetchHumanResumeState({
    productId: props.productId,
    taskId: taskId.value || null,
    scopeId: props.scopeId || null,
  })
  if (!listed.ok) {
    error.value = listed.message
    return
  }
  error.value = ''
  state.value = listed.data
}

async function submitWait() {
  if (busy.value) return
  busy.value = true
  message.value = ''
  const outcome = await holdForHumanResume({
    productId: props.productId,
    taskId: taskId.value,
    threadId: threadId.value,
    checkpointId: checkpointId.value,
    waitingReason: waitingReason.value,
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
  message.value = outcome.data.rerun
    ? '重跑同一代次：纯中断，没有任何写入、模型调用或文件。'
    : '已进入人工等待，租约与执行槽已释放。'
  await load()
}

async function submitResume() {
  if (busy.value) return
  busy.value = true
  message.value = ''
  const outcome = await coordinateHumanResume({
    productId: props.productId,
    taskId: taskId.value,
    threadId: threadId.value,
    decisionId: decisionId.value,
    currentInputVersion: currentInputVersion.value || null,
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
  if (outcome.data.resumed) {
    message.value = outcome.data.replayed
      ? '重复请求：已收敛到同一次有效继续。'
      : '已以原线程重新入队一次。'
  } else if (outcome.data.rejected) {
    message.value = '已明确拒绝：旧路径停止，请重新核实后再恢复。'
  } else if (outcome.data.still_waiting) {
    message.value = '仍待补充，继续等待，不重新入队。'
  } else {
    message.value = outcome.data.message ?? '已受理。'
  }
  await load()
}

watch(
  () => [props.productId, props.scopeId, props.taskId, props.threadId],
  () => {
    if (props.taskId) taskId.value = props.taskId
    if (props.threadId) threadId.value = props.threadId
    void load()
  },
  { immediate: true },
)
</script>

<template>
  <section class="human-resume" data-testid="human-resume-panel">
    <h4>人工等待后恢复</h4>
    <p class="meta">
      等待节点只做中断并释放租约与执行槽；决定与检查点都持久化后才以原线程重新入队一次。
      恢复不等于确认：机器不会把任何事实标记为已确认，也不会覆盖人工结果。
    </p>

    <p v-if="error" class="error" data-testid="human-resume-error">{{ error }}</p>
    <p v-if="message" class="message" data-testid="human-resume-message">{{ message }}</p>

    <div class="form">
      <label>
        任务
        <input v-model="taskId" data-testid="human-resume-task" placeholder="tsk-..." />
      </label>
      <label>
        线程
        <input v-model="threadId" data-testid="human-resume-thread" placeholder="uwf-..." />
      </label>
      <label>
        检查点
        <input v-model="checkpointId" data-testid="human-resume-checkpoint" placeholder="ckpt-..." />
      </label>
      <label>
        等待原因
        <input v-model="waitingReason" data-testid="human-resume-reason" />
      </label>
      <button
        type="button"
        :disabled="busy || !taskId || !threadId || !checkpointId"
        data-testid="human-resume-hold"
        @click="submitWait"
      >
        进入人工等待
      </button>
    </div>

    <div class="form">
      <label>
        决定标识
        <input v-model="decisionId" data-testid="human-resume-decision" placeholder="dcn-..." />
      </label>
      <label>
        当前资料版本（可选）
        <input
          v-model="currentInputVersion"
          data-testid="human-resume-input-version"
          placeholder="留空表示资料未变"
        />
      </label>
      <button
        type="button"
        :disabled="busy || !taskId || !threadId || !decisionId"
        data-testid="human-resume-resume"
        @click="submitResume"
      >
        协调恢复
      </button>
      <button type="button" :disabled="busy" data-testid="human-resume-refresh" @click="load">
        刷新
      </button>
    </div>

    <div v-if="currentWait" class="wait" data-testid="human-resume-wait">
      <p>
        等待状态：<strong>{{ currentWait.status_label }}</strong> · 代次
        {{ currentWait.input_generation }}
      </p>
      <p class="meta">
        租约持有者：{{ currentWait.lease_owner ?? '已释放' }} · 执行槽：{{
          currentWait.slot_released ? '已释放' : '占用中'
        }}
      </p>
      <p class="meta">{{ currentWait.waiting_reason }}</p>
    </div>

    <div v-if="pending" class="pending" data-testid="human-resume-pending">
      <p class="meta">
        待处理：阻断 {{ pending.blocking_open }} · 等待补充 {{ pending.waiting }} · 待复核观测
        {{ pending.pending_observations }} · 待复核事实 {{ pending.facts_needing_recheck }}
      </p>
    </div>

    <ul class="plain-list" data-testid="human-resume-requests">
      <li v-for="item in requests" :key="item.request_id">
        {{ item.status_label }} · {{ item.decision_id }} ·
        {{ item.enqueued_at ? `已入队 ${item.enqueued_at}` : '未入队' }}
      </li>
      <li v-if="!requests.length" class="meta">还没有恢复请求。</li>
    </ul>

    <ul class="plain-list" data-testid="human-resume-history">
      <li v-for="item in history" :key="item.event_id">
        {{ label(item.kind) }} · {{ item.created_at ?? '' }}
      </li>
      <li v-if="!history.length" class="meta">还没有恢复历史。</li>
    </ul>

    <p v-if="guarantees" class="meta" data-testid="human-resume-guarantees">
      自动确认：{{ guarantees.auto_confirm ? '允许' : '禁止' }} · 机器可确认：{{
        guarantees.machine_may_confirm ? '是' : '否'
      }}
      · 可覆盖人工结果：{{ guarantees.may_overwrite_human_results ? '是' : '否' }}
    </p>
  </section>
</template>

<style scoped>
.human-resume {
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

.form label {
  display: flex;
  flex-direction: column;
  font-size: 12px;
  gap: 2px;
}

.wait,
.pending {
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

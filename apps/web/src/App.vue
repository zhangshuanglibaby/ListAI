<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { fetchHealth, type ServiceState } from './api'

const state = ref<ServiceState>('checking')
const message = ref('正在检查本地服务状态…')
const lastChecked = ref('')

const STATUS_LABEL: Record<ServiceState, string> = {
  checking: '检查中',
  available: '可用',
  unavailable: '暂不可用',
}

async function refresh() {
  state.value = 'checking'
  message.value = '正在检查本地服务状态…'
  const result = await fetchHealth()
  state.value = result.state
  message.value =
    result.state === 'available'
      ? '本地应用可用：API 与 PostgreSQL 均已就绪。'
      : '暂不可用：无法连接本地服务或数据库，请确认服务已启动后点击刷新重查。'
  lastChecked.value = new Date().toLocaleString('zh-CN')
}

onMounted(() => {
  void refresh()
})
</script>

<template>
  <main class="page">
    <h1>ListAI 本地运行状态</h1>
    <p class="lead">仅用于确认本地应用与数据库是否就绪，不连接店铺、外部模型或云服务。</p>
    <section class="card" :data-status="state">
      <span class="label">当前状态</span>
      <strong data-testid="overall-status" :data-status="state" aria-live="polite">
        {{ STATUS_LABEL[state] }}
      </strong>
      <p class="message" data-testid="status-message">{{ message }}</p>
      <p v-if="lastChecked" class="meta">最近检查：{{ lastChecked }}</p>
      <button type="button" :disabled="state === 'checking'" @click="refresh">刷新重查</button>
    </section>
  </main>
</template>

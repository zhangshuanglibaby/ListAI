<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import TaskPanel from './TaskPanel.vue'
import BatchProcessingPanel from './BatchProcessingPanel.vue'
import AssistantPanel from './AssistantPanel.vue'
import AssistantProposalsPanel from './AssistantProposalsPanel.vue'
import AssistantDiagnosisPanel from './AssistantDiagnosisPanel.vue'
import CardLinkPanel from './CardLinkPanel.vue'
import AssistantEvaluationPanel from './AssistantEvaluationPanel.vue'
import ProductEvaluationPanel from './ProductEvaluationPanel.vue'
import RetrievalEvaluationPanel from './RetrievalEvaluationPanel.vue'
import LocalTracingPanel from './LocalTracingPanel.vue'
import ExperimentReportPanel from './ExperimentReportPanel.vue'
import ExperimentComparisonPanel from './ExperimentComparisonPanel.vue'
import ImportMappingPanel from './ImportMappingPanel.vue'
import ImportConfirmPanel from './ImportConfirmPanel.vue'
import ZipImageImportPanel from './ZipImageImportPanel.vue'
import ReimportDiffPanel from './ReimportDiffPanel.vue'
import ProductImagePanel from './ProductImagePanel.vue'
import AttributeDraftPanel from './AttributeDraftPanel.vue'
import ListingPanel from './ListingPanel.vue'
import SupplierLinksPanel from './SupplierLinksPanel.vue'
import VisionCandidatePanel from './VisionCandidatePanel.vue'
import TextCandidatePanel from './TextCandidatePanel.vue'
import NormalizeCandidatePanel from './NormalizeCandidatePanel.vue'
import ConflictAnalysisPanel from './ConflictAnalysisPanel.vue'
import UnderstandingWorkflowPanel from './UnderstandingWorkflowPanel.vue'
import EvidenceReviewPanel from './EvidenceReviewPanel.vue'
import HumanResumePanel from './HumanResumePanel.vue'
import ListingGenerationPanel from './ListingGenerationPanel.vue'
import ListingRevisionPanel from './ListingRevisionPanel.vue'
import ClaimReviewPanel from './ClaimReviewPanel.vue'
import LocalPreviewPanel from './LocalPreviewPanel.vue'
import DraftCsvPanel from './DraftCsvPanel.vue'
import VerifiedDownloadPanel from './VerifiedDownloadPanel.vue'
import KnowledgeDocumentsPanel from './KnowledgeDocumentsPanel.vue'
import KnowledgeRetrievalPanel from './KnowledgeRetrievalPanel.vue'
import {
  archiveProduct,
  createDemo,
  createExtraction,
  createProduct,
  createSupplier,
  enqueueProfileCheck,
  fetchHealth,
  fetchProduct,
  fetchProducts,
  fetchScopes,
  fetchSession,
  fetchSettings,
  fetchSkus,
  fetchSuppliers,
  fetchWorkbench,
  login,
  logout,
  resetDemo,
  updateProduct,
  updateSupplier,
  type ExtractionFailure,
  type ExtractionOutcome,
  type ExtractionSuccess,
  type ModelCapability,
  type ModelRole,
  type ModuleItem,
  type Product,
  type ProductConflictPayload,
  type ResetResult,
  type RevisionConflictPayload,
  type ScopeItem,
  type ServiceState,
  type SessionInfo,
  type SettingsPayload,
  type Sku,
  fetchAssetContent,
  type Asset,
  type AssetPurpose,
  type Supplier,
  type TaskEnqueued,
  type WorkbenchPayload,
  uploadAsset,
} from './api'

const NAV_COLLAPSED_KEY = 'listai.pref.navCollapsed'
const SCOPE_KEY = 'listai.pref.scopeId'

function readPreference(key: string): string {
  try {
    if (typeof localStorage === 'undefined') return ''
    return localStorage.getItem(key) ?? ''
  } catch {
    return ''
  }
}

function writePreference(key: string, value: string): void {
  try {
    if (typeof localStorage === 'undefined') return
    localStorage.setItem(key, value)
  } catch {
    // 偏好写入失败不影响功能
  }
}

const state = ref<ServiceState>('checking')
const message = ref('正在检查本地服务状态…')
const lastChecked = ref('')

const session = ref<SessionInfo | null>(null)
const sessionChecked = ref(false)
const sessionMessage = ref('')
const username = ref('')
const password = ref('')
const loginError = ref('')
const submitting = ref(false)

const workbench = ref<WorkbenchPayload | null>(null)
const modules = ref<ModuleItem[]>([])
const settings = ref<SettingsPayload | null>(null)

// 模型角色与能力状态：只显示配置状态，不展示任何凭据
const modelRoles = computed<ModelRole[]>(() => settings.value?.model.roles ?? [])
const modelCapabilities = computed<ModelCapability[]>(
  () => settings.value?.model.capabilities ?? [],
)

// 文本提取演示：内置背包描述，结果区分回放、真实调用与未验证能力
const SAMPLE_EXTRACTION_INPUT = '双肩背包，尼龙材质，容量 20 升，重量 0.9 千克，颜色 黑色。'
const extractionBusy = ref(false)
const extractionError = ref('')
const extractionOutcome = ref<ExtractionOutcome | null>(null)
const extractionSuccess = computed<ExtractionSuccess | null>(() => {
  const outcome = extractionOutcome.value
  return outcome && outcome.ok ? outcome.data : null
})
const extractionFailure = computed<ExtractionFailure | null>(() => {
  const outcome = extractionOutcome.value
  return outcome && !outcome.ok ? outcome : null
})
const scopes = ref<ScopeItem[]>([])
const snapshotLoading = ref(false)
const snapshotError = ref('')
const activeModule = ref('workspace')
const navCollapsed = ref(false)
const assistantOpen = ref(false)

const demoName = ref('')
const demoBusy = ref(false)
const demoError = ref('')
const demoMessage = ref('')
const demoNameInput = ref<HTMLInputElement | null>(null)

const resetPreview = ref<ResetResult | null>(null)
const resetBusy = ref(false)
const resetError = ref('')
const resetMessage = ref('')

// 本地资料暂存：只展示原文件名与内容摘要，不展示磁盘地址或公开链接
const assetFile = ref<File | null>(null)
const assetFileInput = ref<HTMLInputElement | null>(null)
const assetPurpose = ref<AssetPurpose>('import_source')
const assetItems = ref<Asset[]>([])
const assetBusy = ref(false)
const assetError = ref('')
const assetMessage = ref('')
const assetPreview = ref<{ asset: Asset; text: string; objectUrl: string } | null>(null)

const supplierItems = ref<Supplier[]>([])
const supplierNextCursor = ref<string | null>(null)
const supplierStatus = ref<string>('active')
const supplierQuery = ref('')
const supplierLoading = ref(false)
const supplierBusy = ref(false)
const supplierError = ref('')
const supplierMessage = ref('')
const newSupplierName = ref('')
const newSupplierDescription = ref('')
const editingSupplierId = ref('')
const editName = ref('')
const editDescription = ref('')
const editStatus = ref<string>('active')
const editRevision = ref(0)
const editError = ref('')
const editConflict = ref<RevisionConflictPayload | null>(null)

// 商品：范围必须显式选择；分页、状态过滤与选择都只作用于当前页
const productScopeId = ref('')
const productItems = ref<Product[]>([])
const productNextCursor = ref<string | null>(null)
const productPageCursors = ref<string[]>([])
const productPageIndex = ref(1)
const productStatus = ref('')
const productCode = ref('')
const productQuery = ref('')
const productLoading = ref(false)
const productBusy = ref(false)
const productError = ref('')
const productMessage = ref('')
const selectedProductIds = ref<string[]>([])
const newProductName = ref('')
const newProductCode = ref('')
const productDetail = ref<Product | null>(null)
const productDetailLoading = ref(false)
const productDetailError = ref('')
const skuItems = ref<Sku[]>([])
const skuLoading = ref(false)
const skuError = ref('')
const editProductName = ref('')
const editProductRevision = ref(0)
const editProductError = ref('')
const editProductConflict = ref<ProductConflictPayload | null>(null)

// 商品详情内的档案检查提交：只负责入队，执行与结果由独立 Worker 进程写入
const productTaskBusy = ref(false)
const productTaskError = ref('')
const productTaskMessage = ref('')
const productTaskAccepted = ref<TaskEnqueued | null>(null)

const ARCHIVE_STATUS_LABEL: Record<string, string> = {
  DRAFT: '草稿（尚未核实）',
  INCOMPLETE: '资料不完整',
  NEEDS_REVIEW: '待审核',
  READY: '就绪',
  ARCHIVED: '已归档',
}

const STATUS_LABEL: Record<ServiceState, string> = {
  checking: '检查中',
  available: '可用',
  unavailable: '暂不可用',
}

const currentScope = computed<ScopeItem | null>(() => workbench.value?.scope ?? null)
const currentScopeId = computed<string>(() => workbench.value?.scope_id ?? '')
// 助手上下文来自当前页面选择；每次提问由请求携带，服务端重新判定权限与范围。
const assistantProductId = computed<string>(
  () => productDetail.value?.product_id ?? selectedProductIds.value[0] ?? '',
)
const assistantProductRevision = computed<number | null>(
  () => productDetail.value?.revision ?? null,
)
const assistantCsrfToken = computed<string>(() => session.value?.csrf_token ?? '')
const activeModuleItem = computed<ModuleItem | null>(
  () => modules.value.find((item) => item.key === activeModule.value) ?? null,
)
const breadcrumbTrail = computed<string[]>(() => [
  '工作台',
  activeModuleItem.value?.name ?? '工作台',
])
const isDemoScope = computed<boolean>(() => currentScope.value?.kind === 'demo')
const todoTotal = computed<number>(() => workbench.value?.todos?.total ?? 0)
const todoItems = computed<unknown[]>(() => workbench.value?.todos?.items ?? [])
const samples = computed<string[]>(() => workbench.value?.samples ?? [])
const emptyActions = computed<string[]>(
  () => workbench.value?.empty_state?.actions ?? [],
)

function formatTodo(item: unknown): string {
  if (typeof item === 'string') return item
  try {
    return JSON.stringify(item)
  } catch {
    return ''
  }
}

async function refreshHealth() {
  const result = await fetchHealth()
  state.value = result.state
  message.value =
    result.state === 'available'
      ? '本地应用可用：API 与 PostgreSQL 均已就绪。'
      : '暂不可用：无法连接本地服务或数据库，请确认服务已启动后点击刷新重查。'
  lastChecked.value = new Date().toLocaleString('zh-CN')
}

async function refreshSession() {
  session.value = await fetchSession()
  sessionChecked.value = true
}

// 快照请求序号：只允许最新一次请求写入界面，较慢的旧响应不得覆盖新范围
let snapshotSeq = 0

// 任务摘要请求序号：只允许最新一次响应写入界面，避免旧计数覆盖新状态
let taskSummarySeq = 0

function clearProtected() {
  // 使仍在途中的快照请求失效，避免退出或会话失效后旧响应重新填充受保护数据
  snapshotSeq += 1
  taskSummarySeq += 1
  workbench.value = null
  modules.value = []
  settings.value = null
  scopes.value = []
  snapshotError.value = ''
  resetPreview.value = null
  resetError.value = ''
  resetMessage.value = ''
  demoError.value = ''
  demoMessage.value = ''
  clearSupplierState()
  clearProductState()
  clearAssetState()
  extractionOutcome.value = null
  extractionError.value = ''
  productScopeId.value = ''
}

async function loadSettings() {
  const result = await fetchSettings()
  settings.value = result.ok ? result.data : null
}

async function sha256Hex(text: string): Promise<string> {
  const source = globalThis.crypto
  if (!source || !source.subtle) {
    throw new Error('digest unavailable')
  }
  const digest = await source.subtle.digest('SHA-256', new TextEncoder().encode(text))
  return Array.from(new Uint8Array(digest))
    .map((byte) => byte.toString(16).padStart(2, '0'))
    .join('')
}

async function runSampleExtraction() {
  if (extractionBusy.value) return
  const token = session.value?.csrf_token ?? ''
  if (!token) {
    extractionError.value = '会话已失效，请重新登录。'
    return
  }
  extractionBusy.value = true
  extractionError.value = ''
  extractionOutcome.value = null
  try {
    const digest = await sha256Hex(SAMPLE_EXTRACTION_INPUT)
    extractionOutcome.value = await createExtraction(
      {
        capability: 'text_extraction',
        mode: 'replay',
        sample_id: 'devflow-sample-1',
        input: SAMPLE_EXTRACTION_INPUT,
        input_digest: digest,
        template_version: 'text-extraction-v1',
        output_contract_version: 'extraction-v1',
      },
      token,
    )
  } catch {
    extractionError.value = '无法计算输入摘要，未发起提取。'
  } finally {
    extractionBusy.value = false
  }
}

async function refreshScopes() {
  const result = await fetchScopes()
  scopes.value = result.ok ? (result.data.scopes ?? []) : []
}

function applySnapshot(payload: WorkbenchPayload) {
  workbench.value = payload
  modules.value = Array.isArray(payload.modules) ? payload.modules : []
  writePreference(SCOPE_KEY, payload.scope_id)
  // 供应商列表跟随当前范围重新读取，不保留上一个范围的结果
  clearSupplierState()
  void loadSuppliers()
  // 商品列表同样跟随当前范围：范围显式带在请求里，不混入其他实例
  productScopeId.value = payload.scope_id
  clearProductState()
  void loadProducts()
  // 资料列表同样跟随当前范围：切换范围后不保留上一个范围的资料
  clearAssetState()
}

async function loadSnapshot(scopeId?: string | null) {
  const requested = (scopeId ?? '').trim()
  const seq = ++snapshotSeq
  // 快照重取期间丢弃仍在途中的任务摘要响应，避免旧计数写回新快照
  taskSummarySeq += 1
  snapshotLoading.value = true
  snapshotError.value = ''
  // 切换范围时先清空旧范围快照与提示，避免展示过期范围信息
  workbench.value = null
  modules.value = []
  resetPreview.value = null
  resetError.value = ''
  resetMessage.value = ''
  demoError.value = ''
  demoMessage.value = ''

  const result = await fetchWorkbench(requested || null)
  // 期间已发起更新的请求时丢弃本次过期响应，不写入任何状态
  if (seq !== snapshotSeq) return
  if (result.ok) {
    snapshotLoading.value = false
    applySnapshot(result.data)
    return
  }

  if (requested) {
    // 范围不存在或不可用时回退到默认范围，并清除失效偏好
    writePreference(SCOPE_KEY, '')
    const fallback = await fetchWorkbench(null)
    if (seq !== snapshotSeq) return
    snapshotLoading.value = false
    if (fallback.ok) {
      applySnapshot(fallback.data)
      return
    }
    snapshotError.value = fallback.message
    return
  }

  snapshotLoading.value = false
  snapshotError.value = result.message
}

async function loadProtected() {
  await Promise.all([loadSettings(), refreshScopes()])
  await loadSnapshot(readPreference(SCOPE_KEY))
}

async function refresh() {
  state.value = 'checking'
  message.value = '正在检查本地服务状态…'
  await Promise.all([refreshHealth(), refreshSession()])
  if (session.value) {
    await loadProtected()
  } else {
    clearProtected()
  }
}

async function submitLogin() {
  if (submitting.value) return
  submitting.value = true
  loginError.value = ''
  const outcome = await login(username.value, password.value)
  // 提交后立即清空密码输入框，任何情况下都不保留明文密码
  password.value = ''
  submitting.value = false
  if (outcome.ok) {
    session.value = outcome.session
    sessionChecked.value = true
    sessionMessage.value = ''
    username.value = ''
    await loadProtected()
    return
  }
  loginError.value = outcome.message
}

async function submitLogout() {
  const current = session.value
  if (!current) return
  const revoked = await logout(current.csrf_token)
  password.value = ''
  username.value = ''
  if (revoked) {
    session.value = null
    sessionMessage.value = '已退出登录，请重新登录。'
    clearProtected()
    return
  }
  const remaining = await fetchSession()
  session.value = remaining
  sessionMessage.value = remaining
    ? '退出未成功，请重试。'
    : '会话已失效，请重新登录。'
  if (!remaining) {
    clearProtected()
  }
}

function selectModule(key: string) {
  activeModule.value = key
}

function toggleNav() {
  navCollapsed.value = !navCollapsed.value
  writePreference(NAV_COLLAPSED_KEY, navCollapsed.value ? '1' : '0')
}

function toggleAssistant() {
  assistantOpen.value = !assistantOpen.value
}

function onScopeChange(event: Event) {
  const target = event.target as HTMLSelectElement | null
  if (!target) return
  void loadSnapshot(target.value)
}

function reloadCurrentScope() {
  void loadSnapshot(currentScopeId.value || null)
}

// 任务动作（提交、重试、取消、状态变化）后只刷新工作台任务摘要：
// 不清空范围、供应商、商品与资料状态，也不改动当前任务面板的筛选与详情
async function refreshTaskSummary() {
  const scopeId = currentScopeId.value || null
  if (!scopeId) return
  const seq = ++taskSummarySeq
  const result = await fetchWorkbench(scopeId)
  if (seq !== taskSummarySeq) return
  if (!result.ok) return
  const current = workbench.value
  // 范围已切换或快照已清空时丢弃本次摘要，不跨范围写回
  if (!current || current.scope_id !== result.data.scope_id) return
  workbench.value = { ...current, tasks: result.data.tasks }
}

function focusDemoForm() {
  activeModule.value = 'workspace'
  demoNameInput.value?.focus()
}

async function submitCreateDemo() {
  const current = session.value
  const name = demoName.value.trim()
  if (!current) return
  if (!name) {
    demoError.value = '请填写演示实例名称。'
    return
  }
  demoBusy.value = true
  demoError.value = ''
  demoMessage.value = ''
  const result = await createDemo(name, current.csrf_token)
  demoBusy.value = false
  if (!result.ok) {
    demoError.value = result.message
    return
  }
  demoName.value = ''
  const created = result.data
  const notice = `已创建演示实例 ${created.demo_id}，范围 ${created.scope_id}，样例文件 ${created.sample_manifest.count} 个。`
  await refreshScopes()
  await loadSnapshot(created.scope_id)
  // 快照切换完成后才提示，且仅当界面仍停留在刚创建的范围时展示
  if (currentScopeId.value === created.scope_id) {
    demoMessage.value = notice
  }
}

async function requestResetPreview() {
  const current = session.value
  const demoId = currentScope.value?.demo_id
  if (!current || !demoId) return
  resetBusy.value = true
  resetError.value = ''
  resetMessage.value = ''
  const result = await resetDemo(demoId, { confirm: false }, current.csrf_token)
  resetBusy.value = false
  if (!result.ok) {
    resetError.value = result.message
    return
  }
  resetPreview.value = result.data
}

async function confirmReset() {
  const current = session.value
  const demoId = currentScope.value?.demo_id
  const scopeId = currentScopeId.value
  if (!current || !demoId || !scopeId) return
  resetBusy.value = true
  resetError.value = ''
  const result = await resetDemo(
    demoId,
    { confirm: true, scope_id: scopeId },
    current.csrf_token,
  )
  resetBusy.value = false
  if (!result.ok) {
    resetError.value = result.message
    return
  }
  resetPreview.value = null
  const reloadedScope = result.data.scope_id
  // 重新读取服务端快照后再提示结果，避免展示旧范围信息
  await loadSnapshot(reloadedScope)
  if (currentScopeId.value === reloadedScope) {
    resetMessage.value = `已重置范围 ${reloadedScope}，实例本身保留。`
  }
}

function cancelReset() {
  resetPreview.value = null
  resetError.value = ''
}

// 资料请求序号：只允许最新一次请求写入界面
let assetSeq = 0

function revokeAssetPreview() {
  if (assetPreview.value?.objectUrl) {
    URL.revokeObjectURL(assetPreview.value.objectUrl)
  }
  assetPreview.value = null
}

function clearAssetState() {
  assetSeq += 1
  revokeAssetPreview()
  assetBusy.value = false
  assetFile.value = null
  assetItems.value = []
  assetError.value = ''
  assetMessage.value = ''
  if (assetFileInput.value) {
    assetFileInput.value.value = ''
  }
}

function onAssetFileChange(event: Event) {
  const target = event.target as HTMLInputElement | null
  assetFile.value = target?.files?.[0] ?? null
  assetError.value = ''
}

async function submitUploadAsset() {
  const current = session.value
  const file = assetFile.value
  if (!current) return
  if (!file) {
    assetError.value = '请先选择本地文件。'
    return
  }
  const seq = ++assetSeq
  assetBusy.value = true
  assetError.value = ''
  assetMessage.value = ''
  const result = await uploadAsset({
    file,
    purpose: assetPurpose.value,
    scopeId: currentScopeId.value || null,
    csrfToken: current.csrf_token,
  })
  if (seq !== assetSeq) return
  assetBusy.value = false
  if (!result.ok) {
    assetError.value = result.message
    return
  }
  assetFile.value = null
  if (assetFileInput.value) {
    assetFileInput.value.value = ''
  }
  assetItems.value = [
    result.data,
    ...assetItems.value.filter((item) => item.asset_id !== result.data.asset_id),
  ]
  assetMessage.value = `已暂存 ${result.data.original_filename}（身份 ${result.data.asset_id}）。`
}

async function previewAsset(item: Asset) {
  const result = await fetchAssetContent(item.asset_id, item.scope_id)
  if (!result.ok) {
    assetError.value = result.message
    return
  }
  revokeAssetPreview()
  let text = ''
  let objectUrl = ''
  if (item.mime_type === 'text/plain') {
    text = await result.data.text()
  } else if (item.mime_type.startsWith('image/')) {
    // 预览只在浏览器内存中生成临时对象地址，不指向磁盘或外部地址
    objectUrl = URL.createObjectURL(result.data)
  }
  assetPreview.value = { asset: item, text, objectUrl }
}

async function downloadAsset(item: Asset) {
  const result = await fetchAssetContent(item.asset_id, item.scope_id)
  if (!result.ok) {
    assetError.value = result.message
    return
  }
  const objectUrl = URL.createObjectURL(result.data)
  const anchor = document.createElement('a')
  anchor.href = objectUrl
  anchor.download = item.original_filename
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  URL.revokeObjectURL(objectUrl)
}

// 供应商请求序号：只允许最新一次请求写入界面
let supplierSeq = 0

function clearSupplierState() {
  supplierSeq += 1
  supplierItems.value = []
  supplierNextCursor.value = null
  supplierError.value = ''
  supplierMessage.value = ''
  editingSupplierId.value = ''
  editError.value = ''
  editConflict.value = null
}

async function loadSuppliers(options?: { append?: boolean }) {
  const scopeId = currentScopeId.value
  const seq = ++supplierSeq
  supplierLoading.value = true
  supplierError.value = ''
  const result = await fetchSuppliers({
    scopeId: scopeId || null,
    status: supplierStatus.value,
    q: supplierQuery.value.trim() || null,
    cursor: options?.append ? supplierNextCursor.value : null,
  })
  if (seq !== supplierSeq) return
  supplierLoading.value = false
  if (!result.ok) {
    supplierError.value = result.message
    return
  }
  const items = Array.isArray(result.data.items) ? result.data.items : []
  supplierItems.value = options?.append ? [...supplierItems.value, ...items] : items
  supplierNextCursor.value = result.data.next_cursor ?? null
}

function searchSuppliers() {
  void loadSuppliers()
}

function loadMoreSuppliers() {
  if (!supplierNextCursor.value) return
  void loadSuppliers({ append: true })
}

async function submitCreateSupplier() {
  const current = session.value
  const name = newSupplierName.value.trim()
  if (!current) return
  if (!name) {
    supplierError.value = '请填写供应商名称。'
    return
  }
  supplierBusy.value = true
  supplierError.value = ''
  supplierMessage.value = ''
  const description = newSupplierDescription.value.trim()
  const result = await createSupplier(
    { name, description: description || null, scope_id: currentScopeId.value || null },
    current.csrf_token,
  )
  supplierBusy.value = false
  if (!result.ok) {
    supplierError.value = result.message
    return
  }
  newSupplierName.value = ''
  newSupplierDescription.value = ''
  supplierMessage.value = `已创建供应商 ${result.data.name}（身份 ${result.data.supplier_id}）。`
  await loadSuppliers()
}

function startEditSupplier(item: Supplier) {
  editingSupplierId.value = item.supplier_id
  editName.value = item.name
  editDescription.value = item.description ?? ''
  editStatus.value = item.status
  editRevision.value = item.revision
  editConflict.value = null
  editError.value = ''
}

function cancelEditSupplier() {
  editingSupplierId.value = ''
  editError.value = ''
  editConflict.value = null
}

async function submitUpdateSupplier() {
  const current = session.value
  const supplierId = editingSupplierId.value
  if (!current || !supplierId) return
  const name = editName.value.trim()
  if (!name) {
    editError.value = '供应商名称不能为空。'
    return
  }
  supplierBusy.value = true
  editError.value = ''
  const result = await updateSupplier(
    supplierId,
    {
      name,
      description: editDescription.value.trim() || null,
      status: editStatus.value,
      expected_revision: editRevision.value,
    },
    current.csrf_token,
    currentScopeId.value || null,
  )
  supplierBusy.value = false
  if (result.ok) {
    editConflict.value = null
    editingSupplierId.value = ''
    supplierMessage.value = `已更新供应商 ${result.data.name}（修订 ${result.data.revision}）。`
    await loadSuppliers()
    return
  }
  if (result.conflict) {
    // 过期页面：只展示服务端当前值与本次修改的差异，不覆盖其他修改
    editConflict.value = result.conflict
    editError.value = result.message
    return
  }
  editError.value = result.message
}

function adoptServerValues() {
  const serverSide = editConflict.value?.current
  if (!serverSide) return
  editName.value = serverSide.name
  editDescription.value = serverSide.description ?? ''
  editStatus.value = serverSide.status
  editRevision.value = serverSide.revision
  editConflict.value = null
  editError.value = ''
}

async function disableSupplier(item: Supplier) {
  const current = session.value
  if (!current) return
  supplierBusy.value = true
  supplierError.value = ''
  const result = await updateSupplier(
    item.supplier_id,
    { status: 'disabled', expected_revision: item.revision },
    current.csrf_token,
    currentScopeId.value || null,
  )
  supplierBusy.value = false
  if (!result.ok) {
    supplierError.value = result.conflict
      ? `该供应商已被其他修改更新（当前修订 ${result.conflict.current_revision ?? '未知'}），本次停用未写入。`
      : result.message
    // 重新读取服务端状态，避免页面停留在过期修订
    await loadSuppliers()
    return
  }
  supplierMessage.value = `已停用供应商 ${result.data.name}，历史查询仍可定位。`
  await loadSuppliers()
}

// 商品请求序号：只允许最新一次请求写入界面
let productSeq = 0

function clearProductState() {
  productSeq += 1
  productItems.value = []
  productNextCursor.value = null
  productPageCursors.value = []
  productPageIndex.value = 1
  productError.value = ''
  productMessage.value = ''
  selectedProductIds.value = []
  productDetail.value = null
  productDetailError.value = ''
  editProductError.value = ''
  editProductConflict.value = null
  skuItems.value = []
  skuLoading.value = false
  skuError.value = ''
  resetProductTaskState()
}

function resetProductPaging() {
  productPageCursors.value = []
  productPageIndex.value = 1
}

function currentPageCursor(): string | null {
  const index = productPageIndex.value - 2
  return index >= 0 ? (productPageCursors.value[index] ?? null) : null
}

async function loadProducts(options?: { cursor?: string | null; page?: number }) {
  const scopeId = productScopeId.value
  if (!scopeId) {
    productError.value = '请先显式选择数据范围。'
    return
  }
  const seq = ++productSeq
  productLoading.value = true
  productError.value = ''
  // 换页或重新查询都会清空选择：换页不等于全选
  selectedProductIds.value = []
  const result = await fetchProducts({
    scopeId,
    archiveStatus: productStatus.value || null,
    internalCode: productCode.value.trim() || null,
    q: productQuery.value.trim() || null,
    cursor: options?.cursor ?? null,
  })
  if (seq !== productSeq) return
  productLoading.value = false
  if (!result.ok) {
    productError.value = result.message
    return
  }
  productItems.value = Array.isArray(result.data.items) ? result.data.items : []
  productNextCursor.value = result.data.next_cursor ?? null
  productPageIndex.value = options?.page ?? 1
}

function searchProducts() {
  resetProductPaging()
  void loadProducts({ cursor: null, page: 1 })
}

function reloadCurrentProductPage() {
  void loadProducts({ cursor: currentPageCursor(), page: productPageIndex.value })
}

function nextProductPage() {
  const cursor = productNextCursor.value
  if (!cursor) return
  const cursors = [...productPageCursors.value]
  cursors[productPageIndex.value - 1] = cursor
  productPageCursors.value = cursors
  void loadProducts({ cursor, page: productPageIndex.value + 1 })
}

function previousProductPage() {
  if (productPageIndex.value <= 1) return
  const page = productPageIndex.value - 1
  const index = page - 2
  const cursor = index >= 0 ? (productPageCursors.value[index] ?? null) : null
  void loadProducts({ cursor, page })
}

function onProductScopeChange(event: Event) {
  const target = event.target as HTMLSelectElement | null
  if (!target) return
  productScopeId.value = target.value
  resetProductPaging()
  clearProductState()
  productScopeId.value = target.value
  void loadProducts({ cursor: null, page: 1 })
}

function toggleProductSelection(productId: string) {
  selectedProductIds.value = selectedProductIds.value.includes(productId)
    ? selectedProductIds.value.filter((id) => id !== productId)
    : [...selectedProductIds.value, productId]
}

function selectCurrentPageProducts() {
  // 只选择当前页已加载的条目，不跨页、不代表全部结果
  selectedProductIds.value = productItems.value.map((item) => item.product_id)
}

function clearProductSelection() {
  selectedProductIds.value = []
}

function archiveStatusLabel(status: string): string {
  return ARCHIVE_STATUS_LABEL[status] ?? status
}

async function submitCreateProduct() {
  const current = session.value
  const scopeId = productScopeId.value
  if (!current) return
  const name = newProductName.value.trim()
  const internalCode = newProductCode.value.trim()
  if (!scopeId) {
    productError.value = '请先显式选择数据范围。'
    return
  }
  if (!name) {
    productError.value = '请填写商品名称。'
    return
  }
  if (!internalCode) {
    productError.value = '请填写内部商品编码。'
    return
  }
  productBusy.value = true
  productError.value = ''
  productMessage.value = ''
  const result = await createProduct(
    { name, internal_code: internalCode, scope_id: scopeId },
    current.csrf_token,
  )
  productBusy.value = false
  if (!result.ok) {
    productError.value = result.message
    return
  }
  newProductName.value = ''
  newProductCode.value = ''
  productMessage.value = `已创建商品 ${result.data.name}（内部编码 ${result.data.internal_code}，档案状态 ${result.data.archive_status}）。`
  resetProductPaging()
  await loadProducts({ cursor: null, page: 1 })
}

async function openProductDetail(productId: string) {
  const scopeId = productScopeId.value
  if (!scopeId) return
  resetProductTaskState()
  productDetailLoading.value = true
  productDetailError.value = ''
  editProductConflict.value = null
  editProductError.value = ''
  const result = await fetchProduct(productId, scopeId)
  productDetailLoading.value = false
  if (!result.ok) {
    productDetail.value = null
    productDetailError.value = result.message
    return
  }
  productDetail.value = result.data
  editProductName.value = result.data.name
  editProductRevision.value = result.data.revision
  await loadSkus(result.data.product_id)
}

// SKU 列表只包含已登记的实际规格；未提供的组合不会被补建，也不显示为零库存。
async function loadSkus(productId: string) {
  skuLoading.value = true
  skuError.value = ''
  const result = await fetchSkus({
    productId,
    scopeId: productScopeId.value || null,
  })
  skuLoading.value = false
  if (!result.ok) {
    skuItems.value = []
    skuError.value = result.message
    return
  }
  skuItems.value = Array.isArray(result.data.items) ? result.data.items : []
}

function skuOptionsLabel(sku: Sku): string {
  if (!Array.isArray(sku.options) || sku.options.length === 0) {
    return '无销售选项（单一规格）'
  }
  return sku.options.map((option) => `${option.name}: ${option.value}`).join(' / ')
}

// 外部编码缺失必须明确标注，不能显示为 0 或空白。
function skuExternalCodeLabel(sku: Sku): string {
  return sku.external_code === null || sku.external_code === undefined || sku.external_code === ''
    ? '外部编码缺失'
    : sku.external_code
}

function skuStatusLabel(status: string): string {
  return status === 'ARCHIVED' ? '已归档' : '在册'
}

// 当前在册 SKU 的标识集合：新增或归档 SKU 后变化，刊登面板据此提示核对变体集合。
const activeSkuIds = computed<string[]>(() =>
  skuItems.value
    .filter((sku) => sku.status === 'ACTIVE')
    .map((sku) => sku.sku_id)
    .sort(),
)

function closeProductDetail() {
  productDetail.value = null
  productDetailError.value = ''
  editProductConflict.value = null
  editProductError.value = ''
  skuItems.value = []
  skuLoading.value = false
  skuError.value = ''
  resetProductTaskState()
}

async function submitUpdateProduct() {
  const current = session.value
  const detail = productDetail.value
  if (!current || !detail) return
  const name = editProductName.value.trim()
  if (!name) {
    editProductError.value = '商品名称不能为空。'
    return
  }
  productBusy.value = true
  editProductError.value = ''
  const result = await updateProduct(
    detail.product_id,
    { name, expected_revision: editProductRevision.value },
    current.csrf_token,
    productScopeId.value || null,
  )
  productBusy.value = false
  if (result.ok) {
    editProductConflict.value = null
    productDetail.value = result.data
    editProductName.value = result.data.name
    editProductRevision.value = result.data.revision
    productMessage.value = `已更新商品 ${result.data.name}（修订 ${result.data.revision}）。`
    await reloadCurrentProductPage()
    return
  }
  if (result.conflict) {
    // 冲突：展示服务端最新修订，保留本地输入，不覆盖别人的修改
    editProductConflict.value = result.conflict
    editProductError.value = result.message
    return
  }
  editProductError.value = result.message
}

function adoptServerProductValues() {
  const serverSide = editProductConflict.value?.current
  if (!serverSide) return
  editProductName.value = serverSide.name
  editProductRevision.value = serverSide.revision
  editProductConflict.value = null
  editProductError.value = ''
}

async function archiveProductItem(item: Product) {
  const current = session.value
  if (!current) return
  productBusy.value = true
  productError.value = ''
  const result = await archiveProduct(
    item.product_id,
    item.revision,
    current.csrf_token,
    productScopeId.value || null,
  )
  productBusy.value = false
  if (!result.ok) {
    productError.value = result.message
    await reloadCurrentProductPage()
    return
  }
  productMessage.value = `已归档商品 ${result.data.name}：停止新处理，历史仍可读取。`
  if (productDetail.value?.product_id === item.product_id) {
    await openProductDetail(item.product_id)
  }
  await reloadCurrentProductPage()
}

function resetProductTaskState() {
  productTaskBusy.value = false
  productTaskError.value = ''
  productTaskMessage.value = ''
  productTaskAccepted.value = null
}

// 从商品详情提交一次档案检查：只入队并返回已受理信息，
// 执行与结果由独立 Worker 进程写入，刷新或关闭页面不影响执行
async function submitProfileCheckFromDetail() {
  const current = session.value
  const detail = productDetail.value
  if (!current || !detail || productTaskBusy.value) return
  productTaskBusy.value = true
  productTaskError.value = ''
  productTaskMessage.value = ''
  productTaskAccepted.value = null
  const result = await enqueueProfileCheck({
    productId: detail.product_id,
    expectedRevision: detail.revision,
    csrfToken: current.csrf_token,
    scopeId: detail.scope_id || productScopeId.value || null,
  })
  productTaskBusy.value = false
  if (!result.ok) {
    productTaskError.value =
      result.message + ' 下一步：重新打开商品详情读取最新修订后再提交。'
    return
  }
  productTaskAccepted.value = result.data
  productTaskMessage.value =
    '已受理：任务 ' +
    result.data.task_id +
    '（状态 ' +
    result.data.status +
    '，输入修订 ' +
    result.data.input_revision +
    '）。'
  await refreshTaskSummary()
}

onMounted(() => {
  navCollapsed.value = readPreference(NAV_COLLAPSED_KEY) === '1'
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

    <section v-if="session" class="card" data-testid="session-card">
      <span class="label">当前会话</span>
      <strong data-testid="session-username">{{ session.username }}</strong>
      <p class="message">已登录 admin 会话，可访问受保护页面。</p>
      <p v-if="session.expires_at" class="meta">有效期至：{{ session.expires_at }}</p>
      <button type="button" data-testid="logout-button" @click="submitLogout">退出登录</button>
    </section>

    <section v-else class="card" data-testid="login-card">
      <span class="label">管理员登录</span>
      <form class="login-form" @submit.prevent="submitLogin">
        <label class="field">
          <span>用户名</span>
          <input
            v-model="username"
            name="username"
            type="text"
            autocomplete="username"
            placeholder="admin"
            data-testid="login-username"
          />
        </label>
        <label class="field">
          <span>密码</span>
          <input
            v-model="password"
            name="password"
            type="password"
            autocomplete="current-password"
            data-testid="login-password"
          />
        </label>
        <button
          type="submit"
          :disabled="submitting || !sessionChecked"
          data-testid="login-submit"
        >
          登录
        </button>
      </form>
      <p v-if="loginError" class="error" role="alert" data-testid="login-error">
        {{ loginError }}
      </p>
      <p v-if="!sessionChecked" class="meta">正在检查会话状态…</p>
      <p v-if="sessionMessage" class="meta">{{ sessionMessage }}</p>
    </section>

    <div v-if="session" class="workbench" data-testid="workbench">
      <nav class="sidebar" :data-collapsed="navCollapsed ? 'true' : 'false'">
        <div class="sidebar-head">
          <strong class="sidebar-title">导航</strong>
          <button type="button" data-testid="nav-toggle" @click="toggleNav">
            {{ navCollapsed ? '展开导航' : '折叠导航' }}
          </button>
        </div>
        <ul v-show="!navCollapsed" class="module-list">
          <li v-for="item in modules" :key="item.key">
            <button
              type="button"
              class="module-button"
              :data-enabled="item.enabled ? 'true' : 'false'"
              :data-testid="'module-' + item.key"
              :aria-current="item.key === activeModule ? 'true' : 'false'"
              @click="selectModule(item.key)"
            >
              <span class="module-name">{{ item.name }}</span>
              <span v-if="!item.enabled" class="badge">未启用</span>
            </button>
          </li>
        </ul>
        <button type="button" data-testid="assistant-entry" @click="toggleAssistant">
          助手入口
        </button>
      </nav>

      <section class="content">
        <nav class="breadcrumbs" aria-label="面包屑" data-testid="breadcrumbs">
          <button type="button" class="crumb" @click="selectModule('workspace')">
            {{ breadcrumbTrail[0] }}
          </button>
          <span class="crumb" data-testid="breadcrumb-module">{{ breadcrumbTrail[1] }}</span>
          <span class="crumb scope-crumb" data-testid="breadcrumb-scope">
            当前范围：{{ currentScope?.name ?? '未选择' }}
          </span>
        </nav>

        <div class="scope-bar">
          <label class="field">
            <span>切换范围</span>
            <select
              :value="currentScopeId"
              data-testid="scope-select"
              @change="onScopeChange"
            >
              <option v-for="item in scopes" :key="item.scope_id" :value="item.scope_id">
                {{ item.name }}（{{ item.kind === 'demo' ? '演示实例' : '普通范围' }}）
              </option>
            </select>
          </label>
          <button
            type="button"
            data-testid="scope-refresh"
            :disabled="snapshotLoading"
            @click="reloadCurrentScope"
          >
            刷新范围快照
          </button>
        </div>

        <p v-if="snapshotLoading" class="meta" data-testid="snapshot-loading">
          正在读取范围快照…
        </p>
        <p v-else-if="snapshotError" class="error" role="alert" data-testid="snapshot-error">
          {{ snapshotError }}
        </p>

        <template v-else-if="workbench">
          <section v-if="activeModule === 'settings'" class="card" data-testid="settings-panel">
            <span class="label">设置</span>
            <h2>模拟站点与规则来源</h2>
            <dl class="settings-list">
              <div>
                <dt>站点模式</dt>
                <dd data-testid="store-mode">{{ settings?.store.mode ?? '—' }}</dd>
              </div>
              <div>
                <dt>市场</dt>
                <dd data-testid="store-market">{{ settings?.store.market ?? '—' }}</dd>
              </div>
              <div>
                <dt>语言</dt>
                <dd data-testid="store-language">{{ settings?.store.language ?? '—' }}</dd>
              </div>
              <div>
                <dt>货币</dt>
                <dd data-testid="store-currency">{{ settings?.store.currency ?? '—' }}</dd>
              </div>
              <div>
                <dt>模型模式</dt>
                <dd data-testid="model-mode">{{ settings?.model.mode ?? '—' }}</dd>
              </div>
              <div>
                <dt>规则来源</dt>
                <dd data-testid="rules-source">{{ settings?.rules_source ?? '—' }}</dd>
              </div>
            </dl>

            <h3>模型角色与可用状态</h3>
            <p class="meta">
              只显示配置状态：候选接入点不代表已配置或已实测；回放不会把能力标记为已验证。
            </p>
            <table class="model-roles" data-testid="model-roles">
              <thead>
                <tr>
                  <th>角色</th>
                  <th>候选接入点</th>
                  <th>实际接入点</th>
                  <th>已配置</th>
                  <th>已实测</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="role in modelRoles" :key="role.purpose">
                  <td>{{ role.display_name }}</td>
                  <td>{{ role.candidate_endpoint }}</td>
                  <td>{{ role.endpoint || '—' }}</td>
                  <td>{{ role.configured ? '是' : '否' }}</td>
                  <td>{{ role.verified ? '是' : '否' }}</td>
                </tr>
              </tbody>
            </table>
            <ul class="model-capabilities" data-testid="model-capabilities">
              <li v-for="item in modelCapabilities" :key="item.capability">
                {{ item.display_name ?? item.capability }}：{{ item.verified ? '已实测' : '未验证' }}
              </li>
            </ul>

            <h3>文本提取</h3>
            <p class="meta">
              使用内置背包描述执行一次最小结构化提取；回放不联网，真实调用需要服务端授权。
            </p>
            <button
              type="button"
              data-testid="run-sample-extraction"
              :disabled="extractionBusy"
              @click="runSampleExtraction"
            >
              {{ extractionBusy ? '正在提取…' : '用内置样本执行提取' }}
            </button>
            <p
              v-if="extractionError"
              class="error"
              role="alert"
              data-testid="extraction-error"
            >
              {{ extractionError }}
            </p>
            <div v-if="extractionSuccess" data-testid="extraction-result">
              <p>
                来源：{{ extractionSuccess.mode === 'live' ? '真实调用' : '回放' }}；模型：{{
                  extractionSuccess.model
                }}；结束原因：{{ extractionSuccess.finish_reason }}；耗时：{{
                  extractionSuccess.duration_ms
                }} 毫秒
              </p>
              <ul>
                <li v-for="item in extractionSuccess.result.items" :key="item.name">
                  {{ item.name }}：{{ item.value === null ? '—' : String(item.value) }}
                </li>
              </ul>
            </div>
            <div v-else-if="extractionFailure" data-testid="extraction-refused">
              <p>未产生任何结果：{{ extractionFailure.message }}（{{ extractionFailure.code }}）</p>
              <p v-if="extractionFailure.options.length">
                可选操作：{{ extractionFailure.options.join('、') }}
              </p>
            </div>
            <p class="meta">
              本页只显示固定的模拟美国站，不收集店铺域名、令牌或任何绑定凭据，也不提供店铺连接入口。
            </p>

            <h3>供应商</h3>
            <p class="meta">
              身份由服务端标识决定，改名不改变身份；名称可以重复，相同描述不作为合并依据。
            </p>

            <form class="supplier-form" @submit.prevent="submitCreateSupplier">
              <label class="field">
                <span>供应商名称</span>
                <input
                  v-model="newSupplierName"
                  type="text"
                  data-testid="supplier-name"
                  placeholder="例如：华东工厂"
                />
              </label>
              <label class="field">
                <span>描述（可选）</span>
                <input
                  v-model="newSupplierDescription"
                  type="text"
                  data-testid="supplier-description"
                />
              </label>
              <button type="submit" :disabled="supplierBusy" data-testid="supplier-create">
                新增供应商
              </button>
            </form>

            <form class="supplier-form" @submit.prevent="searchSuppliers">
              <label class="field">
                <span>按名称查找</span>
                <input
                  v-model="supplierQuery"
                  type="text"
                  data-testid="supplier-query"
                  placeholder="名称包含"
                />
              </label>
              <label class="field">
                <span>状态</span>
                <select v-model="supplierStatus" data-testid="supplier-status-filter">
                  <option value="active">启用（新导入可选范围）</option>
                  <option value="disabled">已停用</option>
                  <option value="all">全部（历史查询）</option>
                </select>
              </label>
              <button type="submit" :disabled="supplierLoading" data-testid="supplier-search">
                查询
              </button>
            </form>

            <p v-if="supplierError" class="error" role="alert" data-testid="supplier-error">
              {{ supplierError }}
            </p>
            <p v-if="supplierMessage" class="meta" data-testid="supplier-message">
              {{ supplierMessage }}
            </p>
            <p v-if="supplierLoading" class="meta">正在读取供应商…</p>

            <ul v-if="supplierItems.length" class="supplier-list" data-testid="supplier-list">
              <li
                v-for="item in supplierItems"
                :key="item.supplier_id"
                class="supplier-item"
                :data-testid="'supplier-item-' + item.supplier_id"
              >
                <p class="supplier-title">
                  <span class="supplier-name">{{ item.name }}</span>
                  <span class="badge">{{ item.status === 'active' ? '启用' : '已停用' }}</span>
                  <span class="meta">修订 {{ item.revision }}</span>
                </p>
                <p class="meta">身份：{{ item.supplier_id }}</p>
                <p v-if="item.description" class="meta">描述：{{ item.description }}</p>
                <div class="supplier-actions">
                  <button
                    type="button"
                    :disabled="supplierBusy"
                    :data-testid="'supplier-edit-' + item.supplier_id"
                    @click="startEditSupplier(item)"
                  >
                    编辑
                  </button>
                  <button
                    v-if="item.status === 'active'"
                    type="button"
                    :disabled="supplierBusy"
                    :data-testid="'supplier-disable-' + item.supplier_id"
                    @click="disableSupplier(item)"
                  >
                    停用
                  </button>
                </div>
              </li>
            </ul>
            <p v-else class="meta" data-testid="supplier-empty">当前条件下没有供应商。</p>

            <button
              v-if="supplierNextCursor"
              type="button"
              :disabled="supplierLoading"
              data-testid="supplier-more"
              @click="loadMoreSuppliers"
            >
              加载更多
            </button>

            <div v-if="editingSupplierId" class="supplier-editor" data-testid="supplier-editor">
              <h3>编辑供应商</h3>
              <label class="field">
                <span>名称</span>
                <input v-model="editName" type="text" data-testid="supplier-edit-name" />
              </label>
              <label class="field">
                <span>描述</span>
                <input
                  v-model="editDescription"
                  type="text"
                  data-testid="supplier-edit-description"
                />
              </label>
              <label class="field">
                <span>状态</span>
                <select v-model="editStatus" data-testid="supplier-edit-status">
                  <option value="active">启用</option>
                  <option value="disabled">已停用</option>
                </select>
              </label>
              <p class="meta">
                基于修订 {{ editRevision }} 提交；修订不一致时只显示差异，不覆盖其他修改。
              </p>
              <div class="supplier-actions">
                <button
                  type="button"
                  :disabled="supplierBusy"
                  data-testid="supplier-save"
                  @click="submitUpdateSupplier"
                >
                  保存修改
                </button>
                <button
                  type="button"
                  :disabled="supplierBusy"
                  data-testid="supplier-cancel"
                  @click="cancelEditSupplier"
                >
                  取消
                </button>
              </div>
              <p v-if="editError" class="error" role="alert" data-testid="supplier-edit-error">
                {{ editError }}
              </p>
              <div v-if="editConflict" class="impact" data-testid="supplier-conflict">
                <p class="message">
                  该供应商已被其他修改更新（当前修订
                  {{ editConflict.current_revision ?? '未知' }}），本次修改未写入。
                </p>
                <ul class="plain-list">
                  <li>服务端名称：{{ editConflict.current?.name ?? '—' }}</li>
                  <li>服务端描述：{{ editConflict.current?.description ?? '—' }}</li>
                  <li>服务端状态：{{ editConflict.current?.status ?? '—' }}</li>
                </ul>
                <button
                  type="button"
                  data-testid="supplier-conflict-adopt"
                  @click="adoptServerValues"
                >
                  载入服务端当前值
                </button>
              </div>
            </div>
          </section>

          <section
            v-else-if="activeModule === 'products'"
            class="card"
            data-testid="products-panel"
          >
            <span class="label">商品</span>
            <h2>标准商品</h2>
            <p class="meta">
              商品身份由服务端标识决定；名称可以重复，内部编码在同一范围内唯一。新建商品固定为草稿，尚未核实的商品不会显示为就绪。
            </p>

            <div class="scope-bar">
              <label class="field">
                <span>数据范围（显式选择）</span>
                <select
                  :value="productScopeId"
                  data-testid="product-scope-select"
                  @change="onProductScopeChange"
                >
                  <option
                    v-for="item in scopes"
                    :key="item.scope_id"
                    :value="item.scope_id"
                  >
                    {{ item.name }}（{{ item.kind === 'demo' ? '演示实例' : '普通范围' }}）
                  </option>
                </select>
              </label>
            </div>

            <form class="supplier-form" @submit.prevent="submitCreateProduct">
              <label class="field">
                <span>商品名称</span>
                <input
                  v-model="newProductName"
                  type="text"
                  data-testid="product-name"
                  placeholder="例如：双肩背包 20L"
                />
              </label>
              <label class="field">
                <span>内部商品编码</span>
                <input
                  v-model="newProductCode"
                  type="text"
                  data-testid="product-code"
                  placeholder="例如：BP-001"
                />
              </label>
              <button type="submit" :disabled="productBusy" data-testid="product-create">
                新增商品
              </button>
            </form>

            <form class="supplier-form" @submit.prevent="searchProducts">
              <label class="field">
                <span>内部编码（精确匹配）</span>
                <input v-model="productCode" type="text" data-testid="product-code-filter" />
              </label>
              <label class="field">
                <span>名称包含</span>
                <input v-model="productQuery" type="text" data-testid="product-query" />
              </label>
              <label class="field">
                <span>档案状态</span>
                <select v-model="productStatus" data-testid="product-status-filter">
                  <option value="">除已归档外全部</option>
                  <option value="DRAFT">草稿（尚未核实）</option>
                  <option value="INCOMPLETE">资料不完整</option>
                  <option value="NEEDS_REVIEW">待审核</option>
                  <option value="READY">就绪</option>
                  <option value="ARCHIVED">已归档</option>
                  <option value="all">全部（含已归档）</option>
                </select>
              </label>
              <button type="submit" :disabled="productLoading" data-testid="product-search">
                查询
              </button>
            </form>

            <p v-if="productError" class="error" role="alert" data-testid="product-error">
              {{ productError }}
            </p>
            <p v-if="productMessage" class="meta" data-testid="product-message">
              {{ productMessage }}
            </p>
            <p v-if="productLoading" class="meta">正在读取商品…</p>

            <div class="supplier-actions">
              <button
                type="button"
                data-testid="product-select-page"
                @click="selectCurrentPageProducts"
              >
                全选本页
              </button>
              <button
                type="button"
                data-testid="product-clear-selection"
                @click="clearProductSelection"
              >
                清空选择
              </button>
              <span class="meta" data-testid="product-selection-count">
                已选择 {{ selectedProductIds.length }} 项（仅当前页，换页会清空）
              </span>
            </div>

            <ul v-if="productItems.length" class="supplier-list" data-testid="product-list">
              <li
                v-for="item in productItems"
                :key="item.product_id"
                class="supplier-item"
                :data-testid="'product-item-' + item.product_id"
              >
                <label class="field">
                  <input
                    type="checkbox"
                    :checked="selectedProductIds.includes(item.product_id)"
                    :data-testid="'product-select-' + item.product_id"
                    @change="toggleProductSelection(item.product_id)"
                  />
                  <span class="supplier-name">{{ item.name }}</span>
                </label>
                <p class="supplier-title">
                  <span class="badge" :data-status="item.archive_status">
                    商品档案状态：{{ archiveStatusLabel(item.archive_status) }}
                  </span>
                  <span class="meta">修订 {{ item.revision }}</span>
                </p>
                <p class="meta">内部编码：{{ item.internal_code }}</p>
                <p class="meta">身份：{{ item.product_id }}</p>
                <div class="supplier-actions">
                  <button
                    type="button"
                    :disabled="productBusy"
                    :data-testid="'product-open-' + item.product_id"
                    @click="openProductDetail(item.product_id)"
                  >
                    打开详情
                  </button>
                  <button
                    v-if="item.archive_status !== 'ARCHIVED'"
                    type="button"
                    :disabled="productBusy"
                    :data-testid="'product-archive-' + item.product_id"
                    @click="archiveProductItem(item)"
                  >
                    归档
                  </button>
                </div>
              </li>
            </ul>
            <p v-else class="meta" data-testid="product-empty">当前条件下没有商品。</p>

            <div class="supplier-actions">
              <button
                type="button"
                :disabled="productLoading || productPageIndex <= 1"
                data-testid="product-prev"
                @click="previousProductPage"
              >
                上一页
              </button>
              <span class="meta" data-testid="product-page">第 {{ productPageIndex }} 页</span>
              <button
                type="button"
                :disabled="productLoading || !productNextCursor"
                data-testid="product-next"
                @click="nextProductPage"
              >
                下一页
              </button>
            </div>

            <div v-if="productDetail" class="supplier-editor" data-testid="product-detail">
              <h3>商品详情</h3>
              <p class="meta">
                名称：<span data-testid="product-detail-name">{{ productDetail.name }}</span>
              </p>
              <p class="meta">
                内部编码：<span data-testid="product-detail-code">{{
                  productDetail.internal_code
                }}</span>
              </p>
              <p class="meta">
                修订：<span data-testid="product-detail-revision">{{
                  productDetail.revision
                }}</span>
              </p>
              <p class="meta">
                档案状态：<span data-testid="product-detail-status">{{
                  archiveStatusLabel(productDetail.archive_status)
                }}</span>
              </p>
              <p class="meta">范围：{{ productDetail.scope_id }}</p>

              <div class="product-skus" data-testid="product-skus">
                <h4>已登记的 SKU</h4>
                <p class="meta">
                  只展示已登记的实际规格；未提供的组合不会被补建，也不表示为零库存。
                </p>
                <p v-if="skuLoading" class="meta">正在读取 SKU…</p>
                <p
                  v-else-if="skuError"
                  class="error"
                  role="alert"
                  data-testid="product-skus-error"
                >
                  {{ skuError }}
                </p>
                <p v-else-if="skuItems.length === 0" class="meta" data-testid="product-skus-empty">
                  尚未登记任何 SKU。
                </p>
                <ul v-else class="plain-list" data-testid="product-skus-list">
                  <li
                    v-for="sku in skuItems"
                    :key="sku.sku_id"
                    :data-testid="`product-sku-${sku.sku_id}`"
                  >
                    内部编码：<span data-testid="sku-internal-code">{{ sku.internal_code }}</span>；
                    外部编码：<span data-testid="sku-external-code">{{
                      skuExternalCodeLabel(sku)
                    }}</span>；
                    销售选项：<span data-testid="sku-options">{{ skuOptionsLabel(sku) }}</span>；
                    状态：<span data-testid="sku-status">{{ skuStatusLabel(sku.status) }}</span>；
                    修订：<span data-testid="sku-revision">{{ sku.revision }}</span>
                  </li>
                </ul>
              </div>

              <AttributeDraftPanel
                :product-id="productDetail.product_id"
                :scope-id="productScopeId"
                :csrf-token="session?.csrf_token ?? ''"
              />

              <ListingPanel
                :product-id="productDetail.product_id"
                :scope-id="productScopeId"
                :csrf-token="session?.csrf_token ?? ''"
                :product-status="productDetail.archive_status"
                :active-sku-ids="activeSkuIds"
              />

              <ProductImagePanel
                :product-id="productDetail.product_id"
                :scope-id="productScopeId"
                :csrf-token="session?.csrf_token ?? ''"
                :skus="skuItems"
              />

              <VisionCandidatePanel
                :product-id="productDetail.product_id"
                :scope-id="productScopeId"
                :csrf-token="session?.csrf_token ?? ''"
                :skus="skuItems"
              />

              <TextCandidatePanel
                :product-id="productDetail.product_id"
                :scope-id="productScopeId"
                :csrf-token="session?.csrf_token ?? ''"
                :skus="skuItems"
              />

              <NormalizeCandidatePanel
                :product-id="productDetail.product_id"
                :scope-id="productScopeId"
                :csrf-token="session?.csrf_token ?? ''"
                :skus="skuItems"
              />

              <ConflictAnalysisPanel
                :product-id="productDetail.product_id"
                :scope-id="productScopeId"
                :csrf-token="session?.csrf_token ?? ''"
                :skus="skuItems"
              />

              <UnderstandingWorkflowPanel
                :product-id="productDetail.product_id"
                :scope-id="productScopeId"
                :csrf-token="session?.csrf_token ?? ''"
                :skus="skuItems"
              />

              <EvidenceReviewPanel
                :product-id="productDetail.product_id"
                :scope-id="productScopeId"
                :csrf-token="session?.csrf_token ?? ''"
                :skus="skuItems"
              />

              <HumanResumePanel
                :product-id="productDetail.product_id"
                :scope-id="productScopeId"
                :csrf-token="session?.csrf_token ?? ''"
                :skus="skuItems"
              />

              <ListingGenerationPanel
                :product-id="productDetail.product_id"
                :scope-id="productScopeId"
                :csrf-token="session?.csrf_token ?? ''"
                :skus="skuItems"
              />

              <ListingRevisionPanel
                :product-id="productDetail.product_id"
                :scope-id="productScopeId"
                :csrf-token="session?.csrf_token ?? ''"
                :skus="skuItems"
              />

              <ClaimReviewPanel
                :product-id="productDetail.product_id"
                :scope-id="productScopeId"
                :csrf-token="session?.csrf_token ?? ''"
                :skus="skuItems"
              />

              <LocalPreviewPanel
                :product-id="productDetail.product_id"
                :scope-id="productScopeId"
                :csrf-token="session?.csrf_token ?? ''"
              />

              <DraftCsvPanel
                :product-id="productDetail.product_id"
                :scope-id="productScopeId"
                :csrf-token="session?.csrf_token ?? ''"
              />

              <VerifiedDownloadPanel
                :product-id="productDetail.product_id"
                :scope-id="productScopeId"
                :csrf-token="session?.csrf_token ?? ''"
              />

              <div class="product-task" data-testid="product-task">
                <h4>档案检查</h4>
                <p class="meta">
                  提交后只返回已受理：任务由独立 Worker 进程执行，刷新或关闭页面不影响执行。
                </p>
                <p
                  v-if="productDetail.archive_status === 'ARCHIVED'"
                  class="meta"
                  data-testid="product-task-archived-note"
                >
                  该商品已归档，不能启动新的档案检查；历史任务仍可读取。
                </p>
                <button
                  v-else
                  type="button"
                  :disabled="productTaskBusy"
                  data-testid="product-task-submit"
                  @click="submitProfileCheckFromDetail"
                >
                  提交档案检查
                </button>
                <p v-if="productTaskBusy" class="meta">正在提交档案检查…</p>
                <p
                  v-if="productTaskError"
                  class="error"
                  role="alert"
                  data-testid="product-task-error"
                >
                  {{ productTaskError }}
                </p>
                <p v-if="productTaskMessage" class="meta" data-testid="product-task-message">
                  {{ productTaskMessage }}
                </p>
                <p
                  v-if="productTaskAccepted"
                  class="meta"
                  data-testid="product-task-accepted"
                >
                  任务 {{ productTaskAccepted.task_id }} 状态
                  {{ productTaskAccepted.status }}（排队中，尚未开始）。下一步：可在工作台的任务面板查看排队、运行与结果。
                </p>
              </div>

              <template v-if="productDetail.archive_status !== 'ARCHIVED'">
                <label class="field">
                  <span>名称</span>
                  <input v-model="editProductName" type="text" data-testid="product-edit-name" />
                </label>
                <p class="meta">
                  基于修订 {{ editProductRevision }} 提交；修订不一致时只显示最新修订，不覆盖其他修改。
                </p>
                <div class="supplier-actions">
                  <button
                    type="button"
                    :disabled="productBusy"
                    data-testid="product-save"
                    @click="submitUpdateProduct"
                  >
                    保存修改
                  </button>
                  <button type="button" data-testid="product-close" @click="closeProductDetail">
                    关闭详情
                  </button>
                </div>
              </template>
              <template v-else>
                <p class="meta" data-testid="product-archived-note">
                  该商品已归档：停止新处理，历史仍可读取。
                </p>
                <button type="button" data-testid="product-close" @click="closeProductDetail">
                  关闭详情
                </button>
              </template>

              <p
                v-if="editProductError"
                class="error"
                role="alert"
                data-testid="product-edit-error"
              >
                {{ editProductError }}
              </p>
              <div v-if="editProductConflict" class="impact" data-testid="product-conflict">
                <p class="message">
                  该商品已被其他修改更新（当前修订
                  {{ editProductConflict.current_revision ?? '未知' }}），本次修改未写入；下方输入仍保留你的本地内容。
                </p>
                <ul class="plain-list">
                  <li>服务端名称：{{ editProductConflict.current?.name ?? '—' }}</li>
                  <li>服务端档案状态：{{ editProductConflict.current?.archive_status ?? '—' }}</li>
                </ul>
                <button
                  type="button"
                  data-testid="product-conflict-adopt"
                  @click="adoptServerProductValues"
                >
                  载入服务端当前值
                </button>
              </div>
            </div>
            <p v-else-if="productDetailError" class="error" role="alert">
              {{ productDetailError }}
            </p>
            <p v-else-if="productDetailLoading" class="meta">正在读取商品详情…</p>
          </section>

          <section
            v-else-if="activeModuleItem && !activeModuleItem.enabled"
            class="card"
            data-testid="module-disabled"
          >
            <span class="label">未启用</span>
            <h2>{{ activeModuleItem.name }}</h2>
            <p class="message">该模块在当前任务中未启用，不提供任何数据。</p>
            <p v-if="activeModuleItem.description" class="meta">
              {{ activeModuleItem.description }}
            </p>
          </section>

          <section v-else class="card" data-testid="workspace-panel">
            <span class="label">当前范围</span>
            <h2 data-testid="current-scope-name">
              {{ currentScope?.name ?? currentScopeId }}
            </h2>
            <p class="meta" data-testid="current-scope-id">范围标识：{{ currentScopeId }}</p>

            <TaskPanel
              :scope-id="currentScopeId"
              :csrf-token="session?.csrf_token ?? ''"
              :products="productItems"
              :failed-count="workbench?.tasks?.failed ?? 0"
              @tasks-changed="refreshTaskSummary"
            />

            <BatchProcessingPanel
              :scope-id="currentScopeId"
              :csrf-token="session?.csrf_token ?? ''"
              :products="productItems"
            />

            <AssistantProposalsPanel
              :scope-id="currentScopeId"
              :csrf-token="session?.csrf_token ?? ''"
              :products="productItems"
            />

            <AssistantDiagnosisPanel
              :scope-id="currentScopeId"
              :csrf-token="session?.csrf_token ?? ''"
              :products="productItems"
            />

            <CardLinkPanel
              :scope-id="currentScopeId"
              :csrf-token="session?.csrf_token ?? ''"
              :products="productItems"
            />

            <AssistantEvaluationPanel
              :scope-id="currentScopeId"
              :csrf-token="session?.csrf_token ?? ''"
            />

            <ProductEvaluationPanel
              :scope-id="currentScopeId"
              :csrf-token="session?.csrf_token ?? ''"
            />

            <RetrievalEvaluationPanel
              :scope-id="currentScopeId"
              :csrf-token="session?.csrf_token ?? ''"
            />

            <LocalTracingPanel
              :scope-id="currentScopeId"
              :csrf-token="session?.csrf_token ?? ''"
              :products="productItems"
            />

            <ExperimentReportPanel
              :scope-id="currentScopeId"
              :csrf-token="session?.csrf_token ?? ''"
              :products="productItems"
            />

            <ExperimentComparisonPanel
              :csrf-token="session?.csrf_token ?? ''"
            />

            <ImportMappingPanel
              :scope-id="currentScopeId"
              :csrf-token="session?.csrf_token ?? ''"
            />

            <ImportConfirmPanel
              :scope-id="currentScopeId"
              :csrf-token="session?.csrf_token ?? ''"
            />

            <ZipImageImportPanel
              :scope-id="currentScopeId"
              :csrf-token="session?.csrf_token ?? ''"
              :products="productItems"
            />

            <ReimportDiffPanel
              :scope-id="currentScopeId"
              :csrf-token="session?.csrf_token ?? ''"
            />

            <SupplierLinksPanel
              :scope-id="currentScopeId"
              :csrf-token="session?.csrf_token ?? ''"
              :suppliers="supplierItems"
              :products="productItems"
            />

            <KnowledgeDocumentsPanel
              :scope-id="currentScopeId"
              :csrf-token="session?.csrf_token ?? ''"
            />

            <KnowledgeRetrievalPanel :scope-id="currentScopeId" />

            <h3>待办</h3>
            <p data-testid="todo-total">待办数：{{ todoTotal }}</p>
            <ul v-if="todoItems.length" class="plain-list">
              <li v-for="(item, index) in todoItems" :key="index">
                {{ formatTodo(item) }}
              </li>
            </ul>
            <div v-else class="empty-state" data-testid="empty-state">
              <p class="message">当前范围没有待办。可以导入本地商品资料，或初始化一个演示实例。</p>
              <div class="empty-actions">
                <button
                  v-if="emptyActions.includes('import')"
                  type="button"
                  data-testid="empty-import"
                  @click="selectModule('products')"
                >
                  前往导入
                </button>
                <button
                  v-if="emptyActions.includes('demo')"
                  type="button"
                  data-testid="empty-demo"
                  @click="focusDemoForm"
                >
                  初始化演示实例
                </button>
              </div>
            </div>

            <h3>本地样例清单</h3>
            <p v-if="!samples.length" class="meta" data-testid="samples-empty">
              当前范围没有样例清单。
            </p>
            <ul v-else class="plain-list" data-testid="sample-list">
              <li v-for="file in samples" :key="file">{{ file }}</li>
            </ul>
            <p class="meta">样例只在导入任务中接入，不会直接写入已审批商品。</p>

            <h3>本地资料暂存</h3>
            <p class="meta">
              通过本地文件选择器暂存 XLSX、纯文本或图片；资料按服务端身份读取，只展示原文件名与内容摘要，不展示磁盘地址或公开链接。
            </p>
            <form class="demo-form" @submit.prevent="submitUploadAsset">
              <label class="field">
                <span>选择本地文件</span>
                <input
                  ref="assetFileInput"
                  type="file"
                  accept=".xlsx,text/plain,image/png,image/jpeg"
                  data-testid="asset-file"
                  @change="onAssetFileChange"
                />
              </label>
              <label class="field">
                <span>用途</span>
                <select v-model="assetPurpose" data-testid="asset-purpose">
                  <option value="import_source">导入来源（暂存，重置时清理）</option>
                  <option value="test_set">评测集（共享内容，重置后仍可读取）</option>
                </select>
              </label>
              <button type="submit" :disabled="assetBusy" data-testid="asset-upload">
                暂存到当前范围
              </button>
            </form>
            <p v-if="assetError" class="error" role="alert" data-testid="asset-error">
              {{ assetError }}
            </p>
            <p v-if="assetMessage" class="meta" data-testid="asset-message">
              {{ assetMessage }}
            </p>

            <ul v-if="assetItems.length" class="supplier-list" data-testid="asset-list">
              <li
                v-for="item in assetItems"
                :key="item.asset_id"
                class="supplier-item"
                :data-testid="'asset-item-' + item.asset_id"
              >
                <p class="supplier-title">
                  <span class="supplier-name">{{ item.original_filename }}</span>
                  <span class="badge">{{ item.purpose === 'test_set' ? '共享内容' : '暂存' }}</span>
                </p>
                <p class="meta">身份：{{ item.asset_id }}</p>
                <p class="meta">摘要：{{ item.digest }}</p>
                <p class="meta">
                  类型：{{ item.mime_type }}，大小 {{ item.size_bytes }} 字节，范围
                  {{ item.scope_id }}
                </p>
                <div class="supplier-actions">
                  <button
                    type="button"
                    :data-testid="'asset-preview-' + item.asset_id"
                    @click="previewAsset(item)"
                  >
                    预览
                  </button>
                  <button
                    type="button"
                    :data-testid="'asset-download-' + item.asset_id"
                    @click="downloadAsset(item)"
                  >
                    下载
                  </button>
                </div>
              </li>
            </ul>
            <p v-else class="meta" data-testid="asset-empty">当前范围还没有暂存资料。</p>

            <div v-if="assetPreview" class="supplier-editor" data-testid="asset-preview">
              <h3>受控预览：{{ assetPreview.asset.original_filename }}</h3>
              <p class="meta">摘要：{{ assetPreview.asset.digest }}</p>
              <pre
                v-if="assetPreview.text"
                class="plain-list"
                data-testid="asset-preview-text"
              >{{ assetPreview.text }}</pre>
              <img
                v-if="assetPreview.objectUrl"
                :src="assetPreview.objectUrl"
                :alt="assetPreview.asset.original_filename"
                data-testid="asset-preview-image"
              />
              <p
                v-else-if="!assetPreview.text"
                class="meta"
                data-testid="asset-preview-note"
              >
                该格式不提供页面内预览，请按身份下载原始内容。
              </p>
            </div>

            <h3>初始化演示实例</h3>
            <form class="demo-form" @submit.prevent="submitCreateDemo">
              <label class="field">
                <span>演示实例名称</span>
                <input
                  ref="demoNameInput"
                  v-model="demoName"
                  type="text"
                  data-testid="demo-name"
                  placeholder="例如：演示实例 A"
                />
              </label>
              <button type="submit" :disabled="demoBusy" data-testid="demo-create">
                创建演示实例
              </button>
            </form>
            <p v-if="demoError" class="error" role="alert" data-testid="demo-error">
              {{ demoError }}
            </p>
            <p v-if="demoMessage" class="meta" data-testid="demo-message">{{ demoMessage }}</p>

            <div v-if="isDemoScope" class="reset-block">
              <h3>重置演示实例</h3>
              <p class="meta">重置只清空该演示实例范围内的数据，实例本身保留。</p>
              <button
                type="button"
                data-testid="reset-preview"
                :disabled="resetBusy"
                @click="requestResetPreview"
              >
                查看影响范围
              </button>
              <div v-if="resetPreview" class="impact" data-testid="reset-impact">
                <p class="message">确认后将清理以下数据：</p>
                <ul class="plain-list">
                  <li v-for="(value, key) in resetPreview.impact" :key="key">
                    {{ key }}：{{ value }}
                  </li>
                </ul>
                <button
                  type="button"
                  data-testid="reset-confirm"
                  :disabled="resetBusy"
                  @click="confirmReset"
                >
                  确认重置
                </button>
                <button
                  type="button"
                  data-testid="reset-cancel"
                  :disabled="resetBusy"
                  @click="cancelReset"
                >
                  取消
                </button>
              </div>
              <p v-if="resetError" class="error" role="alert" data-testid="reset-error">
                {{ resetError }}
              </p>
              <p v-if="resetMessage" class="meta" data-testid="reset-message">
                {{ resetMessage }}
              </p>
            </div>
          </section>
        </template>

        <AssistantPanel
          v-if="assistantOpen"
          :scope-id="currentScopeId"
          :scope-name="currentScope?.name ?? ''"
          :selected-product-id="assistantProductId"
          :selected-product-revision="assistantProductRevision"
          :csrf-token="assistantCsrfToken"
          @close="toggleAssistant"
        />
      </section>
    </div>
  </main>
</template>

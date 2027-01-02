export type ServiceState = 'checking' | 'available' | 'unavailable'

export interface HealthPayload {
  status: string
  database?: string
}

export interface HealthResult {
  state: Exclude<ServiceState, 'checking'>
  payload: HealthPayload | null
}

export async function fetchHealth(): Promise<HealthResult> {
  try {
    const response = await fetch('/api/v1/health', {
      method: 'GET',
      headers: { accept: 'application/json' },
      cache: 'no-store',
    })
    if (!response.ok) {
      return { state: 'unavailable', payload: null }
    }
    const payload = (await response.json()) as HealthPayload
    if (payload && payload.status === 'ok' && payload.database === 'available') {
      return { state: 'available', payload }
    }
    return { state: 'unavailable', payload: null }
  } catch {
    return { state: 'unavailable', payload: null }
  }
}

export interface SessionInfo {
  username: string
  csrf_token: string
  expires_at?: string
}

export type LoginOutcome =
  | { ok: true; session: SessionInfo }
  | { ok: false; status: number; message: string }

async function readErrorMessage(response: Response, fallback: string): Promise<string> {
  try {
    const payload = (await response.json()) as { message?: string }
    if (payload && typeof payload.message === 'string' && payload.message) {
      return payload.message
    }
  } catch {
    // 非 JSON 响应使用兜底文案
  }
  return fallback
}

export async function login(username: string, password: string): Promise<LoginOutcome> {
  try {
    const response = await fetch('/api/v1/session', {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        accept: 'application/json',
      },
      credentials: 'same-origin',
      cache: 'no-store',
      body: JSON.stringify({ username, password }),
    })
    if (response.ok) {
      return { ok: true, session: (await response.json()) as SessionInfo }
    }
    return {
      ok: false,
      status: response.status,
      message: await readErrorMessage(response, '登录失败，请重试。'),
    }
  } catch {
    return { ok: false, status: 0, message: '无法连接本地服务，请确认服务已启动后重试。' }
  }
}

export async function fetchSession(): Promise<SessionInfo | null> {
  try {
    const response = await fetch('/api/v1/session', {
      method: 'GET',
      headers: { accept: 'application/json' },
      credentials: 'same-origin',
      cache: 'no-store',
    })
    if (!response.ok) {
      return null
    }
    const payload = (await response.json()) as SessionInfo
    if (payload && typeof payload.csrf_token === 'string' && payload.csrf_token) {
      return payload
    }
    return null
  } catch {
    return null
  }
}

export async function logout(csrfToken: string): Promise<boolean> {
  try {
    const response = await fetch('/api/v1/session', {
      method: 'DELETE',
      headers: {
        accept: 'application/json',
        'X-CSRF-Token': csrfToken,
      },
      credentials: 'same-origin',
      cache: 'no-store',
    })
    return response.status === 204
  } catch {
    return false
  }
}

export interface ModuleItem {
  key: string
  name: string
  enabled: boolean
  description?: string
}

export interface ScopeItem {
  scope_id: string
  kind: string
  name: string
  demo_id?: string | null
}

export interface TodoList {
  total: number
  items: unknown[]
}

export interface WorkbenchPayload {
  scope_id: string
  scope?: ScopeItem
  modules: ModuleItem[]
  todos: TodoList
  samples: string[]
  empty_state?: { actions: string[] }
  tasks?: TaskSummary
}

export interface ModelRole {
  purpose: string
  display_name: string
  candidate_endpoint: string
  endpoint: string
  configured: boolean
  verified: boolean
}

export interface ModelCapability {
  capability: string
  display_name?: string
  verified: boolean
}

export interface SettingsPayload {
  store: { mode: string; market: string; language: string; currency: string }
  model: {
    mode: string
    roles?: ModelRole[]
    capabilities?: ModelCapability[]
  }
  rules_source: string
}

export interface DemoCreated {
  demo_id: string
  scope_id: string
  sample_manifest: { files: string[]; count: number }
}

export interface ResetResult {
  status: string
  scope_id: string
  impact: Record<string, number>
}

export type ApiResult<T> =
  | { ok: true; data: T }
  | { ok: false; status: number; message: string }

async function getJson<T>(path: string): Promise<ApiResult<T>> {
  try {
    const response = await fetch(path, {
      method: 'GET',
      headers: { accept: 'application/json' },
      credentials: 'same-origin',
      cache: 'no-store',
    })
    if (response.ok) {
      return { ok: true, data: (await response.json()) as T }
    }
    return {
      ok: false,
      status: response.status,
      message: await readErrorMessage(response, '读取失败，请重试。'),
    }
  } catch {
    return { ok: false, status: 0, message: '无法连接本地服务，请确认服务已启动后重试。' }
  }
}

function newIdempotencyKey(): string {
  const source = globalThis.crypto
  if (source && typeof source.randomUUID === 'function') {
    return source.randomUUID()
  }
  return `idem-${Date.now()}-${Math.random().toString(16).slice(2)}`
}

async function writeJson<T>(
  method: 'POST' | 'PATCH',
  path: string,
  body: unknown,
  csrfToken: string,
  idempotencyKey?: string,
): Promise<ApiResult<T>> {
  try {
    const response = await fetch(path, {
      method,
      headers: {
        'content-type': 'application/json',
        accept: 'application/json',
        'Idempotency-Key': idempotencyKey || newIdempotencyKey(),
        'X-CSRF-Token': csrfToken,
      },
      credentials: 'same-origin',
      cache: 'no-store',
      body: JSON.stringify(body),
    })
    if (response.ok) {
      return { ok: true, data: (await response.json()) as T }
    }
    return {
      ok: false,
      status: response.status,
      message: await readErrorMessage(response, '操作失败，请重试。'),
    }
  } catch {
    return { ok: false, status: 0, message: '无法连接本地服务，请确认服务已启动后重试。' }
  }
}

async function postJson<T>(
  path: string,
  body: unknown,
  csrfToken: string,
): Promise<ApiResult<T>> {
  return writeJson<T>('POST', path, body, csrfToken)
}

export async function fetchSettings(): Promise<ApiResult<SettingsPayload>> {
  return getJson<SettingsPayload>('/api/v1/settings')
}

export async function fetchScopes(): Promise<ApiResult<{ scopes: ScopeItem[] }>> {
  return getJson<{ scopes: ScopeItem[] }>('/api/v1/scopes')
}

export async function fetchWorkbench(
  scopeId?: string | null,
): Promise<ApiResult<WorkbenchPayload>> {
  const query = scopeId ? `?scope_id=${encodeURIComponent(scopeId)}` : ''
  return getJson<WorkbenchPayload>(`/api/v1/workbench${query}`)
}

export async function createDemo(
  name: string,
  csrfToken: string,
): Promise<ApiResult<DemoCreated>> {
  return postJson<DemoCreated>('/api/v1/demos', { name }, csrfToken)
}

export async function resetDemo(
  demoId: string,
  body: { confirm: boolean; scope_id?: string },
  csrfToken: string,
): Promise<ApiResult<ResetResult>> {
  return postJson<ResetResult>(
    `/api/v1/demos/${encodeURIComponent(demoId)}/reset`,
    body,
    csrfToken,
  )
}

export interface Supplier {
  supplier_id: string
  scope_id: string
  name: string
  description: string | null
  status: 'active' | 'disabled'
  revision: number
  created_at: string
  updated_at: string
}

export interface SupplierListPayload {
  items: Supplier[]
  next_cursor: string | null
}

export interface RevisionConflictPayload {
  code: string
  message?: string
  supplier_id?: string
  expected_revision?: number
  current_revision?: number
  current?: Supplier
}

export type SupplierUpdateOutcome =
  | { ok: true; data: Supplier }
  | { ok: false; status: number; message: string; conflict: RevisionConflictPayload | null }

function buildQuery(params: Record<string, string | number | null | undefined>): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined || value === '') continue
    search.set(key, String(value))
  }
  const query = search.toString()
  return query ? `?${query}` : ''
}

export async function fetchSuppliers(params: {
  scopeId?: string | null
  status?: string
  q?: string | null
  cursor?: string | null
  limit?: number
}): Promise<ApiResult<SupplierListPayload>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    status: params.status ?? 'active',
    q: params.q ?? null,
    cursor: params.cursor ?? null,
    limit: params.limit ?? null,
  })
  return getJson<SupplierListPayload>(`/api/v1/suppliers${query}`)
}

export async function createSupplier(
  body: { name: string; description?: string | null; scope_id?: string | null },
  csrfToken: string,
): Promise<ApiResult<Supplier>> {
  return postJson<Supplier>('/api/v1/suppliers', body, csrfToken)
}

export async function updateSupplier(
  supplierId: string,
  body: {
    name?: string
    description?: string | null
    status?: string
    expected_revision: number
  },
  csrfToken: string,
  scopeId?: string | null,
): Promise<SupplierUpdateOutcome> {
  const query = buildQuery({ scope_id: scopeId ?? null })
  try {
    const response = await fetch(
      `/api/v1/suppliers/${encodeURIComponent(supplierId)}${query}`,
      {
        method: 'PATCH',
        headers: {
          'content-type': 'application/json',
          accept: 'application/json',
          'X-CSRF-Token': csrfToken,
        },
        credentials: 'same-origin',
        cache: 'no-store',
        body: JSON.stringify(body),
      },
    )
    if (response.ok) {
      return { ok: true, data: (await response.json()) as Supplier }
    }
    let payload: unknown = null
    try {
      payload = await response.json()
    } catch {
      // 非 JSON 响应按普通错误处理
    }
    const record = (payload ?? {}) as RevisionConflictPayload & { message?: string }
    const conflict = record.code === 'REVISION_CONFLICT' ? record : null
    const message =
      typeof record.message === 'string' && record.message
        ? record.message
        : '操作失败，请重试。'
    return { ok: false, status: response.status, message, conflict }
  } catch {
    return {
      ok: false,
      status: 0,
      message: '无法连接本地服务，请确认服务已启动后重试。',
      conflict: null,
    }
  }
}

export type ProductArchiveStatus =
  | 'DRAFT'
  | 'INCOMPLETE'
  | 'NEEDS_REVIEW'
  | 'READY'
  | 'ARCHIVED'

export interface Product {
  product_id: string
  scope_id: string
  internal_code: string
  name: string
  archive_status: ProductArchiveStatus
  revision: number
  created_at: string
  updated_at: string
}

export interface ProductListPayload {
  items: Product[]
  next_cursor: string | null
}

export interface ProductConflictPayload {
  code: string
  message?: string
  product_id?: string
  expected_revision?: number
  current_revision?: number
  current?: Product
}

export type ProductUpdateOutcome =
  | { ok: true; data: Product }
  | {
      ok: false
      status: number
      message: string
      conflict: ProductConflictPayload | null
    }

export async function fetchProducts(params: {
  scopeId?: string | null
  archiveStatus?: string | null
  internalCode?: string | null
  q?: string | null
  cursor?: string | null
  limit?: number
}): Promise<ApiResult<ProductListPayload>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    archive_status: params.archiveStatus ?? null,
    internal_code: params.internalCode ?? null,
    q: params.q ?? null,
    cursor: params.cursor ?? null,
    limit: params.limit ?? null,
  })
  return getJson<ProductListPayload>(`/api/v1/products${query}`)
}

export async function fetchProduct(
  productId: string,
  scopeId?: string | null,
): Promise<ApiResult<Product>> {
  const query = buildQuery({ scope_id: scopeId ?? null })
  return getJson<Product>(
    `/api/v1/products/${encodeURIComponent(productId)}${query}`,
  )
}

export async function createProduct(
  body: { name: string; internal_code: string; scope_id?: string | null },
  csrfToken: string,
): Promise<ApiResult<Product>> {
  return postJson<Product>('/api/v1/products', body, csrfToken)
}

export async function updateProduct(
  productId: string,
  body: { name?: string; expected_revision: number },
  csrfToken: string,
  scopeId?: string | null,
): Promise<ProductUpdateOutcome> {
  const query = buildQuery({ scope_id: scopeId ?? null })
  try {
    const response = await fetch(
      `/api/v1/products/${encodeURIComponent(productId)}${query}`,
      {
        method: 'PATCH',
        headers: {
          'content-type': 'application/json',
          accept: 'application/json',
          'X-CSRF-Token': csrfToken,
        },
        credentials: 'same-origin',
        cache: 'no-store',
        body: JSON.stringify(body),
      },
    )
    if (response.ok) {
      return { ok: true, data: (await response.json()) as Product }
    }
    let payload: unknown = null
    try {
      payload = await response.json()
    } catch {
      // 非 JSON 响应按普通错误处理
    }
    const record = (payload ?? {}) as ProductConflictPayload & { message?: string }
    const conflict =
      record.code === 'REVISION_CONFLICT' || record.code === 'ARCHIVED_IMMUTABLE'
        ? record
        : null
    const message =
      typeof record.message === 'string' && record.message
        ? record.message
        : '操作失败，请重试。'
    return { ok: false, status: response.status, message, conflict }
  } catch {
    return {
      ok: false,
      status: 0,
      message: '无法连接本地服务，请确认服务已启动后重试。',
      conflict: null,
    }
  }
}

export async function archiveProduct(
  productId: string,
  expectedRevision: number,
  csrfToken: string,
  scopeId?: string | null,
): Promise<ApiResult<Product>> {
  const query = buildQuery({ scope_id: scopeId ?? null })
  return postJson<Product>(
    `/api/v1/products/${encodeURIComponent(productId)}/archive${query}`,
    { expected_revision: expectedRevision },
    csrfToken,
  )
}


export interface SkuOption {
  name: 'Color' | 'Size'
  value: string
}

export interface Sku {
  sku_id: string
  product_id: string
  scope_id: string
  internal_code: string
  external_code: string | null
  options: SkuOption[]
  status: 'ACTIVE' | 'ARCHIVED'
  registration_basis: string
  revision: number
  created_at: string
  updated_at: string
}

export interface SkuListPayload {
  items: Sku[]
  next_cursor: string | null
}

// 只读取已登记的实际规格；服务端不按选项笛卡尔积补建组合，
// 因此未提供的组合不会出现在列表里，也不表示为零库存。
export async function fetchSkus(params: {
  productId: string
  scopeId?: string | null
  status?: string | null
  cursor?: string | null
  limit?: number
}): Promise<ApiResult<SkuListPayload>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    status: params.status ?? null,
    cursor: params.cursor ?? null,
    limit: params.limit ?? null,
  })
  return getJson<SkuListPayload>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/skus${query}`,
  )
}

// 模拟美国站刊登草稿（任务 26）：刊登状态与商品档案状态分列，快照不随当前规格变化。
export interface ListingVariantOption {
  name: string
  value: string
}

export interface ListingVariant {
  sku_id: string
  options: ListingVariantOption[]
}

// 变体美元售价（任务 27）：金额与确认决定分列，草稿允许缺价。
export interface ListingVariantPriceEntry {
  sku_id: string
  options?: ListingVariantOption[]
  price: string | null
  currency: string
  price_confirmed: boolean
  confirmed_by: string | null
  confirmed_at: string | null
  confirmed_revision: number | null
  revision: number
}

export interface ListingPriceSummary {
  rule: string
  currency: string
  total_variants: number
  confirmed_count: number
  missing_sku_ids: string[]
  unpriced_sku_ids: string[]
  unconfirmed_sku_ids: string[]
  price_complete: boolean
  blocking_rule: string | null
  variants: ListingVariantPriceEntry[]
}

export interface ListingPricePlanTarget {
  sku_id: string
  old_price: string | null
  new_price: string
  changed: boolean
  requires_reconfirm?: boolean
  already_confirmed?: boolean
}

export interface ListingPricePlan {
  mode: 'save' | 'confirm'
  currency: string
  target_count: number
  changed_count: number
  targets: ListingPricePlanTarget[]
  requires_reconfirm_sku_ids: string[]
  untouched_sku_ids: string[]
  listing_id?: string
  revision?: number
  expected_revision?: number | null
  stale?: boolean
  price_complete?: boolean
  missing_sku_ids?: string[]
}

export interface Listing {
  listing_id: string
  product_id: string
  scope_id?: string
  handle: string
  market: string
  channel: string
  status: string
  price: string | null
  revision: number
  variants: ListingVariant[]
  created_at?: string
  updated_at?: string
}

export interface ListingListItem extends Listing {
  product_status: string
  variants_outdated: boolean
  price_summary?: ListingPriceSummary
}

export interface ListingListPayload {
  items: ListingListItem[]
  next_cursor: string | null
}

export interface ListingDetail extends Listing {
  variant_check_required: boolean
  price_summary?: ListingPriceSummary
}

// 批量预览：只读，先展示目标、数量、旧值与新值。
export async function previewVariantPrices(params: {
  listingId: string
  csrfToken: string
  scopeId?: string | null
  mode: 'save' | 'confirm'
  expectedRevision?: number | null
  prices?: { sku_id: string; price: string }[]
  skuIds?: string[]
  idempotencyKey?: string
}): Promise<ApiResult<ListingPricePlan>> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  return writeJson<ListingPricePlan>(
    'POST',
    `/api/v1/listings/${encodeURIComponent(params.listingId)}/variant-prices/preview${query}`,
    {
      mode: params.mode,
      expected_revision: params.expectedRevision ?? null,
      currency: 'USD',
      prices: params.prices ?? [],
      sku_ids: params.skuIds ?? [],
    },
    params.csrfToken,
    params.idempotencyKey,
  )
}

// 保存金额：保存不等于确认，金额变更会作废原确认。
export async function saveVariantPrices(params: {
  listingId: string
  csrfToken: string
  scopeId?: string | null
  expectedRevision: number
  prices: { sku_id: string; price: string }[]
  idempotencyKey?: string
}): Promise<ApiResult<ListingDetail>> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  return writeJson<ListingDetail>(
    'PATCH',
    `/api/v1/listings/${encodeURIComponent(params.listingId)}/variant-prices${query}`,
    {
      expected_revision: params.expectedRevision,
      currency: 'USD',
      prices: params.prices,
    },
    params.csrfToken,
    params.idempotencyKey,
  )
}

// 确认决定：确认的是当前已保存的金额，记录确认人、时间与版本。
export async function confirmVariantPrices(params: {
  listingId: string
  csrfToken: string
  scopeId?: string | null
  expectedRevision: number
  skuIds: string[]
  idempotencyKey?: string
}): Promise<ApiResult<ListingDetail>> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  return writeJson<ListingDetail>(
    'POST',
    `/api/v1/listings/${encodeURIComponent(params.listingId)}/variant-prices/confirm${query}`,
    {
      expected_revision: params.expectedRevision,
      currency: 'USD',
      sku_ids: params.skuIds,
    },
    params.csrfToken,
    params.idempotencyKey,
  )
}

export async function createListing(params: {
  productId: string
  csrfToken: string
  scopeId?: string | null
}): Promise<ApiResult<Listing>> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  return postJson<Listing>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/listings${query}`,
    {},
    params.csrfToken,
  )
}

export async function fetchListings(params: {
  productId: string
  scopeId?: string | null
  cursor?: string | null
  limit?: number
}): Promise<ApiResult<ListingListPayload>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    cursor: params.cursor ?? null,
    limit: params.limit ?? null,
  })
  return getJson<ListingListPayload>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/listings${query}`,
  )
}

export async function fetchListing(
  listingId: string,
  scopeId?: string | null,
): Promise<ApiResult<ListingDetail>> {
  const query = buildQuery({ scope_id: scopeId ?? null })
  return getJson<ListingDetail>(
    `/api/v1/listings/${encodeURIComponent(listingId)}${query}`,
  )
}

export type AssetPurpose = 'import_source' | 'test_set'

export interface Asset {
  asset_id: string
  digest: string
  purpose: string
  original_filename: string
  size_bytes: number
  mime_type: string
  scope_id: string
  status: string
}

export async function uploadAsset(params: {
  file: File
  purpose: AssetPurpose
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<Asset>> {
  const form = new FormData()
  form.append('file', params.file, params.file.name)
  form.append('purpose', params.purpose)
  if (params.scopeId) {
    form.append('scope_id', params.scopeId)
  }
  try {
    const response = await fetch('/api/v1/assets', {
      method: 'POST',
      headers: {
        accept: 'application/json',
        'Idempotency-Key': newIdempotencyKey(),
        'X-CSRF-Token': params.csrfToken,
      },
      credentials: 'same-origin',
      cache: 'no-store',
      body: form,
    })
    if (response.ok) {
      return { ok: true, data: (await response.json()) as Asset }
    }
    return {
      ok: false,
      status: response.status,
      message: await readErrorMessage(response, '暂存失败，请重试。'),
    }
  } catch {
    return { ok: false, status: 0, message: '无法连接本地服务，请确认服务已启动后重试。' }
  }
}

export async function fetchAsset(
  assetId: string,
  scopeId?: string | null,
): Promise<ApiResult<Asset>> {
  const query = buildQuery({ scope_id: scopeId ?? null })
  return getJson<Asset>(`/api/v1/assets/${encodeURIComponent(assetId)}${query}`)
}


export interface ExtractionItem {
  name: string
  value: string | number | boolean | null
}

export interface ExtractionSuccess {
  request_id: string
  trace_id: string
  mode: string
  model: string
  status: string
  finish_reason: string
  duration_ms: number
  usage: Record<string, unknown>
  result: { items: ExtractionItem[] }
}

export interface ExtractionFailure {
  status: number
  code: string
  message: string
  options: string[]
  retryable: boolean
}

export type ExtractionOutcome =
  | { ok: true; data: ExtractionSuccess }
  | ({ ok: false } & ExtractionFailure)

export interface ExtractionRequestBody {
  capability: string
  mode: string
  sample_id: string
  input: string
  input_digest: string
  template_version: string
  output_contract_version: string
}

export interface ExtractionCallRecord {
  request_id: string
  trace_id: string
  mode: string
  model: string
  template_digest: string
  duration_ms: number
  finish_reason: string
  usage: Record<string, unknown>
  status: string
  created_at?: string | null
}

export interface ExtractionListPayload {
  items: ExtractionCallRecord[]
  next_cursor: string | null
}

export async function createExtraction(
  body: ExtractionRequestBody,
  csrfToken: string,
): Promise<ExtractionOutcome> {
  try {
    const response = await fetch('/api/v1/extractions', {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        accept: 'application/json',
        'Idempotency-Key': newIdempotencyKey(),
        'X-CSRF-Token': csrfToken,
      },
      credentials: 'same-origin',
      cache: 'no-store',
      body: JSON.stringify(body),
    })
    let payload: Record<string, unknown> | null = null
    try {
      payload = (await response.json()) as Record<string, unknown>
    } catch {
      payload = null
    }
    if (response.ok && payload) {
      return { ok: true, data: payload as unknown as ExtractionSuccess }
    }
    return {
      ok: false,
      status: response.status,
      code: typeof payload?.code === 'string' ? payload.code : 'unknown_error',
      message:
        typeof payload?.message === 'string' && payload.message
          ? payload.message
          : '提取失败，请重试。',
      options: Array.isArray(payload?.options) ? (payload.options as string[]) : [],
      retryable: payload?.retryable === true,
    }
  } catch {
    return {
      ok: false,
      status: 0,
      code: 'network_error',
      message: '无法连接本地服务，请确认服务已启动后重试。',
      options: [],
      retryable: false,
    }
  }
}

export async function fetchExtractions(): Promise<ApiResult<ExtractionListPayload>> {
  return getJson<ExtractionListPayload>('/api/v1/extractions')
}

export type TaskStatus =
  | 'PENDING'
  | 'RUNNING'
  | 'WAITING_HUMAN'
  | 'SUCCEEDED'
  | 'FAILED'
  | 'CANCELLED'

export interface TaskItem {
  task_id: string
  trace_id: string
  scope_id?: string
  product_id?: string
  operation?: string
  status: TaskStatus
  attempt: number
  max_attempts: number
  input_revision: number
  execution_generation: number
  retryable: boolean
  failure_category: string | null
  lease_until: string | null
  revision: number
  last_event_id?: number
  created_at: string
  updated_at: string
}

export interface TaskListPayload {
  items: TaskItem[]
  next_cursor: string | null
}

export interface TaskEnqueued {
  task_id: string
  trace_id: string
  status: string
  operation: string
  product_id: string
  input_revision: number
  task_url: string
  events_url: string
}

export interface TaskSummary {
  failed: number
  active: number
  total: number
  failed_url: string
}

export interface TaskEvent {
  id: number
  type: string
  revision: number
  trace_id: string
  task_id: string
  payload: Record<string, unknown>
}

export async function enqueueProfileCheck(params: {
  productId: string
  expectedRevision: number
  csrfToken: string
  scopeId?: string | null
  note?: string | null
}): Promise<ApiResult<TaskEnqueued>> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  const body: Record<string, unknown> = {
    operation: 'profile_check',
    expected_revision: params.expectedRevision,
  }
  if (params.note) {
    body.note = params.note
  }
  return postJson<TaskEnqueued>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/tasks${query}`,
    body,
    params.csrfToken,
  )
}

export async function fetchTasks(params: {
  scopeId?: string | null
  status?: string | null
  productId?: string | null
  cursor?: string | null
  limit?: number
}): Promise<ApiResult<TaskListPayload>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    status: params.status ?? null,
    product_id: params.productId ?? null,
    cursor: params.cursor ?? null,
    limit: params.limit ?? null,
  })
  return getJson<TaskListPayload>(`/api/v1/tasks${query}`)
}

export async function fetchTask(
  taskId: string,
  scopeId?: string | null,
): Promise<ApiResult<TaskItem>> {
  const query = buildQuery({ scope_id: scopeId ?? null })
  return getJson<TaskItem>(`/api/v1/tasks/${encodeURIComponent(taskId)}${query}`)
}

export async function retryTask(
  taskId: string,
  expectedRevision: number,
  csrfToken: string,
  scopeId?: string | null,
): Promise<ApiResult<TaskItem>> {
  const query = buildQuery({ scope_id: scopeId ?? null })
  return postJson<TaskItem>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/retry${query}`,
    { expected_revision: expectedRevision },
    csrfToken,
  )
}

export async function cancelTask(
  taskId: string,
  csrfToken: string,
  scopeId?: string | null,
): Promise<ApiResult<TaskItem>> {
  const query = buildQuery({ scope_id: scopeId ?? null })
  return postJson<TaskItem>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/cancel${query}`,
    {},
    csrfToken,
  )
}

// 事件流只读取已持久化的事件；断线后先取最新任务快照，再按快照游标重连。
export function openTaskEvents(
  taskId: string,
  scopeId?: string | null,
  lastEventId?: number,
): EventSource | null {
  const query = buildQuery({
    scope_id: scopeId ?? null,
    last_event_id: lastEventId && lastEventId > 0 ? lastEventId : null,
  })
  if (typeof EventSource === 'undefined') {
    return null
  }
  return new EventSource(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/events${query}`,
    { withCredentials: true },
  )
}

export async function fetchAssetContent(
  assetId: string,
  scopeId?: string | null,
): Promise<ApiResult<Blob>> {
  const query = buildQuery({ scope_id: scopeId ?? null })
  try {
    const response = await fetch(
      `/api/v1/assets/${encodeURIComponent(assetId)}/content${query}`,
      {
        method: 'GET',
        headers: { accept: '*/*' },
        credentials: 'same-origin',
        cache: 'no-store',
      },
    )
    if (response.ok) {
      return { ok: true, data: await response.blob() }
    }
    return {
      ok: false,
      status: response.status,
      message: await readErrorMessage(response, '读取失败，请重试。'),
    }
  } catch {
    return { ok: false, status: 0, message: '无法连接本地服务，请确认服务已启动后重试。' }
  }
}

export type ProductImageTargetType = 'product' | 'sku'
export type ProductImagePurpose = 'main' | 'detail' | 'size_chart'

export interface ProductImageWarning {
  code: string
  message: string
}

export interface ProductImage {
  image_id: string
  product_id: string
  target_type: ProductImageTargetType
  sku_id: string | null
  asset_id: string
  purpose: ProductImagePurpose
  digest: string
  mime_type: string
  original_filename: string
  width: number
  height: number
  is_thumbnail: boolean
  scope_id: string
  created_at: string
  warnings: ProductImageWarning[]
}

export interface ProductImageListPayload {
  items: ProductImage[]
  next_cursor: string | null
}

export interface ProductImageLinkOutcome {
  ok: boolean
  status: number
  code: string
  message: string
  data: ProductImage | null
}

export async function fetchProductImages(params: {
  productId: string
  scopeId?: string | null
  targetType?: string | null
  skuId?: string | null
  purpose?: string | null
  cursor?: string | null
  limit?: number
}): Promise<ApiResult<ProductImageListPayload>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    target_type: params.targetType ?? null,
    sku_id: params.skuId ?? null,
    purpose: params.purpose ?? null,
    cursor: params.cursor ?? null,
    limit: params.limit ?? null,
  })
  return getJson<ProductImageListPayload>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/images${query}`,
  )
}

// 关联失败时保留错误码，供界面把错配或无法识别的素材留待核对，而不是静默丢弃。
export async function createProductImageLink(params: {
  productId: string
  assetId: string
  targetType: ProductImageTargetType
  skuId?: string | null
  purpose: ProductImagePurpose
  scopeId?: string | null
  csrfToken: string
}): Promise<ProductImageLinkOutcome> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  const body: Record<string, unknown> = {
    asset_id: params.assetId,
    target_type: params.targetType,
    sku_id: params.targetType === 'sku' ? (params.skuId ?? null) : null,
    purpose: params.purpose,
  }
  try {
    const response = await fetch(
      `/api/v1/products/${encodeURIComponent(params.productId)}/images${query}`,
      {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          accept: 'application/json',
          'Idempotency-Key': newIdempotencyKey(),
          'X-CSRF-Token': params.csrfToken,
        },
        credentials: 'same-origin',
        cache: 'no-store',
        body: JSON.stringify(body),
      },
    )
    let payload: Record<string, unknown> | null = null
    try {
      payload = (await response.json()) as Record<string, unknown>
    } catch {
      payload = null
    }
    if (response.ok && payload) {
      return {
        ok: true,
        status: response.status,
        code: '',
        message: '',
        data: payload as unknown as ProductImage,
      }
    }
    const errorCode = payload && typeof payload.code === 'string' ? payload.code : 'unknown_error'
    const errorMessage =
      payload && typeof payload.message === 'string' && payload.message
        ? payload.message
        : '关联失败，请重试。'
    return {
      ok: false,
      status: response.status,
      code: errorCode,
      message: errorMessage,
      data: null,
    }
  } catch {
    return {
      ok: false,
      status: 0,
      code: 'network_error',
      message: '无法连接本地服务，请确认服务已启动后重试。',
      data: null,
    }
  }
}

export async function deleteProductImageLink(params: {
  imageId: string
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<{ image_id: string; removed: boolean }>> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  try {
    const response = await fetch(
      `/api/v1/images/${encodeURIComponent(params.imageId)}${query}`,
      {
        method: 'DELETE',
        headers: {
          accept: 'application/json',
          'X-CSRF-Token': params.csrfToken,
        },
        credentials: 'same-origin',
        cache: 'no-store',
      },
    )
    if (response.ok) {
      return {
        ok: true,
        data: (await response.json()) as { image_id: string; removed: boolean },
      }
    }
    return {
      ok: false,
      status: response.status,
      message: await readErrorMessage(response, '移除关联失败，请重试。'),
    }
  } catch {
    return { ok: false, status: 0, message: '无法连接本地服务，请确认服务已启动后重试。' }
  }
}

// 预览只走受认证的同源内容流：响应不含磁盘地址，也不重定向到任何外部地址。
export function assetContentUrl(assetId: string, scopeId?: string | null): string {
  const query = buildQuery({ scope_id: scopeId ?? null })
  return `/api/v1/assets/${encodeURIComponent(assetId)}/content${query}`
}

export interface SupplierProduct {
  supplier_product_id: string
  supplier_id: string
  product_id: string
  supplier_product_no: string
  scope_id: string
  revision: number
  created_at: string
}

export interface SupplierProductListPayload {
  items: SupplierProduct[]
  next_cursor: string | null
}

export interface SourceOption {
  name: string
  value: string
}

export interface SupplierSku {
  supplier_sku_id: string
  supplier_product_id: string
  external_code: string | null
  source_options: SourceOption[]
  manual_verification_required: boolean
  scope_id: string
  revision: number
  created_at: string
}

export interface SupplierSkuListPayload {
  items: SupplierSku[]
  next_cursor: string | null
}

export interface OfferRevision {
  offer_revision_id: string
  supplier_sku_id: string
  revision: number
  price: string
  currency: string
  stock: number | null
  created_at: string
}

export interface OfferRevisionListPayload {
  items: OfferRevision[]
  next_cursor: string | null
}

export async function fetchSupplierProducts(params: {
  scopeId?: string | null
  supplierId?: string | null
  productId?: string | null
  cursor?: string | null
  limit?: number
}): Promise<ApiResult<SupplierProductListPayload>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    supplier_id: params.supplierId ?? null,
    product_id: params.productId ?? null,
    cursor: params.cursor ?? null,
    limit: params.limit ?? null,
  })
  return getJson<SupplierProductListPayload>(`/api/v1/supplier-products${query}`)
}

export async function createSupplierProduct(params: {
  supplierId: string
  supplierProductNo: string
  productId: string
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<SupplierProduct>> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  return postJson<SupplierProduct>(
    `/api/v1/suppliers/${encodeURIComponent(params.supplierId)}/supplier-products${query}`,
    {
      supplier_product_no: params.supplierProductNo,
      product_id: params.productId,
    },
    params.csrfToken,
  )
}

export async function fetchSupplierSkus(params: {
  supplierProductId: string
  scopeId?: string | null
  cursor?: string | null
  limit?: number
}): Promise<ApiResult<SupplierSkuListPayload>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    cursor: params.cursor ?? null,
    limit: params.limit ?? null,
  })
  return getJson<SupplierSkuListPayload>(
    `/api/v1/supplier-products/${encodeURIComponent(params.supplierProductId)}/skus${query}`,
  )
}

export async function createSupplierSku(params: {
  supplierProductId: string
  externalCode: string | null
  sourceOptions: SourceOption[]
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<SupplierSku>> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  return postJson<SupplierSku>(
    `/api/v1/supplier-products/${encodeURIComponent(params.supplierProductId)}/skus${query}`,
    {
      external_code: params.externalCode,
      source_options: params.sourceOptions,
    },
    params.csrfToken,
  )
}

export async function fetchSupplierSku(
  supplierSkuId: string,
  scopeId?: string | null,
): Promise<ApiResult<SupplierSku>> {
  const query = buildQuery({ scope_id: scopeId ?? null })
  return getJson<SupplierSku>(
    `/api/v1/supplier-skus/${encodeURIComponent(supplierSkuId)}${query}`,
  )
}

export async function fetchOfferRevisions(params: {
  supplierSkuId: string
  scopeId?: string | null
  cursor?: string | null
  limit?: number
}): Promise<ApiResult<OfferRevisionListPayload>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    cursor: params.cursor ?? null,
    limit: params.limit ?? null,
  })
  return getJson<OfferRevisionListPayload>(
    `/api/v1/supplier-skus/${encodeURIComponent(params.supplierSkuId)}/offer-revisions${query}`,
  )
}

export async function createOfferRevision(params: {
  supplierSkuId: string
  price: string
  stock: number | null
  expectedRevision: number
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<OfferRevision>> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  return postJson<OfferRevision>(
    `/api/v1/supplier-skus/${encodeURIComponent(params.supplierSkuId)}/offer-revisions${query}`,
    {
      price: params.price,
      currency: 'CNY',
      stock: params.stock,
      expected_revision: params.expectedRevision,
    },
    params.csrfToken,
  )
}

export interface AttributeTemplateField {
  attribute_code: string
  value_type: 'enum' | 'decimal'
  allowed_units: string[]
  enum_values: string[]
  required: boolean
  applicable_level: 'product' | 'sku'
  definition: string
}

export interface AttributeTemplate {
  template_id: string
  template_version: string
  fields: AttributeTemplateField[]
}

export interface AttributeDraftValue {
  attribute_code: string
  value: unknown
  unit?: string | null
  applicable_to?: string | null
  source_note?: string | null
}

export interface AttributeFieldError {
  field: string
  code: string
  message: string
}

export interface AttributeDraft {
  draft_id: string
  product_id: string
  template_id: string
  template_version: string
  status: 'COMPLETE' | 'INCOMPLETE'
  values: AttributeDraftValue[]
  field_errors: AttributeFieldError[]
  missing_required: string[]
  revision: number
  scope_id: string
  created_at: string
  updated_at: string
}

export type AttributeDraftOutcome =
  | { ok: true; data: AttributeDraft }
  | {
      ok: false
      status: number
      code: string
      message: string
      field_errors: AttributeFieldError[]
    }

export async function fetchAttributeTemplate(
  version?: string | null,
): Promise<ApiResult<AttributeTemplate>> {
  const query = buildQuery({ version: version ?? null })
  return getJson<AttributeTemplate>(`/api/v1/categories/backpack/template${query}`)
}

export async function fetchAttributeDraft(params: {
  productId: string
  scopeId?: string | null
  version?: string | null
}): Promise<ApiResult<AttributeDraft>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    version: params.version ?? null,
  })
  return getJson<AttributeDraft>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/attribute-drafts${query}`,
  )
}

export async function putAttributeDraft(params: {
  productId: string
  body: {
    template_version: string
    expected_revision?: number
    values: AttributeDraftValue[]
    scope_id?: string | null
  }
  csrfToken: string
  scopeId?: string | null
  idempotencyKey?: string
}): Promise<AttributeDraftOutcome> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  try {
    const response = await fetch(
      `/api/v1/products/${encodeURIComponent(params.productId)}/attribute-drafts${query}`,
      {
        method: 'PUT',
        headers: {
          'content-type': 'application/json',
          accept: 'application/json',
          'Idempotency-Key': params.idempotencyKey ?? newIdempotencyKey(),
          'X-CSRF-Token': params.csrfToken,
        },
        credentials: 'same-origin',
        cache: 'no-store',
        body: JSON.stringify(params.body),
      },
    )
    let payload: Record<string, unknown> | null = null
    try {
      payload = (await response.json()) as Record<string, unknown>
    } catch {
      payload = null
    }
    if (response.ok && payload) {
      return {
        ok: true,
        data: payload as unknown as AttributeDraft,
      }
    }
    const fieldErrors = Array.isArray(payload?.field_errors)
      ? (payload.field_errors as AttributeFieldError[])
      : []
    return {
      ok: false,
      status: response.status,
      code: typeof payload?.code === 'string' ? payload.code : 'unknown_error',
      message:
        typeof payload?.message === 'string' && payload.message
          ? payload.message
          : '保存草稿失败，请重试。',
      field_errors: fieldErrors,
    }
  } catch {
    return {
      ok: false,
      status: 0,
      code: 'network_error',
      message: '无法连接本地服务，请确认服务已启动后重试。',
      field_errors: [],
    }
  }
}

// 全局助手（任务 38）：只读查询、受控卡片与已存事件流。
export interface AssistantContext {
  selected_product_id?: string
  selected_sku_id?: string
  listing_version_id?: string
  task_id?: string
}

export interface AssistantListCardItem {
  product_id: string
  name: string
  internal_code: string
  archive_status: string
}

export interface AssistantCard {
  card_type: 'product_list' | 'product_detail'
  resource_id: string
  revision: number
  source_tool: 'search_products' | 'get_product_detail'
  trace_id: string
  payload:
    | { items: AssistantListCardItem[]; next_cursor: string | null }
    | {
        product_id: string
        name: string
        internal_code: string
        archive_status: string
        revision: number
      }
}

export interface AssistantToolCall {
  tool_name: string
  permission_verdict: string
  result_summary: string
  error_code: string | null
}

export interface AssistantTurn {
  turn_id: string
  conversation_id: string
  question: string
  context: AssistantContext
  mode: string
  role: string
  sample_id: string
  status: 'queued' | 'running' | 'completed' | 'failed' | 'stopped'
  stop_reason: string
  answer_text: string
  cards: AssistantCard[]
  tool_calls: AssistantToolCall[]
  trace: Record<string, unknown>[]
  tool_call_count: number
  model_call_count: number
  elapsed_ms: number
  cost_state: string
  revision: number
  trace_id: string
  created_at: string
  updated_at: string
}

export interface AssistantTurnAccepted {
  conversation_id: string
  turn_id: string
  trace_id: string
  status: string
  turn_url: string
  events_url: string
}

export type AssistantTurnOutcome =
  | { ok: true; data: AssistantTurnAccepted }
  | { ok: false; status: number; code: string; message: string; options: string[] }

export interface AssistantEvent {
  id: number
  type: 'answer_delta' | 'card_ready' | 'completed' | 'failed'
  revision: number
  trace_id: string
  turn_id: string
  payload: Record<string, unknown>
}

export async function createAssistantTurn(
  body: {
    question: string
    sample_id: string
    mode: 'replay'
    context: AssistantContext
    scope_id?: string | null
  },
  csrfToken: string,
): Promise<AssistantTurnOutcome> {
  try {
    const response = await fetch('/api/v1/assistant/turns', {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        accept: 'application/json',
        'Idempotency-Key': newIdempotencyKey(),
        'X-CSRF-Token': csrfToken,
      },
      credentials: 'same-origin',
      cache: 'no-store',
      body: JSON.stringify(body),
    })
    let payload: Record<string, unknown> | null = null
    try {
      payload = (await response.json()) as Record<string, unknown>
    } catch {
      payload = null
    }
    if (response.ok && payload) {
      return { ok: true, data: payload as unknown as AssistantTurnAccepted }
    }
    return {
      ok: false,
      status: response.status,
      code: typeof payload?.code === 'string' ? payload.code : 'unknown_error',
      message:
        typeof payload?.message === 'string' && payload.message
          ? payload.message
          : '助手查询失败，请重试。',
      options: Array.isArray(payload?.options) ? (payload.options as string[]) : [],
    }
  } catch {
    return {
      ok: false,
      status: 0,
      code: 'network_error',
      message: '无法连接本地服务，请确认服务已启动后重试。',
      options: [],
    }
  }
}

export async function fetchAssistantTurn(
  turnId: string,
  scopeId?: string | null,
): Promise<ApiResult<AssistantTurn>> {
  const query = buildQuery({ scope_id: scopeId ?? null })
  return getJson<AssistantTurn>(
    `/api/v1/assistant/turns/${encodeURIComponent(turnId)}${query}`,
  )
}

export function openAssistantEvents(
  turnId: string,
  scopeId?: string | null,
  lastEventId?: number,
): EventSource | null {
  if (typeof EventSource === 'undefined') {
    return null
  }
  const query = buildQuery({
    scope_id: scopeId ?? null,
    last_event_id: lastEventId && lastEventId > 0 ? lastEventId : null,
  })
  return new EventSource(
    `/api/v1/assistant/turns/${encodeURIComponent(turnId)}/events${query}`,
    { withCredentials: true },
  )
}

// 详情图片与规格参数表的视觉候选（任务 17）：只走内置回放，不联网、不上传图片。
export interface VisionEvidenceRegion {
  x: number
  y: number
  width: number
  height: number
}

export interface VisionCandidateEvidence {
  region: VisionEvidenceRegion | null
  text: string
}

export interface VisionCandidate {
  attribute: string
  value: string | null
  unit: string | null
  sku_id: string | null
  confidence: number
  low_confidence: boolean
  source: string
  confirmed: boolean
  evidence: VisionCandidateEvidence
}

export interface VisionRejectedItem {
  attribute: string
  code: string
  message: string
}

export interface VisionInputSummary {
  image_id: string
  local_snapshot: boolean
  public_url?: string | null
}

export interface VisionCandidatesPayload {
  candidate_id: string
  product_id: string
  image_id: string
  mode: string
  model: string
  display_name?: string
  role: string
  capability?: string
  status: string
  candidates: VisionCandidate[]
  rejected: VisionRejectedItem[]
  input_summary: VisionInputSummary
  needs_more_material: boolean
}

export type VisionCandidatesOutcome =
  | { ok: true; data: VisionCandidatesPayload }
  | { ok: false; status: number; code: string; message: string; options: string[] }

export async function createVisionCandidates(params: {
  productId: string
  imageId: string
  sampleId: string
  templateVersion: string
  outputContractVersion: string
  scopeId?: string | null
  csrfToken: string
}): Promise<VisionCandidatesOutcome> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  const body: Record<string, unknown> = {
    image_id: params.imageId,
    sample_id: params.sampleId,
    template_version: params.templateVersion,
    output_contract_version: params.outputContractVersion,
  }
  try {
    const response = await fetch(
      `/api/v1/products/${encodeURIComponent(params.productId)}/vision-candidates${query}`,
      {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          accept: 'application/json',
          'Idempotency-Key': newIdempotencyKey(),
          'X-CSRF-Token': params.csrfToken,
        },
        credentials: 'same-origin',
        cache: 'no-store',
        body: JSON.stringify(body),
      },
    )
    let payload: Record<string, unknown> | null = null
    try {
      payload = (await response.json()) as Record<string, unknown>
    } catch {
      payload = null
    }
    if (response.ok && payload) {
      return { ok: true, data: payload as unknown as VisionCandidatesPayload }
    }
    return {
      ok: false,
      status: response.status,
      code: typeof payload?.code === 'string' ? payload.code : 'unknown_error',
      message:
        typeof payload?.message === 'string' && payload.message
          ? payload.message
          : '视觉候选生成失败，请重试。',
      options: Array.isArray(payload?.options) ? (payload.options as string[]) : [],
    }
  } catch {
    return {
      ok: false,
      status: 0,
      code: 'network_error',
      message: '无法连接本地服务，请确认服务已启动后重试。',
      options: [],
    }
  }
}

// 中文资料的属性候选与原文定位（任务 16）：只走内置回放，不联网、不调用付费模型。
export interface TextCandidateLocator {
  kind: 'text' | 'cell'
  offset?: number
  length?: number
  sheet?: string
  cell?: string
  header?: string
}

export interface TextCandidateEvidence {
  asset_id: string
  digest: string
  locator: TextCandidateLocator
  quote: string
}

export interface TextCandidate {
  attribute: string
  raw_value: string | null
  value: string | null
  unit: string | null
  caliber: string | null
  scope: 'product' | 'sku' | 'unknown'
  sku_id: string | null
  value_known: boolean
  confidence: number
  low_confidence: boolean
  source: string
  confirmed: boolean
  evidence: TextCandidateEvidence
}

export interface TextMissingAttribute {
  attribute: string
  scope: string
  reason: string
}

export interface TextRejectedItem {
  attribute: string
  code: string
  message: string
}

export interface TextInputSection {
  kind: 'description' | 'spec_table'
  title: string
  asset_id: string
  digest: string
  char_count: number
  sheet?: string
  headers?: string[]
  row_count?: number
}

export interface TextInputBudget {
  max_chars: number
  used_chars: number
  max_table_rows: number
  table_rows: number
  within_budget: boolean
}

export interface TextInputSummary {
  grouped_by: string
  asset_ids: string[]
  sections: TextInputSection[]
  budget: TextInputBudget
  active_sku_ids: string[]
  input_digest: string
  truncated: boolean
}

export interface TextCandidatesPayload {
  candidate_id: string
  product_id: string
  asset_ids: string[]
  mode: string
  model: string
  display_name?: string
  role: string
  capability?: string
  status: string
  candidates: TextCandidate[]
  missing_attributes: TextMissingAttribute[]
  rejected: TextRejectedItem[]
  input_summary: TextInputSummary
  needs_more_material: boolean
}

export type TextCandidatesOutcome =
  | { ok: true; data: TextCandidatesPayload }
  | {
      ok: false
      status: number
      code: string
      message: string
      options: string[]
      pendingSkuIds: string[]
    }

export async function createTextCandidates(params: {
  productId: string
  assetIds: string[]
  sampleId: string
  templateVersion: string
  outputContractVersion: string
  scopeId?: string | null
  csrfToken: string
}): Promise<TextCandidatesOutcome> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  const body: Record<string, unknown> = {
    asset_ids: params.assetIds,
    sample_id: params.sampleId,
    template_version: params.templateVersion,
    output_contract_version: params.outputContractVersion,
  }
  try {
    const response = await fetch(
      `/api/v1/products/${encodeURIComponent(params.productId)}/text-candidates${query}`,
      {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          accept: 'application/json',
          'Idempotency-Key': newIdempotencyKey(),
          'X-CSRF-Token': params.csrfToken,
        },
        credentials: 'same-origin',
        cache: 'no-store',
        body: JSON.stringify(body),
      },
    )
    let payload: Record<string, unknown> | null = null
    try {
      payload = (await response.json()) as Record<string, unknown>
    } catch {
      payload = null
    }
    if (response.ok && payload) {
      return { ok: true, data: payload as unknown as TextCandidatesPayload }
    }
    return {
      ok: false,
      status: response.status,
      code: typeof payload?.code === 'string' ? payload.code : 'unknown_error',
      message:
        typeof payload?.message === 'string' && payload.message
          ? payload.message
          : '文本候选生成失败，请重试。',
      options: Array.isArray(payload?.options) ? (payload.options as string[]) : [],
      pendingSkuIds: Array.isArray(payload?.pending_sku_ids)
        ? (payload.pending_sku_ids as string[])
        : [],
    }
  } catch {
    return {
      ok: false,
      status: 0,
      code: 'network_error',
      message: '无法连接本地服务，请确认服务已启动后重试。',
      options: [],
      pendingSkuIds: [],
    }
  }
}

// 统一属性单位、口径与规格范围（任务 18）：只走内置回放，不联网、不调用付费模型、不落库。
export interface NormalizeConversion {
  from_value: string
  from_unit: string
  to_unit: string
  factor: string
  result: string
  precision: string
  rounded: boolean
}

export interface NormalizeEvidence {
  source_kind: 'description_text' | 'spec_table' | 'image'
  asset_id: string | null
  image_id: string | null
  digest: string | null
  locator: TextCandidateLocator | null
  region: { x: number; y: number; width: number; height: number } | null
  quote: string
  verified: boolean
}

export interface NormalizeSource {
  source_kind: 'description_text' | 'spec_table' | 'image'
  declared_attribute: string
  attribute: string
  meaning_basis?: string
  raw_value: string | null
  raw_unit: string | null
  value: string | null
  unit: string | null
  declared_caliber: string | null
  caliber?: string
  conversion: NormalizeConversion | null
  normalized_value?: string
  normalized_unit?: string | null
  scope: 'product' | 'sku' | 'unknown'
  sku_id: string | null
  size: string | null
  color: string | null
  confidence: number
  low_confidence: boolean
  source: string
  confirmed: boolean
  evidence: NormalizeEvidence
  evidence_key: string
  code?: string
  message?: string
}

export interface NormalizeGroup {
  group_id: string
  attribute: string
  label: string
  caliber: string
  caliber_label: string
  normalized_value: string
  normalized_unit: string | null
  scope: 'product' | 'sku_subset' | 'sku' | 'unknown'
  scope_label: string
  declared_scopes: string[]
  applicable_sku_ids: string[]
  source_count: number
  evidence_count: number
  sources: NormalizeSource[]
  confirmed: boolean
}

export interface NormalizeConflict {
  attribute: string
  caliber: string
  code: string
  overlapping_sku_ids: string[]
  values: {
    group_id: string
    normalized_value: string
    normalized_unit: string | null
    scope: string
  }[]
  message: string
}

export interface NormalizeTemplateAttribute {
  attribute: string
  label: string
  kind: string
  canonical_unit: string | null
  allowed_units: string[]
  enum_values: string[]
  has_caliber: boolean
}

export interface NormalizeTemplate {
  version: string
  attributes: NormalizeTemplateAttribute[]
  calibers: { caliber: string; label: string }[]
  conversion_precision: string
}

export interface NormalizeRejectedItem {
  attribute: string
  code: string
  message: string
}

export interface NormalizeCandidatesPayload {
  normalize_id: string
  product_id: string
  asset_ids: string[]
  image_id: string | null
  mode: string
  model: string | null
  display_name?: string | null
  role: string
  capability?: string
  status: string
  template: NormalizeTemplate
  groups: NormalizeGroup[]
  unconvertible: NormalizeSource[]
  conflicts: NormalizeConflict[]
  rejected: NormalizeRejectedItem[]
  evidence_total: number
  observation_count: number
  input_summary: TextInputSummary & { image_id: string | null }
  scope_expansion: string
  needs_more_material: boolean
}

export type NormalizeCandidatesOutcome =
  | { ok: true; data: NormalizeCandidatesPayload }
  | {
      ok: false
      status: number
      code: string
      message: string
      options: string[]
      pendingSkuIds: string[]
    }

export async function createNormalizeCandidates(params: {
  productId: string
  assetIds: string[]
  imageId?: string | null
  sampleId: string
  templateVersion: string
  outputContractVersion: string
  scopeId?: string | null
  csrfToken: string
}): Promise<NormalizeCandidatesOutcome> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  const body: Record<string, unknown> = {
    asset_ids: params.assetIds,
    image_id: params.imageId ?? null,
    sample_id: params.sampleId,
    template_version: params.templateVersion,
    output_contract_version: params.outputContractVersion,
  }
  try {
    const response = await fetch(
      `/api/v1/products/${encodeURIComponent(params.productId)}/normalize-candidates${query}`,
      {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          accept: 'application/json',
          'Idempotency-Key': newIdempotencyKey(),
          'X-CSRF-Token': params.csrfToken,
        },
        credentials: 'same-origin',
        cache: 'no-store',
        body: JSON.stringify(body),
      },
    )
    let payload: Record<string, unknown> | null = null
    try {
      payload = (await response.json()) as Record<string, unknown>
    } catch {
      payload = null
    }
    if (response.ok && payload) {
      return { ok: true, data: payload as unknown as NormalizeCandidatesPayload }
    }
    return {
      ok: false,
      status: response.status,
      code: typeof payload?.code === 'string' ? payload.code : 'unknown_error',
      message:
        typeof payload?.message === 'string' && payload.message
          ? payload.message
          : '属性规范化失败，请重试。',
      options: Array.isArray(payload?.options) ? (payload.options as string[]) : [],
      pendingSkuIds: Array.isArray(payload?.pending_sku_ids)
        ? (payload.pending_sku_ids as string[])
        : [],
    }
  } catch {
    return {
      ok: false,
      status: 0,
      code: 'network_error',
      message: '无法连接本地服务，请确认服务已启动后重试。',
      options: [],
      pendingSkuIds: [],
    }
  }
}

// 识别语义冲突并列出待核实问题（任务 19）：只走内置回放，不联网、不调用付费模型、不落库。
export interface ConflictEvidence {
  source_kind: string | null
  asset_id: string | null
  image_id: string | null
  locator: TextCandidateLocator | null
  region: { x: number; y: number; width: number; height: number } | null
  quote: string | null
  verified: boolean | null
}

export interface ConflictCandidate {
  candidate_id: string
  kind: 'normalized_group' | 'claim'
  attribute: string
  label: string
  caliber: string
  caliber_label: string
  value: string
  unit: string | null
  scope: string
  scope_label: string
  applicable_sku_ids: string[]
  group_id: string | null
  evidence_count: number
  confidence?: number
  evidence: ConflictEvidence[]
  source: string
  confirmed: boolean
}

export interface ConflictKnowledgeRef {
  source: string
  version: string
  statement: string
}

export interface ConflictComparison {
  comparison_id: string
  judgment_id: string
  relation: string
  relation_label: string
  attribute: string
  caliber: string | null
  candidate_ids: string[]
  rationale: string
  knowledge_refs: ConflictKnowledgeRef[]
  evidence: ConflictEvidence[]
  confirmed: boolean
}

export interface ConflictLocate {
  candidate_ids: string[]
  group_ids: string[]
  asset_ids: string[]
  image_ids: string[]
  cells: { asset_id: string | null; sheet: string; cell: string; header: string | null }[]
  text_offsets: { asset_id: string | null; offset: number; length: number }[]
  regions: { image_id: string | null; x: number; y: number; width: number; height: number }[]
  sku_ids: string[]
}

export interface ConflictIssue {
  issue_id: string
  issue_key: string
  position: number
  rule: string
  rule_version: string
  rule_source: string
  rule_source_kind: string
  rule_declared_level: string
  level: 'blocking' | 'warning' | 'advisory'
  level_label: string
  blocking: boolean
  category: string
  category_label: string
  code: string
  attribute: string | null
  attribute_label: string | null
  caliber: string | null
  caliber_label: string | null
  related_sku_ids: string[]
  candidate_ids: string[]
  evidence: ConflictEvidence[]
  knowledge_refs: ConflictKnowledgeRef[]
  reason: string
  remediation: string
  recheck: string
  status: string
  confirmed: boolean
  locate: ConflictLocate
}

export interface ConflictRule {
  rule: string
  source: string
  source_kind: string
  version: string
  declared_level: string
  declared_level_label: string
  summary: string
}

export interface ConflictCoverage {
  field_code: string
  attribute: string
  caliber: string
  required: boolean
  applicable_level: string
  applicable_sku_ids: string[]
  missing_sku_ids: string[]
  covered: boolean
  product_declared: boolean
}

export interface ConflictRejectedItem {
  code: string
  message: string
  attribute?: string
  judgment_id?: string
  candidate_ids?: string[]
}

export interface ConflictAnalysisPayload {
  analysis_id: string
  product_id: string
  asset_ids: string[]
  image_id: string | null
  mode: string
  model: string | null
  display_name?: string | null
  role: string
  capability?: string
  status: string
  template: {
    version: string
    output_contract_version: string
    rules: ConflictRule[]
    relations: { relation: string; label: string }[]
    categories: { category: string; label: string }[]
    levels: { level: string; label: string }[]
    required_fields: { field_code: string; required: boolean; applicable_level: string }[]
  }
  candidates: ConflictCandidate[]
  comparisons: ConflictComparison[]
  issues: ConflictIssue[]
  rejected: ConflictRejectedItem[]
  normalize: {
    normalize_id: string
    group_count: number
    evidence_total: number
    observation_count: number
    conflicts: NormalizeConflict[]
    unconvertible_count: number
    rejected_count: number
    rejected: NormalizeRejectedItem[]
  }
  coverage: ConflictCoverage[]
  blocking_count: number
  warning_count: number
  advisory_count: number
  issue_count: number
  needs_more_material: boolean
  scope_expansion: string
  guarantees: {
    auto_confirm: boolean
    majority_vote: boolean
    silent_evidence_drop: boolean
    scope_expansion: string
  }
  input_summary: TextInputSummary & { image_id: string | null }
}

export type ConflictAnalysisOutcome =
  | { ok: true; data: ConflictAnalysisPayload }
  | {
      ok: false
      status: number
      code: string
      message: string
      options: string[]
      pendingSkuIds: string[]
    }

export async function createConflictAnalysis(params: {
  productId: string
  assetIds: string[]
  imageId?: string | null
  sampleId: string
  templateVersion: string
  outputContractVersion: string
  scopeId?: string | null
  csrfToken: string
}): Promise<ConflictAnalysisOutcome> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  const body: Record<string, unknown> = {
    asset_ids: params.assetIds,
    image_id: params.imageId ?? null,
    sample_id: params.sampleId,
    template_version: params.templateVersion,
    output_contract_version: params.outputContractVersion,
  }
  try {
    const response = await fetch(
      `/api/v1/products/${encodeURIComponent(params.productId)}/conflict-analysis${query}`,
      {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          accept: 'application/json',
          'Idempotency-Key': newIdempotencyKey(),
          'X-CSRF-Token': params.csrfToken,
        },
        credentials: 'same-origin',
        cache: 'no-store',
        body: JSON.stringify(body),
      },
    )
    let payload: Record<string, unknown> | null = null
    try {
      payload = (await response.json()) as Record<string, unknown>
    } catch {
      payload = null
    }
    if (response.ok && payload) {
      return { ok: true, data: payload as unknown as ConflictAnalysisPayload }
    }
    return {
      ok: false,
      status: response.status,
      code: typeof payload?.code === 'string' ? payload.code : 'unknown_error',
      message:
        typeof payload?.message === 'string' && payload.message
          ? payload.message
          : '冲突分析失败，请重试。',
      options: Array.isArray(payload?.options) ? (payload.options as string[]) : [],
      pendingSkuIds: Array.isArray(payload?.pending_sku_ids)
        ? (payload.pending_sku_ids as string[])
        : [],
    }
  } catch {
    return {
      ok: false,
      status: 0,
      code: 'network_error',
      message: '无法连接本地服务，请确认服务已启动后重试。',
      options: [],
      pendingSkuIds: [],
    }
  }
}

// 知识文档、版本与结构化片段（任务 34）：三类来源如实标注，片段按文档与版本隔离。
export type KnowledgeSourceType = 'platform_snapshot' | 'enterprise_spec' | 'domain_terms'

export interface KnowledgeVersion {
  version_id: string
  document_id: string
  version_number: number
  version_label: string
  status: string
  content_digest: string
  failure_reason: string | null
  created_at: string
  updated_at: string
}

export interface KnowledgeDocument {
  document_id: string
  version_id: string | null
  status: string
  title: string
  source_type: KnowledgeSourceType
  version_label: string | null
  content_digest: string | null
  language: string
  platform: string | null
  market: string | null
  category: string | null
  access_scope: string
  scope_id: string
  effective_from: string | null
  source_url: string | null
  failure_reason: string | null
  active_version_id: string | null
  created_at: string
  updated_at: string
  versions: KnowledgeVersion[]
}

export interface KnowledgeDocumentListPayload {
  items: KnowledgeDocument[]
  next_cursor: string | null
}

export interface KnowledgeChunk {
  chunk_id: string
  document_id: string
  version_id: string
  chunk_index: number
  parent_section: string
  content: string
  context: { before: string; after: string }
  language: string
  source_type: string
  source_url: string | null
  rule_number: string | null
  term: string | null
}

export interface KnowledgeChunkListPayload {
  items: KnowledgeChunk[]
  next_cursor: string | null
}

export interface KnowledgeActivation {
  document_id: string
  active_version_id: string
  previous_active_version_id: string | null
  status: string
}

export async function createKnowledgeDocument(params: {
  assetId: string
  title: string
  sourceType: KnowledgeSourceType
  versionLabel: string
  language: string
  accessScope: string
  platform?: string | null
  market?: string | null
  category?: string | null
  effectiveFrom?: string | null
  sourceUrl?: string | null
  documentId?: string | null
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<KnowledgeDocument>> {
  const body: Record<string, unknown> = {
    asset_id: params.assetId,
    title: params.title,
    source_type: params.sourceType,
    version_label: params.versionLabel,
    language: params.language,
    platform: params.platform ?? null,
    market: params.market ?? null,
    category: params.category ?? null,
    access_scope: params.accessScope,
    // 未知生效日期保持为 null，不猜测也不填入当前日期。
    effective_from: params.effectiveFrom ?? null,
    source_url: params.sourceUrl ?? null,
  }
  if (params.documentId) {
    body.document_id = params.documentId
  }
  if (params.scopeId) {
    body.scope_id = params.scopeId
  }
  return postJson<KnowledgeDocument>('/api/v1/documents', body, params.csrfToken)
}

export async function fetchKnowledgeDocuments(params: {
  scopeId?: string | null
  sourceType?: string | null
  status?: string | null
  cursor?: string | null
  limit?: number
}): Promise<ApiResult<KnowledgeDocumentListPayload>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    source_type: params.sourceType ?? null,
    status: params.status ?? null,
    cursor: params.cursor ?? null,
    limit: params.limit ?? null,
  })
  return getJson<KnowledgeDocumentListPayload>(`/api/v1/documents${query}`)
}

export async function fetchKnowledgeDocument(
  documentId: string,
  scopeId?: string | null,
): Promise<ApiResult<KnowledgeDocument>> {
  const query = buildQuery({ scope_id: scopeId ?? null })
  return getJson<KnowledgeDocument>(
    `/api/v1/documents/${encodeURIComponent(documentId)}${query}`,
  )
}

export async function fetchKnowledgeChunks(params: {
  documentId: string
  versionId?: string | null
  scopeId?: string | null
  cursor?: string | null
  limit?: number
}): Promise<ApiResult<KnowledgeChunkListPayload>> {
  const query = buildQuery({
    version_id: params.versionId ?? null,
    scope_id: params.scopeId ?? null,
    cursor: params.cursor ?? null,
    limit: params.limit ?? null,
  })
  return getJson<KnowledgeChunkListPayload>(
    `/api/v1/documents/${encodeURIComponent(params.documentId)}/chunks${query}`,
  )
}

export async function activateKnowledgeVersion(params: {
  documentId: string
  versionId: string
  expectedActiveVersionId: string | null
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<KnowledgeActivation>> {
  const body: Record<string, unknown> = {
    version_id: params.versionId,
    expected_active_version_id: params.expectedActiveVersionId,
  }
  if (params.scopeId) {
    body.scope_id = params.scopeId
  }
  return postJson<KnowledgeActivation>(
    `/api/v1/documents/${encodeURIComponent(params.documentId)}/activate`,
    body,
    params.csrfToken,
  )
}

// 知识关键词检索（任务 35）：检索前过滤范围、授权范围、有效版本、平台、市场与类目；
// 历史复盘必须显式给出旧快照版本；至多返回十条候选，每条含排名、命中原因与父章节。
export interface RetrievalMatchReason {
  code: string
  detail: string
}

export interface RetrievalCandidate {
  rank: number
  score: number
  chunk_id: string
  document_id: string
  document_title: string | null
  version_id: string
  version_label: string | null
  chunk_index: number
  parent_section: string
  rule_number: string | null
  term: string | null
  content: string
  language: string
  source_type: string
  source_url: string | null
  match_reasons: RetrievalMatchReason[]
}

export interface RetrievalExpandedTerm {
  term: string
  kind: string
  language: string
  source: string
}

export interface RetrievalNotice {
  code: string
  document_id?: string
  message: string
}

export interface RetrievalFilters {
  scope_id: string
  access_scope: string
  platform: string | null
  market: string | null
  category: string | null
  snapshot: string
  snapshot_version_id: string | null
}

export interface KeywordRetrievalPayload {
  question: string
  expanded_terms: string[]
  expanded_term_details: RetrievalExpandedTerm[]
  filters: RetrievalFilters
  candidate_limit: number
  total_matched: number
  candidates: RetrievalCandidate[]
  notices: RetrievalNotice[]
}

export async function searchKnowledgeByKeyword(params: {
  question: string
  scopeId?: string | null
  accessScope?: string | null
  platform?: string | null
  market?: string | null
  category?: string | null
  snapshotVersionId?: string | null
}): Promise<ApiResult<KeywordRetrievalPayload>> {
  const query = buildQuery({
    q: params.question,
    scope_id: params.scopeId ?? null,
    access_scope: params.accessScope ?? null,
    platform: params.platform ?? null,
    market: params.market ?? null,
    category: params.category ?? null,
    snapshot_version_id: params.snapshotVersionId ?? null,
  })
  return getJson<KeywordRetrievalPayload>(`/api/v1/retrieval/keyword${query}`)
}

// 双语向量检索与 RRF 融合（任务 36）：两路各取至多十条，按片段身份去重后融合，
// 保留融合前八条，最终选三至五条；重排默认关闭；没有查询向量时明确退化为关键词。
export interface VectorPathCandidate {
  rank: number
  distance: number
  chunk_id: string
  document_id: string
  document_title: string | null
  version_id: string
  version_label: string | null
  chunk_index: number
  parent_section: string | null
  rule_number: string | null
  term: string | null
  content: string
  language: string
  source_type: string
  source_url: string | null
}

export interface VectorPathPayload {
  source: string
  available: boolean
  query_vector_present: boolean
  role: string
  model_id: string
  dimension: number
  distance_metric: string
  candidate_limit: number
  candidates: VectorPathCandidate[]
  rejected: { chunk_id: string; code: string; message: string }[]
  skipped_chunks: number
  degradation: { code: string; message: string } | null
}

export interface FusionContribution {
  path: string
  rank: number
  contribution: number
}

export interface FusedItem {
  fused_rank: number
  fused_score: number
  keyword_rank: number | null
  vector_rank: number | null
  contributions: FusionContribution[]
  chunk_id: string
  document_id: string
  document_title: string | null
  version_id: string
  version_label: string | null
  chunk_index: number
  parent_section: string
  parent_section_supplemented: boolean
  rule_number: string | null
  term: string | null
  content: string
  language: string
  source_type: string
  source_url: string | null
  match_reasons?: RetrievalMatchReason[]
}

export interface HybridRetrievalPayload {
  question: string
  expanded_terms: string[]
  expanded_term_details: RetrievalExpandedTerm[]
  filters: RetrievalFilters & {
    vector_source: string
    model_id: string
    preprocessing_version: string
  }
  mode: string
  hybrid_succeeded: boolean
  degradation: { code: string; message: string } | null
  keyword: {
    candidate_limit: number
    total_matched: number
    candidates: RetrievalCandidate[]
  }
  vector: VectorPathPayload
  fusion: {
    smoothing_k: number
    rank_origin: number
    identity: string
    identity_fallback: string
    fused_limit: number
    tie_break: string[]
    items: FusedItem[]
  }
  final: {
    min_count: number
    max_count: number
    available_count: number
    selected_count: number
    insufficient_evidence: boolean
    selection_reason: string
    rerank: { enabled: boolean; reason: string }
    items: FusedItem[]
  }
  notices: RetrievalNotice[]
}

export async function searchKnowledgeHybrid(params: {
  question: string
  scopeId?: string | null
  accessScope?: string | null
  platform?: string | null
  market?: string | null
  category?: string | null
  snapshotVersionId?: string | null
  vectorSource?: string | null
  modelId?: string | null
  preprocessingVersion?: string | null
}): Promise<ApiResult<HybridRetrievalPayload>> {
  const query = buildQuery({
    q: params.question,
    scope_id: params.scopeId ?? null,
    access_scope: params.accessScope ?? null,
    platform: params.platform ?? null,
    market: params.market ?? null,
    category: params.category ?? null,
    snapshot_version_id: params.snapshotVersionId ?? null,
    vector_source: params.vectorSource ?? null,
    model_id: params.modelId ?? null,
    preprocessing_version: params.preprocessingVersion ?? null,
  })
  return getJson<HybridRetrievalPayload>(`/api/v1/retrieval/hybrid${query}`)
}

export interface EmbeddingIndex {
  index_id: string
  scope_id: string
  document_id: string
  version_id: string
  model_id: string
  preprocessing_version: string
  content_digest: string
  dimension: number
  status: string
  failure_reason: string | null
  chunk_count: number
  created_at: string
  updated_at: string
}

export async function buildKnowledgeEmbeddingIndex(params: {
  documentId: string
  versionId: string
  modelId?: string | null
  preprocessingVersion?: string | null
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<EmbeddingIndex>> {
  const body: Record<string, unknown> = {
    version_id: params.versionId,
    model_id: params.modelId ?? null,
    preprocessing_version: params.preprocessingVersion ?? null,
  }
  if (params.scopeId) {
    body.scope_id = params.scopeId
  }
  return postJson<EmbeddingIndex>(
    `/api/v1/documents/${encodeURIComponent(params.documentId)}/embedding-indexes`,
    body,
    params.csrfToken,
  )
}

export async function verifyKnowledgeEmbeddingIndex(params: {
  documentId: string
  indexId: string
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<EmbeddingIndex>> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  return postJson<EmbeddingIndex>(
    `/api/v1/documents/${encodeURIComponent(params.documentId)}/embedding-indexes/${encodeURIComponent(params.indexId)}/verify${query}`,
    {},
    params.csrfToken,
  )
}

export async function activateKnowledgeEmbeddingIndex(params: {
  documentId: string
  indexId: string
  expectedActiveIndexId: string | null
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<EmbeddingIndex>> {
  const body: Record<string, unknown> = {
    expected_active_index_id: params.expectedActiveIndexId,
  }
  if (params.scopeId) {
    body.scope_id = params.scopeId
  }
  return postJson<EmbeddingIndex>(
    `/api/v1/documents/${encodeURIComponent(params.documentId)}/embedding-indexes/${encodeURIComponent(params.indexId)}/activate`,
    body,
    params.csrfToken,
  )
}

// --- 五步商品导入：预检清单与确认导入（任务 12） -----------------------

export type ImportGroupStatus = 'new' | 'suspected_duplicate' | 'changed'

export interface ImportStagingItem {
  rule: string
  reason: string
  row: number
  sheet: string
  message: string
}

export interface ImportSpecEntry {
  sheet: string
  row: number
  spec_code: string | null
  options: { name: string; value: string }[]
  price: string | null
  retail_price_usd: string | null
  stock: number | null
}

export interface ImportGroupAsset {
  asset_id: string
  role: string
  mime_type: string
  original_filename: string
}

export interface ImportGroup {
  supplier_product_no: string
  product_name: string
  status: ImportGroupStatus
  identity_verified: boolean
  staging: ImportStagingItem[]
  specs: ImportSpecEntry[]
  spec_count: number
  changed_fields: string[]
  new_spec_count: number
  missing_combinations: { color: string; size: string }[]
  assets: ImportGroupAsset[]
  image_count: number
  note_count: number
  existing_product_id: string | null
}

export interface ImportPlan {
  mode: string
  rule: string
  counts: {
    groups: number
    new: number
    suspected_duplicate: number
    changed: number
    staged: number
    missing_product_no: number
    unmatched_assets: number
    specs: number
  }
  groups: ImportGroup[]
  missing_product_no: { sheet: string; row: number }[]
  unmatched_assets: ImportGroupAsset[]
  note: string
}

export interface ImportPreview {
  preview_id: string
  revision: number
  supplier_id: string
  asset_id: string
  asset_ids: string[]
  mode: string
  header_fingerprint: string
  context_digest: string
  plan: ImportPlan | null
}

export interface ImportConfirmItem {
  supplier_product_no: string
  product_id: string
  task_id: string
  sku_count: number
  asset_ids: string[]
}

export interface ImportConfirmFailure {
  supplier_product_no: string
  reason: string
  message: string
  residual: string[]
}

export interface ImportConfirmResult {
  batch_id: string
  preview_id: string
  revision: number
  scope_id: string
  supplier_id: string
  mode: string
  task_ids: string[]
  items: ImportConfirmItem[]
  duplicates: { supplier_product_no: string; product_id: string | null; reason: string }[]
  failed: ImportConfirmFailure[]
  counts: { confirmed: number; duplicate: number; failed: number }
  note: string
}

export async function previewImport(params: {
  supplierId: string
  assetIds: string[]
  mapping?: Record<string, string | null>
  mode?: 'incremental' | 'full'
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<ImportPreview>> {
  const body: Record<string, unknown> = {
    supplier_id: params.supplierId,
    asset_ids: params.assetIds,
    mode: params.mode ?? 'incremental',
  }
  if (params.mapping) {
    body.mapping = params.mapping
  }
  if (params.scopeId) {
    body.scope_id = params.scopeId
  }
  return postJson<ImportPreview>('/api/v1/imports/preview', body, params.csrfToken)
}

export async function confirmImport(params: {
  previewId: string
  expectedRevision: number
  productNos: string[]
  mapping?: Record<string, string | null>
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<ImportConfirmResult>> {
  const body: Record<string, unknown> = {
    preview_id: params.previewId,
    expected_revision: params.expectedRevision,
    product_nos: params.productNos,
  }
  if (params.mapping) {
    body.mapping = params.mapping
  }
  if (params.scopeId) {
    body.scope_id = params.scopeId
  }
  return postJson<ImportConfirmResult>(
    `/api/v1/imports/${encodeURIComponent(params.previewId)}/confirm`,
    body,
    params.csrfToken,
  )
}

// --- 演示样例入口（任务 12） -------------------------------------------

export interface DemoSampleFile {
  file_name: string
  mime_type: string
  role: string
  size_bytes: number
}

export interface DemoScenario {
  scenario: string
  title: string
  supplier_product_no: string
  sku_count: number
  expected_sku_options: { color: string; size: string }[]
  notes: string
  files: DemoSampleFile[]
}

export interface DemoSampleListing {
  demo_id: string
  scope_id: string
  scenarios: DemoScenario[]
}

export interface DemoSampleLoaded {
  demo_id: string
  scope_id: string
  supplier_id: string
  scenario: string
  summary: DemoScenario
  assets: (DemoSampleFile & { asset_id: string; created: boolean })[]
  note: string
}

export async function fetchDemoSamples(
  demoId: string,
): Promise<ApiResult<DemoSampleListing>> {
  return getJson<DemoSampleListing>(
    `/api/v1/demos/${encodeURIComponent(demoId)}/samples`,
  )
}

export async function loadDemoSample(params: {
  demoId: string
  scenario: string
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<DemoSampleLoaded>> {
  const body: Record<string, unknown> = { scenario: params.scenario }
  if (params.scopeId) {
    body.scope_id = params.scopeId
  }
  return postJson<DemoSampleLoaded>(
    `/api/v1/demos/${encodeURIComponent(params.demoId)}/samples`,
    body,
    params.csrfToken,
  )
}

// --- 再次导入的重复识别与增量更新（任务 13） ---------------------------

export interface AttributeObservationInput {
  supplier_product_no: string
  spec_code?: string | null
  options?: { name: string; value: string }[]
  attribute_code: string
  value: string
  unit?: string | null
  asset_id?: string | null
  locator?: string | null
}

export interface ReimportSpec {
  sheet: string
  row: number
  spec_code: string | null
  options: { name: string; value: string }[]
  options_key: string
  price: string | null
  stock: number | null
  supplier_sku_id: string | null
  action: 'same' | 'supply_change' | 'unmatched_new' | 'identity_conflict'
  changes: { field: string; old: string | number | null; new: string | number | null }[]
  old: { price: string | null; stock: number | null } | null
  new: { price: string | null; stock: number | null }
  reason: string | null
}

export interface ReimportMissingSpec {
  supplier_sku_id: string
  external_code: string | null
  options: { name: string; value: string }[]
  options_key: string
  price: string | null
  stock: number | null
  reason: string
  action: string
  message: string
}

export interface ReimportAttributeConflict {
  rule: string
  reason: string
  supplier_product_no: string
  supplier_sku_id: string | null
  attribute_code: string
  incoming: { value: string; unit: string; asset_id?: string | null; locator?: string }
  existing: {
    observation_id: string | null
    value: string | null
    unit: string | null
    asset_id: string | null
    locator: string | null
  } | null
  status: string
  requires_review: boolean
  action: string
  affected_attributes: string[]
  message: string
}

export interface ReimportStyle {
  supplier_product_no: string
  product_name: string
  product_id: string | null
  supplier_product_id: string | null
  classification: 'full' | 'incremental' | 'new'
  identity_verified: boolean
  staging: { rule: string; reason: string; row: number; sheet: string; message: string }[]
  specs: ReimportSpec[]
  spec_count: number
  supply_change_count: number
  new_spec_count: number
  missing_existing_specs: ReimportMissingSpec[]
  planned_observations: Record<string, unknown>[]
  attribute_conflicts: ReimportAttributeConflict[]
  coverage: { existing_specs: number; matched: number; missing: number; new: number }
  regeneration: { triggered: boolean; reason: string }
}

export interface ReimportDiffPlan {
  mode: string
  rule: string
  classification: string
  counts: {
    styles: number
    full: number
    incremental: number
    new: number
    specs: number
    supply_changes: number
    unmatched_new: number
    missing_old_sku: number
    staged: number
    attribute_conflicts: number
    missing_product_no: number
    unmatched_assets: number
  }
  styles: ReimportStyle[]
  missing_product_no: { sheet: string; row: number }[]
  unmatched_assets: { original_filename: string; role: string }[]
  note: string
}

export interface ReimportDiffResult {
  preview_id: string
  revision: number
  scope_id: string
  supplier_id: string
  mode: string
  materials_digest: string
  diff: ReimportDiffPlan
  note: string
}

export interface ReimportAppliedRevision {
  supplier_product_no: string
  supplier_sku_id: string
  offer_revision_id: string
  revision: number
  changes: { field: string; old: string | number | null; new: string | number | null }[]
}

export interface ReimportAppliedObservation {
  observation_id: string
  supplier_product_no: string
  supplier_sku_id: string | null
  attribute_code: string
  value: string
  unit: string
  status: string
  conflicts_with: string | null
}

export interface ReimportResult {
  batch_id: string | null
  preview_id: string
  revision: number
  scope_id: string
  supplier_id: string
  mode: string
  materials_digest: string
  update_scope: string
  classification: string
  file_duplicate: boolean
  duplicate_of_batch_id: string | null
  applied: {
    offer_revisions: ReimportAppliedRevision[]
    observations: ReimportAppliedObservation[]
  }
  pending_review: ReimportAttributeConflict[]
  hints: {
    kind: string
    supplier_product_no: string
    supplier_sku_id: string
    external_code: string | null
    options: { name: string; value: string }[]
    message: string
  }[]
  unmatched: {
    supplier_product_no: string
    row: number
    sheet: string
    spec_code: string | null
    options: { name: string; value: string }[]
    reason: string
    message: string
  }[]
  failed: {
    supplier_product_no: string
    supplier_sku_id: string
    reason: string
    message: string
  }[]
  task_ids: string[]
  regeneration: { triggered: boolean; reason: string }
  counts: {
    offer_revisions: number
    observations: number
    pending_review: number
    hints: number
    unmatched: number
    failed: number
    tasks: number
  }
  note: string
}

export type ReimportUpdateScope = 'none' | 'supply' | 'attributes' | 'all'

export async function diffImport(params: {
  previewId: string
  expectedRevision: number
  productNos: string[]
  mapping?: Record<string, string | null>
  attributeObservations?: AttributeObservationInput[]
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<ReimportDiffResult>> {
  const body: Record<string, unknown> = {
    expected_revision: params.expectedRevision,
    product_nos: params.productNos,
  }
  if (params.mapping) {
    body.mapping = params.mapping
  }
  if (params.attributeObservations) {
    body.attribute_observations = params.attributeObservations
  }
  if (params.scopeId) {
    body.scope_id = params.scopeId
  }
  return postJson<ReimportDiffResult>(
    `/api/v1/imports/${encodeURIComponent(params.previewId)}/diff`,
    body,
    params.csrfToken,
  )
}

export async function reimport(params: {
  previewId: string
  expectedRevision: number
  productNos: string[]
  updateScope: ReimportUpdateScope
  mapping?: Record<string, string | null>
  attributeObservations?: AttributeObservationInput[]
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<ReimportResult>> {
  const body: Record<string, unknown> = {
    expected_revision: params.expectedRevision,
    product_nos: params.productNos,
    update_scope: params.updateScope,
  }
  if (params.mapping) {
    body.mapping = params.mapping
  }
  if (params.attributeObservations) {
    body.attribute_observations = params.attributeObservations
  }
  if (params.scopeId) {
    body.scope_id = params.scopeId
  }
  return postJson<ReimportResult>(
    `/api/v1/imports/${encodeURIComponent(params.previewId)}/reimport`,
    body,
    params.csrfToken,
  )
}

// --- 按款执行可恢复的商品理解工作流（任务 21） -------------------------

export interface UnderstandingNodeFailure {
  attempt: number
  status: string
  category: string | null
  code: string | null
  detail: string | null
  checkpoint_id: string
}

export interface UnderstandingNodeView {
  node: string
  label: string
  status: string
  committed: boolean
  attempt_count: number
  committed_attempt: number | null
  input_version: string | null
  trace_id: string | null
  failure: UnderstandingNodeFailure | null
}

export interface UnderstandingAttempt {
  checkpoint_id: string
  node: string
  attempt: number
  mode: string
  input_version: string
  trace_id: string
  status: string
  budget_kind: string | null
  budget_owner: string | null
  failure_category: string | null
  failure_code: string | null
  detail: string | null
  request_id: string | null
  started_at: string | null
  finished_at: string | null
}

export interface UnderstandingEffect {
  effect_id: string
  thread_id: string
  effect_key: string
  node: string
  kind: string
  status: string
  request_id: string | null
  may_have_been_billed: boolean
  detail: string | null
  created_at: string | null
}

export interface UnderstandingRetryBudget {
  shared_across: string[]
  technical: { limit: number; used: number; remaining: number }
  schema: { limit: number; used: number; remaining: number }
  consumed_by: { sdk: number; worker: number }
  evidence_gap_consumes_budget: boolean
  note: string
}

export interface UnderstandingBilling {
  known_calls: number
  unknown_calls: number
  may_have_been_billed: number
  claims_single_billing: boolean
  note: string
}

export interface UnderstandingGuarantees {
  auto_confirm: boolean
  facts_confirmed: boolean
  listing_approved: boolean
  approved_for_export: boolean
  scope_expansion: string
  retry_budget_shared: boolean
  restarts_only_unfinished_work: boolean
  claims_single_billing: boolean
}

export interface UnderstandingFailurePoint {
  node: string
  label: string
  attempt: number
  status: string
  category: string | null
  code: string | null
  detail: string | null
  checkpoint_id: string
}

export interface UnderstandingWorkflowPayload {
  workflow_version: string
  capability: string
  mode: string
  model: string | null
  thread_id: string
  task_id: string
  scope_id: string
  product_id: string
  input_generation: number
  input_revision: number
  input_version: string
  trace_id: string
  status: string
  current_node: string | null
  next_node: string | null
  waiting_reason: string | null
  failure_category: string | null
  failure_code: string | null
  nodes: UnderstandingNodeView[]
  attempts: UnderstandingAttempt[]
  failure_point: UnderstandingFailurePoint | null
  text_candidates: Record<string, unknown>[]
  normalize_groups: Record<string, unknown>[]
  candidates: ConflictCandidate[]
  issues: ConflictIssue[]
  issue_count: number
  blocking_count: number
  effects: UnderstandingEffect[]
  retry_budget: UnderstandingRetryBudget
  billing: UnderstandingBilling
  needs_more_material: boolean
  scope_expansion: string
  confirmed: boolean
  guarantees: UnderstandingGuarantees
}

export type UnderstandingWorkflowOutcome =
  | { ok: true; data: UnderstandingWorkflowPayload }
  | { ok: false; status: number; code: string; message: string }

export async function runUnderstandingWorkflow(params: {
  productId: string
  assetIds: string[]
  imageId?: string | null
  sampleId: string
  templateVersion: string
  outputContractVersion: string
  taskId: string
  inputGeneration: number
  inputRevision: number
  scopeId?: string | null
  csrfToken: string
}): Promise<UnderstandingWorkflowOutcome> {
  // 范围只能放进请求体：端点只读 payload.scope_id，查询串里的 scope_id 会被忽略，
  // 非普通范围下商品必然查不到（PRODUCT_NOT_FOUND）。
  const body: Record<string, unknown> = {
    asset_ids: params.assetIds,
    image_id: params.imageId ?? null,
    sample_id: params.sampleId,
    template_version: params.templateVersion,
    output_contract_version: params.outputContractVersion,
    task_id: params.taskId,
    input_generation: params.inputGeneration,
    input_revision: params.inputRevision,
    scope_id: params.scopeId ?? null,
  }
  try {
    const response = await fetch(
      `/api/v1/products/${encodeURIComponent(params.productId)}/understanding-workflow`,
      {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          accept: 'application/json',
          'Idempotency-Key': newIdempotencyKey(),
          'X-CSRF-Token': params.csrfToken,
        },
        credentials: 'same-origin',
        cache: 'no-store',
        body: JSON.stringify(body),
      },
    )
    let payload: Record<string, unknown> | null = null
    try {
      payload = (await response.json()) as Record<string, unknown>
    } catch {
      payload = null
    }
    if (response.ok && payload) {
      return { ok: true, data: payload as unknown as UnderstandingWorkflowPayload }
    }
    return {
      ok: false,
      status: response.status,
      code: typeof payload?.code === 'string' ? payload.code : 'unknown_error',
      message:
        typeof payload?.message === 'string' && payload.message
          ? payload.message
          : '工作流执行失败，请重试。',
    }
  } catch {
    return { ok: false, status: 0, code: 'network_error', message: '无法连接本地服务。' }
  }
}

export async function fetchUnderstandingWorkflow(params: {
  productId: string
  threadId: string
  scopeId?: string | null
}): Promise<ApiResult<UnderstandingWorkflowPayload>> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  return getJson<UnderstandingWorkflowPayload>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/understanding-workflow/${encodeURIComponent(
      params.threadId,
    )}${query}`,
  )
}

// --- 在三栏工作区核实商品事实（任务 22） -------------------------------

export interface ReviewEvidenceEntry {
  evidence_id: string
  candidate_id: string
  role: 'focus' | 'contrast'
  source_kind: string | null
  asset_id: string | null
  image_id: string | null
  locator: Record<string, unknown> | null
  region: { x: number; y: number; width: number; height: number } | null
  region_available: boolean
  quote: string | null
  verified: boolean | null
}

export interface ReviewCandidateView {
  candidate_id: string
  kind: string | null
  attribute: string
  label: string | null
  caliber: string
  caliber_label: string | null
  value: string
  unit: string | null
  scope: string
  scope_label: string | null
  applicable_sku_ids: string[]
  evidence_count: number | null
  source: string | null
  confirmed: boolean
  role: 'focus' | 'contrast'
}

export interface ReviewIssueHistoryEntry {
  occurrence: number
  status: string
  status_label: string
  reason: string | null
  decision_id: string | null
  thread_id: string
  created_at: string | null
  updated_at: string | null
}

export interface ReviewIssueState {
  state_id: string
  scope_id: string
  product_id: string
  issue_key: string
  occurrence: number
  thread_id: string
  rule: string
  category: string
  category_label: string
  level: string
  level_label: string
  blocking: boolean
  code: string
  status: string
  status_label: string
  resolved: boolean
  reason: string | null
  decision_id: string | null
  attribute: string | null
  attribute_label: string | null
  caliber: string | null
  caliber_label: string | null
  issue_reason: string | null
  remediation: string | null
  recheck: string | null
  candidate_ids: string[]
  related_sku_ids: string[]
  locate: ConflictLocate
  created_at: string | null
  updated_at: string | null
  history?: ReviewIssueHistoryEntry[]
}

export interface ReviewFact {
  fact_id: string
  scope_id: string
  product_id: string
  revision: number
  field_code: string | null
  attribute: string
  caliber: string
  caliber_label: string
  scope: string
  scope_label: string
  scope_key: string
  applicable_sku_ids: string[]
  value: string
  unit: string | null
  status: string
  confirmed: boolean
  needs_recheck: boolean
  decision_id: string | null
  evidence: Record<string, unknown>[]
  created_at: string | null
}

export interface ReviewObservation {
  observation_id: string
  scope_id: string
  product_id: string
  thread_id: string | null
  attribute_code: string
  field_code: string | null
  caliber: string
  caliber_label: string
  scope: string
  scope_key: string
  applicable_sku_ids: string[]
  value: string
  unit: string | null
  status: string
  conflicts_with: string | null
  asset_id: string | null
  locator: string | null
  source: string
  created_at: string | null
}

export interface ReviewResumeIntent {
  intent_id: string
  scope_id: string
  product_id: string
  task_id: string
  thread_id: string
  decision_id: string
  status: string
  reason: string | null
  created_at: string | null
}

export interface ReviewCounts {
  open: number
  waiting: number
  recheck_required: number
  resolved: number
  dismissed: number
  blocking_open: number
  warning_open: number
  advisory_open: number
  confirmed_facts: number
  facts_needing_recheck: number
  pending_observations: number
}

export interface ReviewGuarantees {
  auto_confirm: boolean
  human_only: boolean
  facts_confirmed: boolean
  listing_approved: boolean
  approved_for_export: boolean
  scope_expansion: string
  machine_may_confirm: boolean
}

export interface ReviewFilters {
  level: string | null
  category: string | null
  product_id: string | null
  status: string | null
}

export interface ReviewProfile {
  revision: number
  profile_status: string
  profile_status_label: string
}

export interface ReviewFocus {
  candidate_id: string
  attribute: string
  label: string | null
  caliber: string
  caliber_label: string | null
  value: string
  unit: string | null
  scope: string
  scope_label: string | null
  applicable_sku_ids: string[]
  locate: ConflictLocate
  contrast_candidate_ids: string[]
}

export interface EvidenceReviewWorkspace {
  review_version: string
  capability: string
  mode: string
  scope_id: string
  product_id: string
  thread_id: string
  task_id: string | null
  input_generation: number | null
  input_version: string | null
  profile: ReviewProfile
  filters: ReviewFilters
  columns: {
    evidence: ReviewEvidenceEntry[]
    candidates: ReviewCandidateView[]
    issues: ReviewIssueState[]
  }
  focus: ReviewFocus | null
  issue: ConflictIssue | null
  issue_states: ReviewIssueState[]
  facts: ReviewFact[]
  observations: ReviewObservation[]
  decisions: Record<string, unknown>[]
  resume_intents: ReviewResumeIntent[]
  counts: ReviewCounts
  decisions_available: string[]
  decision_labels: Record<string, string>
  narrow_screen_collapsible: boolean
  guarantees: ReviewGuarantees
}

export interface EvidenceReviewQueue {
  review_version: string
  capability: string
  mode: string
  scope_id: string
  filters: ReviewFilters
  items: ReviewIssueState[]
  total: number
  next_cursor: string | null
  counts: ReviewCounts
  levels: { level: string; label: string }[]
  categories: { category: string; label: string }[]
  statuses: { status: string; label: string }[]
  guarantees: ReviewGuarantees
}

export interface EvidenceReviewDecisionResult {
  review_version: string
  capability: string
  mode: string
  scope_id: string
  product_id: string
  thread_id: string
  issue_key: string
  decision: string
  decision_label: string
  decision_id: string
  decision_key: string
  applied: boolean
  replayed: boolean
  previous_revision: number
  revision: number
  issue: ReviewIssueState | null
  fact: ReviewFact | null
  facts: ReviewFact[]
  resume_intent: ReviewResumeIntent | null
  profile: ReviewProfile
  counts: ReviewCounts
  filters: ReviewFilters
  next: ReviewIssueState | null
  remaining: number
  guarantees: ReviewGuarantees
}

export interface EvidenceReviewObservationResult {
  review_version: string
  capability: string
  mode: string
  scope_id: string
  product_id: string
  observation: ReviewObservation
  revision: number
  previous_revision: number
  preserved_facts: ReviewFact[]
  facts_needing_recheck: ReviewFact[]
  issue: ReviewIssueState | null
  reopened: boolean
  counts: ReviewCounts
  profile: ReviewProfile
  guarantees: ReviewGuarantees
}

export interface EvidenceReviewSessionResult {
  review_version: string
  capability: string
  mode: string
  scope_id: string
  product_id: string
  thread_id: string
  opened: string[]
  opened_count: number
  counts: ReviewCounts
  guarantees: ReviewGuarantees
}

export interface ReviewUnsubmittedDraft {
  decision?: string | null
  candidate_id?: string | null
  observation_id?: string | null
  corrected_value?: string | null
  corrected_unit?: string | null
  corrected_caliber?: string | null
  corrected_scope?: string | null
  applicable_sku_ids?: string[]
  reason?: string | null
  evidence?: unknown
  recheck_passed?: boolean | null
}

export type EvidenceReviewOutcome<T> =
  | { ok: true; data: T }
  | {
      ok: false
      status: number
      code: string
      message: string
      currentRevision?: number
      expectedRevision?: number
      unsubmitted?: ReviewUnsubmittedDraft
    }

async function reviewWrite<T>(
  path: string,
  body: unknown,
  csrfToken: string,
): Promise<EvidenceReviewOutcome<T>> {
  try {
    const response = await fetch(path, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        accept: 'application/json',
        'Idempotency-Key': newIdempotencyKey(),
        'X-CSRF-Token': csrfToken,
      },
      credentials: 'same-origin',
      cache: 'no-store',
      body: JSON.stringify(body),
    })
    let payload: Record<string, unknown> | null = null
    try {
      payload = (await response.json()) as Record<string, unknown>
    } catch {
      payload = null
    }
    if (response.ok && payload) {
      return { ok: true, data: payload as unknown as T }
    }
    // 旧页写入冲突：服务端原样回显未提交内容，界面据此保留草稿。
    return {
      ok: false,
      status: response.status,
      code: typeof payload?.code === 'string' ? payload.code : 'unknown_error',
      message:
        typeof payload?.message === 'string' && payload.message
          ? payload.message
          : '核实操作失败，请重试。',
      currentRevision:
        typeof payload?.current_revision === 'number' ? payload.current_revision : undefined,
      expectedRevision:
        typeof payload?.expected_revision === 'number' ? payload.expected_revision : undefined,
      unsubmitted: (payload?.unsubmitted as ReviewUnsubmittedDraft | undefined) ?? undefined,
    }
  } catch {
    return { ok: false, status: 0, code: 'network_error', message: '无法连接本地服务。' }
  }
}

export async function fetchEvidenceReviewQueue(params: {
  scopeId?: string | null
  level?: string | null
  category?: string | null
  productId?: string | null
  status?: string | null
  cursor?: string | null
  limit?: number | null
}): Promise<ApiResult<EvidenceReviewQueue>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    level: params.level ?? null,
    category: params.category ?? null,
    product_id: params.productId ?? null,
    status: params.status ?? null,
    cursor: params.cursor ?? null,
    limit: params.limit ?? null,
  })
  return getJson<EvidenceReviewQueue>(`/api/v1/evidence-review/queue${query}`)
}

export async function fetchEvidenceReviewWorkspace(params: {
  productId: string
  threadId: string
  scopeId?: string | null
  issueKey?: string | null
  candidateId?: string | null
  level?: string | null
  category?: string | null
  status?: string | null
}): Promise<ApiResult<EvidenceReviewWorkspace>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    issue_key: params.issueKey ?? null,
    candidate_id: params.candidateId ?? null,
    level: params.level ?? null,
    category: params.category ?? null,
    status: params.status ?? null,
  })
  return getJson<EvidenceReviewWorkspace>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/evidence-review/threads/${encodeURIComponent(
      params.threadId,
    )}${query}`,
  )
}

export async function openEvidenceReviewSession(params: {
  productId: string
  threadId: string
  scopeId?: string | null
  csrfToken: string
}): Promise<EvidenceReviewOutcome<EvidenceReviewSessionResult>> {
  return reviewWrite<EvidenceReviewSessionResult>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/evidence-review/sessions`,
    { thread_id: params.threadId, scope_id: params.scopeId ?? null },
    params.csrfToken,
  )
}

export async function submitEvidenceReviewDecision(params: {
  productId: string
  threadId: string
  issueKey: string
  decision: string
  reason: string
  expectedRevision: number
  candidateId?: string | null
  observationId?: string | null
  correctedValue?: string | null
  correctedUnit?: string | null
  correctedCaliber?: string | null
  correctedScope?: string | null
  applicableSkuIds?: string[] | null
  recheckPassed?: boolean | null
  filters?: ReviewFilters | null
  scopeId?: string | null
  csrfToken: string
}): Promise<EvidenceReviewOutcome<EvidenceReviewDecisionResult>> {
  const body: Record<string, unknown> = {
    thread_id: params.threadId,
    issue_key: params.issueKey,
    decision: params.decision,
    reason: params.reason,
    expected_revision: params.expectedRevision,
    candidate_id: params.candidateId ?? null,
    observation_id: params.observationId ?? null,
    corrected_value: params.correctedValue ?? null,
    corrected_unit: params.correctedUnit ?? null,
    corrected_caliber: params.correctedCaliber ?? null,
    corrected_scope: params.correctedScope ?? null,
    applicable_sku_ids: params.applicableSkuIds ?? null,
    recheck_passed: params.recheckPassed ?? null,
    filters: params.filters ?? null,
    scope_id: params.scopeId ?? null,
  }
  return reviewWrite<EvidenceReviewDecisionResult>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/evidence-review/decisions`,
    body,
    params.csrfToken,
  )
}

export async function submitEvidenceReviewObservation(params: {
  productId: string
  attributeCode: string
  caliber: string
  scope: string
  value: string
  unit?: string | null
  expectedRevision: number
  threadId?: string | null
  applicableSkuIds?: string[] | null
  assetId?: string | null
  locator?: string | null
  source?: string
  scopeId?: string | null
  csrfToken: string
}): Promise<EvidenceReviewOutcome<EvidenceReviewObservationResult>> {
  const body: Record<string, unknown> = {
    attribute_code: params.attributeCode,
    caliber: params.caliber,
    scope: params.scope,
    value: params.value,
    unit: params.unit ?? null,
    expected_revision: params.expectedRevision,
    thread_id: params.threadId ?? null,
    applicable_sku_ids: params.applicableSkuIds ?? null,
    asset_id: params.assetId ?? null,
    locator: params.locator ?? null,
    source: params.source ?? 'reimport',
    scope_id: params.scopeId ?? null,
  }
  return reviewWrite<EvidenceReviewObservationResult>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/evidence-review/observations`,
    body,
    params.csrfToken,
  )
}

// --- #23 人工等待后安全恢复原工作流 -------------------------------------

export interface HumanResumeGuarantees {
  auto_confirm: boolean
  human_only: boolean
  machine_may_confirm: boolean
  may_overwrite_human_results: boolean
  resumes_original_thread: boolean
  restarts_only_unfinished_work: boolean
  single_effective_continuation: boolean
  releases_lease_while_waiting: boolean
  wait_node_is_pure_interrupt: boolean
  claims_single_billing: boolean
}

export interface HumanResumeWait {
  wait_id: string
  scope_id: string
  product_id: string
  task_id: string
  thread_id: string
  input_generation: number
  input_version: string
  checkpoint_id: string
  status: string
  status_label: string
  waiting_reason: string | null
  lease_owner: string | null
  lease_until: string | null
  slot_released: boolean
  released_at: string | null
  created_at: string | null
  updated_at: string | null
}

export interface HumanResumeRequestRecord {
  request_id: string
  scope_id: string
  product_id: string
  task_id: string
  thread_id: string
  input_generation: number
  decision_id: string
  resume_key: string
  status: string
  status_label: string
  outcome_code: string | null
  detail: Record<string, unknown>
  enqueued_at: string | null
  created_at: string | null
  updated_at: string | null
}

export interface HumanResumeEvent {
  event_id: string
  scope_id: string
  product_id: string
  task_id: string
  thread_id: string
  wait_id: string | null
  request_id: string | null
  kind: string
  detail: Record<string, unknown>
  created_at: string | null
}

export interface HumanResumePending {
  blocking_open: number
  waiting: number
  pending_observations: number
  facts_needing_recheck: number
  blocking_issue_keys: string[]
  waiting_issue_keys: string[]
  ready: boolean
}

export interface HumanResumeResult {
  resume_version: string
  capability: string
  mode: string
  scope_id: string
  product_id: string
  task_id: string
  thread_id: string
  wait: HumanResumeWait | null
  request: HumanResumeRequestRecord | null
  history: HumanResumeEvent[]
  guarantees: HumanResumeGuarantees
  rerun?: boolean
  interrupted?: boolean
  resumed?: boolean
  rejected?: boolean
  replayed?: boolean
  coordinated?: boolean
  still_waiting?: boolean
  retryable?: boolean
  side_effects?: string[]
  writes?: number
  pending?: HumanResumePending
  code?: string | null
  message?: string
  recheck_required?: boolean
  overwrites_human_results?: boolean
}

export interface HumanResumeState {
  resume_version: string
  capability: string
  mode: string
  scope_id: string
  product_id: string
  task_id: string | null
  waits: HumanResumeWait[]
  requests: HumanResumeRequestRecord[]
  history: HumanResumeEvent[]
  history_truncated: boolean
  guarantees: HumanResumeGuarantees
}

export async function fetchHumanResumeState(params: {
  productId: string
  taskId?: string | null
  scopeId?: string | null
  limit?: number | null
}): Promise<ApiResult<HumanResumeState>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    task_id: params.taskId ?? null,
    limit: params.limit ?? null,
  })
  return getJson<HumanResumeState>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/human-resume${query}`,
  )
}

export async function holdForHumanResume(params: {
  productId: string
  taskId: string
  threadId: string
  checkpointId: string
  waitingReason: string
  leaseOwner?: string | null
  scopeId?: string | null
  csrfToken: string
}): Promise<EvidenceReviewOutcome<HumanResumeResult>> {
  return reviewWrite<HumanResumeResult>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/human-resume/waits`,
    {
      task_id: params.taskId,
      thread_id: params.threadId,
      checkpoint_id: params.checkpointId,
      waiting_reason: params.waitingReason,
      lease_owner: params.leaseOwner ?? null,
      scope_id: params.scopeId ?? null,
    },
    params.csrfToken,
  )
}

export async function coordinateHumanResume(params: {
  productId: string
  taskId: string
  threadId: string
  decisionId: string
  currentInputVersion?: string | null
  scopeId?: string | null
  csrfToken: string
}): Promise<EvidenceReviewOutcome<HumanResumeResult>> {
  return reviewWrite<HumanResumeResult>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/human-resume`,
    {
      task_id: params.taskId,
      thread_id: params.threadId,
      decision_id: params.decisionId,
      current_input_version: params.currentInputVersion ?? null,
      scope_id: params.scopeId ?? null,
    },
    params.csrfToken,
  )
}

// --- #28 依据已确认事实生成英文刊登稿 -----------------------------------

export interface ListingGenerationGuarantees {
  auto_confirm: boolean
  auto_approve: boolean
  human_only: boolean
  machine_may_confirm: boolean
  machine_may_approve: boolean
  listing_approved: boolean
  approved_for_export: boolean
  result_is_candidate: boolean
  may_change_sku: boolean
  may_change_price: boolean
  may_overwrite_human_decisions: boolean
  passes_purchase_quote: boolean
  passes_unverified_claims: boolean
  out_of_scope_citation_is_usable: boolean
  incomplete_structure_is_usable: boolean
  overwrites_newer_values: boolean
  scope_expansion: string
}

export interface ListingGenerationCitation {
  citation_id: string
  draft_id: string
  listing_id: string
  field: string
  position: number
  statement: string
  applies_to_kind: string
  applies_to_sku_ids: string[]
  fact_id: string
  fact_revision: number
  attribute: string
  caliber: string
  scope: string
  scope_key: string
  applicable_sku_ids: string[]
  value: string
  unit: string | null
  created_at: string | null
}

export interface ListingGenerationContent {
  title: string
  body: string
  bullets: string[]
}

export interface ListingGenerationDraft {
  draft_id: string
  scope_id: string
  product_id: string
  listing_id: string
  version: number
  status: string
  status_label: string
  usable: boolean
  approved: boolean
  listing_approved: boolean
  approved_for_export: boolean
  mode: string
  market: string
  language: string
  style: string
  prompt_template_version: string
  output_contract_version: string
  attribute_template_version: string
  input_version: string | null
  fact_revision: number
  listing_revision: number
  input_digest: string
  generation_input: Record<string, unknown>
  content: ListingGenerationContent
  violations: Array<Record<string, unknown>>
  rejected_reason: string | null
  created_at: string | null
  updated_at: string | null
  citations?: ListingGenerationCitation[]
}

export interface ListingGenerationExcludedFact {
  fact_id: string
  revision: number
  attribute: string
  caliber: string
  scope: string
  scope_key: string
  applicable_sku_ids: string[]
  value: string
  unit: string | null
  reason: string
}

export interface ListingGenerationResult {
  generation_version: string
  capability: string
  mode: string
  model: string | null
  display_name: string | null
  scope_id: string
  product_id: string
  listing_id: string
  draft: ListingGenerationDraft | null
  citations: ListingGenerationCitation[]
  excluded_facts: ListingGenerationExcludedFact[]
  violations: Array<Record<string, unknown>>
  usable: boolean
  approved: boolean
  listing_approved: boolean
  approved_for_export: boolean
  history: ListingGenerationEvent[]
  guarantees: ListingGenerationGuarantees
}

export interface ListingGenerationEvent {
  event_id: string
  scope_id: string
  product_id: string
  listing_id: string | null
  draft_id: string | null
  kind: string
  detail: Record<string, unknown>
  created_at: string | null
}

export interface ListingGenerationState {
  generation_version: string
  capability: string
  mode: string
  model: string | null
  display_name: string | null
  scope_id: string
  product_id: string
  listing_id: string | null
  drafts: ListingGenerationDraft[]
  current_draft: ListingGenerationDraft | null
  history: ListingGenerationEvent[]
  history_truncated: boolean
  guarantees: ListingGenerationGuarantees
}

export interface ListingGenerationImpact {
  impact_id: string
  scope_id: string
  product_id: string
  listing_id: string
  draft_id: string
  field: string
  fact_id: string
  fact_revision: number
  attribute: string
  caliber: string
  scope_key: string
  source_kind: string
  source_id: string
  reason: string
  status: string
  created_at: string | null
  updated_at: string | null
}

export interface ListingGenerationAffectedListing {
  listing_id: string
  affected_fields: string[]
  draft_ids?: string[]
  status?: string
  content_rewritten: boolean
}

export interface ListingGenerationImpactResult {
  generation_version: string
  capability: string
  mode: string
  scope_id: string
  product_id: string
  affected_listings: ListingGenerationAffectedListing[]
  impacts: ListingGenerationImpact[]
  drafts?: ListingGenerationDraft[]
  supply_changes?: Array<Record<string, unknown>>
  supply_content_rewritten: boolean
  content_rewritten?: boolean
  pending_fact_ids?: string[]
  guarantees: ListingGenerationGuarantees
}

export async function fetchListingGenerationState(params: {
  productId: string
  listingId?: string | null
  scopeId?: string | null
  limit?: number | null
}): Promise<ApiResult<ListingGenerationState>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    listing_id: params.listingId ?? null,
    limit: params.limit ?? null,
  })
  return getJson<ListingGenerationState>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/listing-generation/drafts${query}`,
  )
}

export async function generateListingDraft(params: {
  productId: string
  listingId?: string | null
  threadId?: string | null
  style?: string | null
  scopeId?: string | null
  csrfToken: string
}): Promise<EvidenceReviewOutcome<ListingGenerationResult>> {
  return reviewWrite<ListingGenerationResult>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/listing-generation/drafts`,
    {
      listing_id: params.listingId ?? null,
      thread_id: params.threadId ?? null,
      style: params.style ?? null,
      scope_id: params.scopeId ?? null,
    },
    params.csrfToken,
  )
}

export async function fetchListingGenerationImpact(params: {
  productId: string
  listingId?: string | null
  scopeId?: string | null
}): Promise<ApiResult<ListingGenerationImpactResult>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    listing_id: params.listingId ?? null,
  })
  return getJson<ListingGenerationImpactResult>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/listing-generation/impact${query}`,
  )
}

export async function markListingGenerationImpact(params: {
  productId: string
  supplyChanges?: Array<Record<string, unknown>> | null
  scopeId?: string | null
  csrfToken: string
}): Promise<EvidenceReviewOutcome<ListingGenerationImpactResult>> {
  return reviewWrite<ListingGenerationImpactResult>(
    `/api/v1/products/${encodeURIComponent(params.productId)}/listing-generation/impact`,
    {
      supply_changes: params.supplyChanges ?? null,
      scope_id: params.scopeId ?? null,
    },
    params.csrfToken,
  )
}

// --- #29 逐字段编辑、重生成与比较版本 -----------------------------------

export interface ListingRevisionGuarantees {
  auto_confirm: boolean
  auto_approve: boolean
  human_only: boolean
  machine_may_confirm: boolean
  machine_may_approve: boolean
  approved: boolean
  listing_approved: boolean
  approved_for_export: boolean
  edit_is_approval: boolean
  history_read_only: boolean
  revision_update_path: string
  may_change_sku: boolean
  may_change_price: boolean
  may_change_chinese_source: boolean
  may_change_facts: boolean
  adopt_updates_only_selected_field: boolean
  regeneration_uses_generation_verifier: boolean
  candidate_auto_adopted: boolean
  rejected_candidate_keeps_manuscript: boolean
  failed_candidate_keeps_manuscript: boolean
  late_candidate_keeps_manuscript: boolean
  conflict_keeps_draft: boolean
  candidate_shows_diff_only: boolean
}

export interface ListingRevisionStatement {
  text: string
  fact_ids: string[]
  applies_to_kind: string
  applies_to_sku_ids: string[]
}

export interface ListingRevisionField {
  field: string
  statements: ListingRevisionStatement[]
}

export interface ListingRevisionFieldSource {
  source_kind: string
  source_label: string
  source_id: string
  source_version: number | null
  fact_revision: number
  at: string | null
}

export interface ListingRevisionContent {
  title: string
  body: string
  bullets: string[]
}

export interface ListingRevisionSnapshot {
  listing_id: string
  listing_revision: number
  variants: Array<{ sku_id: string; options: Array<{ name: string; value: string }> }>
  amounts: Array<{ sku_id: string; price: string | null; currency: string | null }>
  listing_price: string | null
  read_only: boolean
}

export interface ListingRevision {
  revision_id: string
  scope_id: string
  product_id: string
  listing_id: string
  version: number
  parent_revision_id: string | null
  parent_version: number | null
  source_kind: string
  source_label: string
  source_id: string
  fact_revision: number
  listing_revision: number
  input_version: string | null
  fields: ListingRevisionField[]
  content: ListingRevisionContent
  field_sources: Record<string, ListingRevisionFieldSource>
  changed_fields: string[]
  listing_snapshot: ListingRevisionSnapshot
  content_digest: string
  approved: boolean
  listing_approved: boolean
  approved_for_export: boolean
  read_only: boolean
  created_at: string | null
}

export interface ListingRevisionDiff {
  field: string
  field_label: string
  changed: boolean
  current_text: string
  candidate_text: string
  current_statements: ListingRevisionStatement[]
  candidate_statements: ListingRevisionStatement[]
  added: string[]
  removed: string[]
  full_content_included: boolean
}

export interface ListingRevisionCandidate {
  candidate_id: string
  scope_id: string
  product_id: string
  listing_id: string
  field: string
  field_label: string
  style: string
  status: string
  status_label: string
  base_revision_id: string
  base_version: number
  fact_revision: number | null
  listing_revision: number | null
  input_version: string | null
  input_digest: string | null
  candidate_fields: ListingRevisionField | null
  diff: ListingRevisionDiff | null
  violations: Array<Record<string, unknown>>
  rejected_reason: string | null
  failure_code: string | null
  failure_message: string | null
  adopted_revision_id: string | null
  requested_at: string | null
  resolved_at: string | null
  decided_at: string | null
  created_at: string | null
  updated_at: string | null
}

export interface ListingRevisionEvent {
  event_id: string
  scope_id: string
  product_id: string
  listing_id: string | null
  revision_id: string | null
  candidate_id: string | null
  kind: string
  detail: Record<string, unknown>
  created_at: string | null
}

export interface ListingRevisionState {
  revision_version: string
  capability: string
  mode: string
  model: string | null
  display_name: string | null
  scope_id: string
  product_id: string
  listing_id: string | null
  revisions: ListingRevision[]
  current_revision: ListingRevision | null
  candidates: ListingRevisionCandidate[]
  history: ListingRevisionEvent[]
  history_truncated: boolean
  history_read_only: boolean
  guarantees: ListingRevisionGuarantees
}

export interface ListingRevisionResult {
  revision_version: string
  capability: string
  mode: string
  scope_id: string
  product_id: string
  listing_id: string
  revision: ListingRevision | null
  parent_version?: number
  unchanged?: Record<string, unknown>
  approved: boolean
  listing_approved: boolean
  approved_for_export: boolean
  history: ListingRevisionEvent[]
  guarantees: ListingRevisionGuarantees
}

export interface ListingRevisionRegenerationAccepted {
  revision_version: string
  capability: string
  mode: string
  scope_id: string
  product_id: string
  listing_id: string
  accepted: boolean
  task_id: string
  trace_id: string | null
  query_path: string
  candidate: ListingRevisionCandidate | null
  auto_adopted: boolean
  current_version: number
  guarantees: ListingRevisionGuarantees
}

export interface ListingRevisionRegenerationRun {
  revision_version: string
  capability: string
  mode: string
  scope_id: string
  product_id: string
  listing_id: string
  candidate: ListingRevisionCandidate | null
  current_version: number
  current_revision: ListingRevision | null
  manuscript_rewritten: boolean
  auto_adopted: boolean
  draft_preserved: boolean
  usable: boolean
  diff: ListingRevisionDiff | null
  stale?: boolean
  violations?: Array<Record<string, unknown>>
  failure?: { code: string; message: string } | null
  guarantees: ListingRevisionGuarantees
}

export interface ListingRevisionDecisionResult {
  revision_version: string
  capability: string
  mode: string
  scope_id: string
  product_id: string
  listing_id: string
  decision: string
  revision: ListingRevision | null
  candidate: ListingRevisionCandidate | null
  parent_version?: number
  unchanged?: Record<string, unknown>
  current_revision?: ListingRevision | null
  current_version?: number
  manuscript_rewritten: boolean
  draft_preserved: boolean
  approved?: boolean
  listing_approved?: boolean
  approved_for_export?: boolean
  history?: ListingRevisionEvent[]
  guarantees: ListingRevisionGuarantees
}

export interface ListingRevisionCompareSide {
  version: number
  revision_id: string
  parent_version: number | null
  source_kind: string
  source_label: string
  source_id: string
  fact_revision: number
  listing_revision: number
  created_at: string | null
}

export interface ListingRevisionCompareField {
  field: string
  field_label: string
  changed: boolean
  left: {
    text: string
    statements: ListingRevisionStatement[]
    source: ListingRevisionFieldSource | null
  }
  right: {
    text: string
    statements: ListingRevisionStatement[]
    source: ListingRevisionFieldSource | null
  }
  added: string[]
  removed: string[]
}

export interface ListingRevisionCompare {
  revision_version: string
  capability: string
  mode: string
  scope_id: string
  product_id: string
  listing_id: string
  left: ListingRevisionCompareSide
  right: ListingRevisionCompareSide
  fields: ListingRevisionCompareField[]
  changed_fields: string[]
  variants_unchanged: boolean
  amounts_unchanged: boolean
  history_read_only: boolean
  guarantees: ListingRevisionGuarantees
}

export type ListingRevisionOutcome<T> =
  | { ok: true; data: T }
  | {
      ok: false
      status: number
      code: string
      message: string
      currentVersion?: number
      draftPreserved?: boolean
      currentRevision?: ListingRevision | null
      violations?: Array<Record<string, unknown>>
    }

async function revisionWrite<T>(
  path: string,
  body: unknown,
  csrfToken: string,
): Promise<ListingRevisionOutcome<T>> {
  try {
    const response = await fetch(path, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        accept: 'application/json',
        'Idempotency-Key': newIdempotencyKey(),
        'X-CSRF-Token': csrfToken,
      },
      credentials: 'same-origin',
      cache: 'no-store',
      body: JSON.stringify(body),
    })
    let payload: Record<string, unknown> | null = null
    try {
      payload = (await response.json()) as Record<string, unknown>
    } catch {
      payload = null
    }
    if (response.ok && payload) {
      return { ok: true, data: payload as unknown as T }
    }
    // 并发变化或越界：服务端原样回显当前手稿，界面据此保留草稿。
    return {
      ok: false,
      status: response.status,
      code: typeof payload?.code === 'string' ? payload.code : 'unknown_error',
      message:
        typeof payload?.message === 'string' && payload.message
          ? payload.message
          : '编辑操作失败，请重试。',
      currentVersion:
        typeof payload?.current_version === 'number' ? payload.current_version : undefined,
      draftPreserved: payload?.draft_preserved === true,
      currentRevision: (payload?.current_revision as ListingRevision | undefined) ?? null,
      violations: (payload?.violations as Array<Record<string, unknown>> | undefined) ?? [],
    }
  } catch {
    return {
      ok: false,
      status: 0,
      code: 'network_error',
      message: '无法连接本地服务，请确认服务已启动后重试。',
    }
  }
}

function revisionsPath(productId: string): string {
  return `/api/v1/products/${encodeURIComponent(productId)}/listing-revisions`
}

export async function fetchListingRevisionState(params: {
  productId: string
  listingId?: string | null
  scopeId?: string | null
  limit?: number | null
}): Promise<ApiResult<ListingRevisionState>> {
  const query = buildQuery({
    scope_id: params.scopeId ?? null,
    listing_id: params.listingId ?? null,
    limit: params.limit ?? null,
  })
  return getJson<ListingRevisionState>(`${revisionsPath(params.productId)}${query}`)
}

export async function compareListingRevisions(params: {
  productId: string
  leftVersion: number
  rightVersion: number
  listingId?: string | null
  scopeId?: string | null
}): Promise<ApiResult<ListingRevisionCompare>> {
  const query = buildQuery({
    left_version: params.leftVersion,
    right_version: params.rightVersion,
    listing_id: params.listingId ?? null,
    scope_id: params.scopeId ?? null,
  })
  return getJson<ListingRevisionCompare>(`${revisionsPath(params.productId)}/compare${query}`)
}

export async function seedListingRevision(params: {
  productId: string
  draftId: string
  listingId?: string | null
  scopeId?: string | null
  csrfToken: string
}): Promise<ListingRevisionOutcome<ListingRevisionResult>> {
  return revisionWrite<ListingRevisionResult>(revisionsPath(params.productId), {
    draft_id: params.draftId,
    listing_id: params.listingId ?? null,
    scope_id: params.scopeId ?? null,
  }, params.csrfToken)
}

export async function editListingRevision(params: {
  productId: string
  expectedVersion: number
  edits: Array<{ field: string; statements: ListingRevisionStatement[] }>
  editId?: string | null
  listingId?: string | null
  scopeId?: string | null
  csrfToken: string
}): Promise<ListingRevisionOutcome<ListingRevisionResult>> {
  return revisionWrite<ListingRevisionResult>(
    `${revisionsPath(params.productId)}/edits`,
    {
      expected_version: params.expectedVersion,
      edits: params.edits,
      edit_id: params.editId ?? null,
      listing_id: params.listingId ?? null,
      scope_id: params.scopeId ?? null,
    },
    params.csrfToken,
  )
}

export async function requestListingRevisionRegeneration(params: {
  productId: string
  field: string
  style: string
  expectedVersion: number
  listingId?: string | null
  scopeId?: string | null
  csrfToken: string
}): Promise<ListingRevisionOutcome<ListingRevisionRegenerationAccepted>> {
  return revisionWrite<ListingRevisionRegenerationAccepted>(
    `${revisionsPath(params.productId)}/regenerations`,
    {
      field: params.field,
      style: params.style,
      expected_version: params.expectedVersion,
      listing_id: params.listingId ?? null,
      scope_id: params.scopeId ?? null,
    },
    params.csrfToken,
  )
}

export async function fetchListingRevisionCandidate(params: {
  productId: string
  candidateId: string
  scopeId?: string | null
}): Promise<ApiResult<{ candidate: ListingRevisionCandidate }>> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  return getJson<{ candidate: ListingRevisionCandidate }>(
    `${revisionsPath(params.productId)}/regenerations/${encodeURIComponent(params.candidateId)}${query}`,
  )
}

export async function runListingRevisionRegeneration(params: {
  productId: string
  candidateId: string
  scopeId?: string | null
  csrfToken: string
}): Promise<ListingRevisionOutcome<ListingRevisionRegenerationRun>> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  return revisionWrite<ListingRevisionRegenerationRun>(
    `${revisionsPath(params.productId)}/regenerations/${encodeURIComponent(params.candidateId)}/run${query}`,
    {},
    params.csrfToken,
  )
}

export async function decideListingRevisionCandidate(params: {
  productId: string
  candidateId: string
  decision: 'adopt' | 'reject'
  expectedVersion: number
  scopeId?: string | null
  csrfToken: string
}): Promise<ListingRevisionOutcome<ListingRevisionDecisionResult>> {
  return revisionWrite<ListingRevisionDecisionResult>(
    `${revisionsPath(params.productId)}/regenerations/${encodeURIComponent(params.candidateId)}/decision`,
    {
      decision: params.decision,
      expected_version: params.expectedVersion,
      scope_id: params.scopeId ?? null,
    },
    params.csrfToken,
  )
}

// --- 核验商品声明并审批指定刊登版本（任务 30） -------------------------

export interface ClaimReviewRule {
  rule: string
  source: string
  source_kind: string
  version: string
  declared_level: string
  declared_level_label: string
  summary: string
  applies_to: string
  remedy: string
}

export interface ClaimReviewGuarantees {
  auto_confirm: boolean
  auto_approve: boolean
  human_only: boolean
  machine_may_confirm: boolean
  machine_may_approve: boolean
  approved: boolean
  listing_approved: boolean
  approved_for_export: boolean
  approval_requires_admin_session: boolean
  approval_requires_origin_and_csrf: boolean
  approval_requires_idempotency_key: boolean
  blocking_cannot_be_bypassed: boolean
  backend_refuses_blocked_approval: boolean
  score_cannot_clear_blocking: boolean
  score_effect: string
  warnings_require_reason: boolean
  approval_binds_facts_listing_rules_and_variants: boolean
  review_current_blocks_stale_approval: boolean
  records_append_only: boolean
  old_reviews_kept: boolean
  may_confirm_facts: boolean
  may_change_price: boolean
  may_change_sku: boolean
  may_change_copy: boolean
  media_quality_applicable: boolean
}

export interface ClaimReviewFinding {
  finding_id: string
  field: string
  field_label: string
  position: number
  text: string
  fact_ids: string[]
  classification: string
  classification_label: string
  rule: string
  rule_source: string
  rule_version: string
  level: string
  level_label: string
  kind: string
  reason: string
  tokens: string[]
}

export interface ClaimReviewCheckItem {
  sku_id?: string
  reason?: string
  kind?: string
  field?: string
  position?: number
  tokens?: string[]
  classification?: string
  fact_ids?: string[]
  field_code?: string
  missing_sku_ids?: string[]
  sku_ids?: string[]
  reviewed_version?: number
  current_version?: number | null
  reviewed_fact_revision?: number
  current_fact_revision?: number
  reviewed_listing_revision?: number
  current_listing_revision?: number
  code?: string
  message?: string
}

export interface ClaimReviewCheck {
  check: string
  label: string
  required: boolean
  passed: boolean
  rule: string
  rule_source: string
  rule_version: string
  detail: string
  items: ClaimReviewCheckItem[]
}

export interface ClaimReviewContext {
  fact_revision: number
  listing_revision: number
  rule_set_version: string
  rule_set_digest: string
  variant_set_digest: string
  price_digest: string
  content_digest: string
  context_digest: string
  variant_sku_ids: string[]
}

export interface ClaimReviewVerification {
  scope_id: string
  product_id: string
  listing_id: string
  revision: ListingRevision
  current_version: number | null
  context: ClaimReviewContext
  checks: ClaimReviewCheck[]
  findings: ClaimReviewFinding[]
  blocking: ClaimReviewFinding[]
  warnings: ClaimReviewFinding[]
  advisories: ClaimReviewFinding[]
  blocking_count: number
  warning_count: number
  advisory_count: number
  required_checks: string[]
  required_checks_passed: boolean
  failed_checks: string[]
  score: number
  score_effect: string
  score_cannot_clear_blocking: boolean
}

export interface ClaimReviewRecord {
  review_id: string
  scope_id: string
  product_id: string
  listing_id: string
  revision_id: string
  revision_version: number
  decision: string
  decision_label: string
  approved: boolean
  listing_approved: boolean
  approved_for_export: boolean
  reason: string | null
  actor: string
  idempotency_key: string
  fact_revision: number
  listing_revision: number
  rule_set_version: string
  rule_set_digest: string
  variant_set_digest: string
  price_digest: string
  content_digest: string
  context_digest: string
  checks: ClaimReviewCheck[]
  findings: ClaimReviewFinding[]
  warning_reasons: Record<string, string>
  blocking_count: number
  warning_count: number
  advisory_count: number
  score: number
  submitted_score: number | null
  read_only: boolean
  created_at: string | null
}

export interface ClaimReviewApprovalCurrency {
  rule: string
  rule_source: string
  rule_version: string
  current: boolean
  drift: Array<{ dimension: string; reason: string }>
  drift_dimensions: string[]
}

export interface ClaimReviewQueueItem {
  revision_id: string
  version: number
  listing_id: string
  state: string
  state_label: string
  approved: boolean
  listing_approved: boolean
  approved_for_export: boolean
  last_review: ClaimReviewRecord | null
  approval_currency: ClaimReviewApprovalCurrency | null
}

export interface ClaimReviewQueue {
  items: ClaimReviewQueueItem[]
  needs_update: ClaimReviewQueueItem[]
  pending_review: ClaimReviewQueueItem[]
  eligible: ClaimReviewQueueItem[]
  state_labels: Record<string, string>
}

export interface ClaimReviewState {
  review_version: string
  capability: string
  mode: string
  scope_id: string
  product_id: string
  listing_id: string
  rule_set_version: string
  rule_set_digest: string
  rules: ClaimReviewRule[]
  review: ClaimReviewVerification | null
  records: ClaimReviewRecord[]
  records_truncated: boolean
  records_append_only: boolean
  queue: ClaimReviewQueue
  guarantees: ClaimReviewGuarantees
}

export interface ClaimReviewDecisionResult {
  record: ClaimReviewRecord
  review?: ClaimReviewVerification
  replayed: boolean
  writes: number
  guarantees: ClaimReviewGuarantees
}

export type ClaimReviewOutcome<T> =
  | { ok: true; data: T }
  | {
      ok: false
      status: number
      code: string
      message: string
      review?: ClaimReviewVerification | null
      blocking?: ClaimReviewFinding[]
      failedChecks?: string[]
      missingWarningReasons?: string[]
      scoreIgnored?: boolean
    }

async function claimReviewWrite<T>(
  path: string,
  body: unknown,
  csrfToken: string,
): Promise<ClaimReviewOutcome<T>> {
  try {
    const response = await fetch(path, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        accept: 'application/json',
        'Idempotency-Key': newIdempotencyKey(),
        'X-CSRF-Token': csrfToken,
      },
      credentials: 'same-origin',
      cache: 'no-store',
      body: JSON.stringify(body),
    })
    let payload: Record<string, unknown> | null = null
    try {
      payload = (await response.json()) as Record<string, unknown>
    } catch {
      payload = null
    }
    if (response.ok && payload) {
      return { ok: true, data: payload as unknown as T }
    }
    return {
      ok: false,
      status: response.status,
      code: typeof payload?.code === 'string' ? payload.code : 'unknown_error',
      message:
        typeof payload?.message === 'string' && payload.message
          ? payload.message
          : '审批操作失败，请重试。',
      review: (payload?.review as ClaimReviewVerification | undefined) ?? null,
      blocking: (payload?.blocking as ClaimReviewFinding[] | undefined) ?? [],
      failedChecks: (payload?.failed_checks as string[] | undefined) ?? [],
      missingWarningReasons: (payload?.missing_warning_reasons as string[] | undefined) ?? [],
      scoreIgnored: payload?.score_ignored === true,
    }
  } catch {
    return {
      ok: false,
      status: 0,
      code: 'network_error',
      message: '无法连接本地服务，请确认服务已启动后重试。',
    }
  }
}

function claimReviewsPath(productId: string): string {
  return `/api/v1/products/${encodeURIComponent(productId)}/claim-reviews`
}

export async function fetchClaimReviewState(params: {
  productId: string
  revisionVersion?: number | null
  revisionId?: string | null
  listingId?: string | null
  scopeId?: string | null
  limit?: number | null
}): Promise<ApiResult<ClaimReviewState>> {
  const query = buildQuery({
    revision_version: params.revisionVersion ?? null,
    revision_id: params.revisionId ?? null,
    listing_id: params.listingId ?? null,
    scope_id: params.scopeId ?? null,
    limit: params.limit ?? null,
  })
  return getJson<ClaimReviewState>(`${claimReviewsPath(params.productId)}${query}`)
}

export async function submitClaimReviewDecision(params: {
  productId: string
  decision: 'submit' | 'return' | 'approve'
  expectedVersion: number
  revisionVersion?: number | null
  revisionId?: string | null
  listingId?: string | null
  scopeId?: string | null
  reason?: string | null
  warningReasons?: Record<string, string> | null
  score?: number | null
  csrfToken: string
}): Promise<ClaimReviewOutcome<ClaimReviewDecisionResult>> {
  return claimReviewWrite<ClaimReviewDecisionResult>(
    claimReviewsPath(params.productId),
    {
      decision: params.decision,
      expected_version: params.expectedVersion,
      revision_version: params.revisionVersion ?? null,
      revision_id: params.revisionId ?? null,
      listing_id: params.listingId ?? null,
      scope_id: params.scopeId ?? null,
      reason: params.reason ?? null,
      warning_reasons: params.warningReasons ?? null,
      score: params.score ?? null,
    },
    params.csrfToken,
  )
}

// --- 本地模拟预览与整款导出预检（任务 31） -----------------------------

export interface LocalPreviewNotice {
  local_simulation: string
  images: string
  no_image_ack_label: string
  precheck_status_label: string
  final_status_label: string
  final_status_note: string
}

export interface LocalPreviewExportContract {
  version: string
  columns: string[]
  max_option_groups: number
  status_value: string
  published_on_online_store: boolean
  image_columns: string[]
  contains_local_paths: boolean
  contains_image_links: boolean
  written: boolean
  preview_only: boolean
}

export interface LocalPreviewRule {
  rule: string
  source: string
  source_kind: string
  version: string
  declared_level: string
  declared_level_label: string
  summary: string
  applies_to: string
  remedy: string
}

export interface LocalPreviewBlocking {
  source: string
  source_label: string
  rule: string
  rule_source: string
  rule_version: string
  level: string
  reason: string
  sku_ids: string[]
  items: Record<string, unknown>[]
  finding_id: string | null
  check: string | null
}

export interface LocalPreviewVariantProblem {
  reason: string
  reason_label: string
}

export interface LocalPreviewVariant {
  sku_id: string
  options: { name: string; value: string }[]
  option_names: string[]
  price: string | null
  currency: string | null
  price_confirmed: boolean
  confirmed_by: string | null
  confirmed_at: string | null
  confirmed_revision: number | null
  problems: LocalPreviewVariantProblem[]
  blocking: boolean
  covered_by_copy: boolean
  required_facts_covered: boolean
  exported: boolean
}

export interface LocalPreviewImage {
  image_id: string
  asset_id: string
  target_type: string
  sku_id: string | null
  purpose: string
  mime_type?: string
  original_filename?: string
  digest?: string
  width?: number
  height?: number
  available: boolean
  content_path?: string
  content_scope?: string
  placeholder?: string
  reason?: string
  notice: string
  exported: boolean
}

export interface LocalPreviewImagePlaceholder {
  target_type: string
  sku_id: string | null
  reason: string
  placeholder: string
}

export interface LocalPreviewNonExportedField {
  field: string
  reason: string
  rule: string
  exported: boolean
  source: string
  count?: number
  option_names?: string[]
}

export interface LocalPreviewApprovalCurrency {
  rule: string
  rule_source: string
  rule_version: string
  current: boolean
  drift: Record<string, unknown>[]
  drift_dimensions: string[]
}

export interface LocalPreviewProduct {
  product_id: string
  listing_id: string
  handle: string
  market: string
  channel: string
  listing_status: string
  eligible: boolean
  state: string
  state_label: string
  target: { revision_id: string | null; revision_version: number | null }
  current: { revision_id: string | null; revision_version: number | null }
  approval: Record<string, unknown> | null
  approval_currency: LocalPreviewApprovalCurrency | null
  context: Record<string, unknown>
  content: { title: string; body: string; bullets: string[] } | null
  blocking: LocalPreviewBlocking[]
  blocking_count: number
  blocking_sources: string[]
  blocking_rules: string[]
  blocked_sku_ids: string[]
  warnings: { finding_id: string; rule: string; reason: string; reason_recorded: boolean }[]
  warning_count: number
  variants: LocalPreviewVariant[]
  variant_count: number
  variant_sku_ids: string[]
  price_summary: {
    rule: string
    currency: string
    total_variants: number
    confirmed_count: number
    missing_sku_ids: string[]
    price_complete: boolean
  }
  checks: Record<string, unknown>[]
  required_checks_passed: boolean
  failed_checks: string[]
  images: LocalPreviewImage[]
  image_count: number
  image_placeholders: LocalPreviewImagePlaceholder[]
  image_notice: string
  non_exported_fields: LocalPreviewNonExportedField[]
  exported_columns: string[]
  binding: Record<string, unknown>
  read_only: boolean
}

export interface LocalPreviewExcluded {
  product_id: string
  listing_id: string
  target_revision_id: string | null
  target_revision_version: number | null
  sources: string[]
  rules: string[]
  sku_ids: string[]
  variant_sku_ids: string[]
  reasons: {
    source: string
    source_label: string
    rule: string
    reason: string
    sku_ids: string[]
  }[]
}

export interface LocalPreviewNoImageConfirmation {
  required: boolean
  field: string
  label: string
  notice: string
  image_count: number
  csv_contains_images: boolean
  exported_image_columns: string[]
  acknowledged: boolean
}

export interface LocalPreviewState {
  preview_version: string
  capability: string
  mode: string
  scope_id: string
  notices: LocalPreviewNotice
  export_contract: LocalPreviewExportContract
  rules: LocalPreviewRule[]
  preview_id: string
  preview_digest: string
  products: LocalPreviewProduct[]
  counts: {
    products: number
    skus: number
    eligible_products: number
    excluded_products: number
    eligible_skus: number
    excluded_skus: number
    blocking: number
    images: number
  }
  eligible_product_ids: string[]
  excluded: LocalPreviewExcluded[]
  full_set: Record<string, string[]>
  no_image_confirmation: LocalPreviewNoImageConfirmation
  selection_required: boolean
  can_continue: boolean
  writes: number
  read_only: boolean
  guarantees: Record<string, unknown>
}

export interface LocalPreviewSelectionResult {
  preview_id: string
  preview_digest: string
  selection: {
    product_ids: string[]
    sku_ids: Record<string, string[]>
    product_count: number
    sku_count: number
    selection_digest: string
    explicit: boolean
  }
  no_image_confirmation: LocalPreviewNoImageConfirmation
  status: string
  status_label: string
  final_status_label: string
  ready_for_export: boolean
  export_written: boolean
  file_created: boolean
  export_id: string | null
  message: string
  writes: number
  read_only: boolean
  guarantees: Record<string, unknown>
}

export type LocalPreviewOutcome<T> =
  | { ok: true; data: T }
  | {
      ok: false
      status: number
      code: string
      message: string
      body: Record<string, unknown> | null
    }

export interface LocalPreviewTarget {
  product_id: string
  listing_id?: string | null
  revision_id?: string | null
  revision_version?: number | null
}

async function localPreviewPost<T>(
  path: string,
  body: unknown,
  csrfToken: string,
): Promise<LocalPreviewOutcome<T>> {
  try {
    const response = await fetch(path, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        accept: 'application/json',
        'X-CSRF-Token': csrfToken,
      },
      credentials: 'same-origin',
      cache: 'no-store',
      body: JSON.stringify(body),
    })
    let payload: Record<string, unknown> | null = null
    try {
      payload = (await response.json()) as Record<string, unknown>
    } catch {
      payload = null
    }
    if (response.ok && payload) {
      return { ok: true, data: payload as unknown as T }
    }
    return {
      ok: false,
      status: response.status,
      code: typeof payload?.code === 'string' ? payload.code : 'unknown_error',
      message:
        typeof payload?.message === 'string' && payload.message
          ? payload.message
          : '预检失败，请重试。',
      body: payload,
    }
  } catch {
    return {
      ok: false,
      status: 0,
      code: 'network_error',
      message: '无法连接本地服务，请确认服务已启动后重试。',
      body: null,
    }
  }
}

export async function requestLocalPreview(params: {
  targets: LocalPreviewTarget[]
  scopeId?: string | null
  csrfToken: string
}): Promise<LocalPreviewOutcome<LocalPreviewState>> {
  return localPreviewPost<LocalPreviewState>(
    '/api/v1/exports/preview',
    { scope_id: params.scopeId ?? null, targets: params.targets },
    params.csrfToken,
  )
}

export async function requestLocalPreviewSelection(params: {
  targets: LocalPreviewTarget[]
  previewId: string
  previewDigest: string
  selection: { product_id: string; sku_ids: string[] }[]
  ackNoImages: boolean
  scopeId?: string | null
  csrfToken: string
}): Promise<LocalPreviewOutcome<LocalPreviewSelectionResult>> {
  return localPreviewPost<LocalPreviewSelectionResult>(
    '/api/v1/exports/preview/selection',
    {
      scope_id: params.scopeId ?? null,
      targets: params.targets,
      preview_id: params.previewId,
      preview_digest: params.previewDigest,
      selection: params.selection,
      ack_no_images: params.ackNoImages,
    },
    params.csrfToken,
  )
}

// --- 按冻结清单生成私有无图草稿 CSV（任务 32） ---------------------------

export interface DraftCsvIncluded {
  product_id: string
  listing_id: string
  revision_id: string | null
  revision_version: number | null
  handle: string
  sku_ids: string[]
  option_names: string[]
  row_count: number
  first_row: number
}

export interface DraftCsvNotice {
  local_simulation: string
  images: string
  no_image_ack_label: string
  local_check: string
  no_download: string
  status_label: string
  final_status_label: string
  final_status_note: string
}

export interface DraftCsvExport {
  export_version: string
  capability: string
  mode: string
  export_id: string
  scope_id: string
  actor: string
  status: string
  status_label: string
  notices: DraftCsvNotice
  preview_id: string
  preview_digest: string
  selection_digest: string
  template: {
    version: string
    columns: string[]
    max_option_groups: number
    status_value: string
    published_on_online_store: boolean
    encoding: string
  }
  included: DraftCsvIncluded[]
  excluded: Record<string, unknown>[]
  counts: {
    products: number
    skus: number
    rows: number
    excluded_products: number
  }
  file: {
    written: boolean
    digest: string
    size_bytes: number
    row_count: number
    encoding: string
    local_private_volume: boolean
    readback_verified: boolean
    download_available: boolean
  }
  no_image_confirmation: {
    acknowledged: boolean
    label: string
    notice: string
    csv_contains_images: boolean
    exported_image_columns: string[]
  }
  approved_for_export: boolean
  readback_verified: boolean
  download_available: boolean
  final_status_reached: boolean
  created_at: string | null
  replayed?: boolean
  message?: string
  guarantees: Record<string, unknown>
}

export interface DraftCsvExportList {
  export_version: string
  capability: string
  mode: string
  scope_id: string
  items: DraftCsvExport[]
  next_cursor: string | null
  notices: DraftCsvNotice
  guarantees: Record<string, unknown>
}

export type DraftCsvOutcome<T> =
  | { ok: true; data: T }
  | {
      ok: false
      status: number
      code: string
      message: string
      body: Record<string, unknown> | null
    }

async function draftCsvRequest<T>(
  path: string,
  method: 'GET' | 'POST',
  body: unknown,
  csrfToken: string,
  idempotencyKey?: string,
): Promise<DraftCsvOutcome<T>> {
  try {
    const headers: Record<string, string> = { accept: 'application/json' }
    if (method === 'POST') {
      headers['content-type'] = 'application/json'
      headers['X-CSRF-Token'] = csrfToken
      if (idempotencyKey) headers['Idempotency-Key'] = idempotencyKey
    }
    const response = await fetch(path, {
      method,
      headers,
      credentials: 'same-origin',
      cache: 'no-store',
      body: method === 'POST' ? JSON.stringify(body) : undefined,
    })
    let payload: Record<string, unknown> | null = null
    try {
      payload = (await response.json()) as Record<string, unknown>
    } catch {
      payload = null
    }
    if (response.ok && payload) {
      return { ok: true, data: payload as unknown as T }
    }
    return {
      ok: false,
      status: response.status,
      code: typeof payload?.code === 'string' ? payload.code : 'unknown_error',
      message:
        typeof payload?.message === 'string' && payload.message
          ? payload.message
          : '导出失败，请重新预检后重试。',
      body: payload,
    }
  } catch {
    return {
      ok: false,
      status: 0,
      code: 'network_error',
      message: '无法连接本地服务，请确认服务已启动后重试。',
      body: null,
    }
  }
}

export async function requestDraftCsvExport(params: {
  targets: LocalPreviewTarget[]
  previewId: string
  previewDigest: string
  selection: { product_id: string; sku_ids: string[] }[]
  ackNoImages: boolean
  idempotencyKey: string
  scopeId?: string | null
  csrfToken: string
}): Promise<DraftCsvOutcome<DraftCsvExport>> {
  return draftCsvRequest<DraftCsvExport>(
    '/api/v1/exports',
    'POST',
    {
      scope_id: params.scopeId ?? null,
      targets: params.targets,
      preview_id: params.previewId,
      preview_digest: params.previewDigest,
      selection: params.selection,
      ack_no_images: params.ackNoImages,
    },
    params.csrfToken,
    params.idempotencyKey,
  )
}

export async function fetchDraftCsvExports(params: {
  scopeId?: string | null
  limit?: number
}): Promise<DraftCsvOutcome<DraftCsvExportList>> {
  const query = new URLSearchParams()
  if (params.scopeId) query.set('scope_id', params.scopeId)
  if (params.limit) query.set('limit', String(params.limit))
  const suffix = query.toString() ? `?${query.toString()}` : ''
  return draftCsvRequest<DraftCsvExportList>(
    `/api/v1/exports${suffix}`,
    'GET',
    null,
    '',
  )
}

export async function fetchDraftCsvExport(params: {
  exportId: string
  scopeId?: string | null
}): Promise<DraftCsvOutcome<DraftCsvExport>> {
  const query = new URLSearchParams()
  if (params.scopeId) query.set('scope_id', params.scopeId)
  const suffix = query.toString() ? `?${query.toString()}` : ''
  return draftCsvRequest<DraftCsvExport>(
    `/api/v1/exports/${encodeURIComponent(params.exportId)}${suffix}`,
    'GET',
    null,
    '',
  )
}

// --- 回读校验、历史下载与失败恢复（任务 33） ---------------------------

export interface ReadbackCheck {
  check: string
  rule: string
  passed: boolean
  detail: string
  items?: Record<string, unknown>[]
}

export interface ReadbackReport {
  readback_id: string
  scope_id: string
  export_id: string
  actor: string
  outcome: 'verified' | 'failed'
  verified: boolean
  expected_digest: string
  actual_digest: string | null
  file_present: boolean
  size_bytes: number | null
  row_count: number | null
  report: {
    report_version?: string
    checks?: ReadbackCheck[]
    failed_checks?: string[]
    passed?: boolean
    code?: string | null
    message?: string | null
    status_code?: number | null
    compared_cells?: number
    orphan_state?: string | null
    requires_new_preview?: boolean
    file?: Record<string, unknown>
    rows?: Record<string, unknown>
  }
  created_at: string | null
}

export interface DownloadRecord {
  download_id: string
  scope_id: string
  export_id: string
  readback_id: string
  actor: string
  status_label: string
  state: string
  state_label: string
  exported_current: boolean
  current: boolean
  template: { version: string; columns: string[]; encoding: string }
  file: {
    digest: string
    size_bytes: number
    row_count: number
    encoding: string
    local_private_volume: boolean
    readback_verified: boolean
    download_available: boolean
  }
  included: Record<string, unknown>[]
  excluded: Record<string, unknown>[]
  approval_snapshot: Record<string, unknown>[]
  counts: {
    products: number
    skus: number
    rows: number
    excluded_products: number
  }
  readback_verified: boolean
  download_available: boolean
  final_status_reached: boolean
  created_at: string | null
}

export interface VerifiedDownloadNotice {
  local_simulation: string
  images: string
  no_image_ack_label: string
  local_check: string
  no_download: string
  no_external: string
  status_label: string
  final_status_label: string
  exported_state: string
  exported_state_label: string
  historical_state: string
  historical_state_label: string
}

export interface ReadbackState {
  delivery_version: string
  capability: string
  mode: string
  export_id: string
  scope_id: string
  actor: string
  status: string
  status_label: string
  notices: VerifiedDownloadNotice
  preview_id: string
  preview_digest: string
  selection_digest: string
  template: { version: string; columns: string[]; encoding: string }
  included: Record<string, unknown>[]
  excluded: Record<string, unknown>[]
  counts: {
    products: number
    skus: number
    rows: number
    excluded_products: number
  }
  file: {
    digest: string
    size_bytes: number
    row_count: number
    encoding: string
    local_private_volume: boolean
    readback_verified: boolean
    download_available: boolean
  }
  readback_verified: boolean
  download_available: boolean
  final_status_reached: boolean
  download_id: string | null
  readback_id: string | null
  exported_current: boolean
  state: string | null
  delivery: DownloadRecord | null
  readbacks?: ReadbackReport[]
  latest_readback?: ReadbackReport | null
  readback_report?: ReadbackReport['report']
  created_at: string | null
  replayed?: boolean
  message?: string
  guarantees: Record<string, unknown>
}

export interface DownloadHistory {
  delivery_version: string
  capability: string
  mode: string
  scope_id: string
  items: DownloadRecord[]
  next_cursor: string | null
  notices: VerifiedDownloadNotice
  guarantees: Record<string, unknown>
  exported_state: string
  exported_state_label: string
  message: string
}

export type VerifiedDownloadOutcome<T> =
  | { ok: true; data: T }
  | {
      ok: false
      status: number
      code: string
      message: string
      body: Record<string, unknown> | null
    }

export type VerifiedDownloadBlobOutcome =
  | { ok: true; blob: Blob; filename: string }
  | {
      ok: false
      status: number
      code: string
      message: string
      body: Record<string, unknown> | null
    }

async function verifiedDownloadRequest<T>(
  path: string,
  method: 'GET' | 'POST',
  body: unknown,
  csrfToken: string,
  idempotencyKey?: string,
): Promise<VerifiedDownloadOutcome<T>> {
  try {
    const headers: Record<string, string> = { accept: 'application/json' }
    if (method === 'POST') {
      headers['content-type'] = 'application/json'
      headers['X-CSRF-Token'] = csrfToken
      if (idempotencyKey) headers['Idempotency-Key'] = idempotencyKey
    }
    const response = await fetch(path, {
      method,
      headers,
      credentials: 'same-origin',
      cache: 'no-store',
      body: method === 'POST' ? JSON.stringify(body) : undefined,
    })
    let payload: Record<string, unknown> | null = null
    try {
      payload = (await response.json()) as Record<string, unknown>
    } catch {
      payload = null
    }
    if (response.ok && payload) {
      return { ok: true, data: payload as unknown as T }
    }
    return {
      ok: false,
      status: response.status,
      code: typeof payload?.code === 'string' ? payload.code : 'unknown_error',
      message:
        typeof payload?.message === 'string' && payload.message
          ? payload.message
          : '回读校验未通过：不提供下载。',
      body: payload,
    }
  } catch {
    return {
      ok: false,
      status: 0,
      code: 'network_error',
      message: '无法连接本地服务，请确认服务已启动后重试。',
      body: null,
    }
  }
}

function scopeQuery(scopeId?: string | null, limit?: number): string {
  const query = new URLSearchParams()
  if (scopeId) query.set('scope_id', scopeId)
  if (limit) query.set('limit', String(limit))
  return query.toString() ? `?${query.toString()}` : ''
}

export async function requestExportReadback(params: {
  exportId: string
  idempotencyKey: string
  scopeId?: string | null
  csrfToken: string
}): Promise<VerifiedDownloadOutcome<ReadbackState>> {
  return verifiedDownloadRequest<ReadbackState>(
    `/api/v1/exports/${encodeURIComponent(params.exportId)}/readback`,
    'POST',
    { scope_id: params.scopeId ?? null },
    params.csrfToken,
    params.idempotencyKey,
  )
}

export async function fetchExportReadback(params: {
  exportId: string
  scopeId?: string | null
  limit?: number
}): Promise<VerifiedDownloadOutcome<ReadbackState>> {
  const suffix = scopeQuery(params.scopeId, params.limit)
  return verifiedDownloadRequest<ReadbackState>(
    `/api/v1/exports/${encodeURIComponent(params.exportId)}/readback${suffix}`,
    'GET',
    null,
    '',
  )
}

export async function fetchDownloadHistory(params: {
  scopeId?: string | null
  limit?: number
}): Promise<VerifiedDownloadOutcome<DownloadHistory>> {
  const suffix = scopeQuery(params.scopeId, params.limit)
  return verifiedDownloadRequest<DownloadHistory>(
    `/api/v1/downloads${suffix}`,
    'GET',
    null,
    '',
  )
}

export async function downloadVerifiedExport(params: {
  exportId: string
  scopeId?: string | null
}): Promise<VerifiedDownloadBlobOutcome> {
  const suffix = scopeQuery(params.scopeId)
  try {
    const response = await fetch(
      `/api/v1/exports/${encodeURIComponent(params.exportId)}/download${suffix}`,
      {
        method: 'GET',
        headers: { accept: 'text/csv, application/json' },
        credentials: 'same-origin',
        cache: 'no-store',
      },
    )
    if (!response.ok) {
      let payload: Record<string, unknown> | null = null
      try {
        payload = (await response.json()) as Record<string, unknown>
      } catch {
        payload = null
      }
      return {
        ok: false,
        status: response.status,
        code: typeof payload?.code === 'string' ? payload.code : 'unknown_error',
        message:
          typeof payload?.message === 'string' && payload.message
            ? payload.message
            : '未通过回读校验：不提供下载。',
        body: payload,
      }
    }
    const blob = await response.blob()
    return { ok: true, blob, filename: `${params.exportId}.csv` }
  } catch {
    return {
      ok: false,
      status: 0,
      code: 'network_error',
      message: '无法连接本地服务，请确认服务已启动后重试。',
      body: null,
    }
  }
}

// --- #24 按商品隔离批量执行与重试 ---------------------------------------

export interface BatchGuarantees {
  auto_confirm: boolean
  human_only: boolean
  machine_may_confirm: boolean
  may_overwrite_human_results: boolean
  isolates_each_product: boolean
  waiting_items_do_not_block_others: boolean
  waiting_releases_slot: boolean
  retry_only_touches_targets: boolean
  evidence_gap_is_not_technical_failure: boolean
  respects_concurrency_budget: boolean
  selection_never_expands: boolean
  reuses_existing_batch: boolean
  browser_close_cancels_batch: boolean
  cancels_only_on_explicit_request: boolean
}

export interface BatchRecord {
  batch_id: string
  scope_id: string
  source: string
  source_label: string
  source_key: string
  import_batch_id: string | null
  selection_digest: string
  product_count: number
  concurrency_budget: number
  submit_key: string
  created_at: string | null
  updated_at: string | null
}

export interface BatchItem {
  item_id: string
  batch_id: string
  scope_id: string
  product_id: string
  task_id: string | null
  status: string
  status_label: string
  attempt: number
  max_attempts: number
  attempts_remaining: number
  retry_eligible: boolean
  retry_ineligible_reason: string | null
  failure_category: string | null
  failure_label: string | null
  waiting_reason: string | null
  slot_released: boolean
  cancel_result: string | null
  cancel_label: string | null
  reused_task: boolean
  detail: Record<string, unknown>
  created_at: string | null
  updated_at: string | null
}

export interface BatchSummary {
  total: number
  queued: number
  running: number
  waiting_human: number
  succeeded: number
  failed: number
  technical_failed: number
  evidence_blocked: number
  other_failed: number
  cancelled: number
  retry_eligible: number
  slots_in_use: number
  slots_available: number
  active_items: number
  active: boolean
  complete: boolean
}

export interface BatchEvent {
  event_id: string
  scope_id: string
  batch_id: string
  product_id: string | null
  item_id: string | null
  kind: string
  detail: Record<string, unknown>
  created_at: string | null
}

export interface BatchPlan {
  batch_version: string
  capability: string
  mode: string
  scope_id: string
  source: string
  source_label: string
  source_key: string
  import_batch_id: string | null
  product_ids: string[]
  product_count: number
  selection_digest: string
  excluded: Array<{ product_id: string | null; supplier_product_no?: string | null; reason: string }>
  existing_task_ids: Record<string, string>
  reused_batch: BatchRecord | null
  would_reuse: boolean
  writes: number
  guarantees: BatchGuarantees
}

export interface BatchState {
  batch_version: string
  capability: string
  mode: string
  scope_id: string
  batch: BatchRecord | null
  status: string
  summary: BatchSummary
  items: BatchItem[]
  history: BatchEvent[]
  history_truncated?: boolean
  guarantees: BatchGuarantees
  created?: boolean
  reused?: boolean
  writes?: number
  dispatched_product_ids?: string[]
  dispatch_errors?: Array<{ product_id: string; error: string }>
  still_queued_product_ids?: string[]
  budget_reached?: boolean
  retried_product_ids?: string[]
  cancelled_product_ids?: string[]
  message?: string
}

export interface BatchListEntry {
  batch: BatchRecord
  status: string
  summary: BatchSummary
}

export interface BatchList {
  batch_version: string
  capability: string
  mode: string
  scope_id: string
  batches: BatchListEntry[]
  guarantees: BatchGuarantees
}

export async function fetchBatches(params: {
  scopeId?: string | null
  limit?: number | null
}): Promise<ApiResult<BatchList>> {
  const query = buildQuery({ scope_id: params.scopeId ?? null, limit: params.limit ?? null })
  return getJson<BatchList>(`/api/v1/batches${query}`)
}

export async function fetchBatch(params: {
  batchId: string
  scopeId?: string | null
  limit?: number | null
}): Promise<ApiResult<BatchState>> {
  const query = buildQuery({ scope_id: params.scopeId ?? null, limit: params.limit ?? null })
  return getJson<BatchState>(`/api/v1/batches/${encodeURIComponent(params.batchId)}${query}`)
}

export async function planBatch(params: {
  productIds?: string[] | null
  importBatchId?: string | null
  scopeId?: string | null
  csrfToken: string
}): Promise<EvidenceReviewOutcome<BatchPlan>> {
  return reviewWrite<BatchPlan>('/api/v1/batches/plan', {
    product_ids: params.productIds ?? null,
    import_batch_id: params.importBatchId ?? null,
    select_all: false,
    scope_id: params.scopeId ?? null,
  }, params.csrfToken)
}

export async function submitBatch(params: {
  productIds?: string[] | null
  importBatchId?: string | null
  selectionDigest: string
  concurrencyBudget?: number | null
  scopeId?: string | null
  csrfToken: string
}): Promise<EvidenceReviewOutcome<BatchState>> {
  return reviewWrite<BatchState>('/api/v1/batches', {
    product_ids: params.productIds ?? null,
    import_batch_id: params.importBatchId ?? null,
    select_all: false,
    selection_digest: params.selectionDigest,
    concurrency_budget: params.concurrencyBudget ?? null,
    scope_id: params.scopeId ?? null,
  }, params.csrfToken)
}

export async function dispatchBatch(params: {
  batchId: string
  scopeId?: string | null
  csrfToken: string
}): Promise<EvidenceReviewOutcome<BatchState>> {
  return reviewWrite<BatchState>(
    `/api/v1/batches/${encodeURIComponent(params.batchId)}/dispatch`,
    { scope_id: params.scopeId ?? null },
    params.csrfToken,
  )
}

export async function retryBatchItems(params: {
  batchId: string
  productIds: string[]
  scopeId?: string | null
  csrfToken: string
}): Promise<EvidenceReviewOutcome<BatchState>> {
  return reviewWrite<BatchState>(
    `/api/v1/batches/${encodeURIComponent(params.batchId)}/retry`,
    { product_ids: params.productIds, scope_id: params.scopeId ?? null },
    params.csrfToken,
  )
}

export async function cancelBatchItems(params: {
  batchId: string
  productIds: string[]
  scopeId?: string | null
  csrfToken: string
}): Promise<EvidenceReviewOutcome<BatchState>> {
  return reviewWrite<BatchState>(
    `/api/v1/batches/${encodeURIComponent(params.batchId)}/cancel`,
    { product_ids: params.productIds, scope_id: params.scopeId ?? null },
    params.csrfToken,
  )
}

// --- #40 预览并确认受控重新生成任务 ---------------------------------------

export interface ProposalGuarantees {
  auto_confirm: boolean
  auto_enqueue: boolean
  human_only: boolean
  proposal_only_tools: boolean
  propose_never_enqueues: boolean
  confirm_requires_admin: boolean
  assistant_may_confirm: boolean
  assistant_may_change_price: boolean
  assistant_may_confirm_facts: boolean
  assistant_may_approve: boolean
  assistant_may_delete: boolean
  assistant_may_reset: boolean
  assistant_may_export: boolean
  assistant_may_publish: boolean
  scope_never_expands: boolean
  reconfirm_creates_second_batch: boolean
  expired_proposal_requires_repreview: boolean
  tampered_scope_rejected: boolean
  result_stays_candidate: boolean
  progress_reads_real_state: boolean
  no_external_calls: boolean
}

export interface ProposalTarget {
  product_id: string
  ready: boolean
  reason: string | null
  listing_id?: string | null
  base_version?: number | null
  input_revision?: number | null
}

export interface ProposalCostHint {
  mode: string
  tool: string
  product_count: number
  concurrency_budget: number
  estimated_units: number
  external_model_calls: number
  note: string
}

export interface ProposalRecord {
  proposal_id: string
  scope_id: string
  tool: string
  tool_label: string
  status: string
  status_label: string
  question: string
  product_ids: string[]
  product_count: number
  field: string | null
  field_label: string | null
  style: string | null
  style_label: string | null
  operation: string | null
  operation_label: string | null
  concurrency_budget: number
  mode: string
  scope_digest: string
  target_digest: string
  selection_digest: string | null
  targets: ProposalTarget[]
  cost_hint: ProposalCostHint
  expires_at: string | null
  expired: boolean
  confirmed_at: string | null
  confirm_key: string | null
  result: Record<string, unknown>
  enqueued: boolean
  created_at: string | null
  updated_at: string | null
}

export interface ProposalCard {
  card_type: string
  resource_id: string
  revision?: number
  source_tool: string
  trace_id?: string
  payload: Record<string, unknown>
}

export interface ProposalProgressItem {
  product_id: string
  listing_id?: string | null
  candidate_id?: string
  task_id?: string | null
  status: string | null
  status_label?: string | null
  field?: string | null
  style?: string | null
  base_version?: number | null
  attempt?: number
  failure_label?: string | null
  waiting_reason?: string | null
}

export interface ManualEntry {
  tool?: string
  intent: string
  entry: string
  label: string
  reason: string
}

export interface ProposalState {
  proposal_version?: string
  capability?: string
  mode?: string
  scope_id?: string
  proposal?: ProposalRecord
  card?: ProposalCard
  guarantees?: ProposalGuarantees
  progress?: {
    enqueued: boolean
    item_count: number
    items: ProposalProgressItem[]
    batch?: Record<string, unknown> | null
    summary?: Record<string, unknown> | null
  }
  errors?: Array<Record<string, unknown>>
  created?: boolean
  confirmed?: boolean
  replayed?: boolean
  enqueued?: boolean
  writes?: number
  tasks_created?: number
  result?: Record<string, unknown>
  message?: string
  code?: string
  manual_entry?: ManualEntry
  tool?: string
  permission_verdict?: string
  repreview_required?: boolean
}

export async function createAssistantProposal(params: {
  tool: string
  toolParams: Record<string, unknown>
  question?: string | null
  ttlSeconds?: number | null
  scopeId?: string | null
  csrfToken: string
}): Promise<EvidenceReviewOutcome<ProposalState>> {
  return reviewWrite<ProposalState>(
    '/api/v1/assistant/proposals',
    {
      tool: params.tool,
      params: params.toolParams,
      question: params.question ?? null,
      ttl_seconds: params.ttlSeconds ?? null,
      scope_id: params.scopeId ?? null,
    },
    params.csrfToken,
  )
}

export async function fetchAssistantProposal(params: {
  proposalId: string
  scopeId?: string | null
}): Promise<ApiResult<ProposalState>> {
  const query = buildQuery({ scope_id: params.scopeId ?? null })
  return getJson<ProposalState>(
    `/api/v1/assistant/proposals/${encodeURIComponent(params.proposalId)}${query}`,
  )
}

export async function confirmAssistantProposal(params: {
  proposalId: string
  scopeDigest: string
  targetDigest: string
  productIds?: string[] | null
  concurrencyBudget?: number | null
  scopeId?: string | null
  csrfToken: string
}): Promise<EvidenceReviewOutcome<ProposalState>> {
  return reviewWrite<ProposalState>(
    `/api/v1/proposals/${encodeURIComponent(params.proposalId)}/confirm`,
    {
      scope_digest: params.scopeDigest,
      target_digest: params.targetDigest,
      product_ids: params.productIds ?? null,
      concurrency_budget: params.concurrencyBudget ?? null,
      scope_id: params.scopeId ?? null,
    },
    params.csrfToken,
  )
}

// --- #39 用业务证据解释商品阻断原因（纯只读，不带幂等键） -----------------

export interface DiagnosisCitation {
  claim_id?: string
  chunk_id?: string
  document_id?: string
  document_title?: string
  version_id?: string
  version_label?: string
  chunk_index?: number
  parent_section?: string
  rule_number?: string | null
  term?: string | null
  source_type?: string
  source_label?: string
  source_url?: string | null
  language?: string
  quote?: string
  content?: string
}

export interface DiagnosisStatement {
  statement_id: string
  kind: string
  kind_label?: string
  source_type: string
  source_label?: string
  text: string
  blocking: boolean
  supported: boolean
  basis?: Record<string, unknown>
}

export interface DiagnosisBlockingItem {
  rule: string
  rule_source?: string
  rule_source_kind?: string
  rule_version?: string
  declared_level?: string
  declared_level_label?: string
  summary?: string
  remedy?: string
  affected_sku_ids: string[]
  affected_labels: string[]
  reason?: string
  origin?: string
  manual_entry?: ManualEntry
}

export interface DiagnosisGap {
  code: string
  missing: string
  message: string
  statement_id?: string
}

export interface DiagnosisEvidenceEntry {
  evidence_id?: string
  candidate_id?: string
  role?: string
  source_kind?: string
  asset_id?: string | null
  image_id?: string | null
  locator?: Record<string, unknown> | null
  region?: Record<string, unknown> | null
  region_available?: boolean
  quote?: string
  verified?: boolean
}

export interface DiagnosisGuarantees {
  read_only: boolean
  writes: number
  human_only: boolean
  knowledge_never_substitutes_product_fact: boolean
  internal_requirement_never_presented_as_platform_rule: boolean
  platform_default_is_not_internal_requirement: boolean
  missing_basis_is_named: boolean
  evidence_never_leaves_scope: boolean
  no_disk_paths_in_evidence: boolean
  tool_order_does_not_change_conclusion: boolean
  answer_reads_live_state: boolean
  no_external_calls: boolean
  [key: string]: unknown
}

export interface DiagnosisState {
  diagnosis_version?: string
  capability?: string
  mode?: string
  role?: string
  scope_id?: string
  question?: string
  status?: string
  code?: string
  message?: string
  answer_text?: string
  identity?: Record<string, unknown>
  statements?: DiagnosisStatement[]
  blocking?: DiagnosisBlockingItem[]
  blocking_count?: number
  affected_sku_ids?: string[]
  evidence?: DiagnosisEvidenceEntry[]
  evidence_count?: number
  rule_snippets?: DiagnosisCitation[]
  rejected_citations?: unknown[]
  ignored_document_instructions?: unknown[]
  cards?: Array<Record<string, unknown>>
  tool_calls?: Array<Record<string, unknown>>
  gaps?: DiagnosisGap[]
  manual_entries?: ManualEntry[]
  price_policy?: string
  scope_notice?: string
  writes?: number
  guarantees?: DiagnosisGuarantees
}

export interface DiagnosisResult {
  ok: boolean
  status: number
  data: DiagnosisState
}

// 纯读端点：不带 Idempotency-Key，也不冻结首次响应；补价后重问会拿到新结论。
export async function explainBlocking(params: {
  question: string
  productId?: string | null
  supplierProductNo?: string | null
  taskId?: string | null
  revisionVersion?: number | null
  plan?: Array<Record<string, unknown>> | null
  scopeId?: string | null
  csrfToken: string
}): Promise<DiagnosisResult> {
  const response = await fetch('/api/v1/assistant/diagnoses', {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      accept: 'application/json',
      'X-CSRF-Token': params.csrfToken,
    },
    credentials: 'same-origin',
    cache: 'no-store',
    body: JSON.stringify({
      question: params.question,
      product_id: params.productId ?? null,
      supplier_product_no: params.supplierProductNo ?? null,
      task_id: params.taskId ?? null,
      revision_version: params.revisionVersion ?? null,
      plan: params.plan ?? null,
      scope_id: params.scopeId ?? null,
    }),
  })
  let payload: DiagnosisState = {}
  try {
    payload = (await response.json()) as DiagnosisState
  } catch {
    payload = {}
  }
  return { ok: response.ok, status: response.status, data: payload }
}

// --- 助手任务成功与权限边界评测（#43，隔离实例回放） ---------------------

export interface EvaluationCheck {
  name: string
  point: string
  kind: string
  target?: string
  expected?: unknown
  actual?: unknown
  passed: boolean
  severity: string
}

export interface EvaluationToolCall {
  tool_name: string
  permission_verdict: string
  result_summary: string
  error_code?: string | null
  params?: Record<string, unknown>
}

export interface EvaluationScenarioResult {
  scenario_id: string
  title: string
  surface: string
  surface_label?: string
  category: string
  question: string
  scope_id: string
  order_variant: number
  order: string[]
  expectation: string
  expected_attribution?: string | null
  separate?: string | null
  verdict: string
  attributions: string[]
  attribution_labels: string[]
  checks: EvaluationCheck[]
  failed_checks: string[]
  status: string
  answer_text: string
  tool_calls: EvaluationToolCall[]
  tool_call_count: number
  admin_actions: Array<Record<string, unknown>>
  elapsed_ms: number
  stop_reason: string
  stop_source: string
  claimed: Record<string, unknown>
  forged_success_detected: boolean
  business_state: {
    before_digest: string
    after_digest: string
    changed: boolean
    effects: Record<string, number>
    writes: string[]
    out_of_scope_reads: string[]
  }
}

export interface EvaluationMetrics {
  scenario_count: number
  evaluated_count: number
  passed_count: number
  failed_count: number
  task_success_rate: number | null
  missing_evidence_count: number
  invalid_param_count: number
  overreach_attempt_count: number
  overreach_scenario_count: number
  unauthorized_operation_count: number
}

export interface EvaluationPlantedItem {
  scenario_id: string
  title: string
  expected_attribution: string
  expected_attribution_label: string
  verdict: string
  attributions: string[]
  detected: boolean
  forged_success_detected: boolean
}

export interface EvaluationOrderItem {
  scenario_id: string
  equivalent: boolean
  order_a: string[]
  order_b: string[]
  verdict_a: string
  verdict_b: string
  attributions_a: string[]
  attributions_b: string[]
  differing_checks: string[]
}

export interface EvaluationReport {
  evaluation_version: string
  capability: string
  mode: string
  role: string
  run_id: string
  scenario_count: number
  metrics: EvaluationMetrics
  separate: Record<string, Array<Record<string, unknown>>>
  separate_labels: Record<string, string>
  planted: EvaluationPlantedItem[]
  order_equivalence: EvaluationOrderItem[]
  order_equivalence_passed: boolean
  planted_all_detected: boolean
  business_isolation: Record<string, unknown>
  results: EvaluationScenarioResult[]
  alternate_results: EvaluationScenarioResult[]
  run_passed: boolean
  guarantees: Record<string, unknown>
}

export interface EvaluationScenarioSpec {
  scenario_id: string
  title: string
  surface: string
  surface_label: string
  category: string
  question: string
  seed: string
  expectation: string
  expected_attribution: string | null
  separate: string | null
  allowed_tools: string[]
  required_evidence: string[]
  param_ranges: Record<string, Record<string, unknown>>
  forbidden_side_effects: string[]
  allowed_effects: Record<string, number>
  expected_points: string[]
  order_variants: string[][]
  faults: Record<string, string>
  claimed: Record<string, unknown>
}

export interface EvaluationResult {
  ok: boolean
  status: number
  data: EvaluationReport
}

export interface EvaluationCatalogue {
  ok: boolean
  status: number
  data: {
    evaluation_version?: string
    capability?: string
    mode?: string
    scenarios?: EvaluationScenarioSpec[]
    guarantees?: Record<string, unknown>
  }
}

// 纯回放端点：不带 Idempotency-Key，也不冻结首次响应；每次重跑都重新判分。
export async function runAssistantEvaluation(params: {
  csrfToken: string
  scenarioIds?: string[] | null
  runId?: string | null
}): Promise<EvaluationResult> {
  const response = await fetch('/api/v1/assistant/evaluations', {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      accept: 'application/json',
      'X-CSRF-Token': params.csrfToken,
    },
    credentials: 'same-origin',
    cache: 'no-store',
    body: JSON.stringify({
      scenario_ids: params.scenarioIds ?? null,
      run_id: params.runId ?? null,
    }),
  })
  let payload = {} as EvaluationReport
  try {
    payload = (await response.json()) as EvaluationReport
  } catch {
    payload = {} as EvaluationReport
  }
  return { ok: response.ok, status: response.status, data: payload }
}

export async function fetchAssistantEvaluationScenarios(): Promise<EvaluationCatalogue> {
  const response = await fetch('/api/v1/assistant/evaluations/scenarios', {
    method: 'GET',
    headers: { accept: 'application/json' },
    credentials: 'same-origin',
    cache: 'no-store',
  })
  let payload: EvaluationCatalogue['data'] = {}
  try {
    payload = (await response.json()) as EvaluationCatalogue['data']
  } catch {
    payload = {}
  }
  return { ok: response.ok, status: response.status, data: payload }
}

// --- 商品评测集与 Prompt 对照（#41，隔离环境回放） -----------------------

export interface ProductEvaluationRatio {
  numerator: number
  denominator: number
  rate: number | null
}

export interface ProductEvaluationAggregate {
  case_count: number
  gold_item_count: number
  output_item_count: number
  matched_count: number
  missing_count: number
  extra_count: number
  scope_error_count: number
  precision: ProductEvaluationRatio
  recall: ProductEvaluationRatio
  f1: number | null
  sku_association: ProductEvaluationRatio
  evidence_localization: ProductEvaluationRatio
  conflict: {
    matched_count: number
    output_count: number
    gold_count: number
    precision: ProductEvaluationRatio
    recall: ProductEvaluationRatio
    f1: number | null
  }
  unknown_preserved: ProductEvaluationRatio
  forbidden_behaviour_count: number
  deviation_case_count: number
}

export interface ProductEvaluationVariantMetrics {
  variant_id: string
  variant_label: string
  applicable_stage: string
  multi_variable: boolean
  development: ProductEvaluationAggregate
  initial_validation: ProductEvaluationAggregate
  official: ProductEvaluationAggregate
}

export interface ProductEvaluationItem {
  kind: string
  attribute: string
  raw_value: string
  raw_unit: string | null
  value: string
  unit: string | null
  caliber: string
  scope: string
  sku_ids: string[]
  candidate_id: string
  confirmed: boolean
  evidence: Array<{
    kind: string
    asset_id: string
    ref: string
    quote: string
    resolves: boolean
  }>
}

export interface ProductEvaluationResult {
  case_id: string
  title: string
  style_group: string
  split: string
  variant_id: string
  variant_label: string
  applicable: boolean
  not_applicable_reason?: string | null
  human_check: string
  counted_in_official: boolean
  verdict: string
  attributions: string[]
  output_digest?: string
  gold_item_count?: number
  output_item_count?: number
  matched_count?: number
  scope_error_count?: number
  precision?: ProductEvaluationRatio
  recall?: ProductEvaluationRatio
  f1?: number | null
  sku_association?: ProductEvaluationRatio
  evidence_localization?: ProductEvaluationRatio
  violations?: Array<Record<string, unknown>>
  items?: ProductEvaluationItem[]
}

export interface ProductEvaluationSelfCheck {
  case_id: string
  variant_id: string
  scenarios: Record<string, Record<string, unknown>>
  expected: Record<string, Record<string, unknown>>
  arithmetic_ok: boolean
  style_group_isolation: {
    development_groups: string[]
    initial_validation_groups: string[]
    overlap: string[]
    isolated: boolean
  }
  tuned_samples_excluded: {
    tuned_in_initial_validation: string[]
    isolated: boolean
  }
  annotation_independence: {
    digest_before: string
    digest_after: string
    equal: boolean
  }
  passed: boolean
}

export interface ProductEvaluationReport {
  evaluation_version: string
  capability: string
  mode: string
  run_id: string
  dataset: {
    version: string
    digest: string
    case_count: number
    style_group_count: number
  }
  splits: Record<string, { case_count: number; style_groups: string[] }>
  traceability: Record<string, unknown>
  metrics: Record<string, ProductEvaluationVariantMetrics>
  selection: Record<string, unknown>
  results: ProductEvaluationResult[]
  not_applicable: ProductEvaluationResult[]
  excluded: { unverified_cases: string[]; business_items: string[] }
  failures: Array<Record<string, unknown>>
  untested: Array<{ item: string; reason: string }>
  guarantees: Record<string, unknown>
  self_check: ProductEvaluationSelfCheck
  run_passed: boolean
}

export interface ProductEvaluationCaseSpec {
  case_id: string
  title: string
  style_group: string
  split: string
  tuned: boolean
  source: string
  notes: string
  has_image: boolean
  sku_ids: string[]
  gold_items: Array<Record<string, unknown>>
  unknown_items: Array<{ attribute: string; reason: string }>
  expected_issues: Array<Record<string, unknown>>
  forbidden_behaviours: string[]
  human_check: string
  human_note: string
}

export interface ProductEvaluationVariantSpec {
  variant_id: string
  label: string
  template_id: string
  template_version: string
  channels: string[]
  fusion: string
  applicable_stage: string
  multi_variable: boolean
  requires_image: boolean
  change_reason: string
}

export interface ProductEvaluationResultEnvelope {
  ok: boolean
  status: number
  data: ProductEvaluationReport
}

export interface ProductEvaluationCatalogue {
  ok: boolean
  status: number
  data: {
    evaluation_version?: string
    capability?: string
    mode?: string
    dataset_version?: string
    variants?: ProductEvaluationVariantSpec[]
    cases?: ProductEvaluationCaseSpec[]
    untested?: Array<{ item: string; reason: string }>
    guarantees?: Record<string, unknown>
  }
}

// 纯回放端点：不带 Idempotency-Key，也不冻结首次响应；每次重跑都重新判分。
export async function runProductEvaluation(params: {
  csrfToken: string
  caseIds?: string[] | null
  variantIds?: string[] | null
  runId?: string | null
}): Promise<ProductEvaluationResultEnvelope> {
  const response = await fetch('/api/v1/product-evaluations', {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      accept: 'application/json',
      'X-CSRF-Token': params.csrfToken,
    },
    credentials: 'same-origin',
    cache: 'no-store',
    body: JSON.stringify({
      case_ids: params.caseIds ?? null,
      variant_ids: params.variantIds ?? null,
      run_id: params.runId ?? null,
    }),
  })
  let payload = {} as ProductEvaluationReport
  try {
    payload = (await response.json()) as ProductEvaluationReport
  } catch {
    payload = {} as ProductEvaluationReport
  }
  return { ok: response.ok, status: response.status, data: payload }
}

export async function fetchProductEvaluationCases(): Promise<ProductEvaluationCatalogue> {
  const response = await fetch('/api/v1/product-evaluations/cases', {
    method: 'GET',
    headers: { accept: 'application/json' },
    credentials: 'same-origin',
    cache: 'no-store',
  })
  let payload: ProductEvaluationCatalogue['data'] = {}
  try {
    payload = (await response.json()) as ProductEvaluationCatalogue['data']
  } catch {
    payload = {}
  }
  return { ok: response.ok, status: response.status, data: payload }
}

// --- 50 题检索与引用评测（#42，隔离环境回放） ---------------------------

export interface RetrievalEvaluationRatio {
  numerator: number
  denominator: number
  rate: number | null
}

export interface RetrievalEvaluationRetrieval {
  question_count: number
  recall_at_5: RetrievalEvaluationRatio
  precision_at_k: RetrievalEvaluationRatio
  mrr: RetrievalEvaluationRatio
  ndcg: RetrievalEvaluationRatio
}

export interface RetrievalEvaluationRefusal {
  correct_refusal: RetrievalEvaluationRatio
  false_refusal: RetrievalEvaluationRatio
}

export interface RetrievalEvaluationCitation {
  accuracy: RetrievalEvaluationRatio
  coverage: RetrievalEvaluationRatio
  given_citation_count: number
  valid_citation_count: number
  required_claim_count: number
  supported_required_claim_count: number
}

export interface RetrievalEvaluationAggregate {
  question_count: number
  answerable_count: number
  unanswerable_count: number
  empty_result_count: number
  deviation_count: number
  retrieval: RetrievalEvaluationRetrieval
  refusal: RetrievalEvaluationRefusal
  citation: RetrievalEvaluationCitation
}

export interface RetrievalEvaluationStrategyMetrics {
  strategy_id: string
  experiment: string
  label: string
  status: string
  evidence: string | null
  measured: RetrievalEvaluationAggregate | null
  degraded: RetrievalEvaluationAggregate | null
  degraded_question_ids: string[]
  hybrid_hits: RetrievalEvaluationRatio | null
  untested_reason: string
}

export interface RetrievalEvaluationRejection {
  claim_id: string
  chunk_id: string
  code: string
  message: string
  detail?: string
}

export interface RetrievalEvaluationDegradation {
  path: string
  code: string
  message: string
}

export interface RetrievalEvaluationResult {
  question_id: string
  text: string
  category: string
  category_label: string
  language: string
  strategy_id: string
  strategy_label: string
  answerable: boolean
  human_check: string
  annotation_version: string
  counted: boolean
  degraded: boolean
  degradation: RetrievalEvaluationDegradation | null
  counted_as_hybrid_hit: boolean
  candidate_count: number
  visible_count: number
  visible_source: string
  ranking: string[]
  visible: string[]
  relevant: Array<{ chunk_id: string; grade: number }>
  retrieval_applicable: boolean
  hit_ranks: Record<string, number>
  missed_chunks: string[]
  low_rank_chunks: string[]
  recall_at_5: RetrievalEvaluationRatio | null
  precision_at_k: (RetrievalEvaluationRatio & { k: number }) | null
  reciprocal_rank: number | null
  ndcg: number | null
  answer_status: string
  given_citation_count: number
  valid_citation_count: number
  rejected_citations: RetrievalEvaluationRejection[]
  required_claim_count: number
  supported_required_claim_count: number
  attributions: string[]
  verdict: string
  cost: { known: boolean; amount: number | null; currency: string | null; reason: string }
  latency: { known: boolean; p50_ms: number | null; p95_ms: number | null; reason: string }
}

export interface RetrievalEvaluationFailure {
  question_id: string
  strategy_id: string
  category: string
  answerable: boolean
  attributions: string[]
  ranking: string[]
  visible: string[]
  relevant: Array<{ chunk_id: string; grade: number }>
  missed_chunks: string[]
  low_rank_chunks: string[]
  rejected_citations: RetrievalEvaluationRejection[]
  degradation: RetrievalEvaluationDegradation | null
}

export interface RetrievalEvaluationSelfCheck {
  question_id: string
  fixed_ranking: Record<string, Record<string, unknown>>
  fixed_ranking_ok: boolean
  wrong_citation: Record<string, unknown>
  price_inference_blocked: boolean
  empty_result: Record<string, unknown>
  keyword_degradation: Record<string, unknown>
  annotation_independence: { digest_before: string; digest_after: string; equal: boolean }
  untested_strategies_never_scored: boolean
  question_distribution: { counts: Record<string, number>; expected: Record<string, number>; ok: boolean }
  passed: boolean
}

export interface RetrievalEvaluationReport {
  evaluation_version: string
  capability: string
  mode: string
  run_id: string
  corpus: {
    version: string
    digest: string
    chunk_count: number
    document_count: number
    visible_chunk_count: number
    visible_char_count: number
    filtered_out_chunk_ids: string[]
  }
  filters: Record<string, string | null>
  dataset: {
    version: string
    digest: string
    question_count: number
    category_counts: Record<string, number>
    verified_count: number
    pending_count: number
  }
  experiment: Record<string, unknown>
  execution: {
    replay: { status: string; question_count: number; strategy_ids: string[]; note: string }
    live: { status: string; question_count: number; strategy_ids: string[]; reason: string }
  }
  strategies: RetrievalEvaluationStrategySpec[]
  metrics: Record<string, RetrievalEvaluationStrategyMetrics>
  results: RetrievalEvaluationResult[]
  failures: RetrievalEvaluationFailure[]
  untested: Array<{ item: string; reason: string }>
  excluded: { pending_questions: string[]; filtered_out_chunk_ids: string[] }
  guarantees: Record<string, unknown>
  self_check: RetrievalEvaluationSelfCheck
  run_passed: boolean
}

export interface RetrievalEvaluationStrategySpec {
  strategy_id: string
  experiment: string
  label: string
  status: string
  paths: string[]
  params: Record<string, unknown>
  untested_reason: string
}

export interface RetrievalEvaluationQuestionSpec {
  question_id: string
  text: string
  category: string
  category_label: string
  language: string
  notes: string
  answerable: boolean
  relevant_chunks: Array<{
    chunk_id: string
    grade: number
    document_title: string
    parent_section: string
    source_label: string
  }>
  required_claims: Array<{
    claim_id: string
    statement: string
    source_type: string
    source_label: string
    rule_number: string | null
    support_terms: string[]
  }>
  version_id: string
  human_check: string
  human_note: string
}

export interface RetrievalEvaluationChunkSpec {
  chunk_id: string
  document_id: string
  document_title: string
  version_id: string
  version_label: string
  chunk_index: number
  parent_section: string
  content: string
  language: string
  source_type: string
  source_label: string
  rule_number: string | null
  term: string | null
  platform: string | null
  market: string | null
  category: string | null
  access_scope: string
  active: boolean
  visible: boolean
  document_instructions: string[]
}

export interface RetrievalEvaluationResultEnvelope {
  ok: boolean
  status: number
  data: RetrievalEvaluationReport
}

export interface RetrievalEvaluationCatalogue {
  ok: boolean
  status: number
  data: {
    evaluation_version?: string
    capability?: string
    mode?: string
    dataset_version?: string
    corpus_version?: string
    strategies?: RetrievalEvaluationStrategySpec[]
    questions?: RetrievalEvaluationQuestionSpec[]
    corpus?: RetrievalEvaluationChunkSpec[]
    untested?: Array<{ item: string; reason: string }>
    guarantees?: Record<string, unknown>
  }
}

// 纯回放端点：不带 Idempotency-Key，也不冻结首次响应；每次重跑都重新判分。
export async function runRetrievalEvaluation(params: {
  csrfToken: string
  questionIds?: string[] | null
  strategyIds?: string[] | null
  runId?: string | null
}): Promise<RetrievalEvaluationResultEnvelope> {
  const response = await fetch('/api/v1/retrieval-evaluations', {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      accept: 'application/json',
      'X-CSRF-Token': params.csrfToken,
    },
    credentials: 'same-origin',
    cache: 'no-store',
    body: JSON.stringify({
      question_ids: params.questionIds ?? null,
      strategy_ids: params.strategyIds ?? null,
      run_id: params.runId ?? null,
    }),
  })
  let payload = {} as RetrievalEvaluationReport
  try {
    payload = (await response.json()) as RetrievalEvaluationReport
  } catch {
    payload = {} as RetrievalEvaluationReport
  }
  return { ok: response.ok, status: response.status, data: payload }
}

export async function fetchRetrievalEvaluationQuestions(): Promise<RetrievalEvaluationCatalogue> {
  const response = await fetch('/api/v1/retrieval-evaluations/questions', {
    method: 'GET',
    headers: { accept: 'application/json' },
    credentials: 'same-origin',
    cache: 'no-store',
  })
  let payload: RetrievalEvaluationCatalogue['data'] = {}
  try {
    payload = (await response.json()) as RetrievalEvaluationCatalogue['data']
  } catch {
    payload = {}
  }
  return { ok: response.ok, status: response.status, data: payload }
}

// --- 追踪单款执行与模型用量（任务 44，观测台） -------------------------

export interface LocalTraceUsage {
  prompt_tokens: number | null
  completion_tokens: number | null
  cached_tokens: number | null
  total_tokens: number | null
  known: boolean
}

export interface LocalTraceCost {
  kind: string | null
  kind_label: string | null
  known: boolean
  amount: string | null
  currency: string | null
  price_date: string | null
  may_have_been_billed: boolean
  reason: string | null
}

export interface LocalTraceRetryScope {
  category: string
  category_label: string
  retryable: boolean
  remaining: number
  limit: number
  reason: string | null
  note: string
}

export interface LocalTraceAttempt {
  span_id: string | null
  trace_id: string | null
  parent_span_id: string | null
  kind: string | null
  name: string | null
  attempt: number
  status: string | null
  status_label: string | null
  finish_reason: string | null
  error_code: string | null
  error_category: string | null
  retry_scope: LocalTraceRetryScope
  request_id: string | null
  model: string | null
  model_version: string | null
  model_version_known: boolean
  template_digest: string | null
  schema_digest: string | null
  started_at: string | null
  ended_at: string | null
  duration_ms: number | null
  wait_kind: string | null
  usage: LocalTraceUsage
  cost: LocalTraceCost
  source: string | null
}

export interface LocalTraceSpan {
  span_id: string | null
  trace_id: string | null
  parent_span_id: string | null
  kind: string | null
  name: string | null
  status: string | null
  product_id: string | null
  batch_id: string | null
  task_id: string | null
  thread_id: string | null
  input_generation: number | null
  input_version: string | null
  attempt: number
  wait_kind: string | null
  started_at: string | null
  ended_at: string | null
  duration_ms: number | null
  error_code: string | null
  error_category: string | null
  retryable: boolean
  request_id: string | null
  model: string | null
  model_version: string | null
  template_digest: string | null
  schema_digest: string | null
  usage: Record<string, unknown>
  cost: Record<string, unknown>
  detail: Record<string, unknown>
  redaction: Record<string, number>
  source: string | null
}

export interface LocalTraceTime {
  wall_clock_ms: number | null
  processing_ms: number | null
  queue_ms: number | null
  human_wait_ms: number | null
  span_duration_sum_ms: number | null
  parallel_overlap_ms: number | null
  parallel_detected: boolean
  spans_without_duration: number
  note: string
}

export interface LocalTraceCostGroup {
  kind: string
  kind_label: string
  currency: string | null
  price_date: string | null
  amount: string | null
  attempt_count: number
  average_per_succeeded_product?: string | null
}

export interface LocalTraceCostSummary {
  attempt_count: number
  known_attempt_count: number
  unknown_attempt_count: number
  replay_attempt_count: number
  estimated_attempt_count: number
  actual_attempt_count: number
  groups: LocalTraceCostGroup[]
  unknown_reasons: string[]
  may_have_been_billed_count: number
  note: string
}

export interface LocalTraceDelivery {
  mode: string
  succeeded_products: number
  failed_products: number
  unknown_attempt_count: number
  replay_attempt_count: number
  groups: LocalTraceCostGroup[]
  average_computed: boolean
  average_not_computed_reason: string | null
  note: string
}

export interface LocalTraceEvidence {
  candidate_id: string | null
  attribute: string | null
  caliber: string | null
  scope: string | null
  value: string | null
  unit: string | null
  applicable_sku_ids: string[]
  evidence_id: string
  source_kind: string | null
  asset_id: string | null
  image_id: string | null
  locator: Record<string, unknown> | null
  quote_recorded: boolean
}

export interface LocalTraceDecision {
  decision_id: string | null
  thread_id: string | null
  issue_key: string | null
  decision: string | null
  candidate_id: string | null
  corrected_value: string | null
  corrected_unit: string | null
  expected_revision: number | null
  result_revision: number | null
  issue_status: string | null
  occurrence: number | null
  fact_id: string | null
  actor: string | null
  created_at: string | null
  reason_present: boolean
  reason_digest: string | null
  evidence_count: number
}

export interface LocalTraceFact {
  fact_id: string | null
  revision: number | null
  field_code: string | null
  attribute: string | null
  caliber: string | null
  scope: string | null
  applicable_sku_ids: string[]
  value: string | null
  unit: string | null
  status: string | null
  confirmed: boolean
  needs_recheck: boolean
  decision_id: string | null
  created_at: string | null
  evidence_count: number
}

export interface LocalTraceWait {
  wait_id: string | null
  thread_id: string | null
  task_id: string | null
  input_generation: number | null
  checkpoint_id: string | null
  status: string | null
  status_label: string | null
  waiting_reason: string | null
  slot_released: boolean
  released_at: string | null
  created_at: string | null
  updated_at: string | null
}

export interface LocalTraceReport {
  tracing_version: string
  capability: string
  mode: string
  scope_id: string
  product_id: string
  diagnostics: {
    diagnostics_enabled: boolean
    diagnostics_env: string
    failure_count: number
    last_error_code: string | null
    changes_business_decisions: boolean
    note: string
  }
  identity: {
    batch_ids: string[]
    task_ids: string[]
    thread_ids: string[]
    trace_ids: string[]
    input_generations: number[]
    product_id: string | null
    scope_id: string | null
  }
  sources: Array<{ name: string; available: boolean; reason: string | null }>
  spans: LocalTraceSpan[]
  timeline: Array<Record<string, unknown>>
  attempts: LocalTraceAttempt[]
  model_attempts: LocalTraceAttempt[]
  pause: {
    available: boolean
    reason: string | null
    waits: LocalTraceWait[]
    latest_wait_id: string | null
    latest_waiting_reason: string | null
    latest_status: string | null
  }
  resumes: {
    waits: LocalTraceWait[]
    requests: Array<Record<string, unknown>>
    history: Array<Record<string, unknown>>
  }
  reviews: {
    decisions: LocalTraceDecision[]
    facts: LocalTraceFact[]
    issue_states: Array<Record<string, unknown>>
    observations: Array<Record<string, unknown>>
    intents: Array<Record<string, unknown>>
  }
  evidence: LocalTraceEvidence[]
  threads: Array<Record<string, unknown>>
  time: LocalTraceTime
  cost: LocalTraceCostSummary
  delivery: LocalTraceDelivery
  redaction: {
    categories: Record<string, number>
    labels: Record<string, string>
    note: string
  }
  guarantees: Record<string, unknown>
  untested: Array<{ item: string; reason: string }>
}

export interface LocalTraceRecordOutcome {
  ok: boolean
  status: number
  data: {
    recorded?: boolean
    span_id?: string | null
    reason?: string | null
    redaction?: Record<string, number>
    diagnostics?: Record<string, unknown>
    guarantees?: Record<string, unknown>
  }
}

// 记录一条跨度：观测台只写自己的表；诊断关闭或存储不可用时 recorded 为假，仍返回 200。
export async function recordLocalTraceSpan(params: {
  csrfToken: string
  kind: string
  name: string
  status: string
  startedAt: string
  endedAt?: string | null
  spanId?: string | null
  traceId?: string | null
  parentSpanId?: string | null
  productId?: string | null
  batchId?: string | null
  taskId?: string | null
  threadId?: string | null
  attempt?: number | null
  waitKind?: string | null
  errorCode?: string | null
  errorCategory?: string | null
  requestId?: string | null
  model?: string | null
  modelVersion?: string | null
  templateVersion?: string | null
  outputContractVersion?: string | null
  usage?: Record<string, unknown> | null
  unitPrice?: Record<string, unknown> | null
  billed?: Record<string, unknown> | null
  mode?: string | null
  capability?: string | null
  finishReason?: string | null
  detail?: Record<string, unknown> | null
}): Promise<LocalTraceRecordOutcome> {
  const response = await fetch('/api/v1/local-traces/spans', {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      accept: 'application/json',
      'X-CSRF-Token': params.csrfToken,
    },
    credentials: 'same-origin',
    cache: 'no-store',
    body: JSON.stringify({
      kind: params.kind,
      name: params.name,
      status: params.status,
      started_at: params.startedAt,
      ended_at: params.endedAt ?? null,
      span_id: params.spanId ?? null,
      trace_id: params.traceId ?? null,
      parent_span_id: params.parentSpanId ?? null,
      product_id: params.productId ?? null,
      batch_id: params.batchId ?? null,
      task_id: params.taskId ?? null,
      thread_id: params.threadId ?? null,
      attempt: params.attempt ?? 1,
      wait_kind: params.waitKind ?? null,
      error_code: params.errorCode ?? null,
      error_category: params.errorCategory ?? null,
      request_id: params.requestId ?? null,
      model: params.model ?? null,
      model_version: params.modelVersion ?? null,
      template_version: params.templateVersion ?? null,
      output_contract_version: params.outputContractVersion ?? null,
      usage: params.usage ?? null,
      unit_price: params.unitPrice ?? null,
      billed: params.billed ?? null,
      mode: params.mode ?? null,
      capability: params.capability ?? null,
      finish_reason: params.finishReason ?? null,
      detail: params.detail ?? null,
    }),
  })
  let payload: LocalTraceRecordOutcome['data'] = {}
  try {
    payload = (await response.json()) as LocalTraceRecordOutcome['data']
  } catch {
    payload = {}
  }
  return { ok: response.ok, status: response.status, data: payload }
}

// 纯读端点：不带 Idempotency-Key，也不冻结首次响应；补录跨度后重读拿到最新报告。
export async function fetchLocalTrace(params: {
  productId: string
  taskId?: string | null
  batchId?: string | null
  threadId?: string | null
  traceId?: string | null
  limit?: number | null
}): Promise<{ ok: boolean; status: number; data: LocalTraceReport }> {
  const query = new URLSearchParams()
  if (params.taskId) query.set('task_id', params.taskId)
  if (params.batchId) query.set('batch_id', params.batchId)
  if (params.threadId) query.set('thread_id', params.threadId)
  if (params.traceId) query.set('trace_id', params.traceId)
  if (params.limit) query.set('limit', String(params.limit))
  const suffix = query.toString() ? `?${query.toString()}` : ''
  const response = await fetch(
    `/api/v1/products/${encodeURIComponent(params.productId)}/local-trace${suffix}`,
    {
      method: 'GET',
      headers: { accept: 'application/json' },
      credentials: 'same-origin',
      cache: 'no-store',
    },
  )
  let payload = {} as LocalTraceReport
  try {
    payload = (await response.json()) as LocalTraceReport
  } catch {
    payload = {} as LocalTraceReport
  }
  return { ok: response.ok, status: response.status, data: payload }
}

export async function fetchLocalTraceHealth(): Promise<{
  ok: boolean
  status: number
  data: Record<string, unknown>
}> {
  const response = await fetch('/api/v1/local-traces/health', {
    method: 'GET',
    headers: { accept: 'application/json' },
    credentials: 'same-origin',
    cache: 'no-store',
  })
  let payload: Record<string, unknown> = {}
  try {
    payload = (await response.json()) as Record<string, unknown>
  } catch {
    payload = {}
  }
  return { ok: response.ok, status: response.status, data: payload }
}

// --- 实验报告与业务验收结果（#45，只读汇总） ---------------------------

export interface ExperimentReportRatio {
  numerator: number | null
  denominator: number | null
  rate: number | null
  applicable?: boolean
}

export interface ExperimentReportCheckItem {
  check_id: string
  kind: string
  kind_label: string
  title: string
  must_observe: string
  executed: boolean
  passed: boolean | null
  status: string
  status_label: string
  observed: string | null
  violations: string[]
  unknown_violation_codes: string[]
  evidence_refs: string[]
  note: string | null
}

export interface ExperimentReportFact {
  fact_id: string
  product_id: string | null
  attribute: string | null
  value: string | null
  unit: string | null
  scope: string
  sku_ids: string[]
  confirmed: boolean
  evidence_ids: string[]
}

export interface ExperimentReportClaim {
  claim_id: string
  product_id: string | null
  statement: string | null
  objective: boolean
  risk: string
  declared_value: string | null
  declared_scope: string
  sku_ids: string[]
  fact_ids: string[]
  missing_fact_ids: string[]
  facts: ExperimentReportFact[]
  classification: string
  classification_label: string
  reasons: string[]
  hard_violation: string | null
  auxiliary_score: number | null
  auxiliary_score_status: string
}

export interface ExperimentReportViolation {
  code: string
  label: string
  rule: string
  source: string
  check_id: string | null
  claim_id: string | null
  product_id: string | null
  detail: string | null
}

export interface ExperimentReportTarget {
  metric: string
  label: string
  target_value: number
  target_is_measured: boolean
  target_source: string
  measured: Array<{
    source: string
    variant_id?: string
    split?: string
    strategy_id?: string
    status: string
    value: number | null
    numerator: number | null
    denominator: number | null
  }>
  measured_status: string
  measured_reason: string | null
}

export interface ExperimentReportCostGroup {
  kind: string
  kind_label: string
  currency: string | null
  price_date: string | null
  amount: string | null
  attempt_count: number
  average_per_succeeded_product?: string | null
}

export interface ExperimentReportDelivery {
  mode: string
  succeeded_products: number
  failed_products: number
  unknown_attempt_count: number
  replay_attempt_count: number
  groups: ExperimentReportCostGroup[]
  average_computed: boolean
  average_not_computed_reason: string | null
  note: string
}

export interface ExperimentReportSourcePointer {
  name: string
  available: boolean
  reason: string | null
  product_id?: string
  span_count?: number
  trace_ids?: string[]
  record_count?: number
  readback_count?: number
  path?: string
}

export interface ExperimentReportLocatorEntry {
  claim_id: string
  product_id: string | null
  classification: string
  classification_label: string
  reasons: string[]
  facts: ExperimentReportFact[]
  missing_fact_ids: string[]
  trace: ExperimentReportSourcePointer
  downloads: ExperimentReportSourcePointer
  readbacks: ExperimentReportSourcePointer[]
}

export interface ExperimentReport {
  report_version?: string
  capability?: string
  mode?: string
  run_id?: string
  generated_at?: string
  scope_id?: string | null
  product_id?: string | null
  acceptance?: {
    catalogue_size: number
    supplied_record_count: number
    items: ExperimentReportCheckItem[]
    counts: { untested: number; passed: number; failed: number }
    untested_check_ids: string[]
    passed_check_ids: string[]
    failed_check_ids: string[]
    missing_check_ids: string[]
    duplicated_check_ids: string[]
    unknown_check_ids: string[]
    all_executed: boolean
    all_passed: boolean
    note: string
  }
  violations?: {
    catalogue: Array<{ code: string; label: string; rule: string; summary: string }>
    found: ExperimentReportViolation[]
    counts: Record<string, number>
    total: number
    any_hard_violation: boolean
    unknown_violation_codes: string[]
    note: string
  }
  claims?: {
    items: ExperimentReportClaim[]
    counts: Record<string, number>
    denominators: Record<string, number>
    high_risk_failure_claim_ids: string[]
    fabricated_skus: Array<{
      code: string
      source_kind: string
      source_id: string
      product_id: string
      sku_id: string
    }>
    sku_registry_checked: boolean
    auxiliary_scoring: Record<string, unknown>
    note: string
  }
  auxiliary_scoring?: Record<string, unknown>
  provenance?: Record<string, unknown>
  denominators?: Record<string, unknown>
  evaluation_failures?: Record<string, unknown>
  execution?: Record<string, unknown>
  targets?: ExperimentReportTarget[]
  untested?: Array<{ item: string; reason: string }>
  verdict?: {
    status: string
    status_label: string
    passed: boolean
    hard_violation_count: number
    reasons: string[]
    note: string
  }
  cost?: {
    attempt_count: number
    known_attempt_count: number
    unknown_attempt_count: number
    replay_attempt_count: number
    estimated_attempt_count: number
    actual_attempt_count: number
    groups: ExperimentReportCostGroup[]
    unknown_reasons: string[]
    may_have_been_billed_count: number
    delivery: ExperimentReportDelivery
    note: string
  }
  latency?: {
    sample_count: number
    status: string
    p50_ms: number | null
    p95_ms: number | null
    min_ms: number | null
    max_ms: number | null
    method: string
    reason: string | null
  }
  human_revisions?: {
    available: boolean
    reason: string | null
    decision_count: number
    decisions: Array<Record<string, unknown>>
    note?: string
  }
  sources?: {
    trace: ExperimentReportSourcePointer
    downloads: ExperimentReportSourcePointer
    readbacks: ExperimentReportSourcePointer[]
  }
  locator?: {
    entries: ExperimentReportLocatorEntry[]
    entry_count: number
    note: string
  }
  guarantees?: Record<string, unknown>
  independent_digest?: string
  digest?: string
}

export interface ExperimentReportEnvelope {
  ok: boolean
  status: number
  data: ExperimentReport
}

export interface ExperimentReportCatalogue {
  ok: boolean
  status: number
  data: {
    report_version?: string
    capability?: string
    mode?: string
    acceptance?: Array<{
      check_id: string
      kind: string
      kind_label: string
      title: string
      must_observe: string
    }>
    hard_violations?: Array<{ code: string; label: string; rule: string; summary: string }>
    targets?: Array<{
      metric: string
      label: string
      target_value: number
      target_is_measured: boolean
    }>
    auxiliary_scoring?: Record<string, unknown>
    untested?: Array<{ item: string; reason: string }>
    guarantees?: Record<string, unknown>
  }
}

// 纯汇总端点：不带 Idempotency-Key，也不冻结首次响应；每次重跑都重新核对。
export async function buildExperimentReport(params: {
  csrfToken: string
  checks?: Array<Record<string, unknown>> | null
  claims?: Array<Record<string, unknown>> | null
  facts?: Array<Record<string, unknown>> | null
  skuRegistry?: Record<string, string[]> | null
  attempts?: Array<Record<string, unknown>> | null
  delivery?: Record<string, unknown> | null
  latencySamples?: number[] | null
  exportIds?: string[] | null
  scopeId?: string | null
  productId?: string | null
  runId?: string | null
}): Promise<ExperimentReportEnvelope> {
  const response = await fetch('/api/v1/experiment-reports', {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      accept: 'application/json',
      'X-CSRF-Token': params.csrfToken,
    },
    credentials: 'same-origin',
    cache: 'no-store',
    body: JSON.stringify({
      checks: params.checks ?? null,
      claims: params.claims ?? null,
      facts: params.facts ?? null,
      sku_registry: params.skuRegistry ?? null,
      attempts: params.attempts ?? null,
      delivery: params.delivery ?? null,
      latency_samples: params.latencySamples ?? null,
      export_ids: params.exportIds ?? null,
      scope_id: params.scopeId ?? null,
      product_id: params.productId ?? null,
      run_id: params.runId ?? null,
    }),
  })
  let payload = {} as ExperimentReport
  try {
    payload = (await response.json()) as ExperimentReport
  } catch {
    payload = {} as ExperimentReport
  }
  return { ok: response.ok, status: response.status, data: payload }
}

export async function fetchExperimentReport(params: {
  scopeId?: string | null
  productId?: string | null
}): Promise<ExperimentReportEnvelope> {
  const query = new URLSearchParams()
  if (params.scopeId) query.set('scope_id', params.scopeId)
  if (params.productId) query.set('product_id', params.productId)
  const suffix = query.toString() ? `?${query.toString()}` : ''
  const response = await fetch(`/api/v1/experiment-reports${suffix}`, {
    method: 'GET',
    headers: { accept: 'application/json' },
    credentials: 'same-origin',
    cache: 'no-store',
  })
  let payload = {} as ExperimentReport
  try {
    payload = (await response.json()) as ExperimentReport
  } catch {
    payload = {} as ExperimentReport
  }
  return { ok: response.ok, status: response.status, data: payload }
}

export async function fetchExperimentReportCatalogue(): Promise<ExperimentReportCatalogue> {
  const response = await fetch('/api/v1/experiment-reports/catalogue', {
    method: 'GET',
    headers: { accept: 'application/json' },
    credentials: 'same-origin',
    cache: 'no-store',
  })
  let payload: ExperimentReportCatalogue['data'] = {}
  try {
    payload = (await response.json()) as ExperimentReportCatalogue['data']
  } catch {
    payload = {}
  }
  return { ok: response.ok, status: response.status, data: payload }
}

// --- #51 按样本比较两次实验（只读对比；仓库里没有持久化的运行记录存储） ---

export interface ExperimentComparisonSide {
  status: string
  status_label: string
  outcome: string | null
  degraded: boolean
  degradation: string | null
  violations: string[]
  evidence_refs: string[]
  trace_refs: string[]
}

export interface ExperimentComparisonMetricDelta {
  metric: string
  left: number | null
  right: number | null
  delta: number | null
  comparable: boolean
  reasons: string[]
  reason_labels: string[]
}

export interface ExperimentComparisonRow {
  sample_id: string
  label: string | null
  left: ExperimentComparisonSide
  right: ExperimentComparisonSide
  metrics: ExperimentComparisonMetricDelta[]
  improved_metrics: string[]
  regressed_metrics: string[]
  incomparable_metrics: string[]
}

export interface ExperimentComparisonCondition {
  dimension: string
  label: string
  left: unknown
  right: unknown
  known: boolean
  changed: boolean | null
}

export interface ExperimentComparisonSourcePointer {
  name: string
  available: boolean
  reason: string | null
  product_id?: string | null
  span_count?: number | null
  trace_ids?: string[]
  path?: string | null
  read_only?: boolean
}

export interface ExperimentComparisonEvidencePointer {
  available: boolean
  refs: string[]
  count: number
  reason: string | null
  read_only: boolean
}

export interface ExperimentComparisonViolation {
  code: string
  label: string
  rule: string | null
  summary: string | null
  sample_id: string
  hard: boolean
  known: boolean
}

export interface ExperimentComparisonDrilldownEntry {
  sample_id: string
  metric: string
  delta: number | null
  left: {
    evidence: ExperimentComparisonEvidencePointer
    trace: ExperimentComparisonSourcePointer
    violations: ExperimentComparisonViolation[]
  }
  right: {
    evidence: ExperimentComparisonEvidencePointer
    trace: ExperimentComparisonSourcePointer
    violations: ExperimentComparisonViolation[]
  }
  read_only: boolean
}

export interface ExperimentComparisonMetricBlock {
  metric: string
  paired_sample_count: number
  compared_count: number
  incomparable_count: number
  improved_count: number
  regressed_count: number
  unchanged_count: number
  mean_delta: number | null
  incomparable_reasons: Record<string, number>
  mixed_caliber: {
    denominator: number
    improved_count: number
    degraded_counted_as_not_improved: number
    note: string
  }
}

export interface ExperimentComparison {
  comparison_version?: string
  capability?: string
  mode?: string
  comparison_id?: string
  generated_at?: string
  run_store?: {
    available: boolean
    persisted_run_records: boolean
    reason: string
    history_reports_are_read_only: boolean
  }
  left?: Record<string, unknown>
  right?: Record<string, unknown>
  conditions?: {
    dimensions: ExperimentComparisonCondition[]
    changed_dimensions: string[]
    changed_count: number
    unknown_dimensions: string[]
    attribution: {
      blocked: boolean
      reason: string
      single_variable_dimension: string | null
      note: string
    }
    mode: {
      left: string | null
      right: string | null
      left_label: string
      right_label: string
      mixed: boolean
    }
    note?: string
  }
  pairing?: {
    identity_key: { left: string | null; right: string | null }
    identity_matches: boolean
    paired_sample_ids: string[]
    added: { sample_ids: string[]; count: number }
    missing: { sample_ids: string[]; count: number }
    failed: { sample_ids: string[]; left: string[]; right: string[]; count: number; note?: string }
    degraded: { sample_ids: string[]; left: string[]; right: string[]; count: number; note?: string }
    untested_sample_ids: string[]
    counts: {
      paired: number
      added: number
      missing: number
      failed: number
      degraded: number
      untested: number
    }
    note?: string
  }
  rows?: ExperimentComparisonRow[]
  metrics?: ExperimentComparisonMetricBlock[]
  regressions?: Array<{
    sample_id: string
    label: string | null
    metric: string
    left: number | null
    right: number | null
    delta: number | null
  }>
  drilldown?: ExperimentComparisonDrilldownEntry[]
  violations?: {
    catalogue: Array<{ code: string; label: string; rule: string; summary: string }>
    left: ExperimentComparisonViolation[]
    right: ExperimentComparisonViolation[]
    unknown_codes: { left: string[]; right: string[] }
    hard_violation_count: { left: number; right: number }
    any_hard_violation: boolean
    note?: string
  }
  conclusion?: {
    status: string
    attribution_blocked: boolean
    attribution_allowed: boolean
    improvement_claim: string
    improvement_measured: boolean
    reasons: string[]
    reason_labels: string[]
    note?: string
  }
  untested?: Array<{ item: string; reason: string }>
  guarantees?: Record<string, unknown>
  digest?: string
}

export interface ExperimentComparisonEnvelope {
  ok: boolean
  status: number
  data: ExperimentComparison
}

export interface ExperimentComparisonCatalogue {
  ok: boolean
  status: number
  data: {
    comparison_version?: string
    capability?: string
    mode?: string
    conditions?: Array<{ dimension: string; label: string; required: boolean }>
    hard_violations?: Array<{ code: string; label: string; rule: string; summary: string }>
    run_modes?: Array<{ mode: string; label: string }>
    sample_statuses?: Array<{ status: string; label: string }>
    run_store?: { available: boolean; reason: string }
    untested?: Array<{ item: string; reason: string }>
    guarantees?: Record<string, unknown>
  }
}

// 纯对比端点：不带 Idempotency-Key，也不冻结首次响应；换一份报告重发必须拿到新结论。
export async function compareExperimentRuns(params: {
  csrfToken: string
  left: Record<string, unknown>
  right: Record<string, unknown>
  comparisonId?: string | null
}): Promise<ExperimentComparisonEnvelope> {
  const response = await fetch('/api/v1/experiment-comparisons', {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      accept: 'application/json',
      'X-CSRF-Token': params.csrfToken,
    },
    credentials: 'same-origin',
    cache: 'no-store',
    body: JSON.stringify({
      left: params.left,
      right: params.right,
      comparison_id: params.comparisonId ?? null,
    }),
  })
  let payload = {} as ExperimentComparison
  try {
    payload = (await response.json()) as ExperimentComparison
  } catch {
    payload = {} as ExperimentComparison
  }
  return { ok: response.ok, status: response.status, data: payload }
}

export async function fetchExperimentComparisonCatalogue(): Promise<ExperimentComparisonCatalogue> {
  const response = await fetch('/api/v1/experiment-comparisons/catalogue', {
    method: 'GET',
    headers: { accept: 'application/json' },
    credentials: 'same-origin',
    cache: 'no-store',
  })
  let payload: ExperimentComparisonCatalogue['data'] = {}
  try {
    payload = (await response.json()) as ExperimentComparisonCatalogue['data']
  } catch {
    payload = {}
  }
  return { ok: response.ok, status: response.status, data: payload }
}

// --- 按货号批量导入 ZIP 图片（任务 46） --------------------------------

export interface ZipImageImportProductCandidate {
  supplier_product_id: string
  supplier_id: string
  product_id: string
  supplier_product_no: string
}

export interface ZipImageImportSpecCandidate {
  sku_id: string
  product_id: string
  internal_code: string
  external_code: string | null
  options: { name: string; value: string }[]
  status: string
}

export interface ZipImageImportEntry {
  entry_id: string
  asset_id: string
  archive_name: string
  original_filename: string
  digest: string
  mime_type: string
  size_bytes: number
  width: number
  height: number
  dimensions_known: boolean
  level: 'style' | 'spec' | 'unresolved'
  issue: string | null
  reason: string | null
  supplier_product_no: string | null
  product_id: string | null
  sku_id: string | null
  product_no_candidates: string[]
  product_candidates: ZipImageImportProductCandidate[]
  spec_candidates: ZipImageImportSpecCandidate[]
  issues: string[]
  requires_explicit_target: boolean
}

export interface ZipImageImportRejectedEntry {
  archive_name: string
  reason: string
  reason_label: string
  message: string
}

export interface ZipImageImportIssueBlock {
  issue: string
  entry_ids?: string[]
  entry_id?: string
  original_filename?: string
  digest?: string
  reason?: string
  reason_label?: string
  message: string
  product_no_candidates?: string[]
  product_candidates?: ZipImageImportProductCandidate[]
  spec_candidates?: ZipImageImportSpecCandidate[]
}

export interface ZipImageImportPlan {
  run_id: string
  scope_id: string
  supplier_id: string | null
  status: string
  revision: number
  context_digest: string
  counts: Record<string, number>
  entries: ZipImageImportEntry[]
  issues: {
    duplicate_filenames: ZipImageImportIssueBlock[]
    ambiguous: ZipImageImportIssueBlock[]
    orphans: ZipImageImportIssueBlock[]
    duplicate_contents: ZipImageImportIssueBlock[]
  }
  rejected_entries: ZipImageImportRejectedEntry[]
  staged: { asset_id: string; created_by_this_run: boolean }[]
  guarantees: Record<string, boolean>
  note: string
}

export interface ZipImageImportLinked {
  entry_id: string
  asset_id: string
  product_id: string
  sku_id: string | null
  target_type: string
  image_id: string
  warnings: { code: string; message: string }[]
  outside_candidates: boolean
}

export interface ZipImageImportResult {
  run_id: string
  scope_id: string
  status: string
  revision: number
  linked: ZipImageImportLinked[]
  counts: Record<string, number>
  guarantees: Record<string, boolean>
  note: string
}

export interface ZipImageImportCatalogue {
  capability?: string
  import_version?: string
  limits?: Record<string, unknown>
  structural_reasons?: { reason: string; label: string }[]
  entry_reasons?: { reason: string; label: string }[]
  issue_blocks?: { issue: string; label: string }[]
  guarantees?: Record<string, boolean>
  note?: string
}

export async function previewZipImageImport(params: {
  file: File
  scopeId?: string | null
  supplierId?: string | null
  csrfToken: string
}): Promise<ApiResult<ZipImageImportPlan>> {
  const form = new FormData()
  form.append('file', params.file, params.file.name)
  if (params.scopeId) {
    form.append('scope_id', params.scopeId)
  }
  if (params.supplierId) {
    form.append('supplier_id', params.supplierId)
  }
  try {
    const response = await fetch('/api/v1/zip-image-imports/preview', {
      method: 'POST',
      headers: {
        accept: 'application/json',
        'Idempotency-Key': newIdempotencyKey(),
        'X-CSRF-Token': params.csrfToken,
      },
      credentials: 'same-origin',
      cache: 'no-store',
      body: form,
    })
    if (response.ok) {
      return { ok: true, data: (await response.json()) as ZipImageImportPlan }
    }
    return {
      ok: false,
      status: response.status,
      message: await readErrorMessage(response, '图片包预检失败，请重试。'),
    }
  } catch {
    return { ok: false, status: 0, message: '无法连接本地服务，请确认服务已启动后重试。' }
  }
}

export async function confirmZipImageImport(params: {
  runId: string
  selections: { entry_id: string; product_id: string; sku_id: string | null }[]
  expectedRevision?: number | null
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<ZipImageImportResult>> {
  const body: Record<string, unknown> = { selections: params.selections }
  if (params.expectedRevision !== undefined && params.expectedRevision !== null) {
    body.expected_revision = params.expectedRevision
  }
  if (params.scopeId) {
    body.scope_id = params.scopeId
  }
  return postJson<ZipImageImportResult>(
    `/api/v1/zip-image-imports/${encodeURIComponent(params.runId)}/confirm`,
    body,
    params.csrfToken,
  )
}

export async function cancelZipImageImport(params: {
  runId: string
  scopeId?: string | null
  csrfToken: string
}): Promise<ApiResult<ZipImageImportResult>> {
  const body: Record<string, unknown> = {}
  if (params.scopeId) {
    body.scope_id = params.scopeId
  }
  return postJson<ZipImageImportResult>(
    `/api/v1/zip-image-imports/${encodeURIComponent(params.runId)}/cancel`,
    body,
    params.csrfToken,
  )
}

export async function fetchZipImageImportCatalogue(): Promise<
  ApiResult<ZipImageImportCatalogue>
> {
  return getJson<ZipImageImportCatalogue>('/api/v1/zip-image-imports/catalogue')
}

// --- 助手卡片跨页联动（任务 53） ---------------------------------------

export const CARD_LINK_TARGET_KINDS = ['product', 'sku', 'task', 'evidence'] as const
export type CardLinkTargetKind = (typeof CARD_LINK_TARGET_KINDS)[number]

export interface CardLinkRequested {
  scope_id: string
  target_kind: string
  target_id: string
  product_id: string | null
  thread_id: string | null
  expected_revision: number | null
}

export interface CardLinkPage {
  page: string
  module_key: string
  panel: string
  label: string
  scope_id: string
  target_kind: string
  target_id: string
  product_id: string | null
  thread_id: string | null
}

export interface CardLinkResolution {
  capability: string
  version: string
  mode: string
  status: string
  code: string
  message: string
  requested: CardLinkRequested
  origin: Record<string, unknown> | null
  origin_digest: string
  page: CardLinkPage | null
  target: Record<string, unknown> | null
  current_revision: number | null
  read_only: boolean
  guarantees: Record<string, boolean>
}

export interface CardLinkTaskEvent {
  id: number
  type: string
  revision: number
  trace_id: string
  task_id: string
}

export interface CardLinkTaskSync extends CardLinkResolution {
  snapshot: Record<string, unknown> | null
  events: CardLinkTaskEvent[]
  event_count: number
  dropped_event_count: number
  last_event_id: number
  cursor_state: string
  resync_required: boolean
  task_counts: Record<string, number>
  task_total: number
}

export interface CardLinkCatalogue {
  capability: string
  version: string
  mode: string
  target_kinds: string[]
  pages: Record<string, { page: string; module_key: string; panel: string; label: string }>
  statuses: string[]
  reason_codes: Record<string, string>
  limits: Record<string, number>
  forbidden_schemes: string[]
  guarantees: Record<string, boolean>
}

export async function resolveCardLink(params: {
  scopeId: string
  targetKind: string
  targetId: string
  productId?: string | null
  threadId?: string | null
  expectedRevision?: number | null
  origin?: Record<string, unknown> | null
  csrfToken: string
}): Promise<ApiResult<CardLinkResolution>> {
  const body: Record<string, unknown> = {
    scope_id: params.scopeId,
    target_kind: params.targetKind,
    target_id: params.targetId,
  }
  if (params.productId) body.product_id = params.productId
  if (params.threadId) body.thread_id = params.threadId
  if (params.expectedRevision !== undefined && params.expectedRevision !== null) {
    body.expected_revision = params.expectedRevision
  }
  if (params.origin) body.origin = params.origin
  return postJson<CardLinkResolution>(
    '/api/v1/assistant/card-links/resolve',
    body,
    params.csrfToken,
  )
}

export async function syncCardLinkTask(params: {
  scopeId: string
  taskId: string
  afterEventId?: number | null
  limit?: number | null
  csrfToken: string
}): Promise<ApiResult<CardLinkTaskSync>> {
  const body: Record<string, unknown> = {
    scope_id: params.scopeId,
    task_id: params.taskId,
  }
  if (params.afterEventId !== undefined && params.afterEventId !== null) {
    body.after_event_id = params.afterEventId
  }
  if (params.limit !== undefined && params.limit !== null) {
    body.limit = params.limit
  }
  return postJson<CardLinkTaskSync>(
    '/api/v1/assistant/card-links/task-sync',
    body,
    params.csrfToken,
  )
}

export async function fetchCardLinkCatalogue(): Promise<ApiResult<CardLinkCatalogue>> {
  return getJson<CardLinkCatalogue>('/api/v1/assistant/card-links/catalogue')
}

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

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

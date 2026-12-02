export interface Account {
  id: string
  username: string
  display_name?: string
  role?: string
  roles?: string[]
  status?: string
}

export function isAdminAccount(acc: Account | null | undefined): boolean {
  if (!acc) return false
  if (Array.isArray(acc.roles) && acc.roles.some((r) => String(r).toLowerCase() === 'admin')) {
    return true
  }
  return String(acc.role || '').toLowerCase() === 'admin'
}

export interface StreamEvent {
  event: string
  data: Record<string, any>
  step?: string
  timestamp?: number
  trace_id?: string
}

const ACCESS_KEY = 'fyt_access_token'
const REFRESH_KEY = 'fyt_refresh_token'

export function getAccessToken(): string {
  return localStorage.getItem(ACCESS_KEY) || ''
}

export function setTokens(access: string, refresh?: string) {
  localStorage.setItem(ACCESS_KEY, access)
  if (refresh) localStorage.setItem(REFRESH_KEY, refresh)
}

export function clearTokens() {
  localStorage.removeItem(ACCESS_KEY)
  localStorage.removeItem(REFRESH_KEY)
}

async function tryRefresh(): Promise<boolean> {
  const refresh = localStorage.getItem(REFRESH_KEY)
  if (!refresh) return false
  const res = await fetch('/v1/auth/refresh', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ refresh_token: refresh }),
  })
  if (!res.ok) {
    clearTokens()
    return false
  }
  const data = await res.json()
  if (data.access_token) {
    setTokens(data.access_token, data.refresh_token)
    return true
  }
  return false
}

export async function apiFetch<T = any>(path: string, init: RequestInit = {}, retry = true): Promise<T> {
  const headers = new Headers(init.headers || {})
  const token = getAccessToken()
  if (token) headers.set('Authorization', `Bearer ${token}`)
  if (!(init.body instanceof FormData) && !headers.has('Content-Type') && init.body) {
    headers.set('Content-Type', 'application/json')
  }

  const res = await fetch(path, { ...init, headers })
  if (res.status === 401 && retry) {
    const refreshed = await tryRefresh()
    if (refreshed) return apiFetch<T>(path, init, false)
  }
  if (!res.ok) {
    let msg = `请求失败 (${res.status})`
    try {
      const err = await res.json()
      msg = err?.error?.message || err?.detail || msg
    } catch {
      /* ignore */
    }
    throw new Error(msg)
  }
  return res.json()
}

export async function login(username: string, password: string): Promise<Account> {
  const data = await apiFetch('/v1/auth/login', {
    method: 'POST',
    body: JSON.stringify({ username, password }),
  }, false)
  setTokens(data.access_token, data.refresh_token)
  return data.account || (await fetchCurrentAccount())
}

export async function register(username: string, password: string, displayName: string): Promise<Account> {
  const data = await apiFetch('/v1/auth/register', {
    method: 'POST',
    body: JSON.stringify({ username, password, display_name: displayName || username }),
  }, false)
  if (data.access_token) setTokens(data.access_token, data.refresh_token)
  return data.account || (await fetchCurrentAccount())
}

export async function fetchCurrentAccount(): Promise<Account> {
  const data = await apiFetch('/v1/auth/me')
  return data.account || data
}

export async function streamSSE(
  path: string,
  payload: Record<string, any>,
  onEvent: (ev: StreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const doFetch = async () =>
    fetch(path, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(getAccessToken() ? { Authorization: `Bearer ${getAccessToken()}` } : {}),
      },
      body: JSON.stringify(payload),
      signal,
    })

  let res = await doFetch()
  if (res.status === 401 && (await tryRefresh())) {
    res = await doFetch()
  }
  if (!res.ok || !res.body) {
    throw new Error(`流式连接失败 (${res.status})`)
  }

  const reader = res.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''

  while (true) {
    const { value, done } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    const parts = buffer.split('\n\n')
    buffer = parts.pop() || ''
    for (const part of parts) {
      const lines = part.split('\n')
      for (const line of lines) {
        if (line.startsWith('data:')) {
          const raw = line.slice(5).trim()
          if (!raw) continue
          try {
            const parsed = JSON.parse(raw)
            if (parsed && typeof parsed === 'object') {
              onEvent(parsed as StreamEvent)
            }
          } catch {
            /* ignore malformed line */
          }
        }
      }
    }
  }
}

export const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || 'http://localhost:8000'

/** Calls the backend and unwraps its `{success, data | detail}` envelope. */
export async function api(path, { method = 'GET', body } = {}) {
  let res
  try {
    res = await fetch(`${API_BASE_URL}${path}`, {
      method,
      headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    })
  } catch {
    throw new Error('Backend unreachable')
  }
  let json = null
  try {
    json = await res.json()
  } catch {
    // non-JSON error page
  }
  if (!res.ok || (json && json.success === false)) {
    throw new Error(json?.detail || `${res.status} ${res.statusText}`)
  }
  // /health is not enveloped
  return json && 'data' in json ? json.data : json
}

export const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || 'http://localhost:8000'

/** Calls the backend and unwraps its `{success, data | detail}` envelope. */
export async function api(path, { method = 'GET', body } = {}) {
  let res
  try {
    res = await fetch(`${API_BASE_URL}${path}`, {
      method,
      // Orders from the dashboard are tagged as manual (IB orderRef), so the
      // algos never adopt them and TWS/fills show where they came from.
      headers: {
        ...(body ? { 'Content-Type': 'application/json' } : {}),
        ...(method !== 'GET' ? { 'X-Order-Ref': 'manual:dashboard' } : {}),
      },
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

// Thin wrapper over `/api`. Every error comes back in one shape (06-api.md, «Ошибки»),
// so the caller never has to guess whether it got a message or a validation dump.

async function request(path, { params, ...options } = {}) {
  const url = new URL(path, window.location.origin)
  for (const [key, value] of Object.entries(params ?? {})) {
    if (value === null || value === undefined || value === '') continue
    url.searchParams.set(key, value)
  }
  // Inside Telegram the API checks the signed initData (v2/api/auth.py).
  const initData = window.Telegram?.WebApp?.initData
  const response = await fetch(url, {
    ...options,
    headers: {
      'Content-Type': 'application/json',
      ...(initData ? { 'X-Telegram-Init-Data': initData } : {}),
      ...options.headers,
    },
  })
  const body = await response.json().catch(() => null)
  if (!response.ok) {
    const error = body?.error ?? {}
    throw Object.assign(new Error(error.message || `Ошибка ${response.status}`), {
      code: error.code ?? 'ERROR',
      status: response.status,
      details: error,
    })
  }
  return body
}

export const api = {
  items: (params) => request('/api/catalog/items', { params }),
  item: (id) => request(`/api/catalog/items/${id}`),
  facets: () => request('/api/catalog/facets'),
  stats: (params) => request('/api/catalog/stats', { params }),
  toggle: (id, payload) =>
    request(`/api/catalog/items/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  bulkToggle: (params, payload) =>
    request('/api/catalog/items/bulk-toggle', {
      method: 'POST',
      params,
      body: JSON.stringify(payload),
    }),
  reimport: (params) => request('/api/catalog/import', { method: 'POST', params }),

  rules: () => request('/api/rules'),
  saveRules: (payload) => request('/api/rules', { method: 'PUT', body: JSON.stringify(payload) }),
  ruleVersions: () => request('/api/rules/versions'),
  templates: () => request('/api/rules/templates'),
  template: (format) => request(`/api/rules/templates/${format}`),
  saveTemplate: (format, payload) =>
    request(`/api/rules/templates/${format}`, { method: 'PUT', body: JSON.stringify(payload) }),
  validateTemplate: (format, payload) =>
    request(`/api/rules/templates/${format}/validate`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  preview: (payload) =>
    request('/api/plan/preview', { method: 'POST', body: JSON.stringify(payload) }),
  createEstimate: (payload) =>
    request('/api/estimates', { method: 'POST', body: JSON.stringify(payload) }),
  estimate: (id) => request(`/api/estimates/${id}`),
  addEstimateLine: (id, edit) => request(`/api/estimates/${id}/lines`, {
    method: 'POST', body: JSON.stringify({ edit: { action: 'add', ...edit } }),
  }),
  updateEstimateLine: (id, lineId, edit) => request(`/api/estimates/${id}/lines/${lineId}`, {
    method: 'PATCH', body: JSON.stringify({ edit: { action: 'update', ...edit } }),
  }),
  deleteEstimateLine: (id, lineId) => request(`/api/estimates/${id}/lines/${lineId}`, { method: 'DELETE' }),
  undoEstimate: (id) => request(`/api/estimates/${id}/undo`, { method: 'POST' }),
  estimateChat: (id, payload) => request(`/api/estimates/${id}/chat`, {
    method: 'POST', body: JSON.stringify(payload),
  }),
  transcribeAudio: (audio, sampleRate = 16000) => request('/api/speech/transcribe', {
    method: 'POST',
    params: { audio_format: 'lpcm', sample_rate: sampleRate },
    headers: { 'Content-Type': 'application/octet-stream' },
    body: audio,
  }),
  applyEstimateProposal: (id, payload) => request(`/api/estimates/${id}/proposals/apply`, {
    method: 'POST', body: JSON.stringify(payload),
  }),
  presets: () => request('/api/presets'),
  seedPresets: () => request('/api/presets/seed', { method: 'POST' }),
  resetPreset: (key) => request(`/api/presets/${key}/reset`, { method: 'POST' }),
  feasibility: (payload) =>
    request('/api/plan/feasibility', { method: 'POST', body: JSON.stringify(payload) }),
}

// Money and ₽/г arrive as strings on purpose; formatting is the only thing done to them
// in the browser, never arithmetic.
export function formatMoney(value, digits = 0) {
  if (value === null || value === undefined) return '—'
  return Number(value).toLocaleString('ru-RU', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })
}

// Shares arrive as strings with four decimals. Summed as scaled integers, because
// 0.35 + 0.35 + 0.30 in binary floating point is 0.9999999999999999 and the manager
// would see a template that adds up highlighted as if it did not. The authoritative
// sum still comes from the server; this one only has to be instant and honest.
export function sumShares(values) {
  const scaled = values.reduce((total, value) => total + Math.round(Number(value) * 10000), 0)
  return (scaled / 10000).toFixed(4)
}

export function formatSpecific(value) {
  if (value === null || value === undefined) return '—'
  return Number(value).toLocaleString('ru-RU', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })
}

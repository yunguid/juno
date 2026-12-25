const rawApiUrl = (import.meta.env.VITE_API_URL || '').trim().replace(/\/+$/, '')

export const API_URL = rawApiUrl.endsWith('/api') ? rawApiUrl.slice(0, -4) : rawApiUrl
export const API_BASE = API_URL ? `${API_URL}/api` : '/api'

const DEFAULT_WS_URL = `${window.location.protocol === 'https:' ? 'wss:' : 'ws:'}//${window.location.host}`
export const WS_URL = (import.meta.env.VITE_WS_URL || '').trim().replace(/\/+$/, '') || DEFAULT_WS_URL

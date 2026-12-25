import { API_BASE } from '../config'
import type {
  HealthStatus,
  LLMConfig,
  Patch,
  PatchCategory,
  PreviewPatchResponse,
  Sample,
  SelectPatchResponse,
  SoundType,
} from '../types'

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init)
  if (!res.ok) {
    let detail = ''
    try {
      const data: unknown = await res.json()
      if (data && typeof data === 'object' && 'detail' in data) {
        const rawDetail = (data as { detail?: unknown }).detail
        detail = typeof rawDetail === 'string' ? rawDetail : ''
      }
    } catch {
      detail = ''
    }
    const message = detail || `Request failed (${res.status})`
    throw new Error(message)
  }
  return res.json() as Promise<T>
}

export async function fetchHealth(signal?: AbortSignal): Promise<HealthStatus> {
  return requestJson<HealthStatus>(`${API_BASE}/health`, { signal })
}

export async function fetchLlmConfig(signal?: AbortSignal): Promise<LLMConfig> {
  return requestJson<LLMConfig>(`${API_BASE}/llm/config`, { signal })
}

export async function updateLlmConfig(provider?: string, model?: string): Promise<LLMConfig> {
  await requestJson(`${API_BASE}/llm/config`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider, model }),
  })
  return fetchLlmConfig()
}

export async function startSession(prompt: string, key: string, bpm: number, bars: number): Promise<Sample> {
  const data = await requestJson<{ sample: Sample }>(`${API_BASE}/session/start`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ prompt, key, bpm, bars }),
  })
  return data.sample
}

export async function generateLayer(sound: SoundType): Promise<Sample> {
  const data = await requestJson<{ sample: Sample }>(`${API_BASE}/session/generate-layer`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ sound }),
  })
  return data.sample
}

export async function improveLayers(feedback: Record<SoundType, string>): Promise<Sample> {
  const data = await requestJson<{ sample: Sample }>(`${API_BASE}/session/improve`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ feedback }),
  })
  return data.sample
}

export async function playSample(layers?: SoundType[]): Promise<void> {
  await requestJson(`${API_BASE}/play`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(layers || null),
  })
}

export async function stopSample(): Promise<void> {
  await requestJson(`${API_BASE}/stop`, { method: 'POST' })
}

export async function exportMidi(): Promise<{ data: string; filename: string }> {
  return requestJson(`${API_BASE}/export`)
}

export async function exportAudio(): Promise<{ data: string; filename: string }> {
  return requestJson(`${API_BASE}/export/audio`, { method: 'POST' })
}

export async function fetchPatches(
  soundType: SoundType,
  params: {
    search?: string
    category?: string
    subCategory?: string
    limit?: number
    offset?: number
    allSounds?: boolean
  } = {},
  signal?: AbortSignal
): Promise<{ patches: Patch[]; total: number; categories: PatchCategory[]; subcategories: string[] }> {
  const url = new URL(`${API_BASE}/patches`, window.location.origin)
  url.searchParams.set('sound_type', soundType)
  if (params.search) url.searchParams.set('search', params.search)
  if (params.category) url.searchParams.set('category', params.category)
  if (params.subCategory) url.searchParams.set('sub_category', params.subCategory)
  if (typeof params.limit === 'number') url.searchParams.set('limit', String(params.limit))
  if (typeof params.offset === 'number') url.searchParams.set('offset', String(params.offset))
  if (params.allSounds) url.searchParams.set('all_sounds', 'true')
  return requestJson(url.toString(), { signal })
}

export async function selectPatch(soundType: SoundType, patchId: string): Promise<SelectPatchResponse> {
  return requestJson<SelectPatchResponse>(`${API_BASE}/sound/${soundType}/select`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ patch_id: patchId }),
  })
}

export async function previewPatch(soundType: SoundType, patchId: string): Promise<PreviewPatchResponse> {
  return requestJson<PreviewPatchResponse>(`${API_BASE}/sound/${soundType}/preview`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ patch_id: patchId }),
  })
}

export async function getCurrentSounds(signal?: AbortSignal): Promise<Record<SoundType, Patch | null>> {
  return requestJson<Record<SoundType, Patch | null>>(`${API_BASE}/sounds/current`, { signal })
}

import { useState, useEffect, useRef, useCallback, useMemo } from 'react'
import './App.css'
import { WS_URL } from './config'
import {
  FAVORITES_STORAGE_KEY,
  KEYS,
  RECENTS_STORAGE_KEY,
  STEPS,
  VIBE_PRESETS,
} from './constants'
import { useAudioStream } from './hooks/useAudioStream'
import {
  exportAudio as exportAudioApi,
  exportMidi as exportMidiApi,
  fetchHealth,
  fetchLlmConfig,
  fetchPatches,
  generateLayer as generateLayerApi,
  getCurrentSounds,
  improveLayers as improveLayersApi,
  playSample,
  previewPatch as previewPatchApi,
  selectPatch as selectPatchApi,
  startSession as startSessionApi,
  stopSample,
  updateLlmConfig as updateLlmConfigApi,
} from './services/api'
import type {
  HealthStatus,
  LLMConfig,
  Patch,
  PatchCategory,
  Sample,
  SoundType,
  Step,
  VibePreset,
} from './types'

type WsStatus = 'connecting' | 'connected' | 'reconnecting'

const SOUND_CHANNELS: SoundType[] = ['pad', 'lead', 'bass']
const PATCH_LIMIT = 60

function readStoredIdList(storageKey: string): string[] {
  try {
    const raw = localStorage.getItem(storageKey)
    if (!raw) return []
    const parsed: unknown = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    return parsed.filter((item): item is string => typeof item === 'string')
  } catch {
    return []
  }
}

function isSoundType(value: unknown): value is SoundType {
  return value === 'pad' || value === 'lead' || value === 'bass'
}

function formatPromptPreview(text: string): string {
  const trimmed = text.trim()
  if (trimmed.length <= 50) return trimmed
  return `${trimmed.slice(0, 50).trimEnd()}...`
}

function triggerBase64Download(base64Data: string, mimeType: string, filename: string) {
  const bytes = atob(base64Data)
  const buffer = new Uint8Array(bytes.length)
  for (let i = 0; i < bytes.length; i += 1) {
    buffer[i] = bytes.charCodeAt(i)
  }
  const blob = new Blob([buffer], { type: mimeType })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  link.click()
  URL.revokeObjectURL(url)
}

function App() {
  const [step, setStep] = useState<Step>('setup')
  const [prompt, setPrompt] = useState('')
  const [key, setKey] = useState('C minor')
  const [bpm, setBpm] = useState(90)
  const [bpmInput, setBpmInput] = useState('90')
  const [bars, setBars] = useState(4)
  const [sample, setSample] = useState<Sample | null>(null)
  const [loading, setLoading] = useState(false)
  const [playing, setPlaying] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [improving, setImproving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const [wsStatus, setWsStatus] = useState<WsStatus>('connecting')
  const [health, setHealth] = useState<HealthStatus | null>(null)
  const [showSettings, setShowSettings] = useState(false)
  const [llmConfig, setLlmConfig] = useState<LLMConfig | null>(null)
  const [settingsLoading, setSettingsLoading] = useState(false)
  const [feedback, setFeedback] = useState<Record<SoundType, string>>({
    pad: '',
    lead: '',
    bass: '',
  })

  // Sound Browser state
  const [showSoundPicker, setShowSoundPicker] = useState<SoundType | null>(null)
  const [catalogTotal, setCatalogTotal] = useState<number>(3487)
  const [patches, setPatches] = useState<Patch[]>([])
  const [patchTotal, setPatchTotal] = useState<number | null>(null)
  const [patchCategories, setPatchCategories] = useState<PatchCategory[]>([])
  const [patchSubcategories, setPatchSubcategories] = useState<string[]>([])
  const [patchSearch, setPatchSearch] = useState('')
  const [patchCategory, setPatchCategory] = useState('')
  const [patchSubCategory, setPatchSubCategory] = useState('')
  const [patchLoading, setPatchLoading] = useState(false)
  const [patchError, setPatchError] = useState<string | null>(null)
  const [previewingPatchId, setPreviewingPatchId] = useState<string | null>(null)
  const [previewNotice, setPreviewNotice] = useState<string | null>(null)
  const [showAllSounds, setShowAllSounds] = useState(true)
  const [favoritePatchIds, setFavoritePatchIds] = useState<string[]>(() =>
    readStoredIdList(FAVORITES_STORAGE_KEY)
  )
  const [recentPatchIds, setRecentPatchIds] = useState<string[]>(() =>
    readStoredIdList(RECENTS_STORAGE_KEY)
  )
  const [showFavoritesOnly, setShowFavoritesOnly] = useState(false)
  const [showRecentOnly, setShowRecentOnly] = useState(false)
  const [sortMode, setSortMode] = useState<'az' | 'category'>('az')
  const [currentSounds, setCurrentSounds] = useState<Record<SoundType, Patch | null>>({
    bass: null,
    pad: null,
    lead: null,
  })

  const soundPickerListRef = useRef<HTMLDivElement | null>(null)
  const patchAbortRef = useRef<AbortController | null>(null)
  const wsRef = useRef<WebSocket | null>(null)
  const previewNoticeTimerRef = useRef<number | null>(null)

  const { startStreaming, stopStreaming, transport, bufferMs } = useAudioStream(WS_URL)

  const refreshStudioMetadata = useCallback(async (signal?: AbortSignal) => {
    const [healthRes, llmRes, soundsRes, catalogRes] = await Promise.allSettled([
      fetchHealth(signal),
      fetchLlmConfig(signal),
      getCurrentSounds(signal),
      fetchPatches('pad', { allSounds: true, limit: 1 }, signal),
    ])

    if (signal?.aborted) return
    if (healthRes.status === 'fulfilled') {
      setHealth(healthRes.value)
    }
    if (llmRes.status === 'fulfilled') {
      setLlmConfig(llmRes.value)
    }
    if (soundsRes.status === 'fulfilled') {
      setCurrentSounds({
        bass: soundsRes.value.bass ?? null,
        pad: soundsRes.value.pad ?? null,
        lead: soundsRes.value.lead ?? null,
      })
    }
    if (catalogRes.status === 'fulfilled' && typeof catalogRes.value.total === 'number' && catalogRes.value.total > 0) {
      setCatalogTotal(catalogRes.value.total)
    }
  }, [])

  // Hydrate studio status, LLM config, current sounds, and catalog total on mount
  useEffect(() => {
    const controller = new AbortController()
    void refreshStudioMetadata(controller.signal)
    return () => controller.abort()
  }, [refreshStudioMetadata])

  // Persist favorites and recents to localStorage
  useEffect(() => {
    try {
      localStorage.setItem(FAVORITES_STORAGE_KEY, JSON.stringify(favoritePatchIds))
    } catch {
      // Ignore storage errors
    }
  }, [favoritePatchIds])

  useEffect(() => {
    try {
      localStorage.setItem(RECENTS_STORAGE_KEY, JSON.stringify(recentPatchIds))
    } catch {
      // Ignore storage errors
    }
  }, [recentPatchIds])

  // Cleanup preview notice timeout on unmount
  useEffect(() => {
    return () => {
      if (previewNoticeTimerRef.current !== null) {
        window.clearTimeout(previewNoticeTimerRef.current)
      }
    }
  }, [])

  // Main /ws connection with exponential-backoff reconnection
  useEffect(() => {
    let isMounted = true
    let reconnectTimer: number | null = null
    let backoffMs = 1000

    const connect = () => {
      if (!isMounted) return
      const ws = new WebSocket(`${WS_URL}/ws`)
      wsRef.current = ws

      ws.onopen = () => {
        if (!isMounted || wsRef.current !== ws) {
          ws.close()
          return
        }
        backoffMs = 1000
        setWsStatus('connected')
        setError((prev) => (prev === 'Disconnected from server' ? null : prev))
        void refreshStudioMetadata()
      }

      ws.onmessage = (event) => {
        if (!isMounted || wsRef.current !== ws) return
        try {
          const data: unknown = JSON.parse(String(event.data))
          if (!data || typeof data !== 'object' || !('type' in data)) return
          const msg = data as {
            type: string
            sample?: Sample
            channel?: unknown
            patch?: Patch
          }

          if (msg.type === 'sample_updated' && msg.sample) {
            setSample(msg.sample)
            setLoading(false)
          } else if (msg.type === 'playback_started') {
            setPlaying(true)
          } else if (msg.type === 'playback_complete' || msg.type === 'playback_stopped') {
            setPlaying(false)
            stopStreaming()
          } else if (msg.type === 'patch_selected' && isSoundType(msg.channel) && msg.patch) {
            const channel = msg.channel
            const patch = msg.patch
            setCurrentSounds((prev) => ({ ...prev, [channel]: patch }))
          }
        } catch (parseErr) {
          console.warn('Ignored malformed WebSocket frame:', parseErr)
        }
      }

      ws.onerror = () => {
        if (!isMounted || wsRef.current !== ws) return
        ws.close()
      }

      ws.onclose = () => {
        if (!isMounted || wsRef.current !== ws) return
        wsRef.current = null
        setPlaying(false)
        stopStreaming()
        setWsStatus('reconnecting')
        const delay = backoffMs
        backoffMs = Math.min(15000, backoffMs * 2)
        reconnectTimer = window.setTimeout(connect, delay)
      }
    }

    connect()

    return () => {
      isMounted = false
      if (reconnectTimer !== null) {
        window.clearTimeout(reconnectTimer)
      }
      const active = wsRef.current
      wsRef.current = null
      if (active) {
        active.onopen = null
        active.onmessage = null
        active.onerror = null
        active.onclose = null
        active.close()
      }
    }
  }, [refreshStudioMetadata, stopStreaming])

  const commitBpm = useCallback(
    (rawValue: string): number => {
      const parsed = parseInt(rawValue, 10)
      let clamped = bpm
      if (!Number.isNaN(parsed)) {
        clamped = Math.max(40, Math.min(200, parsed))
      }
      setBpm(clamped)
      setBpmInput(String(clamped))
      return clamped
    },
    [bpm]
  )

  const handleUpdateLlmConfig = async (provider?: string, model?: string) => {
    setSettingsLoading(true)
    setError(null)
    try {
      const updated = await updateLlmConfigApi(provider, model)
      setLlmConfig(updated)
      setHealth((prev) =>
        prev
          ? { ...prev, llm_provider: updated.provider, llm_model: updated.model }
          : prev
      )
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Failed to update LLM configuration')
    } finally {
      setSettingsLoading(false)
    }
  }

  const handleRetrySettings = async () => {
    setSettingsLoading(true)
    try {
      await refreshStudioMetadata()
    } finally {
      setSettingsLoading(false)
    }
  }

  const handleApplyPreset = (preset: VibePreset) => {
    setPrompt(preset.prompt)
    setKey(preset.key)
    setBpm(preset.bpm)
    setBpmInput(String(preset.bpm))
    setBars(preset.bars)
  }

  const handleStartSession = async () => {
    const cleanPrompt = prompt.trim()
    if (!cleanPrompt) return
    const syncedBpm = commitBpm(bpmInput)

    setLoading(true)
    setError(null)
    try {
      const nextSample = await startSessionApi(cleanPrompt, key, syncedBpm, bars)
      setSample(nextSample)
      setStep('pad')
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Failed to start session')
    } finally {
      setLoading(false)
    }
  }

  const stop = useCallback(async () => {
    try {
      await stopSample()
    } catch (e) {
      console.error('Stop failed:', e)
    } finally {
      stopStreaming()
      setPlaying(false)
    }
  }, [stopStreaming])

  const play = async (layers?: SoundType[]) => {
    setError(null)
    try {
      await startStreaming()
      await playSample(layers)
    } catch (e: unknown) {
      console.error('Play failed:', e)
      setError(e instanceof Error ? e.message : 'Playback failed')
      setPlaying(false)
      stopStreaming()
    }
  }

  const handleGenerateLayer = async (sound: SoundType, isRedo = false) => {
    if (isRedo && playing) {
      await stop()
    }
    setLoading(true)
    setError(null)
    try {
      const updated = await generateLayerApi(sound)
      setSample(updated)
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Generation failed')
    } finally {
      setLoading(false)
    }
  }

  const handleExportMidi = async () => {
    setError(null)
    try {
      const data = await exportMidiApi()
      triggerBase64Download(data.data, 'audio/midi', data.filename)
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'MIDI export failed')
    }
  }

  const handleExportAudio = async () => {
    setExporting(true)
    setError(null)
    try {
      const data = await exportAudioApi()
      triggerBase64Download(data.data, 'audio/wav', data.filename)
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Audio export failed')
    } finally {
      setExporting(false)
    }
  }

  const handleImproveLayers = async () => {
    const hasFeedback = SOUND_CHANNELS.some((ch) => feedback[ch].trim().length > 0)
    if (!hasFeedback) {
      setError('Enter feedback for at least one layer before improving.')
      return
    }

    if (playing) {
      await stop()
    }

    setImproving(true)
    setError(null)
    try {
      const updated = await improveLayersApi(feedback)
      setSample(updated)
      setFeedback({ pad: '', lead: '', bass: '' })
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Failed to improve layers')
    } finally {
      setImproving(false)
    }
  }

  const handleRestart = async () => {
    if (playing) {
      await stop()
    }
    setSample(null)
    setStep('setup')
    setPrompt('')
    setFeedback({ pad: '', lead: '', bass: '' })
    setError(null)
  }

  const getLayer = (sound: SoundType) => sample?.layers.find((l) => l.sound === sound)

  const isStepUnlocked = useCallback(
    (target: Step): boolean => {
      if (target === 'setup') return true
      if (!sample) return false
      if (target === 'pad') return true
      const hasPad = sample.layers.some((l) => l.sound === 'pad')
      const hasLead = sample.layers.some((l) => l.sound === 'lead')
      const hasBass = sample.layers.some((l) => l.sound === 'bass')
      if (target === 'lead') return hasPad || hasLead || hasBass
      if (target === 'bass') return hasLead || hasBass
      return sample.layers.length > 0
    },
    [sample]
  )

  const resumeStepTarget = useMemo<Step | null>(() => {
    if (!sample) return null
    const hasPad = sample.layers.some((l) => l.sound === 'pad')
    const hasLead = sample.layers.some((l) => l.sound === 'lead')
    const hasBass = sample.layers.some((l) => l.sound === 'bass')
    if (hasBass) return 'complete'
    if (hasLead) return 'bass'
    if (hasPad) return 'lead'
    return 'pad'
  }, [sample])

  const handleStepSelect = async (target: Step) => {
    if (!isStepUnlocked(target) || target === step) return
    if (playing) {
      await stop()
    }
    setStep(target)
  }

  const nextStep = async () => {
    if (playing) {
      await stop()
    }
    const order: Step[] = ['setup', 'pad', 'lead', 'bass', 'complete']
    const idx = order.indexOf(step)
    if (idx < order.length - 1) {
      setStep(order[idx + 1])
    }
  }

  // Sound Picker fetching (explicit offset avoids reset loop on Load More)
  const loadPatches = useCallback(
    async (soundType: SoundType, offset: number, append: boolean) => {
      if (patchAbortRef.current) {
        patchAbortRef.current.abort()
      }
      const controller = new AbortController()
      patchAbortRef.current = controller

      setPatchLoading(true)
      setPatchError(null)
      try {
        const data = await fetchPatches(
          soundType,
          {
            search: patchSearch.trim() || undefined,
            category: patchCategory || undefined,
            subCategory: patchSubCategory || undefined,
            allSounds: showAllSounds,
            limit: PATCH_LIMIT,
            offset,
          },
          controller.signal
        )
        if (controller.signal.aborted) return

        setPatchCategories(data.categories || [])
        setPatchSubcategories(data.subcategories || [])
        setPatchTotal(typeof data.total === 'number' ? data.total : null)
        if (showAllSounds && !patchSearch.trim() && !patchCategory && !patchSubCategory && data.total > 0) {
          setCatalogTotal(data.total)
        }
        setPatches((prev) => (append ? [...prev, ...data.patches] : data.patches))
      } catch (e: unknown) {
        if (e instanceof DOMException && e.name === 'AbortError') return
        console.error('Failed to fetch patches:', e)
        setPatchError(e instanceof Error ? e.message : 'Unable to load sounds right now.')
      } finally {
        if (!controller.signal.aborted) {
          setPatchLoading(false)
        }
      }
    },
    [patchCategory, patchSearch, patchSubCategory, showAllSounds]
  )

  const closeSoundPicker = useCallback(() => {
    if (patchAbortRef.current) {
      patchAbortRef.current.abort()
      patchAbortRef.current = null
    }
    setShowSoundPicker(null)
    setPatchError(null)
    setPreviewNotice(null)
  }, [])

  const openSoundPicker = useCallback((soundType: SoundType) => {
    setShowSoundPicker(soundType)
    setPatchSearch('')
    setPatchCategory('')
    setPatchSubCategory('')
    setPatchError(null)
    setPreviewNotice(null)
  }, [])

  // Debounced reload when Sound Picker filter or channel changes
  useEffect(() => {
    if (!showSoundPicker) return
    const timeout = window.setTimeout(() => {
      void loadPatches(showSoundPicker, 0, false)
    }, 180)
    return () => {
      window.clearTimeout(timeout)
    }
  }, [loadPatches, showSoundPicker])

  // Escape-to-close for Sound Browser dialog
  useEffect(() => {
    if (!showSoundPicker) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        closeSoundPicker()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [closeSoundPicker, showSoundPicker])

  const loadMorePatches = useCallback(() => {
    if (!showSoundPicker || patchLoading) return
    void loadPatches(showSoundPicker, patches.length, true)
  }, [loadPatches, patchLoading, patches.length, showSoundPicker])

  const showTransientPreviewNotice = useCallback((message: string) => {
    setPreviewNotice(message)
    if (previewNoticeTimerRef.current !== null) {
      window.clearTimeout(previewNoticeTimerRef.current)
    }
    previewNoticeTimerRef.current = window.setTimeout(() => {
      setPreviewNotice(null)
      previewNoticeTimerRef.current = null
    }, 3500)
  }, [])

  const handleSelectPatch = async (patch: Patch) => {
    if (!showSoundPicker) return
    setPatchError(null)
    try {
      const result = await selectPatchApi(showSoundPicker, patch.id)
      const chosen = result.patch ?? patch
      setCurrentSounds((prev) => ({ ...prev, [showSoundPicker]: chosen }))
      setRecentPatchIds((prev) => [chosen.id, ...prev.filter((id) => id !== chosen.id)].slice(0, 24))
      closeSoundPicker()
    } catch (e: unknown) {
      setPatchError(e instanceof Error ? e.message : 'Failed to select patch')
    }
  }

  const handlePreviewPatch = async (patch: Patch) => {
    if (!showSoundPicker) return
    setPreviewingPatchId(patch.id)
    setPatchError(null)
    try {
      const result = await previewPatchApi(showSoundPicker, patch.id)
      if (result.midi_applied === false) {
        showTransientPreviewNotice(`"${patch.name}" selected for browse mode (connect MONTAGE M to audition audio).`)
      } else {
        showTransientPreviewNotice(`Auditioned "${patch.name}" on ${showSoundPicker.toUpperCase()}.`)
      }
    } catch (e: unknown) {
      const msg = e instanceof Error ? e.message : 'Preview unavailable'
      showTransientPreviewNotice(msg)
    } finally {
      setPreviewingPatchId(null)
    }
  }

  const toggleFavorite = (patchId: string) => {
    setFavoritePatchIds((prev) => {
      if (prev.includes(patchId)) {
        return prev.filter((id) => id !== patchId)
      }
      return [patchId, ...prev].slice(0, 200)
    })
  }

  const visiblePatches = useMemo(() => {
    let list = patches
    if (showFavoritesOnly) {
      list = list.filter((p) => favoritePatchIds.includes(p.id))
    }
    if (showRecentOnly) {
      list = list.filter((p) => recentPatchIds.includes(p.id))
    }
    if (sortMode === 'az') {
      list = [...list].sort((a, b) => a.name.localeCompare(b.name))
    } else {
      list = [...list].sort((a, b) => {
        const cat = a.category.localeCompare(b.category)
        if (cat !== 0) return cat
        return a.name.localeCompare(b.name)
      })
    }
    return list
  }, [patches, favoritePatchIds, recentPatchIds, showFavoritesOnly, showRecentOnly, sortMode])

  const letterIndex = useMemo(() => {
    const letters = new Set<string>()
    for (const patch of visiblePatches) {
      const letter = patch.name.trim().charAt(0).toUpperCase()
      if (letter) letters.add(letter)
    }
    return Array.from(letters).sort()
  }, [visiblePatches])

  const jumpToLetter = (letter: string) => {
    if (!soundPickerListRef.current) return
    const target = soundPickerListRef.current.querySelector(`[data-letter="${letter}"]`)
    if (target instanceof HTMLElement) {
      target.scrollIntoView({ behavior: 'smooth', block: 'start' })
    }
  }

  const currentStepInfo = STEPS.find((s) => s.id === step)
  const currentSound = currentStepInfo?.sound
  const defaultBrowseChannel: SoundType = currentSound ?? 'pad'

  const activeLlmLabel = llmConfig
    ? `${llmConfig.provider} · ${llmConfig.model}`
    : health?.llm_model
      ? `${health.llm_provider ?? 'llm'} · ${health.llm_model}`
      : 'LLM Offline'

  const midiConnected = Boolean(health?.midi_connected)
  const midiTitle = health?.midi_ports?.length
    ? `MIDI ports: ${health.midi_ports.join(', ')}`
    : 'No hardware MIDI ports detected'

  return (
    <div className="app">
      <header className="studio-header">
        <div className="brand-block">
          <div className="brand-title-row">
            <span className="brand-led" aria-hidden="true" />
            <h1>JUNO</h1>
          </div>
          <span className="brand-subtitle">AI Synth Composer · MONTAGE M</span>
        </div>

        <div className="header-actions">
          <button
            type="button"
            className="sounds-header-btn"
            onClick={() => openSoundPicker(defaultBrowseChannel)}
          >
            <span className="sounds-btn-label">Sounds</span>
            <span className="sounds-btn-count">{catalogTotal.toLocaleString()}</span>
          </button>
          <button
            type="button"
            className={`settings-btn ${showSettings ? 'active' : ''}`}
            onClick={() => setShowSettings((prev) => !prev)}
            aria-label={showSettings ? 'Close LLM settings' : 'Open LLM settings'}
            aria-expanded={showSettings}
          >
            {showSettings ? '×' : '⚙'}
          </button>
        </div>
      </header>

      {/* Studio Status Strip */}
      <div className="status-strip" role="region" aria-label="Studio status">
        <div className="status-pills">
          <span className={`status-pill ws-${wsStatus}`}>
            <span className="status-dot" aria-hidden="true" />
            {wsStatus === 'connected' && 'Backend Live'}
            {wsStatus === 'connecting' && 'Connecting...'}
            {wsStatus === 'reconnecting' && 'Reconnecting...'}
            {transport !== 'idle' && (
              <span className="status-sub">
                {transport === 'webrtc'
                  ? 'WebRTC'
                  : bufferMs !== null
                    ? `WS ${bufferMs}ms`
                    : 'WS Audio'}
              </span>
            )}
          </span>

          <span
            className={`status-pill ${midiConnected ? 'midi-online' : 'midi-offline'}`}
            title={midiTitle}
          >
            <span className="status-dot" aria-hidden="true" />
            {midiConnected
              ? 'MONTAGE Connected'
              : 'Hardware Offline · Browse & Compose Mode'}
          </span>

          <button
            type="button"
            className="status-pill llm-pill"
            onClick={() => setShowSettings((prev) => !prev)}
            title="Click to configure AI provider and model"
          >
            <span className="status-tag">AI</span>
            <span className="status-model">{activeLlmLabel}</span>
          </button>
        </div>

        {playing && (
          <button
            type="button"
            className="transport-stop-pill"
            onClick={() => void stop()}
            aria-label="Stop playback"
          >
            <span className="transport-pulse" aria-hidden="true" />
            ■ Stop
          </button>
        )}
      </div>

      {/* Settings Drawer */}
      {showSettings && (
        <section className="settings-panel" aria-label="AI model settings">
          {llmConfig ? (
            <div className="settings-grid">
              <div className="settings-row">
                <label htmlFor="llm-provider-select">Provider</label>
                <select
                  id="llm-provider-select"
                  value={llmConfig.provider}
                  disabled={settingsLoading}
                  onChange={(e) => void handleUpdateLlmConfig(e.target.value, undefined)}
                >
                  {llmConfig.available_providers.map((p) => (
                    <option key={p} value={p}>
                      {p}
                    </option>
                  ))}
                </select>
              </div>
              <div className="settings-row">
                <label htmlFor="llm-model-select">Model</label>
                <select
                  id="llm-model-select"
                  value={llmConfig.model}
                  disabled={settingsLoading}
                  onChange={(e) => void handleUpdateLlmConfig(undefined, e.target.value)}
                >
                  {(llmConfig.available_models[llmConfig.provider] || []).map((m) => (
                    <option key={m} value={m}>
                      {m}
                    </option>
                  ))}
                </select>
              </div>
            </div>
          ) : (
            <div className="settings-offline">
              <div className="settings-offline-copy">
                <strong>AI settings unavailable</strong>
                <span>Could not load model configuration from the Juno server.</span>
              </div>
              <button
                type="button"
                className="settings-retry-btn"
                onClick={() => void handleRetrySettings()}
                disabled={settingsLoading}
              >
                {settingsLoading ? 'Checking...' : 'Retry'}
              </button>
            </div>
          )}
        </section>
      )}

      {/* Progress Stepper */}
      <nav className="progress" aria-label="Composition steps">
        {STEPS.map((s, i) => {
          const unlocked = isStepUnlocked(s.id)
          const active = step === s.id
          const currentIdx = STEPS.findIndex((x) => x.id === step)
          const completed =
            i < currentIdx ||
            (s.sound ? Boolean(sample?.layers.some((l) => l.sound === s.sound)) : false)

          return (
            <button
              key={s.id}
              type="button"
              className={`progress-step ${active ? 'active' : ''} ${completed && !active ? 'done' : ''}`}
              disabled={!unlocked}
              aria-current={active ? 'step' : undefined}
              onClick={() => void handleStepSelect(s.id)}
            >
              <span className="step-num">{i + 1}</span>
              <span className="step-label">{s.label.split('. ')[1]}</span>
            </button>
          )
        })}
      </nav>

      {error && (
        <div className="error" role="alert">
          <span className="error-text">{error}</span>
          <button
            type="button"
            className="error-dismiss"
            onClick={() => setError(null)}
            aria-label="Dismiss error"
          >
            ×
          </button>
        </div>
      )}

      <main>
        {/* Step 1: Setup */}
        {step === 'setup' && (
          <section className="step-content">
            {sample && resumeStepTarget && (
              <div className="resume-banner">
                <div className="resume-copy">
                  <span className="resume-kicker">Active session</span>
                  <span className="resume-summary">
                    "{formatPromptPreview(sample.prompt)}" · {sample.key} · {sample.bpm} BPM
                  </span>
                </div>
                <button
                  type="button"
                  className="resume-btn"
                  onClick={() => setStep(resumeStepTarget)}
                >
                  Resume →
                </button>
              </div>
            )}

            <div className="step-heading">
              <h2>What do you want to create?</h2>
              <p className="step-sub">
                Describe the mood, texture, or reference style. Juno composes chords, melody, and bass for MONTAGE M.
              </p>
            </div>

            <div className="presets-section">
              <span className="presets-label">Quick-start vibes</span>
              <div className="presets-grid">
                {VIBE_PRESETS.map((preset) => {
                  const isSelected =
                    prompt.trim() === preset.prompt &&
                    key === preset.key &&
                    bpm === preset.bpm &&
                    bars === preset.bars
                  return (
                    <button
                      key={preset.id}
                      type="button"
                      className={`preset-chip ${isSelected ? 'selected' : ''}`}
                      onClick={() => handleApplyPreset(preset)}
                    >
                      <span className="preset-title">{preset.title}</span>
                      <span className="preset-subtitle">{preset.subtitle}</span>
                      <span className="preset-meta">
                        {preset.key} · {preset.bpm} BPM · {preset.bars} bars
                      </span>
                    </button>
                  )
                })}
              </div>
            </div>

            <div className="prompt-field">
              <label htmlFor="prompt-input" className="field-label">
                Composition brief
              </label>
              <textarea
                id="prompt-input"
                value={prompt}
                onChange={(e) => setPrompt(e.target.value)}
                placeholder="Describe the vibe... e.g., 'Vangelis-style atmospheric piece with lush pads and soaring melody'"
                rows={4}
              />
            </div>

            <div className="settings">
              <div className="setting">
                <label htmlFor="key-select">Key</label>
                <select
                  id="key-select"
                  value={key}
                  onChange={(e) => setKey(e.target.value)}
                >
                  {KEYS.map((k) => (
                    <option key={k} value={k}>
                      {k}
                    </option>
                  ))}
                </select>
              </div>

              <div className="setting">
                <label htmlFor="bpm-input">BPM</label>
                <input
                  id="bpm-input"
                  type="text"
                  inputMode="numeric"
                  value={bpmInput}
                  onChange={(e) => {
                    const val = e.target.value.replace(/[^0-9]/g, '')
                    setBpmInput(val)
                    const num = parseInt(val, 10)
                    if (!Number.isNaN(num) && num >= 40 && num <= 200) {
                      setBpm(num)
                    }
                  }}
                  onBlur={() => {
                    commitBpm(bpmInput)
                  }}
                  onFocus={(e) => e.target.select()}
                  placeholder="40–200"
                />
              </div>

              <div className="setting">
                <label htmlFor="bars-select">Bars</label>
                <select
                  id="bars-select"
                  value={bars}
                  onChange={(e) => setBars(Number(e.target.value))}
                >
                  {[2, 4, 8, 16].map((b) => (
                    <option key={b} value={b}>
                      {b} bars
                    </option>
                  ))}
                </select>
              </div>
            </div>

            <div className="setup-footer">
              <button
                type="button"
                onClick={() => void handleStartSession()}
                disabled={loading || !prompt.trim()}
                className="primary-btn"
              >
                {loading ? 'Starting Session...' : 'Start Creating'}
              </button>
            </div>
          </section>
        )}

        {/* Layer Steps */}
        {['pad', 'lead', 'bass'].includes(step) && sample && (
          <section className="step-content">
            <div className="sample-meta">
              <span className="prompt-preview">"{formatPromptPreview(sample.prompt)}"</span>
              <span>{sample.key}</span>
              <span>{sample.bpm} BPM</span>
              <span>{sample.bars} bars</span>
            </div>

            <h2>
              {step === 'pad' && 'Step 2: Generate Chords'}
              {step === 'lead' && 'Step 3: Generate Melody'}
              {step === 'bass' && 'Step 4: Generate Bass'}
            </h2>

            <p className="hint">
              {step === 'pad' && 'The pad creates the harmonic foundation.'}
              {step === 'lead' && 'The melody plays on top of your chords.'}
              {step === 'bass' && 'The bass locks in with chords and melody.'}
            </p>

            {/* Show generated layers */}
            {sample.layers.length > 0 && (
              <div className="layers-preview">
                {sample.layers.map((layer) => (
                  <div
                    key={layer.id}
                    className={`layer-chip ${layer.sound === currentSound ? 'current' : ''}`}
                  >
                    <span className="chip-sound">{layer.sound}</span>
                    <span className="chip-name">{layer.name}</span>
                    <button
                      type="button"
                      onClick={() => openSoundPicker(layer.sound)}
                      className="chip-patch"
                      title="Change MONTAGE M sound"
                    >
                      {layer.patch_name || currentSounds[layer.sound]?.name || 'Default Sound'}
                    </button>
                    <button
                      type="button"
                      onClick={() => void play([layer.sound])}
                      disabled={playing}
                      className="chip-play"
                      aria-label={`Play ${layer.sound} layer`}
                    >
                      ▶
                    </button>
                  </div>
                ))}
              </div>
            )}

            {/* Current layer */}
            {currentSound && (
              <div className="current-layer">
                {!getLayer(currentSound) ? (
                  <button
                    type="button"
                    onClick={() => void handleGenerateLayer(currentSound)}
                    disabled={loading}
                    className="generate-btn large"
                  >
                    {loading ? 'Generating...' : `Generate ${currentSound.toUpperCase()}`}
                  </button>
                ) : (
                  <div className={`layer-result ${loading ? 'regenerating' : ''}`}>
                    {loading && <div className="regen-overlay">Regenerating...</div>}
                    <div className="layer-info">
                      <span className="layer-sound">{currentSound.toUpperCase()}</span>
                      <span className="layer-name">{getLayer(currentSound)?.name}</span>
                      <span className="layer-notes">
                        {getLayer(currentSound)?.notes.length} notes
                      </span>
                    </div>
                    <button
                      type="button"
                      onClick={() => openSoundPicker(currentSound)}
                      className="sound-select-btn"
                    >
                      <span className="sound-select-label">Patch</span>
                      <span className="sound-select-value">
                        {getLayer(currentSound)?.patch_name ||
                          currentSounds[currentSound]?.name ||
                          'Default Sound'}
                      </span>
                      <span className="sound-select-action">Browse</span>
                    </button>
                    <div className="layer-actions">
                      <button
                        type="button"
                        onClick={() => void play([currentSound])}
                        disabled={playing || loading}
                        className="action-btn play"
                      >
                        {playing ? 'Playing...' : '▶ Play Layer'}
                      </button>
                      <button
                        type="button"
                        onClick={() => void stop()}
                        disabled={!playing}
                        className="action-btn stop"
                        aria-label="Stop playback"
                      >
                        ■
                      </button>
                      <button
                        type="button"
                        onClick={() => void handleGenerateLayer(currentSound, true)}
                        disabled={loading}
                        className="action-btn regen"
                      >
                        <span className={`regen-icon ${loading ? 'spinning' : ''}`} aria-hidden="true">
                          ↻
                        </span>
                        <span>{loading ? 'Redoing...' : 'Redo'}</span>
                      </button>
                    </div>
                  </div>
                )}
              </div>
            )}

            {/* Play all */}
            {sample.layers.length > 1 && (
              <button
                type="button"
                onClick={() => void play()}
                disabled={playing}
                className="play-all-btn"
              >
                ▶ Play All Layers Together
              </button>
            )}

            {/* Next */}
            {currentSound && getLayer(currentSound) && (
              <button type="button" onClick={() => void nextStep()} className="next-btn">
                {step === 'bass' ? 'Finish & Export →' : 'Continue to Next Layer →'}
              </button>
            )}
          </section>
        )}

        {/* Step 5: Complete & Export */}
        {step === 'complete' && sample && (
          <section className="step-content complete">
            <h2>Composition Ready</h2>
            <div className="sample-meta centered">
              <span className="prompt-preview">"{formatPromptPreview(sample.prompt)}"</span>
              <span>{sample.key}</span>
              <span>{sample.bpm} BPM</span>
              <span>{sample.bars} bars</span>
            </div>

            <div className="final-layers">
              {sample.layers.map((layer) => (
                <div key={layer.id} className="final-layer">
                  <span className="fl-sound">{layer.sound.toUpperCase()}</span>
                  <span className="fl-name">{layer.name}</span>
                  <button
                    type="button"
                    onClick={() => openSoundPicker(layer.sound)}
                    className="fl-patch"
                  >
                    {layer.patch_name || currentSounds[layer.sound]?.name || 'Default Sound'}
                  </button>
                  <button
                    type="button"
                    onClick={() => void play([layer.sound])}
                    disabled={playing}
                    className="fl-play"
                    aria-label={`Play ${layer.sound} layer`}
                  >
                    ▶
                  </button>
                </div>
              ))}
            </div>

            <div className="final-controls">
              <button
                type="button"
                onClick={() => void play()}
                disabled={playing || exporting || improving}
                className="big-btn play"
              >
                {playing ? 'Playing...' : '▶ Play All'}
              </button>
              <button
                type="button"
                onClick={() => void stop()}
                disabled={!playing}
                className="big-btn stop"
                aria-label="Stop playback"
              >
                ■ Stop
              </button>
            </div>

            {/* Improve Section */}
            <div className="improve-section">
              <h3>Refine with AI</h3>
              <p className="improve-hint">
                Add notes for any layer to iterate on its musical phrasing and harmony.
              </p>

              <div className="feedback-inputs">
                {sample.layers.map((layer) => (
                  <div key={layer.id} className="feedback-row">
                    <label htmlFor={`feedback-${layer.sound}`}>
                      {layer.sound.toUpperCase()}
                    </label>
                    <input
                      id={`feedback-${layer.sound}`}
                      type="text"
                      placeholder={`e.g., "make it more ${
                        layer.sound === 'pad'
                          ? 'dramatic'
                          : layer.sound === 'lead'
                            ? 'melodic'
                            : 'groovy'
                      }"`}
                      value={feedback[layer.sound]}
                      onChange={(e) =>
                        setFeedback((prev) => ({
                          ...prev,
                          [layer.sound]: e.target.value,
                        }))
                      }
                      disabled={improving}
                    />
                  </div>
                ))}
              </div>

              <button
                type="button"
                onClick={() => void handleImproveLayers()}
                disabled={
                  improving ||
                  playing ||
                  !SOUND_CHANNELS.some((ch) => feedback[ch].trim().length > 0)
                }
                className="improve-btn"
              >
                {improving ? 'Refining Layers...' : 'Apply Feedback'}
              </button>
            </div>

            <div className="final-controls">
              <button
                type="button"
                onClick={() => void handleExportAudio()}
                disabled={exporting || playing || improving}
                className="big-btn export"
              >
                {exporting ? 'Recording WAV...' : '↓ Export WAV'}
              </button>
              <button
                type="button"
                onClick={() => void handleExportMidi()}
                disabled={exporting || improving}
                className="big-btn export"
              >
                ↓ Export MIDI
              </button>
            </div>

            <button
              type="button"
              onClick={() => void handleRestart()}
              className="restart-btn"
            >
              Start Over
            </button>
          </section>
        )}
      </main>

      {/* Sound Browser Modal */}
      {showSoundPicker && (
        <div
          className="sound-picker-overlay"
          onClick={closeSoundPicker}
          role="presentation"
        >
          <div
            className="sound-picker"
            role="dialog"
            aria-modal="true"
            aria-labelledby="sound-picker-title"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="sound-picker-header">
              <div className="sound-picker-title-group">
                <h2 id="sound-picker-title">MONTAGE M Sound Browser</h2>
                <span className="sound-picker-count">
                  {showFavoritesOnly || showRecentOnly
                    ? `${visiblePatches.length} matching sounds`
                    : patchTotal !== null
                      ? `Showing ${patches.length.toLocaleString()} of ${patchTotal.toLocaleString()} sounds`
                      : `${patches.length.toLocaleString()} sounds`}
                </span>
              </div>
              <button
                type="button"
                className="sound-picker-close"
                onClick={closeSoundPicker}
                aria-label="Close sound browser"
              >
                ×
              </button>
            </div>

            <div className="sound-picker-channels" role="tablist" aria-label="Target synth part">
              {SOUND_CHANNELS.map((ch) => {
                const assigned = currentSounds[ch]?.name
                return (
                  <button
                    key={ch}
                    type="button"
                    role="tab"
                    aria-selected={showSoundPicker === ch}
                    className={`channel-tab ${showSoundPicker === ch ? 'active' : ''}`}
                    onClick={() => setShowSoundPicker(ch)}
                  >
                    <span className="channel-tab-name">{ch.toUpperCase()}</span>
                    <span className="channel-tab-patch">{assigned || 'Default'}</span>
                  </button>
                )
              })}
            </div>

            <div className="sound-picker-controls">
              <div className="sound-picker-search">
                <label htmlFor="patch-search-input" className="sr-only">
                  Search patches
                </label>
                <span className="sound-picker-icon" aria-hidden="true">
                  ⌕
                </span>
                <input
                  id="patch-search-input"
                  type="text"
                  placeholder="Search by patch name, category, or timbre..."
                  value={patchSearch}
                  onChange={(e) => setPatchSearch(e.target.value)}
                />
                {patchSearch && (
                  <button
                    type="button"
                    className="sound-picker-clear"
                    onClick={() => setPatchSearch('')}
                    aria-label="Clear search"
                  >
                    ×
                  </button>
                )}
              </div>

              <div className="sound-picker-filters">
                <div className="sound-picker-chips">
                  {patchCategories.slice(0, 8).map((cat) => (
                    <button
                      key={cat.id}
                      type="button"
                      className={`sound-chip ${patchCategory === cat.name ? 'active' : ''}`}
                      onClick={() => {
                        setPatchCategory((prev) => (prev === cat.name ? '' : cat.name))
                        setPatchSubCategory('')
                      }}
                    >
                      {cat.name}
                    </button>
                  ))}
                </div>

                <div className="sound-picker-selects">
                  <label htmlFor="patch-category-select" className="sr-only">
                    Category
                  </label>
                  <select
                    id="patch-category-select"
                    value={patchCategory}
                    onChange={(e) => {
                      setPatchCategory(e.target.value)
                      setPatchSubCategory('')
                    }}
                  >
                    <option value="">All Categories</option>
                    {patchCategories.map((cat) => (
                      <option key={cat.id} value={cat.name}>
                        {cat.name} ({cat.count})
                      </option>
                    ))}
                  </select>

                  <label htmlFor="patch-subcategory-select" className="sr-only">
                    Subcategory
                  </label>
                  <select
                    id="patch-subcategory-select"
                    value={patchSubCategory}
                    onChange={(e) => setPatchSubCategory(e.target.value)}
                    disabled={!patchSubcategories.length}
                  >
                    <option value="">All Subcategories</option>
                    {patchSubcategories.map((sub) => (
                      <option key={sub} value={sub}>
                        {sub}
                      </option>
                    ))}
                  </select>

                  <button
                    type="button"
                    className="sound-picker-reset"
                    onClick={() => {
                      setPatchSearch('')
                      setPatchCategory('')
                      setPatchSubCategory('')
                      setShowFavoritesOnly(false)
                      setShowRecentOnly(false)
                      setShowAllSounds(true)
                    }}
                  >
                    Reset
                  </button>
                </div>
              </div>

              <div className="sound-picker-toggles">
                <label className="sound-picker-toggle" htmlFor="toggle-all-sounds">
                  <input
                    id="toggle-all-sounds"
                    type="checkbox"
                    checked={showAllSounds}
                    onChange={(e) => setShowAllSounds(e.target.checked)}
                  />
                  <span>All categories</span>
                </label>

                <label className="sound-picker-toggle" htmlFor="toggle-favorites-only">
                  <input
                    id="toggle-favorites-only"
                    type="checkbox"
                    checked={showFavoritesOnly}
                    onChange={(e) => {
                      setShowFavoritesOnly(e.target.checked)
                      if (e.target.checked) setShowRecentOnly(false)
                    }}
                  />
                  <span>Favorites ({favoritePatchIds.length})</span>
                </label>

                <label className="sound-picker-toggle" htmlFor="toggle-recent-only">
                  <input
                    id="toggle-recent-only"
                    type="checkbox"
                    checked={showRecentOnly}
                    onChange={(e) => {
                      setShowRecentOnly(e.target.checked)
                      if (e.target.checked) setShowFavoritesOnly(false)
                    }}
                  />
                  <span>Recent</span>
                </label>

                <label htmlFor="patch-sort-select" className="sr-only">
                  Sort order
                </label>
                <select
                  id="patch-sort-select"
                  className="sound-picker-sort"
                  value={sortMode}
                  onChange={(e) => setSortMode(e.target.value as 'az' | 'category')}
                >
                  <option value="az">Sort A–Z</option>
                  <option value="category">Sort by Category</option>
                </select>
              </div>
            </div>

            {previewNotice && (
              <div className="sound-picker-notice" role="status">
                {previewNotice}
              </div>
            )}

            {patchError && (
              <div className="sound-picker-error" role="alert">
                {patchError}
              </div>
            )}

            {letterIndex.length > 0 && (
              <div className="sound-picker-letterbar" aria-label="Jump to letter">
                {letterIndex.map((letter) => (
                  <button
                    key={letter}
                    type="button"
                    onClick={() => jumpToLetter(letter)}
                  >
                    {letter}
                  </button>
                ))}
              </div>
            )}

            <div className="sound-picker-list" ref={soundPickerListRef}>
              {visiblePatches.length === 0 && !patchLoading && !patchError && (
                <div className="sound-picker-empty">
                  No sounds match your current filters. Try clearing your search.
                </div>
              )}

              {visiblePatches.map((patch) => {
                const isSelected = currentSounds[showSoundPicker]?.id === patch.id
                const isFavorite = favoritePatchIds.includes(patch.id)
                const isPreviewing = previewingPatchId === patch.id

                return (
                  <div
                    key={patch.id}
                    className={`sound-option ${isSelected ? 'selected' : ''}`}
                    data-letter={patch.name.trim().charAt(0).toUpperCase()}
                  >
                    <button
                      type="button"
                      className="sound-option-select"
                      onClick={() => void handleSelectPatch(patch)}
                    >
                      <span className="sound-option-name">{patch.name}</span>
                      <span className="sound-option-meta">
                        {patch.category}
                        {patch.sub_category ? ` · ${patch.sub_category}` : ''}
                      </span>
                    </button>

                    <div className="sound-option-actions">
                      <button
                        type="button"
                        className={`sound-preview-btn ${isPreviewing ? 'active' : ''}`}
                        onClick={() => void handlePreviewPatch(patch)}
                        disabled={previewingPatchId !== null}
                        aria-label={`Preview ${patch.name}`}
                        title={
                          midiConnected
                            ? `Audition ${patch.name} on MONTAGE M`
                            : 'Audition patch (requires MONTAGE M MIDI)'
                        }
                      >
                        {isPreviewing ? '…' : '▶'}
                      </button>

                      <button
                        type="button"
                        className={`sound-favorite ${isFavorite ? 'active' : ''}`}
                        onClick={() => toggleFavorite(patch.id)}
                        aria-pressed={isFavorite}
                        aria-label={
                          isFavorite
                            ? `Remove ${patch.name} from favorites`
                            : `Add ${patch.name} to favorites`
                        }
                      >
                        ★
                      </button>
                    </div>
                  </div>
                )
              })}
            </div>

            <div className="sound-picker-footer">
              <button
                type="button"
                className="sound-picker-load"
                onClick={loadMorePatches}
                disabled={
                  patchLoading || (patchTotal !== null && patches.length >= patchTotal)
                }
              >
                {patchLoading
                  ? 'Loading sounds...'
                  : patchTotal !== null && patches.length >= patchTotal
                    ? `All ${patchTotal.toLocaleString()} sounds loaded`
                    : 'Load more sounds'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}

export default App

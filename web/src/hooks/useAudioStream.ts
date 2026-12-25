import { useCallback, useEffect, useRef, useState } from 'react'

export type AudioTransport = 'webrtc' | 'ws' | 'idle'

interface PlayoutDelayReceiver extends RTCRtpReceiver {
  playoutDelayHint?: number
}

type InlineAudioElement = HTMLAudioElement & {
  playsInline?: boolean
}

const MAX_SCRIPT_QUEUE_CHUNKS = 20
const SCRIPT_STATUS_INTERVAL_MS = 80
const UI_BUFFER_UPDATE_INTERVAL_MS = 180

const IS_IOS = (() => {
  if (typeof navigator === 'undefined') return false
  const ua = navigator.userAgent
  return /iP(ad|hone|od)/.test(ua) || (ua.includes('Mac') && 'ontouchend' in document)
})()

export function useAudioStream(wsUrl: string) {
  const [transport, setTransport] = useState<AudioTransport>('idle')
  const [bufferMs, setBufferMs] = useState<number | null>(null)

  const audioContextRef = useRef<AudioContext | null>(null)
  const workletNodeRef = useRef<AudioWorkletNode | null>(null)
  const scriptNodeRef = useRef<ScriptProcessorNode | null>(null)
  const scriptQueueRef = useRef<{ data: Float32Array; offset: number; channels: number }[]>([])
  const scriptConfigRef = useRef<{ sampleRate: number; channels: number } | null>(null)
  const lastScriptStatusMsRef = useRef(0)
  const lastUiBufferUpdateMsRef = useRef(0)

  const wsRef = useRef<WebSocket | null>(null)
  const rtcWsRef = useRef<WebSocket | null>(null)
  const rtcPcRef = useRef<RTCPeerConnection | null>(null)
  const rtcAudioElRef = useRef<InlineAudioElement | null>(null)
  const rtcSourceNodeRef = useRef<MediaStreamAudioSourceNode | null>(null)
  const rtcStatsTimerRef = useRef<number | null>(null)

  const transportRef = useRef<'webrtc' | 'ws' | null>(null)
  const isStreamingRef = useRef(false)
  const webrtcDisabledRef = useRef(false)
  const connectGenRef = useRef(0)
  const connectPromiseRef = useRef<Promise<void> | null>(null)
  const audioConfigRef = useRef<{ sampleRate: number; channels: number } | null>(null)
  const lastStatusLogMsRef = useRef(0)
  const lastUnderrunsRef = useRef(0)
  const initialTargetBufferMs = IS_IOS ? 180 : 80
  const iceServersRef = useRef<RTCIceServer[] | null>(null)
  const preferredTransportRef = useRef<string | null>(null)

  const updateUiBufferMs = useCallback((ms: number | null) => {
    if (ms === null) {
      lastUiBufferUpdateMsRef.current = 0
      setBufferMs(null)
      return
    }
    const now = performance.now()
    if (now - lastUiBufferUpdateMsRef.current >= UI_BUFFER_UPDATE_INTERVAL_MS) {
      lastUiBufferUpdateMsRef.current = now
      setBufferMs(Math.round(ms))
    }
  }, [])

  const initAudioContext = useCallback(async () => {
    if (!audioContextRef.current) {
      audioContextRef.current = new AudioContext({ latencyHint: 'interactive' })
      console.log('AudioContext created, state:', audioContextRef.current.state)
    }
    if (audioContextRef.current.state === 'suspended') {
      console.log('Resuming AudioContext...')
      await audioContextRef.current.resume()
      console.log('AudioContext resumed, state:', audioContextRef.current.state)
    }
    return audioContextRef.current
  }, [])

  const ensureAudioUnlocked = useCallback(async () => {
    const ctx = await initAudioContext()
    if (ctx.state !== 'running') {
      try {
        await ctx.resume()
      } catch (error) {
        console.warn('AudioContext resume failed:', error)
      }
    }
    if (ctx.state !== 'running') {
      console.warn('AudioContext is not running; user gesture may be required.')
    }
    return ctx
  }, [initAudioContext])

  const loadIceServers = useCallback(() => {
    if (iceServersRef.current) return iceServersRef.current
    const raw = import.meta.env.VITE_ICE_SERVERS
    if (!raw) {
      iceServersRef.current = [{ urls: ['stun:stun.l.google.com:19302'] }]
      return iceServersRef.current
    }
    try {
      const parsed: unknown = JSON.parse(raw)
      if (Array.isArray(parsed)) {
        iceServersRef.current = parsed as RTCIceServer[]
      } else {
        iceServersRef.current = []
      }
    } catch {
      iceServersRef.current = []
    }
    return iceServersRef.current
  }, [])

  const initScriptProcessor = useCallback((audioContext: AudioContext) => {
    if (scriptNodeRef.current) return scriptNodeRef.current

    const node = audioContext.createScriptProcessor(1024, 0, 2)
    node.onaudioprocess = (event) => {
      const output = event.outputBuffer
      const channels = output.numberOfChannels
      const frames = output.length
      const config = scriptConfigRef.current
      const queue = scriptQueueRef.current

      let queueSamples = 0
      for (const item of queue) {
        queueSamples += (item.data.length - item.offset) / Math.max(1, item.channels)
      }

      if (config && config.sampleRate > 0) {
        const currentBufferMs = (queueSamples / config.sampleRate) * 1000
        const now = performance.now()
        if (now - lastStatusLogMsRef.current > 2000) {
          lastStatusLogMsRef.current = now
          console.log(`[AudioStream] ScriptProcessor buffer ${currentBufferMs.toFixed(0)}ms`)
        }
        if (now - lastScriptStatusMsRef.current >= SCRIPT_STATUS_INTERVAL_MS) {
          lastScriptStatusMsRef.current = now
          updateUiBufferMs(currentBufferMs)
          const ws = wsRef.current
          if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({
              type: 'buffer_status',
              buffer_ms: currentBufferMs,
              target_ms: null,
              underruns: 0,
            }))
          }
        }
      }

      const channelOutputs: Float32Array[] = []
      for (let ch = 0; ch < channels; ch += 1) {
        channelOutputs.push(output.getChannelData(ch))
      }

      for (let i = 0; i < frames; i += 1) {
        if (!queue.length) {
          for (let ch = 0; ch < channels; ch += 1) {
            channelOutputs[ch][i] = 0
          }
          continue
        }
        const item = queue[0]
        const itemChannels = Math.max(1, item.channels)
        const frameOffset = item.offset

        for (let ch = 0; ch < channels; ch += 1) {
          if (frameOffset + itemChannels <= item.data.length) {
            const srcCh = itemChannels === 1 ? 0 : Math.min(ch, itemChannels - 1)
            channelOutputs[ch][i] = item.data[frameOffset + srcCh]
          } else {
            channelOutputs[ch][i] = 0
          }
        }

        item.offset += itemChannels
        if (item.offset >= item.data.length) {
          queue.shift()
        }
      }
    }

    node.connect(audioContext.destination)
    scriptNodeRef.current = node
    console.warn('[AudioStream] AudioWorklet unavailable; using ScriptProcessor fallback.')
    return scriptNodeRef.current
  }, [updateUiBufferMs])

  const initAudioWorklet = useCallback(async (audioContext: AudioContext) => {
    if (workletNodeRef.current || scriptNodeRef.current) {
      return workletNodeRef.current ?? scriptNodeRef.current
    }

    if (!audioContext.audioWorklet || !audioContext.audioWorklet.addModule) {
      return initScriptProcessor(audioContext)
    }

    try {
      await audioContext.audioWorklet.addModule('/audio-processor.js')
      console.log('AudioWorklet module loaded')

      const workletNode = new AudioWorkletNode(audioContext, 'pcm-processor', {
        numberOfInputs: 0,
        numberOfOutputs: 1,
        outputChannelCount: [2],
      })

      workletNode.port.onmessage = (event) => {
        const payload = event.data as {
          type?: string
          bufferMs?: number
          targetMs?: number
          underruns?: number
          droppedSamples?: number
        }
        if (payload.type === 'status' && typeof payload.bufferMs === 'number') {
          const currentBufferMs = payload.bufferMs
          const targetMs = payload.targetMs
          const underruns = payload.underruns ?? 0
          const droppedSamples = payload.droppedSamples ?? 0

          updateUiBufferMs(currentBufferMs)

          const now = performance.now()
          const shouldLog = underruns > lastUnderrunsRef.current || now - lastStatusLogMsRef.current > 2000
          if (shouldLog) {
            lastStatusLogMsRef.current = now
            lastUnderrunsRef.current = underruns

            const targetStr = typeof targetMs === 'number' ? ` (target ${targetMs.toFixed(0)}ms)` : ''
            const droppedStr = droppedSamples > 0 ? ` dropped=${droppedSamples}` : ''
            if (underruns > 0) {
              console.warn(`[AudioStream] Buffer: ${currentBufferMs.toFixed(0)}ms${targetStr}, underruns=${underruns}${droppedStr}`)
            } else {
              console.log(`[AudioStream] Buffer: ${currentBufferMs.toFixed(0)}ms${targetStr}${droppedStr}`)
            }
          }

          const ws = wsRef.current
          if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({
              type: 'buffer_status',
              buffer_ms: currentBufferMs,
              target_ms: targetMs ?? null,
              underruns,
            }))
          }
        }
      }

      workletNode.connect(audioContext.destination)
      workletNodeRef.current = workletNode
      console.log('AudioWorklet node created and connected')

      return workletNodeRef.current
    } catch (error) {
      console.error('Failed to initialize AudioWorklet:', error)
      return initScriptProcessor(audioContext)
    }
  }, [initScriptProcessor, updateUiBufferMs])

  const stopStreamingWebSocket = useCallback(() => {
    const ws = wsRef.current
    wsRef.current = null
    if (ws) {
      ws.onopen = null
      ws.onmessage = null
      ws.onclose = null
      ws.onerror = null
      if (ws.readyState === WebSocket.CONNECTING || ws.readyState === WebSocket.OPEN) {
        ws.close()
      }
    }

    if (workletNodeRef.current) {
      workletNodeRef.current.port.postMessage({ type: 'reset' })
    }
    if (scriptNodeRef.current) {
      scriptNodeRef.current.disconnect()
      scriptNodeRef.current = null
    }
    scriptQueueRef.current = []
    scriptConfigRef.current = null
    lastScriptStatusMsRef.current = 0

    isStreamingRef.current = false
    audioConfigRef.current = null
    if (transportRef.current === 'ws') {
      transportRef.current = null
      setTransport('idle')
    }
    updateUiBufferMs(null)
  }, [updateUiBufferMs])

  const stopStreamingWebRtc = useCallback(() => {
    if (rtcStatsTimerRef.current !== null) {
      window.clearInterval(rtcStatsTimerRef.current)
      rtcStatsTimerRef.current = null
    }
    if (rtcSourceNodeRef.current) {
      try {
        rtcSourceNodeRef.current.disconnect()
      } catch {
        // Ignore disconnect errors
      }
      rtcSourceNodeRef.current = null
    }
    if (rtcAudioElRef.current) {
      rtcAudioElRef.current.pause()
      rtcAudioElRef.current.srcObject = null
    }
    const rtcWs = rtcWsRef.current
    rtcWsRef.current = null
    if (rtcWs) {
      rtcWs.onopen = null
      rtcWs.onmessage = null
      rtcWs.onclose = null
      rtcWs.onerror = null
      if (rtcWs.readyState === WebSocket.CONNECTING || rtcWs.readyState === WebSocket.OPEN) {
        rtcWs.close()
      }
    }
    const pc = rtcPcRef.current
    rtcPcRef.current = null
    if (pc) {
      pc.ontrack = null
      pc.onicecandidate = null
      pc.onconnectionstatechange = null
      pc.close()
    }
    isStreamingRef.current = false
    if (transportRef.current === 'webrtc') {
      transportRef.current = null
      setTransport('idle')
    }
  }, [])

  const startStreamingWebSocket = useCallback(async (gen: number) => {
    if (isStreamingRef.current) return

    const audioContext = await ensureAudioUnlocked()
    if (gen !== connectGenRef.current) return
    await initAudioWorklet(audioContext)
    if (gen !== connectGenRef.current) return

    audioConfigRef.current = null
    scriptQueueRef.current = []
    lastScriptStatusMsRef.current = 0

    const ws = new WebSocket(`${wsUrl}/ws/audio`)
    ws.binaryType = 'arraybuffer'
    wsRef.current = ws

    let opened = false
    let settleOpen: (() => void) | null = null
    let failOpen: ((err: Error) => void) | null = null

    const waitForOpen = new Promise<void>((resolve, reject) => {
      const timeout = window.setTimeout(() => {
        failOpen = null
        settleOpen = null
        reject(new Error('Audio stream connection timeout'))
      }, 5000)

      settleOpen = () => {
        window.clearTimeout(timeout)
        settleOpen = null
        failOpen = null
        resolve()
      }
      failOpen = (err: Error) => {
        window.clearTimeout(timeout)
        settleOpen = null
        failOpen = null
        reject(err)
      }
    })

    // Attach all WebSocket handlers BEFORE awaiting onopen so initial audio_config is never missed.
    ws.onmessage = (event) => {
      if (wsRef.current !== ws) return
      if (typeof event.data === 'string') {
        try {
          const config = JSON.parse(event.data) as {
            type?: string
            sample_rate?: number
            channels?: number
            chunk_frames?: number
          }
          if (config.type === 'audio_config' && typeof config.sample_rate === 'number' && typeof config.channels === 'number') {
            audioConfigRef.current = {
              sampleRate: config.sample_rate,
              channels: config.channels,
            }
            console.log('Audio config:', audioConfigRef.current)
            scriptConfigRef.current = audioConfigRef.current

            if (workletNodeRef.current) {
              let targetBufferMs = initialTargetBufferMs
              if (typeof config.chunk_frames === 'number') {
                const chunkMs = (config.chunk_frames / config.sample_rate) * 1000
                if (Number.isFinite(chunkMs) && chunkMs > 0) {
                  targetBufferMs = Math.max(50, Math.min(220, Math.max(targetBufferMs, chunkMs * 2.2)))
                }
              }
              workletNodeRef.current.port.postMessage({
                type: 'config',
                data: {
                  sampleRate: config.sample_rate,
                  channels: config.channels,
                  targetBufferMs,
                },
              })
            }
          }
        } catch (parseErr) {
          console.warn('Invalid audio WS message:', parseErr)
        }
      } else if (event.data instanceof ArrayBuffer) {
        if (workletNodeRef.current && audioConfigRef.current) {
          workletNodeRef.current.port.postMessage(
            { type: 'pcm', data: event.data },
            [event.data]
          )
        } else if (scriptNodeRef.current && audioConfigRef.current) {
          const validBytes = event.data.byteLength - (event.data.byteLength % 2)
          if (validBytes <= 0) return
          const channels = Math.max(1, audioConfigRef.current.channels)
          const input = new Int16Array(event.data, 0, validBytes / 2)
          const floatData = new Float32Array(input.length)
          for (let i = 0; i < input.length; i += 1) {
            floatData[i] = input[i] / 32768
          }
          const queue = scriptQueueRef.current
          while (queue.length >= MAX_SCRIPT_QUEUE_CHUNKS) {
            queue.shift()
          }
          queue.push({ data: floatData, offset: 0, channels })
        }
      }
    }

    ws.onopen = () => {
      if (wsRef.current !== ws || gen !== connectGenRef.current) {
        ws.close()
        return
      }
      opened = true
      console.log('Audio stream connected')
      settleOpen?.()
    }

    ws.onerror = () => {
      const err = new Error('Audio stream connection error')
      if (!opened) {
        failOpen?.(err)
      }
      if (wsRef.current === ws) {
        wsRef.current = null
        isStreamingRef.current = false
        if (transportRef.current === 'ws') {
          transportRef.current = null
          setTransport('idle')
        }
        updateUiBufferMs(null)
      }
    }

    ws.onclose = () => {
      if (!opened) {
        failOpen?.(new Error('Audio stream closed before opening'))
      }
      if (wsRef.current === ws) {
        console.log('Audio stream disconnected')
        wsRef.current = null
        isStreamingRef.current = false
        if (transportRef.current === 'ws') {
          transportRef.current = null
          setTransport('idle')
        }
        updateUiBufferMs(null)
        if (workletNodeRef.current) {
          workletNodeRef.current.port.postMessage({ type: 'reset' })
        }
      }
    }

    try {
      await waitForOpen
      if (gen !== connectGenRef.current) {
        stopStreamingWebSocket()
        return
      }
      isStreamingRef.current = true
    } catch (error) {
      console.error('Failed to start audio streaming:', error)
      stopStreamingWebSocket()
      throw error
    }
  }, [ensureAudioUnlocked, initAudioWorklet, wsUrl, initialTargetBufferMs, stopStreamingWebSocket, updateUiBufferMs])

  const startStreamingWebRtc = useCallback(async (gen: number) => {
    if (!('RTCPeerConnection' in window)) {
      webrtcDisabledRef.current = true
      throw new Error('WebRTC not supported')
    }

    const iceServers = loadIceServers()
    const pc = new RTCPeerConnection({ iceServers })
    rtcPcRef.current = pc
    pc.addTransceiver('audio', { direction: 'recvonly' })

    const signalWs = new WebSocket(`${wsUrl}/ws/rtc`)
    rtcWsRef.current = signalWs

    let openSettled = false
    let trackSettled = false
    let trackReceived = false
    let remoteDescriptionSet = false
    const pendingCandidates: RTCIceCandidateInit[] = []

    let resolveOpen: (() => void) | null = null
    let rejectOpen: ((err: Error) => void) | null = null
    let openTimeout: number | null = null

    const waitForOpen = new Promise<void>((resolve, reject) => {
      resolveOpen = resolve
      rejectOpen = reject
      openTimeout = window.setTimeout(() => {
        if (!openSettled) {
          openSettled = true
          reject(new Error('WebRTC signaling timeout'))
        }
      }, 5000)
    })

    const succeedOpen = () => {
      if (openSettled) return
      openSettled = true
      if (openTimeout !== null) {
        window.clearTimeout(openTimeout)
        openTimeout = null
      }
      resolveOpen?.()
    }

    const failOpen = (err: Error) => {
      if (openSettled) return
      openSettled = true
      if (openTimeout !== null) {
        window.clearTimeout(openTimeout)
        openTimeout = null
      }
      rejectOpen?.(err)
    }

    let resolveTrack: (() => void) | null = null
    let rejectTrack: ((err: Error) => void) | null = null
    let trackTimeout: number | null = null

    const trackReady = new Promise<void>((resolve, reject) => {
      resolveTrack = resolve
      rejectTrack = reject
      trackTimeout = window.setTimeout(() => {
        if (!trackSettled) {
          trackSettled = true
          reject(new Error('WebRTC track timeout'))
        }
      }, 8000)
    })
    // Prevent unhandled rejection if waitForOpen fails before trackReady is awaited.
    trackReady.catch(() => {})

    const succeedTrack = () => {
      if (trackSettled) return
      trackSettled = true
      trackReceived = true
      if (trackTimeout !== null) {
        window.clearTimeout(trackTimeout)
        trackTimeout = null
      }
      resolveTrack?.()
    }

    const failTrack = (err: Error) => {
      if (trackSettled) return
      trackSettled = true
      if (trackTimeout !== null) {
        window.clearTimeout(trackTimeout)
        trackTimeout = null
      }
      rejectTrack?.(err)
    }

    pc.ontrack = async (event) => {
      if (rtcPcRef.current !== pc || gen !== connectGenRef.current) return
      const stream = event.streams?.[0] ?? new MediaStream([event.track])
      try {
        const receiver = event.receiver as PlayoutDelayReceiver | undefined
        if (receiver && 'playoutDelayHint' in receiver) {
          receiver.playoutDelayHint = 0.06
        }

        // Attach a hidden muted <audio> sink alongside MediaStreamAudioSourceNode so Chromium pumps WebRTC audio.
        const sinkEl: InlineAudioElement = rtcAudioElRef.current ?? new Audio()
        sinkEl.autoplay = true
        sinkEl.playsInline = true
        sinkEl.muted = true
        sinkEl.srcObject = stream
        rtcAudioElRef.current = sinkEl

        try {
          const ctx = await ensureAudioUnlocked()
          if (rtcPcRef.current !== pc || gen !== connectGenRef.current) return
          const source = ctx.createMediaStreamSource(stream)
          source.connect(ctx.destination)
          rtcSourceNodeRef.current = source
          sinkEl.play().catch(() => {
            // Muted sink play failure is non-fatal when AudioContext is active
          })
        } catch (e) {
          console.warn('AudioContext stream play failed, falling back to audio element:', e)
          sinkEl.muted = false
          await sinkEl.play()
        }
        succeedTrack()
      } catch (e) {
        failTrack(e instanceof Error ? e : new Error('Failed to attach WebRTC audio'))
      }
    }

    pc.onconnectionstatechange = () => {
      if (pc.connectionState === 'failed' || pc.connectionState === 'disconnected') {
        failTrack(new Error(`WebRTC connection ${pc.connectionState}`))
      }
    }

    pc.onicecandidate = (event) => {
      if (!event.candidate || signalWs.readyState !== WebSocket.OPEN) return
      signalWs.send(JSON.stringify({
        type: 'candidate',
        candidate: event.candidate.candidate,
        sdpMid: event.candidate.sdpMid,
        sdpMLineIndex: event.candidate.sdpMLineIndex,
      }))
    }

    signalWs.onopen = () => {
      if (rtcWsRef.current !== signalWs || gen !== connectGenRef.current) {
        signalWs.close()
        return
      }
      succeedOpen()
    }

    signalWs.onerror = () => {
      const err = new Error('WebRTC signaling error')
      failOpen(err)
      if (!trackReceived) {
        failTrack(err)
      }
    }

    signalWs.onclose = () => {
      if (!trackReceived) {
        const err = new Error('WebRTC signaling closed unexpectedly')
        failOpen(err)
        failTrack(err)
      }
    }

    signalWs.onmessage = async (event) => {
      if (rtcWsRef.current !== signalWs || gen !== connectGenRef.current) return
      try {
        const msg = JSON.parse(String(event.data)) as {
          type?: string
          sdp?: string
          candidate?: string
          sdpMid?: string | null
          sdpMLineIndex?: number | null
          reason?: string
        }
        if (msg.type === 'error') {
          const reason = msg.reason || 'WebRTC unavailable on server'
          console.warn('WebRTC unavailable:', reason)
          webrtcDisabledRef.current = true
          const err = new Error(reason)
          failOpen(err)
          failTrack(err)
          return
        }
        if (msg.type === 'answer' && msg.sdp) {
          await pc.setRemoteDescription({ type: 'answer', sdp: msg.sdp })
          remoteDescriptionSet = true
          while (pendingCandidates.length > 0) {
            const candidate = pendingCandidates.shift()
            if (candidate && rtcPcRef.current === pc) {
              try {
                await pc.addIceCandidate(candidate)
              } catch (iceErr) {
                console.warn('Failed to add queued ICE candidate:', iceErr)
              }
            }
          }
        } else if (msg.type === 'candidate' && msg.candidate) {
          const candidateInit: RTCIceCandidateInit = {
            candidate: msg.candidate,
            sdpMid: msg.sdpMid ?? null,
            sdpMLineIndex: msg.sdpMLineIndex ?? null,
          }
          if (!remoteDescriptionSet) {
            pendingCandidates.push(candidateInit)
          } else {
            await pc.addIceCandidate(candidateInit)
          }
        }
      } catch (e) {
        console.warn('Failed to handle WebRTC signaling message:', e)
      }
    }

    await waitForOpen
    if (gen !== connectGenRef.current) {
      stopStreamingWebRtc()
      return
    }
    if (trackSettled && !trackReceived) {
      await trackReady
    }

    const offer = await pc.createOffer()
    if (gen !== connectGenRef.current) {
      stopStreamingWebRtc()
      return
    }
    await pc.setLocalDescription(offer)
    if (signalWs.readyState === WebSocket.OPEN) {
      signalWs.send(JSON.stringify({ type: 'offer', sdp: offer.sdp }))
    }

    await trackReady
    if (gen !== connectGenRef.current) {
      stopStreamingWebRtc()
      return
    }
    isStreamingRef.current = true

    rtcStatsTimerRef.current = window.setInterval(async () => {
      if (!rtcPcRef.current) return
      try {
        const stats = await rtcPcRef.current.getStats()
        stats.forEach((report) => {
          if (report.type === 'inbound-rtp' && report.kind === 'audio') {
            const loss = report.packetsLost ?? 0
            const jitter = report.jitter ?? 0
            if (loss > 0) {
              console.warn(`[WebRTC] audio loss=${loss} jitter=${jitter}`)
            }
          }
        })
      } catch {
        // Ignore stats errors
      }
    }, 4000)
  }, [ensureAudioUnlocked, loadIceServers, stopStreamingWebRtc, wsUrl])

  const startStreaming = useCallback(async () => {
    if (transportRef.current) return
    if (connectPromiseRef.current) return connectPromiseRef.current

    if (!preferredTransportRef.current) {
      const preference = String(import.meta.env.VITE_AUDIO_TRANSPORT || '').toLowerCase()
      preferredTransportRef.current = preference || null
    }

    const gen = ++connectGenRef.current

    const connectPromise = (async () => {
      const skipWebRtc = preferredTransportRef.current === 'ws' || webrtcDisabledRef.current

      if (!skipWebRtc) {
        try {
          await startStreamingWebRtc(gen)
          if (gen !== connectGenRef.current) {
            stopStreamingWebRtc()
            return
          }
          transportRef.current = 'webrtc'
          setTransport('webrtc')
          updateUiBufferMs(null)
          return
        } catch (error) {
          console.warn('WebRTC stream failed, falling back to WebSocket:', error)
          stopStreamingWebRtc()
          if (gen !== connectGenRef.current) return
        }
      }

      await startStreamingWebSocket(gen)
      if (gen !== connectGenRef.current) {
        stopStreamingWebSocket()
        return
      }
      transportRef.current = 'ws'
      setTransport('ws')
    })().finally(() => {
      if (connectGenRef.current === gen) {
        connectPromiseRef.current = null
      }
    })

    connectPromiseRef.current = connectPromise
    return connectPromise
  }, [
    startStreamingWebRtc,
    startStreamingWebSocket,
    stopStreamingWebRtc,
    stopStreamingWebSocket,
    updateUiBufferMs,
  ])

  const stopStreaming = useCallback(() => {
    connectGenRef.current += 1
    connectPromiseRef.current = null

    if (transportRef.current === 'webrtc') {
      stopStreamingWebRtc()
    } else if (transportRef.current === 'ws') {
      stopStreamingWebSocket()
    } else {
      stopStreamingWebRtc()
      stopStreamingWebSocket()
    }
    transportRef.current = null
    setTransport('idle')
    updateUiBufferMs(null)
  }, [stopStreamingWebRtc, stopStreamingWebSocket, updateUiBufferMs])

  useEffect(() => {
    const handler = () => {
      const ctx = audioContextRef.current
      if (ctx && ctx.state === 'suspended') {
        ctx.resume().catch(() => {})
      }
    }

    window.addEventListener('touchstart', handler, { passive: true })
    window.addEventListener('click', handler)
    return () => {
      window.removeEventListener('touchstart', handler)
      window.removeEventListener('click', handler)
    }
  }, [])

  useEffect(() => {
    return () => {
      stopStreaming()
      if (workletNodeRef.current) {
        try {
          workletNodeRef.current.disconnect()
        } catch {
          // Ignore disconnect errors
        }
        workletNodeRef.current = null
      }
      if (audioContextRef.current) {
        audioContextRef.current.close().catch(() => {})
        audioContextRef.current = null
      }
    }
  }, [stopStreaming])

  return { startStreaming, stopStreaming, transport, bufferMs }
}

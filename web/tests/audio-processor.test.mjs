import assert from 'node:assert/strict'
import test from 'node:test'

// Minimal AudioWorkletProcessor stub so public/audio-processor.js loads cleanly in Node.
class MockAudioWorkletProcessor {
  constructor() {
    this.postedMessages = []
    this.port = {
      onmessage: null,
      postMessage: (msg) => {
        this.postedMessages.push(msg)
      },
    }
  }
}

globalThis.AudioWorkletProcessor = MockAudioWorkletProcessor
globalThis.sampleRate = 48000

await import('../public/audio-processor.js')

const PCMProcessor = globalThis.__JunoPCMProcessor
assert.ok(PCMProcessor, 'PCMProcessor should be exposed on globalThis.__JunoPCMProcessor')

function createProcessor({ outputSampleRate = 48000, inputSampleRate = 44100, channels = 2, targetBufferMs = 80 } = {}) {
  globalThis.sampleRate = outputSampleRate
  const proc = new PCMProcessor()
  proc.port.onmessage({
    data: {
      type: 'config',
      data: {
        sampleRate: inputSampleRate,
        channels,
        targetBufferMs,
      },
    },
  })
  return proc
}

function sendPcm(proc, int16Array) {
  const buf = int16Array.buffer.slice(int16Array.byteOffset, int16Array.byteOffset + int16Array.byteLength)
  proc.port.onmessage({
    data: {
      type: 'pcm',
      data: buf,
    },
  })
}

function makeOutput(channels, frameCount = 128) {
  return Array.from({ length: channels }, () => new Float32Array(frameCount))
}

function estimateFrequencyHz(samples, sampleRateHz) {
  const crossings = []
  for (let i = 1; i < samples.length; i += 1) {
    const prev = samples[i - 1]
    const curr = samples[i]
    if (prev <= 0 && curr > 0) {
      const frac = -prev / (curr - prev)
      crossings.push(i - 1 + frac)
    }
  }
  assert.ok(crossings.length >= 20, `Expected >= 20 positive zero-crossings, got ${crossings.length}`)
  const totalSpan = crossings[crossings.length - 1] - crossings[0]
  const cycles = crossings.length - 1
  return (cycles * sampleRateHz) / totalSpan
}

test('44.1 kHz -> 48 kHz fractional resampling preserves pitch (<1% error) with zero underruns over 1 second', () => {
  const inputRate = 44100
  const outputRate = 48000
  const channels = 2
  const freqHz = 440
  const blockSize = 128
  const chunkFrames = 882 // 20 ms at 44.1 kHz
  const proc = createProcessor({
    outputSampleRate: outputRate,
    inputSampleRate: inputRate,
    channels,
    targetBufferMs: 80,
  })

  let inputFrameIndex = 0
  const makeSineChunk = (frames) => {
    const pcm = new Int16Array(frames * channels)
    for (let i = 0; i < frames; i += 1) {
      const value = Math.sin((2 * Math.PI * freqHz * inputFrameIndex) / inputRate)
      const s16 = Math.round(value * 24000)
      pcm[i * 2] = s16
      pcm[i * 2 + 1] = s16
      inputFrameIndex += 1
    }
    return pcm
  }

  // Prebuffer 90 ms (just above 80 ms target)
  const prebufferFrames = Math.ceil(inputRate * 0.09)
  sendPcm(proc, makeSineChunk(prebufferFrames))
  assert.equal(proc.started, true, 'Processor should start once prebuffered past targetBufferMs')

  const totalOutputBlocks = Math.ceil(outputRate / blockSize) // >= 1.0 s at 48 kHz
  const recordedLeft = new Float32Array(totalOutputBlocks * blockSize)
  let producedOutputFrames = 0
  let streamedInputFrames = 0

  for (let b = 0; b < totalOutputBlocks; b += 1) {
    // Pace incoming 44.1 kHz chunks to match real-time 48 kHz output clock.
    const expectedInputFrames = Math.floor((producedOutputFrames * inputRate) / outputRate)
    while (streamedInputFrames + chunkFrames <= expectedInputFrames) {
      sendPcm(proc, makeSineChunk(chunkFrames))
      streamedInputFrames += chunkFrames
    }

    const out = makeOutput(2, blockSize)
    proc.process([], [out])
    recordedLeft.set(out[0], b * blockSize)
    producedOutputFrames += blockSize
  }

  assert.equal(proc.underrunCount, 0, 'Expected zero underruns across 1 second of 44.1->48k streaming')
  assert.ok(Math.abs(proc.driftTrim) <= 0.004 + 1e-9, `driftTrim should stay clamped to +/-0.4%, got ${proc.driftTrim}`)

  // Measure frequency after initial 64-sample fade-in
  const steadySignal = recordedLeft.subarray(256)
  const measuredHz = estimateFrequencyHz(steadySignal, outputRate)
  const relativeError = Math.abs(measuredHz - freqHz) / freqHz
  assert.ok(
    relativeError < 0.01,
    `Expected resampled frequency near ${freqHz} Hz (<1% error), measured ${measuredHz.toFixed(2)} Hz`
  )

  // Verify 80 ms status interval (~12 reports in 1.0 s at 48 kHz)
  const statusPosts = proc.postedMessages.filter((m) => m.type === 'status')
  assert.ok(statusPosts.length >= 11 && statusPosts.length <= 14, `Expected ~12 status messages in 1s, got ${statusPosts.length}`)
})

test('channel bounds: mono duplicates cleanly to stereo and 4-channel input does not throw on stereo output', () => {
  // Mono -> stereo duplication
  const monoProc = createProcessor({
    outputSampleRate: 48000,
    inputSampleRate: 48000,
    channels: 1,
    targetBufferMs: 50,
  })
  const monoFrames = 3000
  const monoPcm = new Int16Array(monoFrames)
  monoPcm.fill(16384) // +0.5
  sendPcm(monoProc, monoPcm)
  assert.equal(monoProc.started, true)

  const stereoOut = makeOutput(2, 128)
  monoProc.process([], [stereoOut])
  for (let i = 0; i < 128; i += 1) {
    assert.equal(stereoOut[0][i], stereoOut[1][i], `Stereo sample ${i} should match for mono input`)
  }
  assert.ok(Math.abs(stereoOut[0][100] - 0.5) < 0.01, `Expected +0.5 after fade-in, got ${stereoOut[0][100]}`)

  // 4-channel input -> 2-channel stereo output
  const quadProc = createProcessor({
    outputSampleRate: 48000,
    inputSampleRate: 48000,
    channels: 4,
    targetBufferMs: 50,
  })
  const quadFrames = 3000
  const quadPcm = new Int16Array(quadFrames * 4)
  for (let i = 0; i < quadFrames; i += 1) {
    quadPcm[i * 4] = 8192       // +0.25
    quadPcm[i * 4 + 1] = -16384 // -0.50
    quadPcm[i * 4 + 2] = 24576  // +0.75
    quadPcm[i * 4 + 3] = -24576 // -0.75
  }
  sendPcm(quadProc, quadPcm)
  assert.equal(quadProc.started, true)

  const quadToStereoOut = makeOutput(2, 128)
  assert.doesNotThrow(() => quadProc.process([], [quadToStereoOut]))
  assert.ok(Math.abs(quadToStereoOut[0][100] - 0.25) < 0.01)
  assert.ok(Math.abs(quadToStereoOut[1][100] - -0.5) < 0.01)
})

test('startup fade-in avoids step pop and 0-frame underrun decays smoothly from lastOutputSample to 0', () => {
  const proc = createProcessor({
    outputSampleRate: 48000,
    inputSampleRate: 48000,
    channels: 2,
    targetBufferMs: 50,
  })

  const frames = 3000
  const pcm = new Int16Array(frames * 2)
  for (let i = 0; i < frames; i += 1) {
    pcm[i * 2] = 26214     // ~+0.8
    pcm[i * 2 + 1] = -19661 // ~-0.6
  }
  sendPcm(proc, pcm)
  assert.equal(proc.started, true)

  // First block should fade in smoothly over 64 samples starting near 0
  const startOut = makeOutput(2, 128)
  proc.process([], [startOut])
  assert.ok(Math.abs(startOut[0][0]) < 0.02, `Fade-in sample 0 should be near 0, got ${startOut[0][0]}`)
  assert.ok(startOut[0][32] > 0.35 && startOut[0][32] < 0.45, `Fade-in midpoint should be ~0.4, got ${startOut[0][32]}`)
  assert.ok(startOut[0][64] > 0.78, `Post-fade sample 64 should be ~0.8, got ${startOut[0][64]}`)
  assert.ok(startOut[1][64] < -0.58, `Post-fade right sample 64 should be ~-0.6, got ${startOut[1][64]}`)

  // Force a 0-frame underrun right after full-amplitude output
  const prevLeft = proc.lastOutputSample[0]
  const prevRight = proc.lastOutputSample[1]
  assert.ok(prevLeft > 0.75 && prevRight < -0.55)

  proc.availableSamples = 0
  proc.phase = 0

  const underrunOut = makeOutput(2, 128)
  proc.process([], [underrunOut])
  assert.equal(proc.underrunCount, 1)
  assert.equal(proc.started, false)

  // Should ramp smoothly down from lastOutputSample over 64 samples and reach 0
  assert.ok(
    Math.abs(underrunOut[0][0] - prevLeft * (63 / 64)) < 1e-4,
    `Underrun ramp sample 0 should continue smoothly from lastOutputSample`
  )
  assert.ok(underrunOut[0][0] > underrunOut[0][31] && underrunOut[0][31] > underrunOut[0][63])
  assert.ok(Math.abs(underrunOut[0][63]) < 1e-6, `Sample 63 should reach 0, got ${underrunOut[0][63]}`)
  assert.equal(underrunOut[0][100], 0)

  assert.ok(Math.abs(underrunOut[1][0] - prevRight * (63 / 64)) < 1e-4)
  assert.ok(Math.abs(underrunOut[1][63]) < 1e-6)
  assert.equal(underrunOut[1][100], 0)
})

test('odd-byte and oversized chunks do not throw or corrupt availableSamples', () => {
  const proc = createProcessor({
    outputSampleRate: 48000,
    inputSampleRate: 44100,
    channels: 2,
    targetBufferMs: 80,
  })

  // Odd-byte ArrayBuffer (17 bytes -> 16 bytes -> 8 int16 samples -> 4 stereo frames)
  const oddBuf = new ArrayBuffer(17)
  new Uint8Array(oddBuf).fill(0x10)
  assert.doesNotThrow(() => {
    proc.port.onmessage({ data: { type: 'pcm', data: oddBuf } })
  })
  assert.equal(proc.availableSamples % proc.channels, 0)
  assert.equal(proc.availableSamples, 8)

  // Oversized chunk: 2.5 seconds of stereo PCM (well above 1.0 s ring capacity)
  const hugeSamples = Math.ceil(44100 * 2.5) * 2
  const hugePcm = new Int16Array(hugeSamples)
  for (let i = 0; i < hugeSamples; i += 1) {
    hugePcm[i] = (i % 100) * 100
  }
  assert.doesNotThrow(() => sendPcm(proc, hugePcm))
  assert.ok(proc.availableSamples >= 0 && proc.availableSamples <= proc.bufferSize)
  assert.equal(proc.availableSamples % proc.channels, 0)
  assert.ok(proc.droppedSamples > 0, 'Oversized chunk should record dropped samples')

  // Verify subsequent process() reads cleanly without throwing
  const out = makeOutput(2, 128)
  assert.doesNotThrow(() => proc.process([], [out]))
})

test('damped recovery hysteresis raises floor on repeated underruns and caps consecutive resets', () => {
  const proc = createProcessor({
    outputSampleRate: 48000,
    inputSampleRate: 48000,
    channels: 2,
    targetBufferMs: 80,
  })

  const out = makeOutput(2, 128)
  for (let k = 0; k < 10; k += 1) {
    proc.started = true
    proc.availableSamples = 0
    proc.process([], [out])
  }

  assert.equal(proc.underrunCount, 10)
  assert.equal(proc.consecutiveResets, proc.maxConsecutiveResets)
  assert.equal(proc.targetBufferMs, proc.maxTargetMs)
  assert.ok(proc.recoveryFloorMs > proc.minTargetMs, 'Recovery floor should stay elevated after repeated underruns')
})

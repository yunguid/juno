// AudioWorklet processor for smooth PCM streaming with fractional linear resampling,
// gentle PI clock-drift trim, damped underrun hysteresis, and click-free ramps.
// Runs on dedicated audio thread with precise timing.

class PCMProcessor extends AudioWorkletProcessor {
  constructor() {
    super();

    // Interleaved ring buffer (Float32) sized for headroom; target latency is managed separately.
    this.capacitySeconds = 1.0;
    this.bufferSize = 0;
    this.buffer = new Float32Array(0);
    this.writePos = 0;
    this.readPos = 0;
    this.availableSamples = 0;

    // Input stream config vs output AudioWorklet sample rate
    this.inputSampleRate = 44100;
    this.channels = 2;
    this.outputSampleRate = this._resolveOutputSampleRate();

    // Fractional-phase linear resampling state
    this.phase = 0;

    // Gentle PI clock-drift trim (clamped to +/- 0.4%)
    this.maxDriftTrim = 0.004;
    this.driftKp = 0.00006;
    this.driftKi = 0.0000008;
    this.driftIntegral = 0;
    this.driftTrim = 0;

    // Adaptive buffering with damped recovery hysteresis
    this.started = false;
    this.minTargetMs = 50;
    this.maxTargetMs = 240;
    this.targetBufferMs = 90;
    this.recoveryFloorMs = this.minTargetMs;
    this.maxExtraBufferMs = 110;
    this.smoothedBufferMs = this.targetBufferMs;

    // Anti-click ramps
    this.fadeLength = 64;
    this.fadeInRemaining = 0;
    this.lastOutputSample = new Float32Array(2);

    // Underrun & damped recovery tracking
    this.underrunCount = 0;
    this.consecutiveResets = 0;
    this.maxConsecutiveResets = 6;
    this.steadyStatusCount = 0;
    this.lastUnderrunFrame = 0;
    this.frameCount = 0;
    this.droppedSamples = 0;
    this.lastTargetDecreaseFrame = 0;
    this.lastFloorDecreaseFrame = 0;

    // Status reporting at 80 ms using output sampleRate
    this.statusIntervalSeconds = 0.08;
    this.statusIntervalFrames = Math.max(1, Math.floor(this.outputSampleRate * this.statusIntervalSeconds));
    this.framesUntilStatus = this.statusIntervalFrames;

    this._configureBuffer();

    // Message handler for receiving PCM data from main thread
    this.port.onmessage = (event) => {
      const msg = event && event.data;
      if (!msg || typeof msg !== 'object') return;
      const { type, data } = msg;

      if (type === 'config' && data) {
        const nextInputRate = Number(data.sampleRate);
        if (Number.isFinite(nextInputRate) && nextInputRate > 0) {
          this.inputSampleRate = nextInputRate;
        }
        const nextChannels = Math.floor(Number(data.channels));
        if (Number.isFinite(nextChannels) && nextChannels >= 1) {
          this.channels = nextChannels;
        }
        this.outputSampleRate = this._resolveOutputSampleRate();
        if (typeof data.targetBufferMs === 'number' && Number.isFinite(data.targetBufferMs)) {
          this.targetBufferMs = this._clampTargetMs(data.targetBufferMs);
        }
        this.recoveryFloorMs = this.minTargetMs;
        this._reset();
        this._configureBuffer();
      } else if (type === 'pcm' && data) {
        this._ingestPcmBuffer(data);
      } else if (type === 'reset') {
        this._reset();
      }
    };
  }

  _resolveOutputSampleRate() {
    if (typeof sampleRate === 'number' && Number.isFinite(sampleRate) && sampleRate > 0) {
      return sampleRate;
    }
    return this.inputSampleRate;
  }

  _clampTargetMs(value) {
    return Math.max(this.minTargetMs, Math.min(this.maxTargetMs, value));
  }

  _ensureLastOutputCapacity(channelCount) {
    if (channelCount <= this.lastOutputSample.length) return;
    const next = new Float32Array(channelCount);
    next.set(this.lastOutputSample);
    this.lastOutputSample = next;
  }

  _reset() {
    this.outputSampleRate = this._resolveOutputSampleRate();
    this.writePos = 0;
    this.readPos = 0;
    this.availableSamples = 0;
    this.phase = 0;
    this.started = false;
    this.fadeInRemaining = 0;
    this.lastOutputSample.fill(0);
    this.driftIntegral = 0;
    this.driftTrim = 0;
    this.smoothedBufferMs = this.targetBufferMs;
    this.underrunCount = 0;
    this.consecutiveResets = 0;
    this.steadyStatusCount = 0;
    this.lastUnderrunFrame = 0;
    this.droppedSamples = 0;
    this.frameCount = 0;
    this.statusIntervalFrames = Math.max(1, Math.floor(this.outputSampleRate * this.statusIntervalSeconds));
    this.framesUntilStatus = this.statusIntervalFrames;
    this.lastTargetDecreaseFrame = 0;
    this.lastFloorDecreaseFrame = 0;
  }

  _configureBuffer() {
    const capacityFrames = Math.max(2, Math.ceil(this.inputSampleRate * this.capacitySeconds));
    this.bufferSize = capacityFrames * this.channels;
    this.buffer = new Float32Array(this.bufferSize);
    this._ensureLastOutputCapacity(Math.max(2, this.channels));
  }

  _bufferMs() {
    const availableFrames = Math.max(0, this.availableSamples / this.channels - this.phase);
    return (availableFrames / this.inputSampleRate) * 1000;
  }

  _dropOldestSamples(samplesToDrop) {
    if (samplesToDrop <= 0 || this.bufferSize <= 0) return;
    let alignedDrop = samplesToDrop - (samplesToDrop % this.channels);
    if (alignedDrop <= 0) return;
    if (alignedDrop > this.availableSamples) {
      alignedDrop = this.availableSamples - (this.availableSamples % this.channels);
    }
    if (alignedDrop <= 0) return;
    this.readPos = (this.readPos + alignedDrop) % this.bufferSize;
    this.availableSamples -= alignedDrop;
    this.droppedSamples += alignedDrop;
    if (this.availableSamples === 0) {
      this.phase = 0;
    }
  }

  _ingestPcmBuffer(data) {
    if (data instanceof Int16Array) {
      this._writeInt16PCM(data);
      return;
    }
    if (data instanceof ArrayBuffer) {
      const validBytes = data.byteLength - (data.byteLength % 2);
      if (validBytes <= 0) return;
      this._writeInt16PCM(new Int16Array(data, 0, validBytes / 2));
      return;
    }
    if (ArrayBuffer.isView(data)) {
      const validBytes = data.byteLength - (data.byteLength % 2);
      if (validBytes <= 0) return;
      if (data.byteOffset % 2 === 0) {
        this._writeInt16PCM(new Int16Array(data.buffer, data.byteOffset, validBytes / 2));
      } else {
        const copy = new Uint8Array(validBytes);
        copy.set(new Uint8Array(data.buffer, data.byteOffset, validBytes));
        this._writeInt16PCM(new Int16Array(copy.buffer));
      }
    }
  }

  _writeInt16PCM(int16Data) {
    const channels = this.channels;
    const bufferSize = this.bufferSize;
    if (!int16Data || int16Data.length === 0 || bufferSize <= 0 || channels <= 0) return;

    // Ignore trailing partial frame if sample count is not aligned to channel count.
    const usableSamples = int16Data.length - (int16Data.length % channels);
    if (usableSamples <= 0) return;

    // Clamp oversized chunks to the trailing slice fitting the ring buffer, aligned to channels.
    const maxChunkSamples = bufferSize - (bufferSize % channels);
    if (maxChunkSamples <= 0) return;

    let srcIndex = 0;
    let totalSamples = usableSamples;
    if (totalSamples > maxChunkSamples) {
      const skipped = totalSamples - maxChunkSamples;
      srcIndex = skipped;
      totalSamples = maxChunkSamples;
      this.droppedSamples += skipped;
    }

    const bufferAvailable = bufferSize - this.availableSamples;
    if (totalSamples > bufferAvailable) {
      // Drop oldest audio to keep latency bounded and prevent ring overwrite corruption.
      this._dropOldestSamples(totalSamples - bufferAvailable);
    }

    const invScale = 1.0 / 32768.0;
    const buffer = this.buffer;
    let writePos = this.writePos;
    let remaining = totalSamples;

    while (remaining > 0) {
      const chunk = Math.min(remaining, bufferSize - writePos);
      for (let i = 0; i < chunk; i++) {
        buffer[writePos + i] = int16Data[srcIndex + i] * invScale;
      }
      writePos += chunk;
      if (writePos >= bufferSize) writePos = 0;
      srcIndex += chunk;
      remaining -= chunk;
    }

    this.writePos = writePos;
    this.availableSamples = Math.min(bufferSize, this.availableSamples + totalSamples);

    // Keep latency bounded when the client falls behind.
    const maxHoldMs = Math.min(this.capacitySeconds * 1000, this.targetBufferMs + this.maxExtraBufferMs);
    const rawMaxSamples = Math.floor((maxHoldMs / 1000) * this.inputSampleRate * channels);
    const maxSamples = Math.min(bufferSize, rawMaxSamples - (rawMaxSamples % channels));
    if (maxSamples > 0 && this.availableSamples > maxSamples) {
      this._dropOldestSamples(this.availableSamples - maxSamples);
    }

    if (!this.started && this._bufferMs() >= this.targetBufferMs) {
      this.started = true;
      this.fadeInRemaining = this.fadeLength;
      this.smoothedBufferMs = this._bufferMs();
    }
  }

  _updateDriftTrim(frameCount) {
    const dt = frameCount / this.outputSampleRate;
    const currentMs = this._bufferMs();
    // Smooth packet-arrival sawtooth (~120 ms time constant) before PI trim.
    const alpha = Math.min(1, dt / 0.12);
    this.smoothedBufferMs += (currentMs - this.smoothedBufferMs) * alpha;

    const errorMs = this.smoothedBufferMs - this.targetBufferMs;
    const maxIntegral = (this.maxDriftTrim * 0.75) / this.driftKi;
    this.driftIntegral = Math.max(-maxIntegral, Math.min(maxIntegral, this.driftIntegral + errorMs * dt));

    const rawTrim = this.driftKp * errorMs + this.driftKi * this.driftIntegral;
    this.driftTrim = Math.max(-this.maxDriftTrim, Math.min(this.maxDriftTrim, rawTrim));
  }

  _rampToSilence(output, startFrame, frameCount) {
    const outChannels = output.length;
    this._ensureLastOutputCapacity(outChannels);
    const remaining = frameCount - startFrame;
    if (remaining <= 0) return;

    const rampFrames = Math.min(this.fadeLength, remaining);
    for (let ch = 0; ch < outChannels; ch++) {
      const channelData = output[ch];
      const startVal = this.lastOutputSample[ch];
      if (Math.abs(startVal) > 1e-6) {
        for (let i = 0; i < rampFrames; i++) {
          const gain = 1.0 - (i + 1) / rampFrames;
          channelData[startFrame + i] = startVal * gain;
        }
        const tailStart = startFrame + rampFrames;
        if (tailStart < frameCount) {
          channelData.fill(0, tailStart, frameCount);
        }
        this.lastOutputSample[ch] = channelData[frameCount - 1];
      } else {
        channelData.fill(0, startFrame, frameCount);
        this.lastOutputSample[ch] = 0;
      }
    }
  }

  readPCM(output, frameCount) {
    const outChannels = output.length;
    this._ensureLastOutputCapacity(outChannels);

    if (!this.started) {
      this._rampToSilence(output, 0, frameCount);
      return;
    }

    this._updateDriftTrim(frameCount);

    const baseRatio = this.inputSampleRate / this.outputSampleRate;
    const step = baseRatio * (1.0 + this.driftTrim);
    const channels = this.channels;
    const buffer = this.buffer;
    const bufferSize = this.bufferSize;

    let readPos = this.readPos;
    let availableSamples = this.availableSamples;
    let phase = this.phase;

    const availableFrames = Math.floor(availableSamples / channels);
    const lastPos = phase + (frameCount - 1) * step;
    const lastIdx = Math.floor(lastPos);
    const needsNextFrame = (lastPos - lastIdx) > 1e-7;
    const maxFrameReferenced = lastIdx + (needsNextFrame ? 1 : 0);
    const totalAdvance = Math.floor(phase + frameCount * step);
    const requiredFrames = Math.max(totalAdvance, maxFrameReferenced + 1);

    if (availableFrames < requiredFrames) {
      // Underrun handling with damped hysteresis and smooth fade-out.
      this.underrunCount++;
      this.lastUnderrunFrame = this.frameCount;
      this.steadyStatusCount = 0;
      this.driftIntegral *= 0.5;
      this.driftTrim = 0;

      if (this.consecutiveResets < this.maxConsecutiveResets) {
        this.consecutiveResets++;
        this.targetBufferMs = this._clampTargetMs(
          Math.max(this.targetBufferMs * 1.2, this.targetBufferMs + 15)
        );
        this.recoveryFloorMs = Math.min(
          this.maxTargetMs - 40,
          Math.max(this.recoveryFloorMs, this.minTargetMs) + 10
        );
      } else {
        this.targetBufferMs = this.maxTargetMs;
        this.recoveryFloorMs = Math.min(this.maxTargetMs - 20, Math.max(this.recoveryFloorMs, 140));
      }
      this.started = false;

      // Render as many valid resampled frames as remain in the ring buffer.
      let produced = 0;
      while (produced < frameCount) {
        const remFrames = Math.floor(availableSamples / channels);
        const frac = phase;
        if (remFrames <= 0 || (remFrames === 1 && frac > 1e-7)) {
          break;
        }
        const nextPos = readPos + channels >= bufferSize ? 0 : readPos + channels;
        const canInterp = remFrames >= 2;

        let inGain = 1.0;
        if (this.fadeInRemaining > 0) {
          inGain = (this.fadeLength - this.fadeInRemaining) / this.fadeLength;
          this.fadeInRemaining--;
        }

        for (let ch = 0; ch < outChannels; ch++) {
          const srcCh = Math.min(ch, channels - 1);
          const s0 = buffer[readPos + srcCh];
          const sample = canInterp ? s0 + (buffer[nextPos + srcCh] - s0) * frac : s0;
          const outVal = sample * inGain;
          output[ch][produced] = outVal;
          this.lastOutputSample[ch] = outVal;
        }

        produced++;
        phase += step;
        const advance = Math.floor(phase);
        if (advance > 0) {
          phase -= advance;
          const advanceSamples = Math.min(availableSamples, advance * channels);
          readPos = (readPos + advanceSamples) % bufferSize;
          availableSamples -= advanceSamples;
        }
      }

      if (produced >= 16) {
        // Apply linear fade-out across the tail of the produced frames.
        const fadeFrames = Math.min(this.fadeLength, produced);
        const fadeStart = produced - fadeFrames;
        for (let i = 0; i < fadeFrames; i++) {
          const fadeGain = (fadeFrames - 1 - i) / fadeFrames;
          const idx = fadeStart + i;
          for (let ch = 0; ch < outChannels; ch++) {
            output[ch][idx] *= fadeGain;
          }
        }
        for (let ch = 0; ch < outChannels; ch++) {
          output[ch].fill(0, produced, frameCount);
          this.lastOutputSample[ch] = 0;
        }
      } else {
        // 0 frames (or tiny tail): ramp smoothly from lastOutputSample to 0 over up to 64 samples.
        this._rampToSilence(output, produced, frameCount);
      }

      this.readPos = readPos;
      this.availableSamples = availableSamples;
      this.phase = availableSamples === 0 ? 0 : phase;
      return;
    }

    // Normal resampled read from ring buffer
    for (let i = 0; i < frameCount; i++) {
      const frac = phase;
      const nextPos = readPos + channels >= bufferSize ? 0 : readPos + channels;

      let gain = 1.0;
      if (this.fadeInRemaining > 0) {
        gain = (this.fadeLength - this.fadeInRemaining) / this.fadeLength;
        this.fadeInRemaining--;
      }

      for (let ch = 0; ch < outChannels; ch++) {
        const srcCh = Math.min(ch, channels - 1);
        const s0 = buffer[readPos + srcCh];
        const sample = frac > 1e-7 ? s0 + (buffer[nextPos + srcCh] - s0) * frac : s0;
        const outVal = sample * gain;
        output[ch][i] = outVal;
        this.lastOutputSample[ch] = outVal;
      }

      phase += step;
      const advance = Math.floor(phase);
      if (advance > 0) {
        phase -= advance;
        const advanceSamples = advance * channels;
        readPos = (readPos + advanceSamples) % bufferSize;
        availableSamples -= advanceSamples;
      }
    }

    this.readPos = readPos;
    this.availableSamples = Math.max(0, availableSamples);
    this.phase = phase;
  }

  process(inputs, outputs) {
    const output = outputs[0];
    if (!output || output.length === 0) {
      return true;
    }

    const frameCount = output[0].length;
    this.readPCM(output, frameCount);
    this.frameCount += frameCount;

    // Report buffer status every 80 ms (using output sampleRate) for backpressure + diagnostics.
    this.framesUntilStatus -= frameCount;
    if (this.framesUntilStatus <= 0) {
      const bufferMs = this._bufferMs();
      const secondsSinceUnderrun = (this.frameCount - this.lastUnderrunFrame) / this.outputSampleRate;

      if (this.started) {
        this.steadyStatusCount++;
      } else {
        this.steadyStatusCount = 0;
      }

      if (this.steadyStatusCount >= 64 && secondsSinceUnderrun >= 5) {
        this.consecutiveResets = 0;
      }

      this.port.postMessage({
        type: 'status',
        bufferMs,
        targetMs: this.targetBufferMs,
        underruns: this.underrunCount,
        droppedSamples: this.droppedSamples,
        started: this.started,
        driftTrim: this.driftTrim,
      });

      // Damped recovery: require sustained steady streak before stepping target down gradually.
      const secondsSinceDecrease = (this.frameCount - this.lastTargetDecreaseFrame) / this.outputSampleRate;
      if (
        this.started &&
        secondsSinceUnderrun >= 15 &&
        this.steadyStatusCount >= 150 &&
        secondsSinceDecrease >= 4 &&
        this.targetBufferMs > this.recoveryFloorMs
      ) {
        this.targetBufferMs = this._clampTargetMs(
          Math.max(this.recoveryFloorMs, this.targetBufferMs - 5)
        );
        this.lastTargetDecreaseFrame = this.frameCount;
      }

      // Slowly relax recoveryFloorMs only after prolonged clean streaming.
      const secondsSinceFloorDecrease = (this.frameCount - this.lastFloorDecreaseFrame) / this.outputSampleRate;
      if (
        this.started &&
        secondsSinceUnderrun >= 45 &&
        this.steadyStatusCount >= 400 &&
        secondsSinceFloorDecrease >= 15 &&
        this.recoveryFloorMs > this.minTargetMs
      ) {
        this.recoveryFloorMs = Math.max(this.minTargetMs, this.recoveryFloorMs - 5);
        this.lastFloorDecreaseFrame = this.frameCount;
      }

      this.framesUntilStatus = this.statusIntervalFrames;
    }

    return true;
  }
}

if (typeof globalThis !== 'undefined') {
  globalThis.__JunoPCMProcessor = PCMProcessor;
}

if (typeof registerProcessor === 'function') {
  registerProcessor('pcm-processor', PCMProcessor);
}

class PCMProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._targetRate = 16000;
    this._chunkSize = 640; // 40 ms at 16 kHz (1280 bytes Int16 LE)
    this._buffer = new Int16Array(this._chunkSize);
    this._offset = 0;
    this._sumSquares = 0;
    this._inputOffset = 0;
    this._prevSample = 0;
  }

  _floatToInt16(sample) {
    const clamped = Math.max(-1, Math.min(1, sample));
    return clamped < 0 ? Math.round(clamped * 32768) : Math.round(clamped * 32767);
  }

  _pushSample(sample) {
    const pcmSample = this._floatToInt16(sample);
    this._buffer[this._offset++] = pcmSample;
    this._sumSquares += pcmSample * pcmSample;

    if (this._offset >= this._chunkSize) {
      const chunk = this._buffer;
      const rms = Math.sqrt(this._sumSquares / this._chunkSize);
      this._buffer = new Int16Array(this._chunkSize);
      this._offset = 0;
      this._sumSquares = 0;
      this.port.postMessage({ pcm: chunk.buffer, rms }, [chunk.buffer]);
    }
  }

  process(inputs) {
    const input = inputs[0];
    if (!input || input.length === 0) {
      return true;
    }

    const channel = input[0];
    if (!channel || channel.length === 0) {
      return true;
    }

    if (sampleRate === this._targetRate) {
      for (let i = 0; i < channel.length; i++) {
        this._pushSample(channel[i]);
      }
      return true;
    }

    const ratio = sampleRate / this._targetRate;
    while (this._inputOffset < channel.length) {
      const idx = Math.floor(this._inputOffset);
      const frac = this._inputOffset - idx;
      const s0 = idx >= 0 ? channel[idx] : this._prevSample;
      const s1 = idx + 1 < channel.length ? channel[idx + 1] : s0;
      const interpolated = s0 + (s1 - s0) * frac;
      this._pushSample(interpolated);
      this._inputOffset += ratio;
    }

    this._inputOffset -= channel.length;
    this._prevSample = channel[channel.length - 1];
    return true;
  }
}

registerProcessor("pcm-processor", PCMProcessor);

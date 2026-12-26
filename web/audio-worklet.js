// マイク入力（AudioContext のネイティブレート、通常 16kHz / 44.1kHz / 48kHz）を
// 16kHz mono PCM16 に変換し、1600サンプル（100ms / 3200byte）ごとに
// Transferable ArrayBuffer で main スレッドへ postMessage する。
const TARGET_RATE = 16000;
const CHUNK_SAMPLES = 1600; // 100ms
const RING_SIZE = 8192; // 2の冪（約170ms @ 48kHz）
const RING_MASK = RING_SIZE - 1;
const PHASES = 64;
const INITIAL_FREE_BUFFERS = 4;
const MAX_FREE_BUFFERS = 8;

function buildPolyphaseSincTable(ratio) {
  const halfWidth = Math.max(8, Math.min(24, Math.ceil(4 * ratio)));
  const taps = 2 * halfWidth;
  const fc = 0.42 / ratio;
  const table = new Float32Array((PHASES + 1) * taps);
  const twoPi = 2 * Math.PI;
  const fourPi = 4 * Math.PI;
  const invSpan = 1 / (2 * halfWidth);

  for (let p = 0; p <= PHASES; p++) {
    const frac = p / PHASES;
    const rowOffset = p * taps;
    let sum = 0;
    for (let t = 0; t < taps; t++) {
      const x = t - (halfWidth - 1) - frac;
      const u = (x + halfWidth) * invSpan;
      const window = 0.42 - 0.5 * Math.cos(twoPi * u) + 0.08 * Math.cos(fourPi * u);
      const arg = twoPi * fc * x;
      const sinc = Math.abs(arg) < 1e-12 ? 1.0 : Math.sin(arg) / arg;
      const weight = sinc * window;
      table[rowOffset + t] = weight;
      sum += weight;
    }
    const invSum = 1 / sum;
    for (let t = 0; t < taps; t++) {
      table[rowOffset + t] *= invSum;
    }
  }
  return { taps, table };
}

function stereoPolarity(left, right) {
  let sumPower = 0;
  let differencePower = 0;
  for (let i = 0; i < left.length; i++) {
    const sum = left[i] + right[i];
    const difference = left[i] - right[i];
    sumPower += sum * sum;
    differencePower += difference * difference;
  }
  // 左右の和が差より20dB以上小さい量子だけ、右の極性を反転して相殺を防ぐ。
  return sumPower < differencePower * 0.01 ? -1 : 1;
}

class PCM16Downsampler extends AudioWorkletProcessor {
  constructor() {
    super();
    this.sampleRate = sampleRate;
    this.ratio = sampleRate / TARGET_RATE;
    this.mode = sampleRate > TARGET_RATE ? "downsample" : sampleRate === TARGET_RATE ? "direct" : "upsample";
    if (this.mode === "downsample") {
      const fir = buildPolyphaseSincTable(this.ratio);
      this.taps = fir.taps;
      this.firTable = fir.table;
    } else {
      this.taps = 2;
      this.firTable = null;
    }
    this.ring = new Float32Array(RING_SIZE);
    this.polarities = new Array(32);
    this.channelNorms = new Array(32);
    this.mix = new Float64Array(RING_SIZE);
    this.writeIndex = 0;
    this.totalInput = 0;
    this.outSampleIndex = 0;
    this.freeBuffers = [];
    for (let i = 0; i < INITIAL_FREE_BUFFERS; i++) {
      this.freeBuffers.push(new ArrayBuffer(CHUNK_SAMPLES * 2));
    }
    this.out = new Int16Array(this.freeBuffers.pop());
    this.outLen = 0;
    this.stopped = false;
    this.port.onmessage = ({ data }) => {
      if (data === "stop") {
        this.stopped = true;
      } else if (
        data instanceof ArrayBuffer &&
        data.byteLength === CHUNK_SAMPLES * 2 &&
        this.freeBuffers.length < MAX_FREE_BUFFERS
      ) {
        this.freeBuffers.push(data);
      }
    };
  }

  emitSample(sample) {
    const clamped = Math.max(-1, Math.min(1, sample));
    this.out[this.outLen++] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
    if (this.outLen === CHUNK_SAMPLES) {
      const buf = this.out.buffer;
      this.port.postMessage(buf, [buf]);
      const nextBuf = this.freeBuffers.pop() || new ArrayBuffer(CHUNK_SAMPLES * 2);
      this.out = new Int16Array(nextBuf);
      this.outLen = 0;
    }
  }

  drainOutput() {
    const rate = this.sampleRate;
    const ring = this.ring;
    const total = this.totalInput;
    let k = this.outSampleIndex;

    if (this.mode === "direct") {
      while (k < total) {
        this.emitSample(ring[k & RING_MASK]);
        k++;
      }
      this.outSampleIndex = k;
      return;
    }

    if (this.mode === "upsample") {
      while (true) {
        const numerator = k * rate;
        const base = Math.floor(numerator / TARGET_RATE);
        if (base + 1 >= total) break;
        const frac = (numerator - base * TARGET_RATE) / TARGET_RATE;
        const sample = ring[base & RING_MASK] * (1 - frac) + ring[(base + 1) & RING_MASK] * frac;
        this.emitSample(sample);
        k++;
      }
      this.outSampleIndex = k;
      return;
    }

    const taps = this.taps;
    const table = this.firTable;
    const lead = taps - 2;
    while (true) {
      const numerator = k * rate;
      const base = Math.floor(numerator / TARGET_RATE);
      if (base + 1 >= total) break;
      const frac = (numerator - base * TARGET_RATE) / TARGET_RATE;
      const phase = Math.round(frac * PHASES);
      const rowOffset = phase * taps;
      let acc = 0;
      const start = base - lead;
      for (let t = 0; t < taps; t++) {
        acc += ring[(start + t) & RING_MASK] * table[rowOffset + t];
      }
      this.emitSample(acc);
      k++;
    }
    this.outSampleIndex = k;
  }

  updateChannelPolarities(channels) {
    const norms = this.channelNorms;
    for (let c = 0; c < channels.length; c++) {
      const channel = channels[c];
      this.polarities[c] = 1;
      let power = 0;
      if (channel) {
        for (let i = 0; i < channel.length; i++) power += channel[i] * channel[i];
      }
      norms[c] = Math.sqrt(power);
      if (!power) continue;
      // 入力のゲインをそろえた場合の和と差の電力の合計は 4 * power。
      // 和が差の 1% 未満になる可能性がなくなった時点で、そのペアの走査を打ち切る。
      const limit = 4 * power / 101;
      for (let j = 0; j < c; j++) {
        const previous = channels[j];
        if (!norms[j] || previous.length !== channel.length) continue;
        const gain = norms[c] / norms[j];
        let sumPower = 0;
        for (let i = 0; i < channel.length; i++) {
          const sum = channel[i] + gain * previous[i];
          sumPower += sum * sum;
          if (sumPower >= limit) break;
        }
        if (sumPower < limit) {
          this.polarities[c] = -this.polarities[j];
          break;
        }
      }
    }
  }

  process(inputs) {
    if (this.stopped) return false;
    const channels = inputs[0];
    if (!channels || channels.length === 0) {
      return true;
    }
    const ch0 = channels[0];
    if (!ch0 || ch0.length === 0) {
      return true;
    }
    const frames = ch0.length;
    const chCount = channels.length;
    const right = chCount === 2 && channels[1]?.length === frames ? channels[1] : null;
    const polarity = right ? stereoPolarity(ch0, right) : 1;
    if (chCount > 1 && !right) this.updateChannelPolarities(channels);
    const maxBatch = RING_SIZE - this.taps;
    const ring = this.ring;

    let offset = 0;
    while (offset < frames) {
      const count = Math.min(maxBatch, frames - offset);
      const end = offset + count;
      if (chCount === 1) {
        for (let i = offset; i < end; i++) {
          ring[this.writeIndex] = ch0[i];
          this.writeIndex = (this.writeIndex + 1) & RING_MASK;
        }
      } else if (right) {
        for (let i = offset; i < end; i++) {
          ring[this.writeIndex] = (ch0[i] + polarity * right[i]) * 0.5;
          this.writeIndex = (this.writeIndex + 1) & RING_MASK;
        }
      } else {
        const invCount = 1 / chCount;
        const mix = this.mix;
        for (let i = 0; i < count; i++) mix[i] = ch0[offset + i];
        for (let c = 1; c < chCount; c++) {
          const ch = channels[c];
          if (!ch) continue;
          const available = Math.min(count, ch.length - offset);
          const sign = this.polarities[c];
          for (let i = 0; i < available; i++) mix[i] += sign * ch[offset + i];
        }
        for (let i = 0; i < count; i++) {
          ring[this.writeIndex] = mix[i] * invCount;
          this.writeIndex = (this.writeIndex + 1) & RING_MASK;
        }
      }
      this.totalInput += count;
      this.drainOutput();
      offset = end;
    }
    return true;
  }
}

registerProcessor("pcm16-downsampler", PCM16Downsampler);

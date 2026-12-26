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
    this.opposedFrames = null;
    this.polarities = new Array(32);
    this.channelNorms = new Array(32);
    this.recentPower = new Float64Array(32);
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

  stereoPolarity(left, right) {
    let leftPower = 0;
    let rightPower = 0;
    let cross = 0;
    for (let i = 0; i < left.length; i++) {
      leftPower += left[i] * left[i];
      rightPower += right[i] * right[i];
      cross += left[i] * right[i];
    }
    if (!leftPower || !rightPower) {
      this.opposedFrames = null;
      return 1;
    }
    if (cross >= 0) {
      this.opposedFrames = 0;
      return 1;
    }
    // 共通音があっても、逆相が続けば反転する。偶然の弱い負相関を除くため、
    // 相関係数の二乗で重み付けし、完全な逆相の4ms分を目安にする。
    const confidence = cross * cross / (leftPower * rightPower);
    const minimum = this.sampleRate * 0.004;
    if (this.opposedFrames === null && confidence > 0.81) this.opposedFrames = minimum;
    this.opposedFrames = (this.opposedFrames ?? 0) + confidence * left.length;
    return confidence > 0.98 || this.opposedFrames >= minimum ? -1 : 1;
  }

  alignCancelledGroup(channels, offset, count, totalPower, peakPower) {
    const mix = this.mix;
    const norms = this.channelNorms;
    let mixPower = 0;
    for (let i = 0; i < count; i++) mixPower += mix[i] * mix[i];
    // 和がほぼ無音か、独立した1入力だけが残る場合を調べる。
    if (mixPower >= peakPower + (totalPower - peakPower) / 8) return;
    let separate = -1;
    let residual = mixPower;
    for (let c = 0; c < channels.length && residual > 0; c++) {
      if (!norms[c]) continue;
      const ch = channels[c];
      if (ch.length < offset + count) return;
      let power = 0;
      for (let i = 0; i < count; i++) {
        const difference = mix[i] - ch[offset + i];
        power += difference * difference;
        if (power >= residual) break;
      }
      if (power < residual) {
        residual = power;
        separate = c;
      }
    }
    if (separate >= 0) totalPower -= norms[separate] ** 2;
    if (residual >= totalPower / 8) return;

    // A, B, -(A+B) のうち、直近の電力が最も大きい入力を反転和とみなす。
    // 発音直後の短い量子だけでは電力が偏るので、初回はピークで比べる。
    // 対象音の先頭チャンネルが反転和なら、残りの入力の極性を変える。
    let first = -1;
    let strongest = -1;
    let strongestPower = 0;
    for (let c = 0; c < channels.length; c++) {
      if (c === separate || !norms[c]) continue;
      if (first < 0) first = c;
      let power = this.recentPower[c];
      if (!power) {
        const ch = channels[c];
        for (let i = offset; i < offset + count; i++) {
          const squared = ch[i] * ch[i];
          if (squared > power) power = squared;
        }
        power *= count;
      } else {
        power += norms[c] ** 2;
      }
      if (power > strongestPower) {
        strongestPower = power;
        strongest = c;
      }
    }
    for (let c = 0; c < channels.length; c++) {
      const reverse = first === strongest ? c !== strongest : c === strongest;
      this.polarities[c] = c !== separate && norms[c] && reverse ? -1 : 1;
    }
  }

  mixChannels(channels, offset, count) {
    const mix = this.mix;
    const norms = this.channelNorms;
    let totalPower = 0;
    let peakPower = 0;
    mix.fill(0, 0, count);
    for (let c = 0; c < channels.length; c++) {
      const channel = channels[c];
      const limit = channel ? Math.min(count, channel.length - offset) : 0;
      this.polarities[c] = 1;
      let power = 0;
      for (let i = 0; i < limit; i++) {
        const value = channel[offset + i];
        power += value * value;
        mix[i] += value;
      }
      norms[c] = Math.sqrt(power);
      totalPower += power;
      if (power > peakPower) peakPower = power;
    }
    // 複数の逆相ペアが同時に消えるときは、ペアごとに極性をそろえる。
    if (this.alignPairs(channels, offset, count) < 2) {
      this.alignCancelledGroup(channels, offset, count, totalPower, peakPower);
    }
    for (let c = 0; c < channels.length; c++) {
      this.recentPower[c] = norms[c] ? this.recentPower[c] * 0.95 + norms[c] ** 2 : 0;
      if (this.polarities[c] === 1) continue;
      const ch = channels[c];
      const available = Math.min(count, ch.length - offset);
      for (let i = 0; i < available; i++) mix[i] -= 2 * ch[offset + i];
    }
  }

  alignPairs(channels, offset, count) {
    let matches = 0;
    const norms = this.channelNorms;
    for (let c = 1; c < channels.length; c++) {
      if (!norms[c]) continue;
      const channel = channels[c];
      const end = Math.min(channel.length, offset + count);
      const power = norms[c] ** 2;
      // 入力のゲインをそろえた場合の和と差の電力の合計は 4 * power。
      // 和が差の 1% 未満になる可能性がなくなった時点で、そのペアの走査を打ち切る。
      const limit = 4 * power / 101;
      for (let j = 0; j < c; j++) {
        const previous = channels[j];
        if (!norms[j] || previous.length !== channel.length) continue;
        const gain = norms[c] / norms[j];
        let sumPower = 0;
        for (let i = offset; i < end; i++) {
          const sum = channel[i] + gain * previous[i];
          sumPower += sum * sum;
          if (sumPower >= limit) break;
        }
        if (sumPower < limit) {
          this.polarities[c] = -this.polarities[j];
          matches++;
          break;
        }
      }
    }
    return matches;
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
    const polarity = right ? this.stereoPolarity(ch0, right) : 1;
    if (!right) this.opposedFrames = null;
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
        this.mixChannels(channels, offset, count);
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

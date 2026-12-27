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
      const step = Math.floor(this.ratio);
      let row = 0;
      let column = 0;
      for (let j = 0; j < step && j < this.taps; ++j) {
        let sum = 0;
        for (let i = j; i < this.taps; i += step) sum += Math.abs(this.firTable[i]);
        row += sum;
        column = Math.max(column, sum);
      }
      // 位相0の間引き行列の最大行和と最大列和の積は、出力電力と入力電力の比の上限。
      this.powerBound = row * column;
      // 8kHzの正弦波で隣接標本の差分電力と入力電力の比を求める。
      this.bandEdgeDifference = 4 * Math.sin(Math.PI / (2 * this.ratio)) ** 2;
    } else {
      this.taps = 2;
      this.firTable = null;
    }
    this.ring = new Float32Array(RING_SIZE);
    this.opposedFrames = null;
    this.polarities = new Array(32);
    this.channelNorms = new Array(32);
    this.differencePower = new Float64Array(32);
    this.recentPower = new Float64Array(32);
    this.groups = new Int8Array(32);
    this.partners = new Int8Array(32);
    this.correlations = new Float64Array(32 * 32);
    this.lostFrames = new Float64Array(32 * 32);
    this.cycleChannels = new Int8Array(3);
    this.cyclePole = Math.exp(-2 * Math.PI * 1000 / sampleRate);
    this.cycleMemory = 0;
    this.lastSamples = new Float32Array(32);
    this.correlationWindow = sampleRate * 0.04;
    this.checkAfter = 0;
    this.channelCount = 0;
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
    const step = this.ratio;
    // 整数比の間引きでは全標本が位相0。
    const integer = Number.isInteger(step);
    while (true) {
      const numerator = k * rate;
      const base = integer ? k * step : Math.floor(numerator / TARGET_RATE);
      if (base + 1 >= total) break;
      const frac = integer ? 0 : (numerator - base * TARGET_RATE) / TARGET_RATE;
      const rowOffset = integer ? 0 : Math.round(frac * PHASES) * taps;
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

  // 強い帯域外の音で左右の相関が逆転する場合に、送信帯域での極性を確かめる。
  // 確認用の畳み込みだけに位相0の係数を使い、送出する標本は元の入力から作る。
  passbandPolarity(left, right, inputLeft, inputRight, inputCross, offset = 0, length = left.length) {
    const taps = this.taps;
    const step = Math.floor(this.ratio);
    if (length < taps + 8 * step) return 0;
    const last = Math.floor((length - taps) / step);
    // ステレオでは区間に散らした6点で判定が変わらない場合を除く。
    // 多入力は差分電力で候補を絞ってあるので、最初から全点を確認する。
    const checkLoss = this.channelCount > 2;
    for (let pass = checkLoss ? 1 : 0; pass < 2; pass++) {
      const count = pass === 0 ? 6 : last + 1;
      const stride = pass === 0 ? Math.floor(last / 5) * step : step;
      let leftPower = 0;
      let rightPower = 0;
      let cross = 0;
      for (let j = 0; j < count; j++) {
        const i = offset + j * stride;
        let a = 0;
        let b = 0;
        for (let t = 0; t < taps; t++) {
          a += left[i + t] * this.firTable[t];
          b += right[i + t] * this.firTable[t];
        }
        leftPower += a * a;
        rightPower += b * b;
        cross += a * b;
        if (!checkLoss && pass === 1 && j === 5 && cross * cross < 0.5 * leftPower * rightPower) return 0;
      }
      // 和か差で送信帯域の電力の9割以上を失う場合に、残る方の符号を返す。
      if (checkLoss) return 2 * Math.abs(cross) > 0.9 * (leftPower + rightPower) ? Math.sign(cross) : 0;
      if (pass === 1) return cross * cross > 0.98 * leftPower * rightPower ? Math.sign(cross) : 0;

      // 部分列の最小二乗残差は全点の残差以下。全電力の上限の2%を超えれば
      // 全点の相関の二乗は0.98を超えない。丸め誤差の分だけ余裕を取る。
      const residual = leftPower * rightPower - cross * cross;
      const bound = this.powerBound * Math.min(inputLeft * rightPower, inputRight * leftPower);
      if (residual > 0.020001 * bound) return 0;

      // 元の相関が強ければ、極性が逆になる場合しか判定は変わらない。
      // 逆なら右から左の比例成分を引いた電力は右の電力以上になる。
      if (Math.abs(inputCross) >= 0.9 * Math.sqrt(inputLeft * inputRight)) {
        const confidence = inputCross * inputCross / (inputLeft * inputRight);
        if (rightPower > this.powerBound * inputRight * (1.000001 - confidence)) return 0;
      }
    }
    return 0;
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
    if (this.firTable) {
      const passband = this.passbandPolarity(left, right, leftPower, rightPower, cross);
      if (passband && passband * cross < 0.9 * Math.sqrt(leftPower * rightPower)) {
        this.opposedFrames = 0;
        return passband;
      }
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

  // 逆相の組を見つけたら、同じ音を含む入力にも符号を伝える。
  // 各グループの先頭チャンネルを基準にし、独立した入力は反転しない。
  linkChannels(a, b, polarity, size) {
    const groups = this.groups;
    const signs = this.polarities;
    if (groups[a] === groups[b]) return;
    const first = Math.min(groups[a], groups[b]);
    const second = Math.max(groups[a], groups[b]);
    const factor = signs[a] * signs[b] * polarity;
    for (let c = second; c < size; c++) {
      if (groups[c] !== second) continue;
      groups[c] = first;
      signs[c] *= factor;
    }
  }

  // 二つの負相関だけでは独立した音が一時的に逆向きになった場合と区別できない。
  // 三つの入力の和がほぼ消える場合だけ、反転和を発音直後から補正する。
  linkSum(channels, inverted, a, b, offset, end) {
    const norms = this.channelNorms;
    const recent = this.recentPower;
    if (recent[inverted] <= Math.max(recent[a], recent[b])) return;
    const limit = (norms[a] ** 2 + norms[b] ** 2 + norms[inverted] ** 2) / 64;
    let power = 0;
    for (let i = offset; i < end; i++) {
      const sum = channels[inverted][i] + channels[a][i] + channels[b][i];
      power += sum * sum;
      if (power >= limit) return;
    }
    this.linkChannels(inverted, a, -1, channels.length);
    this.linkChannels(inverted, b, -1, channels.length);
  }

  // 逆相ペアに小さな別入力が重なると、相関係数ではその入力を区別できない。
  // ペアの和に残った信号が第三の入力と一致する場合だけ、同じ組に含める。
  linkResidual(channels, c, j, power, offset, end) {
    const norms = this.channelNorms;
    const stronger = this.recentPower[c] > this.recentPower[j] ? c : j;
    for (let k = 0; k < channels.length; k++) {
      if (k === c || k === j || !norms[k] || channels[k].length < end) continue;
      if (Math.abs(power - norms[k] ** 2) > power / 8) continue;
      let dot = 0;
      for (let i = offset; i < end; i++) dot += (channels[c][i] + channels[j][i]) * channels[k][i];
      if (dot * dot > 0.98 * power * norms[k] ** 2) {
        this.linkChannels(stronger, k, Math.sign(dot), channels.length);
      }
    }
  }

  // 入力の切替で境界の段差が区間内の最大変化の2倍を超えたら、前の極性を引き継がない。
  hasDiscontinuity(channel, offset, end, last) {
    if (end - offset < 2) return false;
    const halfJump = Math.abs(channel[offset] - last) / 2;
    for (let i = offset + 1; i < end; i++) {
      if (Math.abs(channel[i] - channel[i - 1]) >= halfJump) return false;
    }
    return true;
  }

  alignChannels(channels, offset, count) {
    const norms = this.channelNorms;
    const size = channels.length;
    const partners = this.partners;
    const history = this.correlations;
    const weight = Math.min(1, count / this.correlationWindow);
    let opposing = false;
    let opposedPairs = 0;
    let changed = 0;
    const minimum = this.sampleRate * 0.004;
    for (let c = 0; c < size; c++) {
      const channel = channels[c];
      partners[c] = -1;
      const end = channel ? Math.min(channel.length, offset + count) : offset;
      if (this.firTable && norms[c]) {
        let difference = 0;
        for (let i = offset + 1; i < end; i++) {
          const delta = channel[i] - channel[i - 1];
          difference += delta * delta;
        }
        this.differencePower[c] = difference;
      }
      if (this.recentPower[c] && norms[c] && this.hasDiscontinuity(channel, offset, end, this.lastSamples[c])) {
        changed |= 1 << c;
        this.recentPower[c] = 0;
      }
      if (norms[c]) this.lastSamples[c] = channel[end - 1];
      this.recentPower[c] = norms[c] ? this.recentPower[c] * (1 - weight) + norms[c] ** 2 * weight / count : 0;
      for (let j = 0; j < c; j++) {
        const previous = channels[j];
        const index = c * 32 + j;
        const comparable = norms[c] && norms[j] && channel.length === previous.length;
        if (!comparable || (changed & ((1 << c) | (1 << j)))) {
          history[index] = 0;
          this.lostFrames[index] = 0;
          if (!comparable) continue;
        }
        let dot = 0;
        for (let i = offset; i < end; i++) dot += channel[i] * previous[i];
        const power = norms[c] ** 2 + norms[j] ** 2;
        // 和と差のうち強い方の電力は power + 2|dot|。その差分電力は
        // 両入力の差分電力の和の2倍以下。上限が8kHzの目安を超えた組を調べる。
        if (this.firTable && 2 * (this.differencePower[c] + this.differencePower[j]) >
            this.bandEdgeDifference * (power + 2 * Math.abs(dot))) {
          const sign = this.passbandPolarity(channel, previous, norms[c] ** 2, norms[j] ** 2, dot, offset, end - offset);
          if (sign && sign * dot <= 0) {
            history[index] = 0;
            this.lostFrames[index] = 0;
            this.linkChannels(c, j, sign, size);
            opposing = true;
            continue;
          }
        }
        const correlation = dot / (norms[c] * norms[j]);
        // 和で失われる電力は -2 * dot。ステレオ同様、消失率の二乗で継続時間を重み付けする。
        const loss = dot < 0 ? -2 * dot / power : 0;
        const prior = this.lostFrames[index];
        const frames = loss > 0 ? prior + count * loss * loss : 0;
        this.lostFrames[index] = correlation < -0.9 ? 0 : frames;
        const average = history[index] + (dot / count - history[index]) * weight;
        // ほぼ同じ波形の間は即時に判定できる。別の声に戻った後まで反転を残さない。
        history[index] = Math.abs(correlation) > 0.98 ? 0 : average;
        // 弱い声が合成音に含まれる場合は、その声の電力を基準にする。
        const threshold = Math.max(0.07 * norms[c] * norms[j], 0.45 * Math.min(norms[c], norms[j]) ** 2);
        let polarity = 0;
        if (Math.abs(correlation) > 0.9) {
          polarity = Math.sign(correlation);
        } else if (prior > 0 && frames >= minimum) {
          polarity = -1;
        } else if (Math.abs(average) * count > threshold) {
          polarity = Math.sign(average);
        }
        if (polarity) {
          // 音量差があると、強い組は即時に、弱い組は平均相関で逆相と確定する。
          if (polarity < 0 && dot < 0 && (prior > 0 || correlation < -0.9)) opposedPairs++;
          this.linkChannels(c, j, polarity, size);
        }
        // 判定に必要な量に近づいたら、定期検査から毎回の検査へ戻す。
        if (frames >= minimum * weight) opposing = true;
        if (correlation >= -0.5) continue;
        opposing = true;
        if (correlation < -0.9) {
          const residual = power + 2 * dot;
          if (residual > 0) this.linkResidual(channels, c, j, residual, offset, end);
          continue;
        }
        if (partners[c] >= 0) this.linkSum(channels, c, j, partners[c], offset, end);
        if (partners[j] >= 0) this.linkSum(channels, j, c, partners[j], offset, end);
        partners[c] = j;
        partners[j] = c;
      }
    }
    if (!opposing) {
      history.fill(0);
      this.recentPower.fill(0);
      this.polarities.fill(1, 0, size);
      this.checkAfter = this.correlationWindow;
    } else {
      this.checkAfter = 0;
    }
    if (opposedPairs !== 3) return false;
    let active = 0;
    let power = 0;
    for (let c = 0; c < size; c++) {
      if (!norms[c]) continue;
      if (active === 3) return false;
      this.cycleChannels[active++] = c;
      power += norms[c] ** 2;
    }
    // 元の和に Float32 の丸め誤差を超える音が残る場合は通常の補正を使う。
    let residual = 0;
    for (let i = 0; i < count; i++) residual += this.mix[i] ** 2;
    return residual <= 1e-12 * power;
  }

  // 3組すべてが逆向きなら、符号だけでは必ず1組の共通音が消える。
  // 3本目は一次全域通過フィルタで振幅を保ち、1kHz付近で約90度ずらす。
  mixCycle(channels, offset, count) {
    const first = channels[this.cycleChannels[0]];
    const second = channels[this.cycleChannels[1]];
    const third = channels[this.cycleChannels[2]];
    const pole = this.cyclePole;
    let memory = this.cycleMemory;
    for (let i = 0; i < count; i++) {
      const j = offset + i;
      const input = third[j];
      const shifted = memory - pole * input;
      memory = input + pole * shifted;
      this.mix[i] = first[j] - second[j] - shifted;
    }
    this.cycleMemory = memory;
  }

  mixChannels(channels, offset, count) {
    const mix = this.mix;
    const norms = this.channelNorms;
    mix.fill(0, 0, count);
    for (let c = 0; c < channels.length; c++) {
      const channel = channels[c];
      const limit = channel ? Math.min(count, channel.length - offset) : 0;
      this.groups[c] = c;
      this.polarities[c] = 1;
      let power = 0;
      for (let i = 0; i < limit; i++) {
        const value = channel[offset + i];
        power += value * value;
        mix[i] += value;
      }
      norms[c] = Math.sqrt(power);
    }
    // 独立した入力では完全な逆相だけを毎回調べ、共通音を含む組も定期的に見直す。
    this.checkAfter -= count;
    if (this.checkAfter > 0 && !this.hasOppositePair(channels, offset, count)) return;
    if (this.alignChannels(channels, offset, count)) {
      this.mixCycle(channels, offset, count);
      return;
    }
    this.cycleMemory = 0;
    for (let c = 0; c < channels.length; c++) {
      if (this.polarities[c] === 1) continue;
      const ch = channels[c];
      const available = Math.min(count, ch.length - offset);
      for (let i = 0; i < available; i++) mix[i] -= 2 * ch[offset + i];
    }
  }

  hasOppositePair(channels, offset, count) {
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
        if (sumPower < limit) return true;
      }
    }
    return false;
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
    if (chCount !== this.channelCount) {
      this.channelCount = chCount;
      this.correlations.fill(0);
      this.lostFrames.fill(0);
      this.cycleMemory = 0;
      this.recentPower.fill(0);
      this.checkAfter = 0;
    }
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

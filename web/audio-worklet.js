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

function buildPolyphaseSincTable(ratio, polarityOnly = false) {
  const halfWidth = Math.max(8, Math.min(24, Math.ceil((polarityOnly ? 8 : 4) * ratio)));
  const taps = 2 * halfWidth;
  const fc = (polarityOnly ? 0.35 : 0.42) / ratio;
  const rows = polarityOnly ? 1 : PHASES + 1;
  const table = new Float32Array(rows * taps);
  const twoPi = 2 * Math.PI;
  const fourPi = 4 * Math.PI;
  const invSpan = 1 / (2 * halfWidth);

  for (let p = 0; p < rows; p++) {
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
      // 出力用の短いフィルタでは強い帯域外音が残る。極性の判定だけは
      // 8 kHzまでに減衰する長いフィルタを使い、送出するPCMの帯域は保つ。
      this.polarityFilter = buildPolyphaseSincTable(this.ratio, true).table;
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
    this.bandStep = Math.max(1, Math.floor(this.ratio));
    this.bandHistory = new Float32Array(32 * 256);
    this.bandInput = new Float32Array(32 * 64);
    this.blend = new Float64Array(32 * 32);
    this.blendMemory = new Float64Array(32 * 32);
    this.blendEnd = new Float64Array(32 * 32);
    this.bandEnd = new Float64Array(32);
    this.bandStart = new Float64Array(32);
    this.bandLoss = new Float64Array(32 * 32);
    this.bandChecked = new Float64Array(32 * 32);
    this.bandUntil = new Float64Array(32 * 32);
    this.sameSource = new Uint8Array(32 * 32);
    this.meanCorrelation = new Float32Array(32 * 32);
    this.checkedCorrelation = new Float32Array(32 * 32);
    this.correlationAt = new Float64Array(32 * 32);
    this.cycleChannels = new Int8Array(3);
    this.opposed = new Uint32Array(32);
    this.cyclePole = Math.exp(-2 * Math.PI * 1000 / sampleRate);
    this.cycleMemory = 0;
    this.threeWay = false;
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
    // 整数比では全標本が位相0。窓の両側で等しい係数を1回だけ掛ける。
    if (Number.isInteger(step)) {
      const middle = (taps >> 1) - 1;
      for (let base = k * step; base + 1 < total; base += step) {
        const start = base - lead;
        let acc = ring[(base - middle) & RING_MASK] * table[middle];
        for (let t = 0; t < middle; t++) {
          acc += (ring[(start + t) & RING_MASK] + ring[(base - t) & RING_MASK]) * table[t];
        }
        this.emitSample(acc);
        k++;
      }
      this.outSampleIndex = k;
      return;
    }
    while (true) {
      const numerator = k * rate;
      const base = Math.floor(numerator / TARGET_RATE);
      if (base + 1 >= total) break;
      const frac = (numerator - base * TARGET_RATE) / TARGET_RATE;
      const rowOffset = Math.round(frac * PHASES) * taps;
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

  // 入力和の差分電力は両入力の差分電力の和の2倍以下。
  // 声が逆相で消えて弱い高域音だけが残る場合も、和の電力を基準にして拾う。
  needsPassbandCheck(difference, sumPower) {
    return this.firTable && 2 * difference > this.bandEdgeDifference * sumPower;
  }

  // 確認用の畳み込みだけに位相0の係数を使い、送出する標本は元の入力から作る。
  passbandPolarity(left, right, offset, length) {
    const filter = this.polarityFilter;
    const taps = filter.length;
    const step = Math.floor(this.ratio);
    if (length < taps + 8 * step) return 0;
    let power = 0;
    let cross = 0;
    let lastSum = 0, lastDiff = 0, sumSlope = 0, diffSlope = 0, imbalance = 0;
    for (let i = offset; i <= offset + length - taps; i += step) {
      const middle = (taps >> 1) - 1;
      const center = i + middle;
      let a = left[center] * filter[middle];
      let b = right[center] * filter[middle];
      // 位相0の係数は中央の左右で等しい。末尾の窓端は0。
      // 左右対称な係数を2組ずつ読む。丸めが変わらないよう加算順は保つ。
      let t = 0;
      for (; t + 1 < middle; t += 2) {
        const end = i + taps - 2 - t;
        a += (left[i + t] + left[end]) * filter[t];
        b += (right[i + t] + right[end]) * filter[t];
        a += (left[i + t + 1] + left[end - 1]) * filter[t + 1];
        b += (right[i + t + 1] + right[end - 1]) * filter[t + 1];
      }
      if (t < middle) {
        a += (left[center - 1] + left[center + 1]) * filter[t];
        b += (right[center - 1] + right[center + 1]) * filter[t];
      }
      power += a * a + b * b;
      cross += a * b;
      imbalance += a * a - b * b;
      if (i !== offset) {
        sumSlope += (a + b - lastSum) ** 2;
        diffSlope += (a - b - lastDiff) ** 2;
      }
      lastSum = a + b;
      lastDiff = a - b;
      if (i === offset + 5 * step && 2 * Math.abs(cross) < 0.5 * power) return 0;
    }
    // 和か差で送信帯域の電力の9割以上を失う場合に、残る方の符号を返す。
    if (2 * Math.abs(cross) <= 0.9 * power) return 0;
    // 反転で弱い声を失う場合だけ、両方の帯域を混ぜる。残った高域ノイズや
    // 同じ声の音量差は、隣接標本の差と和・差の相関で区別する。
    const residual = power - 2 * Math.abs(cross);
    const slope = cross < 0 ? sumSlope : diffSlope;
    if (slope < 0.5 * residual && residual > 0.0001 * power &&
        imbalance ** 2 < 0.95 * residual * (power + 2 * Math.abs(cross))) return 2 * Math.sign(cross);
    return Math.sign(cross);
  }

  // 音量差の方が和で失う電力より大きい組は、部分的な逆相が続くだけでは
  // 反転しない。小さい方が反転和にほぼ全て含まれる場合は補正を続ける。
  partialCancellation(a, b, cross) {
    return Math.abs(a - b) > -2 * cross && -cross < 0.9 * Math.min(a, b);
  }

  // 48 kHz の128標本だけでは、例えば300 Hzと600 Hzを分離できない。
  // 音量差で判定が曖昧な入力だけ、複数ブロックにわたり最大16 ms分を保持する。
  rememberBand(c, channel, offset, end) {
    const start = this.totalInput;
    const until = start + end - offset;
    if (this.bandEnd[c] === until) return;
    if (this.bandEnd[c] !== start) this.bandStart[c] = start;
    const step = this.bandStep;
    // 判定用にも間引き前のローパスを通す。48kHz入力の15,625Hzなどを
    // 375Hzの声に重ねない。直前ブロックの末尾も畳み込みに使う。
    const filter = this.polarityFilter;
    for (let i = start; i < until; i++) {
      let sample = channel[offset + i - start];
      if (step > 1) {
        this.bandInput[c * 64 + (i & 63)] = sample;
        if (i % step) continue;
        sample = 0;
        const taps = Math.min(filter.length, i - this.bandStart[c] + 1);
        for (let k = 0; k < taps; k++) {
          sample += this.bandInput[c * 64 + ((i - k) & 63)] * filter[k];
        }
      }
      this.bandHistory[c * 256 + ((i / step) & 255)] = sample;
    }
    this.bandEnd[c] = until;
  }

  // Goertzel 法で和と差を比較し、一方でほぼ消える成分の電力が小さい方を選ぶ。
  losesBand(left, right, offset, end, c, j, channels = null) {
    this.rememberBand(c, left, offset, end);
    this.rememberBand(j, right, offset, end);
    const index = c * 32 + j;
    const length = 256;
    const span = this.bandStep * length;
    const until = this.bandEnd[c];
    if (until - Math.max(this.bandStart[c], this.bandStart[j]) < span) return 0;
    if (until - this.bandChecked[index] < span) return this.bandLoss[index];
    this.bandChecked[index] = until;
    const bands = Math.floor(length * Math.min(1, this.bandStep / this.ratio) / 2);
    let lostInSum = 0, lostInDifference = 0, leftPower = 0, rightPower = 0, cross = 0, absoluteCross = 0;
    for (let k = 1; k <= bands; k++) {
      const coeff = 2 * Math.cos(2 * Math.PI * k / length);
      let u = 0, v = 0, p = 0, q = 0;
      for (let i = 0; i < length; i++) {
        const a = this.bandHistory[c * length + i], b = this.bandHistory[j * length + i];
        const sum = a + b + coeff * u - v;
        const difference = a - b + coeff * p - q;
        v = u;
        u = sum;
        q = p;
        p = difference;
      }
      const plus = u * u + v * v - coeff * u * v;
      const minus = p * p + q * q - coeff * p * q;
      cross += plus - minus;
      absoluteCross += Math.abs(plus - minus);
      const x = u + p, y = v + q, z = u - p, w = v - q;
      leftPower += x * x + y * y - coeff * x * y;
      rightPower += z * z + w * w - coeff * z * w;
      // 9割の消失を超える分だけ数え、完全に消える音と弱まる音を区別する。
      if (plus * 19 < minus) lostInSum += minus - 19 * plus;
      if (minus * 19 < plus) lostInDifference += plus - 19 * minus;
    }
    // 大きい声に埋もれた逆相も見逃さないよう、小さい方の入力の電力に対する
    // 消失率で判定する。x,y と z,w は各入力の2倍なので電力の尺度は差と同じ。
    const quieter = Math.min(leftPower, rightPower);
    // 和と差のどちらでも別々の声が消える場合は、等しい重みを避ける。
    // 近い倍音が同じ帯域に重なると、弱い方の声の消失を周波数別には
    // 測れない。強い逆相の下で和に残る複合音も保護する。
    // 他に有音のマイクがあっても、両方に複合音がある組では共有する声を保護する。
    // 片方が単音なら、別のマイクと合わせて反転和を構成する可能性を残す。
    const shared = lostInSum > 0.1 * quieter && (this.activeInputs <= 2 ||
      this.hasComplexSum(left, left, offset, end) && this.hasComplexSum(right, right, offset, end)) &&
      this.hasComplexSum(left, right, offset, end) &&
      (!channels || !this.hasInvertedSum(channels, offset, end, c, j));
    // 同じ音のゲイン差を、差にしか残らない声と区別する。
    // 4倍の内積は和と差の電力差。各マイクの電力も4倍で求めている。
    const product = leftPower * rightPower;
    const separate = cross * cross < 0.9999 * product;
    // 基本音が近いと周波数ごとの比較だけでは和と差のどちらも選べない。
    // 同相と逆相の声が同じ大きさのときは全体の相関が0になる。
    // 帯域ごとに相関の絶対値を加算し、和と差が別の複合音なら両方を残す。
    const overlap = separate && (absoluteCross ** 2 > 0.04 * product || Math.abs(this.meanCorrelation[index]) > 0.2) &&
      this.hasComplexSum(left, right, offset, end, -1) &&
      this.hasComplexSum(left, right, offset, end) &&
      this.hasComplexSum(left, left, offset, end) && this.hasComplexSum(right, right, offset, end) &&
      (!channels || !this.hasInvertedSum(channels, offset, end, c, j));
    const weak = overlap || (lostInDifference > 0.4 * quieter && separate &&
      (lostInSum > 0.001 * quieter || this.hasComplexSum(left, right, offset, end, -1)));
    const blend = shared || weak || Math.min(lostInSum, lostInDifference) > 0.1 * quieter;
    const lost = lostInSum > 0.1 * quieter && (blend || lostInSum > lostInDifference);
    // 独立した声を非対称に混ぜると、強い側が弱まって検出できなくなる。
    // 位相を切り替えず、通常の平均に比べて不足する電力だけを補う。
    // 多チャンネルでは blendPair に渡す順がこの検査と逆。
    const first = channels ? rightPower : leftPower;
    const second = channels ? leftPower : rightPower;
    const mixed = 1.6 ** 2 * first + 0.4 ** 2 * second;
    this.blend[index] = blend ? (mixed < first + second ? Math.sqrt((first + second) / mixed) : 1) : 0;
    this.bandLoss[index] = weak ? 1 : lost && quieter ? Math.min(1, lostInSum / quieter) : 0;
    return this.bandLoss[index];
  }

  // ほかのマイクがこの組の反転和なら、ペア補正で循環を切らない。
  hasInvertedSum(channels, offset, end, c, j) {
    for (let k = 0; k < channels.length; k++) {
      if (k === c || k === j || !this.channelNorms[k]) continue;
      const limit = 0.1 * this.channelNorms[k] ** 2;
      let residual = 0;
      for (let i = offset; i < end && residual <= limit; i++) {
        residual += (channels[c][i] + channels[j][i] + channels[k][i]) ** 2;
      }
      if (residual <= limit) return true;
    }
    return false;
  }

  // 一つの音を両マイクで拾った後、別の声が加わると、全体の相関が正の
  // ままでも一方の声だけが消える。符号にかかわらず再検査する。
  sourceSeparated(index, cross, powerProduct, count) {
    const same = cross * cross > 0.98 * powerProduct;
    // 片方だけに環境音があるときは、発声前から完全な同相にならない。
    // 短い揺れは平均し、最後に調べた相関からの変化で再検査する。
    const elapsed = this.totalInput + count - this.correlationAt[index];
    const weight = Math.min(1, 2 * elapsed / this.correlationWindow);
    const mean = this.meanCorrelation[index] +=
      (cross / Math.sqrt(powerProduct) - this.meanCorrelation[index]) * weight;
    this.correlationAt[index] = this.totalInput + count;
    const peak = Math.max(this.checkedCorrelation[index], mean);
    this.checkedCorrelation[index] = peak;
    const separated = this.sameSource[index] && !same ||
      (peak > 0.2 && peak - mean > Math.max(0.002, 0.15 * (1 - peak)));
    this.sameSource[index] = same ? 1 : 0;
    if (separated) {
      this.checkedCorrelation[index] = mean;
      this.bandChecked[index] = 0;
    }
    return separated;
  }

  // 共通音が単音なら、前後の標本の和は中央の標本に比例する。
  // 強い逆相の声の下でも、滑らかで複数の周波数を含む声は帯域検査に残す。
  hasComplexSum(left, right, offset, end, sign = 1) {
    const lag = Math.max(1, Math.round(this.sampleRate / 4000));
    let power = 0, cross = 0, neighbors = 0, slope = 0, curvature = 0;
    let previousDelta = 0;
    for (let i = offset + lag; i < end - lag; i++) {
      const x = left[i] + sign * right[i];
      const y = left[i - lag] + sign * right[i - lag] + left[i + lag] + sign * right[i + lag];
      power += x * x;
      cross += x * y;
      neighbors += y * y;
      const delta = x - (left[i - 1] + sign * right[i - 1]);
      slope += delta * delta;
      if (i > offset + lag) curvature += (delta - previousDelta) ** 2;
      previousDelta = delta;
    }
    // 矩形波の鋭い立ち上がりだけで複数の声と判定しない。
    return curvature < slope && slope * this.ratio ** 2 < 0.5 * power &&
      power * neighbors - cross * cross > 1e-5 * power * power;
  }

  stereoPolarity(left, right) {
    this.activeInputs = 2;
    let leftPower = 0;
    let rightPower = 0;
    let cross = 0;
    let difference = 0;
    let previousLeft = left[0];
    let previousRight = right[0];
    for (let i = 0; i < left.length; i++) {
      const x = left[i];
      const y = right[i];
      difference += (x - previousLeft) ** 2 + (y - previousRight) ** 2;
      leftPower += x * x;
      rightPower += y * y;
      cross += x * y;
      previousLeft = x;
      previousRight = y;
    }
    if (!leftPower || !rightPower) {
      this.opposedFrames = null;
      this.correlations[1] = 0;
      this.bandUntil[1] = 0;
      this.sameSource[1] = 0;
      return 1;
    }
    if (this.needsPassbandCheck(difference, leftPower + rightPower + 2 * cross)) {
      const passband = this.passbandPolarity(left, right, 0, left.length);
      if (passband && Math.sign(passband) * cross < 0.9 * Math.sqrt(leftPower * rightPower)) {
        this.opposedFrames = 0;
        return Math.abs(passband) === 2 ? 0 : passband;
      }
    }
    const minimum = this.sampleRate * 0.004;
    // 独立した声の一時的な逆相で帯域検査を繰り返さない。相関を40msで平滑化する。
    const weight = Math.min(1, left.length / this.correlationWindow);
    const mean = this.correlations[1] += (cross / left.length - this.correlations[1]) * weight;
    const first = this.opposedFrames === null;
    if (this.sourceSeparated(1, cross, leftPower * rightPower, left.length) || first && cross >= 0 ||
        (this.bandLoss[1] && this.blend[1]) ||
        (this.opposedFrames >= minimum && cross < 0 && this.hasComplexSum(left, right, 0, left.length)) ||
        (first || this.bandLoss[1] || this.opposedFrames >= minimum ||
        mean * left.length < -0.07 * Math.sqrt(leftPower * rightPower))
        && this.partialCancellation(leftPower, rightPower, cross)
        && (!first || Math.max(leftPower, rightPower) > 1.5 * Math.min(leftPower, rightPower))) {
      this.bandUntil[1] = this.totalInput + this.correlationWindow;
    }
    if (this.totalInput < this.bandUntil[1] && this.losesBand(left, right, 0, left.length, 0, 1)) {
      return this.blend[1] ? 0 : -1;
    }
    if (cross >= 0) {
      this.opposedFrames = 0;
      return 1;
    }
    // 共通音があっても、逆相が続けば反転する。偶然の弱い負相関を除くため、
    // 相関係数の二乗で重み付けし、完全な逆相の4ms分を目安にする。
    const confidence = cross * cross / (leftPower * rightPower);
    if (this.opposedFrames === null && confidence > 0.81) this.opposedFrames = minimum;
    this.opposedFrames = (this.opposedFrames ?? 0) + confidence * left.length;
    if (this.opposedFrames >= minimum && this.partialCancellation(leftPower, rightPower, cross)) return 1;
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
    let sharedInput = false;
    let opposedPairs = 0;
    let changed = 0;
    const minimum = this.sampleRate * 0.004;
    for (let c = 0; c < size; c++) {
      const channel = channels[c];
      partners[c] = -1;
      this.opposed[c] = 0;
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
          this.bandUntil[index] = 0;
          this.bandLoss[index] = 0;
          if (!comparable) this.sameSource[index] = 0;
          if (changed & (1 << c)) this.bandStart[c] = this.totalInput;
          if (changed & (1 << j)) this.bandStart[j] = this.totalInput;
          if (!comparable) continue;
        }
        let dot = 0;
        for (let i = offset; i < end; i++) dot += channel[i] * previous[i];
        const power = norms[c] ** 2 + norms[j] ** 2;
        if (this.needsPassbandCheck(this.differencePower[c] + this.differencePower[j], power + 2 * dot)) {
          const sign = this.passbandPolarity(channel, previous, offset, end - offset);
          if (sign && Math.sign(sign) * dot < 0.9 * norms[c] * norms[j]) {
            history[index] = 0;
            this.lostFrames[index] = 0;
            if (Math.abs(sign) === 2) this.blendPair(previous, channel, offset, end, index);
            else this.linkChannels(c, j, sign, size);
            opposing = true;
            continue;
          }
        }
        const correlation = dot / (norms[c] * norms[j]);
        if (this.meanCorrelation[index] > 0.2) sharedInput = true;
        // 和で失われる電力は -2 * dot。ステレオ同様、消失率の二乗で継続時間を重み付けする。
        const prior = this.lostFrames[index];
        const average = history[index] + (dot / count - history[index]) * weight;
        // 低い声は1ブロックの途中で符号も音量比も変わるため、直前の逆相を
        // 捨てる前に、直近の電力差が続く組については帯域の確認を完了させる。
        const a = this.recentPower[c], b = this.recentPower[j];
        const unequal = Math.max(a, b) > 1.5 * Math.min(a, b);
        const separated = this.sourceSeparated(index, dot, norms[c] ** 2 * norms[j] ** 2, count);
        const initial = !this.totalInput && dot >= 0;
        if (initial || separated || this.bandLoss[index] || (prior > 0 && dot >= 0 && unequal) ||
            (prior >= minimum && dot < 0 && this.hasComplexSum(channel, previous, offset, end)) ||
            ((correlation < -0.07 || prior >= minimum || unequal && correlation < 0.5)
              && this.partialCancellation(norms[c] ** 2, norms[j] ** 2, dot))) {
          this.bandUntil[index] = this.totalInput + this.correlationWindow;
        }
        const inspect = this.totalInput < this.bandUntil[index];
        const sustained = initial || separated || prior >= minimum || average * count < -0.04 * norms[c] * norms[j]
          || unequal && (!this.bandChecked[index] || this.bandLoss[index]);
        const bandLoss = inspect && (sustained || this.bandEnd[c] === this.totalInput && this.bandEnd[j] === this.totalInput)
          ? this.losesBand(channel, previous, offset, end, c, j, channels) : 0;
        if (inspect) opposing = true;
        if (bandLoss && this.blend[index]) {
          this.blendPair(previous, channel, offset, end, index);
          continue;
        }
        const loss = Math.max(bandLoss, -2 * dot / power);
        const frames = loss > 0 ? prior + count * loss * loss : 0;
        this.lostFrames[index] = correlation < -0.9 ? 0 : frames;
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
        if (bandLoss) polarity = -1;
        if (polarity) {
          // 音量差があると、強い組は即時に、弱い組は平均相関で逆相と確定する。
          if (polarity < 0 && dot < 0 && (prior > 0 || correlation < -0.9)) {
            this.opposed[c] |= 1 << j;
            opposedPairs++;
          }
          // 循環の判定には全ての辺を残し、単独の部分逆相による反転だけを抑える。
          if (polarity > 0 || correlation < -0.9 || bandLoss ||
              !this.partialCancellation(this.recentPower[c], this.recentPower[j], average)) {
            this.linkChannels(c, j, polarity, size);
          }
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
      // 周期的な信号でも毎回同じ位相だけを調べない。
      this.checkAfter = (sharedInput ? this.correlationWindow / 4 : this.correlationWindow) + count;
    } else {
      this.checkAfter = 0;
    }
    if (opposedPairs < 3) return false;
    // 逆向きの3組を構成する入力だけで和を調べ、独立したマイクを巻き込まない。
    for (let c = 2; c < size; c++) {
      for (let b = 1; b < c; b++) {
        if (!(this.opposed[c] & (1 << b))) continue;
        let common = this.opposed[c] & this.opposed[b];
        while (common) {
          const a = 31 - Math.clz32(common);
          common ^= 1 << a;
          const limit = 1e-12 * (norms[a] ** 2 + norms[b] ** 2 + norms[c] ** 2);
          let residual = 0;
          for (let i = offset; i < offset + count && residual <= limit; i++) {
            residual += (channels[a][i] + channels[b][i] + channels[c][i]) ** 2;
          }
          if (residual <= limit) {
            this.cycleChannels[0] = a;
            this.cycleChannels[1] = b;
            this.cycleChannels[2] = c;
            return true;
          }
        }
      }
    }
    return false;
  }

  // 固定した重みだけでは、同じ比率で逆相の声が消える。
  // 和と差が別々の音を落とす場合だけ、片方の位相もずらす。
  blendPair(left, right, offset, end, index) {
    const gain = this.blend[index] || 1;
    const direct = 1.6 * gain;
    const delayed = 0.4 * gain;
    const pole = this.cyclePole;
    let memory = this.blendEnd[index] === this.totalInput ? this.blendMemory[index] : 0;
    for (let i = offset; i < end; i++) {
      const shifted = memory - pole * right[i];
      memory = right[i] + pole * shifted;
      if (index === 1) this.mix[i - offset] = direct * left[i] + delayed * shifted;
      else this.mix[i - offset] += (direct - 1) * left[i] - right[i] + delayed * shifted;
    }
    this.blendMemory[index] = memory;
    this.blendEnd[index] = this.totalInput + end - offset;
  }

  // 3組すべてが逆向きなら、符号だけでは必ず1組の共通音が消える。
  // 3本目は一次全域通過フィルタで振幅を保ち、1kHz付近で約90度ずらす。
  mixCycle(channels, offset, count) {
    const second = channels[this.cycleChannels[1]];
    const third = channels[this.cycleChannels[2]];
    const pole = this.cyclePole;
    let memory = this.cycleMemory;
    for (let i = 0; i < count; i++) {
      const j = offset + i;
      const input = third[j];
      const shifted = memory - pole * input;
      memory = input + pole * shifted;
      this.mix[i] -= 2 * second[j] + input + shifted;
    }
    this.cycleMemory = memory;
  }

  mixChannels(channels, offset, count) {
    const mix = this.mix;
    const norms = this.channelNorms;
    mix.fill(0, 0, count);
    this.activeInputs = 0;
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
      if (power) this.activeInputs++;
    }
    if (this.threeWay) {
      // 和がゼロなら、2本の内積の2倍は残り1本の電力から2本の電力を
      // 引いた値。全組が逆相のままなら、同じ3組の探索を繰り返さない。
      const a = norms[0] ** 2, b = norms[1] ** 2, c = norms[2] ** 2;
      const total = a + b + c;
      const limit = 1e-12 * total;
      let residual = 0;
      for (let i = 0; i < count && residual <= limit; i++) residual += mix[i] ** 2;
      if (residual <= limit && 2 * Math.max(a, b, c) < total * 0.99) {
        this.mixCycle(channels, offset, count);
        return;
      }
      // 別々の声に戻った最初の区間を、直前の循環の相関で反転させない。
      this.threeWay = false;
      this.recentPower.fill(0);
      for (const index of [32, 64, 65]) {
        this.correlations[index] = this.lostFrames[index] = 0;
        this.bandLoss[index] = this.bandUntil[index] = 0;
        this.sameSource[index] = 0;
      }
      this.bandEnd.fill(-1);
    }
    // 独立した入力では完全な逆相だけを毎回調べ、共通音を含む組も定期的に見直す。
    this.checkAfter -= count;
    if (this.checkAfter > 0 && !this.hasOppositePair(channels, offset, count)) return;
    if (this.alignChannels(channels, offset, count)) {
      this.threeWay = channels.length === 3;
      this.mixCycle(channels, offset, count);
      for (const c of this.cycleChannels) this.polarities[c] = 1;
    } else {
      this.cycleMemory = 0;
    }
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
      this.threeWay = false;
      this.correlations.fill(0);
      this.lostFrames.fill(0);
      this.bandEnd.fill(-1);
      this.bandChecked.fill(0);
      this.bandUntil.fill(0);
      this.blendEnd.fill(0);
      this.bandLoss.fill(0);
      this.sameSource.fill(0);
      this.meanCorrelation.fill(0);
      this.checkedCorrelation.fill(0);
      this.correlationAt.fill(0);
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
      } else if (right && polarity) {
        for (let i = offset; i < end; i++) {
          ring[this.writeIndex] = (ch0[i] + polarity * right[i]) * 0.5;
          this.writeIndex = (this.writeIndex + 1) & RING_MASK;
        }
      } else {
        const invCount = 1 / chCount;
        const mix = this.mix;
        if (right) this.blendPair(ch0, right, offset, end, 1);
        else this.mixChannels(channels, offset, count);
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

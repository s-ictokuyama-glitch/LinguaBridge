"use strict";

const fs = require("node:fs");
const { page } = require("./teacher_audio.cjs");

const TARGET = 16000;
const PACKET = 1600;
const RATES = [8000, 16000, 22050, 32000, 44100, 48000, 88200, 96000];
const OFFSETS = [-2, -1, 0, 1, 2];
const LAYOUTS = [
  { gains: [1], expectedGain: 1 },
  { gains: [1, -1], expectedGain: 1 },
  { gains: [1, 0, -1], expectedGain: 2 / 3 },
  { gains: [0.5, 0.5, -1], expectedGain: 2 / 3 },
  { gains: [-1, 0.5, 0.5], expectedGain: -2 / 3 },
  { gains: [0, 1, 0, -1], expectedGain: 1 / 2 },
  { gains: [1, -0.25, 0], expectedGain: 5 / 12 },
];

const voice = (i) => (i & 8 ? 1 : -1) / 8;
const otherVoice = (i) => (i & 16 ? 1 : -1) / 8;
const noise = (i) => (i & 1 ? 1 : -1) / 64;
const inverted = (i) => -voice(i) - otherVoice(i);
function gainSwitch(start) {
  const switched = (i) => i >= start && i < start + 128;
  return {
    name: "gain_switch",
    signals: [voice, (i) => switched(i) ? -voice(i) / 4 : otherVoice(i), () => 0],
    expected: (i) => Math.fround(switched(i) ? 5 * voice(i) / 12 : (voice(i) + otherVoice(i)) / 3),
  };
}
const voices = [2, 4, 8, 16, 32].map((mask) => (i) => (i & mask ? 1 : -1) / 8);
const sum = (i) => voices.reduce((total, signal) => total + signal(i), 0);
const MIXTURES = [
  { name: "common_noise", signals: [(i) => voice(i) + noise(i), (i) => -voice(i) + noise(i)],
    expected: voice },
  { name: "inverted_sum", signals: [voice, otherVoice, inverted],
    expected: (i) => Math.fround((voice(i) + otherVoice(i)) * 2 / 3) },
  gainSwitch(128),
  { name: "shared_signal", signals: [(i) => voice(i) + otherVoice(i) / 2,
    (i) => -voice(i) + otherVoice(i) / 2, noise],
    expected: (i) => Math.fround((2 * voice(i) + noise(i)) / 3), settled: true },
  { name: "overlapping_pairs", signals: [(i) => inverted(i) - voice(i), voice, (i) => -voice(i), otherVoice],
    expected: (i) => -voice(i) - otherVoice(i) / 2, settled: true },
  { name: "weaker_voice", signals: [(i) => voice(i) / 4, otherVoice, (i) => voice(i) / 4 - otherVoice(i)],
    expected: (i) => Math.fround((voice(i) / 2 - 2 * otherVoice(i)) / 3), settled: true },
  { name: "inverted_array", signals: [(i) => -sum(i), ...voices],
    expected: (i) => Math.fround(-sum(i) / 3), settled: true },
  { name: "sustained_loss", signals: [(i) => voice(i) + 5 * otherVoice(i) / 8, () => 0,
    (i) => -voice(i) + 5 * otherVoice(i) / 8],
    expected: (i) => Math.fround(2 * voice(i) / 3), settled: true },
  { name: "weak_residual", signals: [(i) => voice(i) / 32, otherVoice, (i) => voice(i) / 32 - otherVoice(i)],
    expected: (i) => Math.fround((voice(i) / 16 - 2 * otherVoice(i)) / 3), settled: true },
];

// One reproducible Float32 signal with changing slopes, both signs and clipped peaks.
function microphone(i) {
  const bits = Math.imul(i ^ (i >>> 3), 2654435761) >>> 16;
  return Math.fround((bits - 32768) / 24576);
}

const PHASES = 64;
const firCache = new Map();

function firSpec(rate) {
  if (firCache.has(rate)) return firCache.get(rate);
  const ratio = rate / TARGET;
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
    for (let t = 0; t < taps; t++) table[rowOffset + t] *= invSum;
  }
  const spec = { taps, table };
  firCache.set(rate, spec);
  return spec;
}

function expectedSample(k, rate, signal) {
  // Locate the kth output on the original input clock using integer arithmetic.
  let value;
  if (rate === TARGET) {
    value = signal(k);
  } else if (rate < TARGET) {
    const numerator = k * rate;
    const left = Math.floor(numerator / TARGET);
    const rightWeight = numerator % TARGET;
    value = (signal(left) * (TARGET - rightWeight) +
             signal(left + 1) * rightWeight) / TARGET;
  } else {
    const { taps, table } = firSpec(rate);
    const numerator = k * rate;
    const base = Math.floor(numerator / TARGET);
    const frac = (numerator - base * TARGET) / TARGET;
    const phase = Math.round(frac * PHASES);
    const rowOffset = phase * taps;
    const start = base - (taps - 2);
    let acc = 0;
    for (let t = 0; t < taps; t++) {
      const idx = start + t;
      if (idx >= 0) acc += signal(idx) * table[rowOffset + t];
    }
    value = acc;
  }
  const clipped = Math.max(-1, Math.min(1, value));
  return Math.trunc(clipped * (clipped < 0 ? 32768 : 32767));
}

function samplesForPacket(number, rate) {
  if (rate === TARGET) return number * PACKET;
  // Only the FIR and linear interpolation need the sample to the right.
  return Math.floor((number * PACKET - 1) * rate / TARGET) + 2;
}

function packetCount(samples, rate) {
  const available = rate === TARGET ? samples : Math.ceil((samples - 1) * TARGET / rate);
  return Math.floor(available / PACKET);
}

async function checkCase(root, rate, first, second, layout) {
  const { gains, expectedGain, signals, name } = layout;
  const mixed = layout.expected ?? ((i) => Math.fround(microphone(i) * expectedGain));
  let received = 0;
  let consumed = 0;
  let violation;
  function fail(property, expected, actual, outputSample) {
    violation ??= { property, rate, gains, name, offsets: [first, second], inputSamples: consumed,
      outputSample, expected, actual };
  }
  const teacher = await page(root, (bytes) => {
    if (bytes.length !== 2 * PACKET) {
      fail("packet_bytes", 2 * PACKET, bytes.length, received * PACKET);
    } else if (!layout.settled || received > 0) {
      // 共通音の有無を判定する最初の100msも転送数と長さは照合する。
      for (let i = 0; i < PACKET; i++) {
        const k = received * PACKET + i;
        const actual = bytes.readInt16LE(2 * i);
        const expected = expectedSample(k, rate, mixed);
        if (Math.abs(actual - expected) > 1) {
          fail("pcm_sample", expected, actual, k);
          break;
        }
      }
    }
    received++;
  }, undefined, rate);
  await teacher.click("start");
  const cuts = [samplesForPacket(1, rate) + first, samplesForPacket(2, rate) + second,
    samplesForPacket(3, rate)];
  for (const end of cuts) {
    while (consumed < end && !violation) {
      const start = consumed;
      consumed = Math.min(end, start + 128);
      const channels = signals ? signals.map((signal) => (i) => signal(start + i)) : gains;
      teacher.pump(consumed - start, (i) => microphone(start + i), channels);
      const due = packetCount(consumed, rate);
      if (received !== due) fail("packet_count", due, received, Math.min(due, received) * PACKET);
    }
  }
  return violation;
}

async function quietPair(root, rate, reversed) {
  const energy = [];
  let violation;
  const teacher = await page(root, (bytes) => {
    if (bytes.length !== 2 * PACKET) {
      violation ??= { property: "packet_bytes", rate, reversed, expected: 2 * PACKET, actual: bytes.length };
      return;
    }
    let squares = 0;
    for (let i = 0; i < PACKET; i++) squares += bytes.readInt16LE(2 * i) ** 2;
    energy.push(Math.sqrt(squares / PACKET));
  }, undefined, rate);
  const tone = (hz, gain) => (i) => {
    const x = 2 * Math.PI * hz * i / rate;
    return gain * (Math.sin(x) + Math.sin(2 * x) / 2 + Math.sin(3 * x) / 4);
  };
  const pair = [tone(180, 0.008), tone(200, 0.03)];
  await teacher.click("start");
  teacher.pump(rate * 0.4, () => 0, reversed ? pair.reverse() : pair);
  if (violation) return violation;
  if (energy.length !== 4 || energy.some((rms) => rms <= 300)) {
    return { property: "quiet_voice_energy", rate, reversed, energy };
  }
}

async function bounded(root, only) {
  let cases = 0;
  let failed = 0;
  let firstViolation;
  for (const rate of RATES) {
    const layouts = [16000, 44100, 48000].includes(rate) ? [...LAYOUTS, ...MIXTURES] : LAYOUTS;
    // 48 kHzで64 ms後、起動時の帯域検査が終わってから利得の異なる逆相に切り替える。
    if (rate === 48000) layouts.push(gainSwitch(3072));
    for (const first of OFFSETS) {
      for (const second of OFFSETS) {
        if (only && (rate !== only[0] || first !== only[1] || second !== only[2])) continue;
        for (const layout of layouts) {
          const violation = await checkCase(root, rate, first, second, layout);
          if (violation) {
            failed++;
            firstViolation ??= violation;
          }
          cases++;
        }
      }
    }
    if ([16000, 44100, 48000].includes(rate) && (!only || rate === only[0] && cases > 0)) {
      for (const reversed of [false, true]) {
        const violation = await quietPair(root, rate, reversed);
        if (violation) {
          failed++;
          firstViolation ??= violation;
        }
        cases++;
      }
    }
  }
  if (!cases) throw new Error("case outside the declared bounds");
  return { status: failed ? "FAIL" : "PASS", cases, failed, firstViolation };
}

async function capture(request) {
  const { root, rate, seconds, input, output } = request;
  const samples = input ? fs.readFileSync(input) : null;
  const length = samples ? samples.length / 4 : seconds * rate;
  if (!Number.isSafeInteger(length) || length <= 0) throw new Error("invalid microphone input");
  const fd = fs.openSync(output, "w");
  try {
    let packets = 0;
    let firstViolation;
    const teacher = await page(root, (bytes) => {
      if (bytes.length !== 2 * PACKET) {
        firstViolation ??= { property: "packet_bytes", packet: packets, expected: 2 * PACKET,
          actual: bytes.length };
      }
      fs.writeSync(fd, bytes);
      packets++;
    }, undefined, rate);
    await teacher.click("start");
    teacher.pump(length, samples ? (i) => samples.readFloatLE(i * 4) : (i) => {
      const second = Math.floor(i / rate);
      return second % 5 < 4 ? (1001.25 + Math.floor(second / 5)) / 32767 : 0;
    });
    const expected = packetCount(length, rate);
    if (expected !== packets) firstViolation ??= { property: "packet_count", expected, actual: packets };
    return { status: firstViolation ? "FAIL" : "PASS", rate, inputSamples: length, packets, firstViolation };
  } finally {
    fs.closeSync(fd);
  }
}

async function main() {
  const request = JSON.parse(fs.readFileSync(0, "utf8"));
  const report = request.output ? await capture(request) : await bounded(request.root, request.only);
  process.stdout.write(JSON.stringify(report));
  process.exitCode = Number(report.status === "FAIL");
}

main().catch((error) => {
  process.stderr.write(error.stack + "\n");
  process.exitCode = 2;
});

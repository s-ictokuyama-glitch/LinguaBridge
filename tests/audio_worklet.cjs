const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

const source = fs.readFileSync(path.join(__dirname, "../web/audio-worklet.js"), "utf8");

function instantiate(rate, { recycle = false, trackTransfers = null, copyChunks = true, extraGlobals = {} } = {}) {
  const chunks = [];
  let postedCount = 0;
  let Processor;
  vm.runInNewContext(source, {
    sampleRate: rate,
    AudioWorkletProcessor: class {
      port = {
        onmessage: null,
        postMessage: (buffer, transfer) => {
          postedCount++;
          if (trackTransfers) trackTransfers.push({ buffer, transfer });
          if (copyChunks) chunks.push(new Int16Array(buffer.slice(0)));
          if (recycle) {
            this.port.onmessage?.({ data: buffer });
          }
        },
      };
    },
    registerProcessor(name, implementation) {
      assert.equal(name, "pcm16-downsampler");
      Processor = implementation;
    },
    ...extraGlobals,
  });
  return { processor: new Processor(), chunks, getPostedCount: () => postedCount };
}

function convertChannels(rate, channels, blocks, { emptyInputs = false, recycle = false } = {}) {
  const { processor, chunks } = instantiate(rate, { recycle });
  const totalFrames = channels[0].length;
  let offset = 0;
  let block = 0;
  while (offset < totalFrames) {
    const end = Math.min(offset + blocks[block++ % blocks.length], totalFrames);
    if (emptyInputs) {
      for (const inputs of [[], [[]], [[new Float32Array(0)]]]) {
        assert.equal(processor.process(inputs), true);
      }
    }
    const slice = channels.map((ch) => ch.subarray(offset, end));
    assert.equal(processor.process([slice]), true);
    offset = end;
  }
  const output = new Int16Array(chunks.length * 1600);
  chunks.forEach((chunk, index) => {
    assert.equal(chunk.length, 1600);
    output.set(chunk, index * 1600);
  });
  return output;
}

function convert(rate, input, blocks, emptyInputs = false) {
  return convertChannels(rate, [input], blocks, { emptyInputs });
}

function rms(samples, start = 0, end = samples.length) {
  let sum = 0;
  const count = end - start;
  for (let i = start; i < end; i++) {
    sum += samples[i] * samples[i];
  }
  return Math.sqrt(sum / count);
}

for (const length of [3200, 16000, 32000]) {
  test(`16000 Hz emits the last complete packet at exactly ${length} input samples`, () => {
    const input = new Float32Array(length);
    input.fill(0.5, length - 1600);
    const output = convert(16000, input, [128]);
    assert.equal(output.length, length);
    assert.ok(output.subarray(0, length - 1600).every((sample) => sample === 0));
    assert.ok(output.subarray(-1600).every((sample) => sample === 16383));
  });
}

for (const rate of [44100, 48000]) {
  test(`${rate} Hz emits 960000 samples for 60 seconds`, () => {
    const input = new Float32Array(rate * 60);
    const output = convert(rate, input, [128]);
    assert.equal(output.length, 960000);
    assert.ok(output.every((sample) => sample === 0));
  });
}

for (const rate of [16000, 44100, 48000]) {
  test(`${rate} Hz preserves passband waveform and is invariant across block boundaries`, () => {
    const freq = 437;
    const input = Float32Array.from({ length: rate + 1 }, (_, i) =>
      0.7 * Math.sin(2 * Math.PI * freq * i / rate));
    const reference = convert(rate, input, [128], false);
    assert.equal(reference.length, 16000);

    for (const blocks of [[128], [1], [1, 2, 7, 127, 3, 256, 5]]) {
      const actual = convert(rate, input, blocks, true);
      assert.equal(actual.length, reference.length, `blocks ${blocks}`);
      assert.deepEqual(actual, reference, `block boundary mismatch for blocks ${blocks}`);
    }

    // Passband 437 Hz sine wave amplitude must stay within 0.5 dB of 0.7 * 32767 / sqrt(2)
    const expectedRms = 0.7 * 32767 / Math.SQRT2;
    const steadyRms = rms(reference, 100, 15900);
    const gainDb = 20 * Math.log10(steadyRms / expectedRms);
    assert.ok(Math.abs(gainDb) < 0.5, `${rate} Hz passband gain drift: ${gainDb.toFixed(2)} dB`);

    if (rate === 16000) {
      for (let i = 0; i < 16000; i++) {
        const expected = Math.trunc(input[i] * (input[i] < 0 ? 0x8000 : 0x7fff));
        assert.ok(Math.abs(reference[i] - expected) <= 1, `16kHz sample ${i}: ${reference[i]} vs ${expected}`);
      }
    }
  });

  test(`${rate} Hz clips PCM16 and keeps posted chunks independent`, () => {
    const input = Float32Array.from({ length: rate + 1 }, (_, i) =>
      i < rate / 2 ? -2 : 2);
    const output = convert(rate, input, [128]);
    assert.equal(output.length, 16000);
    const settle = rate > 16000 ? 16 : 2;
    assert.ok(output.subarray(settle, 8000 - settle).every((sample) => sample === -32768));
    assert.ok(output.subarray(8000 + settle).every((sample) => sample === 32767));
  });
}

for (const rate of [44100, 48000]) {
  for (const aliasFreq of [12000, 18000]) {
    test(`${rate} Hz attenuates ${aliasFreq} Hz high-frequency aliasing by >35 dB`, () => {
      const passbandInput = Float32Array.from({ length: rate + 1 }, (_, i) =>
        0.7 * Math.sin(2 * Math.PI * 437 * i / rate));
      const aliasInput = Float32Array.from({ length: rate + 1 }, (_, i) =>
        0.7 * Math.sin(2 * Math.PI * aliasFreq * i / rate));
      const passOut = convert(rate, passbandInput, [128]);
      const aliasOut = convert(rate, aliasInput, [128]);
      const passRms = rms(passOut, 200, 15800);
      const aliasRms = rms(aliasOut, 200, 15800);
      const attenuationDb = 20 * Math.log10(passRms / Math.max(aliasRms, 1e-6));
      assert.ok(
        attenuationDb > 35,
        `${rate} Hz @ ${aliasFreq} Hz attenuation ${attenuationDb.toFixed(1)} dB <= 35 dB`,
      );
    });
  }
}

test("multi-channel mixdown averages all channels so ch1-only stereo audio is never silent", () => {
  const rate = 48000;
  const speech = Float32Array.from({ length: rate + 1 }, (_, i) =>
    0.6 * Math.sin(2 * Math.PI * 437 * i / rate));
  const silent = new Float32Array(rate + 1);

  const mono = convertChannels(rate, [speech], [128]);
  const ch1Only = convertChannels(rate, [silent, speech], [128]);
  const dualMono = convertChannels(rate, [speech, speech], [128]);

  const monoRms = rms(mono, 200, 15800);
  const ch1OnlyRms = rms(ch1Only, 200, 15800);
  const dualMonoRms = rms(dualMono, 200, 15800);

  assert.ok(ch1OnlyRms > monoRms * 0.45 && ch1OnlyRms < monoRms * 0.55,
    `ch1-only stereo RMS ${ch1OnlyRms} expected ~0.5x mono RMS ${monoRms}`);
  assert.ok(Math.abs(dualMonoRms - monoRms) / monoRms < 0.01,
    `dual-mono RMS ${dualMonoRms} should match mono RMS ${monoRms}`);
});

for (const frequency of [12000, 18000]) {
  test(`a loud ${frequency} Hz component cannot set the polarity of stereo speech`, () => {
    const rate = 48000;
    const voice = Float32Array.from({ length: rate / 5 }, (_, i) =>
      0.125 * Math.sin(2 * Math.PI * 375 * i / rate));
    const expected = convert(rate, voice, [128]);
    for (const gain of [0.75, 1 / 32]) {
      const high = voice.map((_, i) => gain * Math.sin(2 * Math.PI * frequency * i / rate));
      const left = voice.map((v, i) => v + high[i]);
      for (const sign of [1, -1]) {
        const right = voice.map((v, i) => sign * (v - high[i]));
        const mixed = convertChannels(rate, [left, right], [128]);
        assert.equal(mixed.length, 3200);
        assert.equal(mixed.findIndex((v, i) => Math.abs(v - expected[i]) > 1), -1);
      }
    }
  });
}

for (const [frequency, gain, amplitude = 0.125] of [
  [12000, 0.2], [12000, 0.75], [9750, 0.18], [9750, 0.24], [9375, 0.2], [9375, 1 / 32],
  [8250, 0.5], [9000, 0.75], [9375, 0.5], [10500, 0.75], [9750, 0.2, 1 / 32],
]) {
  const rate = 48000;
  const tone = (hz, amplitude) => Float32Array.from({ length: 2 * rate / 5 }, (_, i) =>
    amplitude * Math.sin(2 * Math.PI * hz * i / rate));
  const voice = tone(375, amplitude);
  const high = tone(frequency, gain);
  const left = voice.map((v, i) => v + high[i]);
  const otherVoice = tone(750, 0.125);
  const silence = new Float32Array(voice.length);

  test(`independent voices under shared ${frequency} Hz noise at gain ${gain} keep the average`, () => {
    const right = otherVoice.map((v, i) => v + high[i]);
    for (const channels of [[left, right], [left, right, silence]]) {
      const expected = convert(rate, left.map((v, i) => (v + right[i]) / channels.length), [128]);
      assert.deepEqual(convertChannels(rate, channels, [128]), expected);
    }
  });

  for (const sign of [1, -1]) {
    test(`two and three mics retain 375 Hz speech with ${frequency} Hz noise at gain ${gain} and speech polarity ${sign}`, () => {
      const right = voice.map((v, i) => sign * (v - high[i]));
      const stereo = convertChannels(rate, [left, right], [128]);
      const mono = convert(rate, voice, [128]);
      assert.equal(stereo.length, 6400);
      assert.equal(stereo.findIndex((v, i) => Math.abs(v - mono[i]) > 1), -1);
      for (const other of [silence, otherVoice]) {
        const expected = convert(rate, voice.map((v, i) => (2 * v + other[i]) / 3), [128]);
        for (const channels of [[left, right, other], [other, left, right], [left, other, right]]) {
          const mixed = convertChannels(rate, channels, [128]);
          assert.equal(mixed.length, 6400);
          const mismatch = mixed.findIndex((v, i) => Math.abs(v - expected[i]) > 1);
          assert.equal(mismatch, -1, `PCM[${mismatch}] = ${mixed[mismatch]}, expected ${expected[mismatch]}`);
        }
      }
    });
  }
}

for (const rate of [16000, 48000]) {
  test(`${rate} Hz unequal common levels cannot mask another speaker in opposite polarity`, () => {
    const hz = rate === 16000 ? 500 : 375;
    for (const [a, b, gain, harmonics, leftGain = 2, rightGain = 0.25, level = 0.125, delay = 0, noise = 0] of [
      [hz, 2 * hz, 1, false], [430, 1160, 0.98, false],
      [hz, 2 * hz, 1, true], [430, 1160, 0.98, true],
      [430, 1160, 0.98, 3],
      [300, 600, 1, false], [300, 600, 1, true], [300, 620, 1, true],
      [180, 360, 1, true], [220, 440, 1, false],
      [120, 240, 1, true],
      [hz, 2 * hz, 1, 3, 1.2, 0.5, 0.2],
      [hz, 2 * hz, 1, false, 1.2, 0.5, 0.2],
      [hz, 2 * hz, 1, false, 4.5, 1 / 16],
      [180, 360, 1, false, 2, 0.625, 0.125, 0.08],
      [180, 360, 1, true, 2, 0.625, 0.125, 0.08],
      [hz, 2 * hz, 1, false, 2, 1, 0.15, 0.2],
      [hz, 2 * hz, 1, false, 1.25, 0.79, 0.30, -0.2],
      [hz, 2 * hz, 1, false, 1.25, 1],
      [hz, 2 * hz, 1, false, 1.25, 0.95],
      [180, 360, 1, true, 1.25, 0.95],
      [130, 210, 1, 3, 0.5, 0.5, 0.25],
      [130, 210, 1, 3, 0.5, 0.49, 0.25],
      [130, 210, 1, 3, 2, 1], [180, 210, 1, 3, 2, 1],
      ...(rate === 48000 ? [0.25, 0.35].map((gain) => [hz, 2 * hz, 1, false, 2, 0.25, 0.125, 0, gain]) : []),
    ]) {
      const tone = (hz) => Float32Array.from({ length: rate * 2 / 5 }, (_, i) =>
        level * Math.sin(2 * Math.PI * hz * i / rate));
      const upperA = tone(3 * a);
      const upperB = tone(2 * b);
      const fifth = tone(5 * a);
      const voice = tone(a).map((v, i) => harmonics === 3 ? v + 0.5 * upperA[i] + 0.25 * fifth[i]
        : harmonics ? v + 0.4 * upperA[i] : v);
      const common = tone(b).map((v, i) => harmonics === 3 ? v + 0.5 * upperB[i]
        : harmonics ? v + 0.25 * upperB[i] : v);
      if (delay > 0) voice.fill(0, 0, rate * delay);
      if (delay < 0) common.fill(0, 0, -rate * delay);
      const high = tone(16000 - a);
      const left = voice.map((v, i) => v + leftGain * common[i] + noise * high[i]);
      const right = voice.map((v, i) => -gain * v + rightGain * common[i] + noise * high[i]);
      for (const channels of [[left, right], [left, right, new Float32Array(left.length)]]) {
        const mixed = convertChannels(rate, channels, [128]);
        assert.equal(mixed.length, 6400);
        for (const hz of [a, b]) {
          let sine = 0;
          let cosine = 0;
          for (let i = 3200; i < mixed.length; i++) {
            const angle = 2 * Math.PI * hz * i / 16000;
            sine += mixed[i] * Math.sin(angle);
            cosine += mixed[i] * Math.cos(angle);
          }
          const amplitude = Math.hypot(sine, cosine) / 1600;
          assert.ok(amplitude > 4096 / channels.length, `${hz} Hz amplitude ${amplitude}`);
        }
      }
    }
  });

  test(`${rate} Hz partial cancellation with unequal levels keeps the common voice`, () => {
    const tone = (hz) => Float32Array.from({ length: rate * 2 / 5 }, (_, i) =>
      0.125 * Math.sin(2 * Math.PI * hz * i / rate));
    const hz = rate === 16000 ? 500 : 375;
    const a = tone(hz);
    const b = tone(2 * hz);
    const c = tone(4 * hz);
    const left = a.map((v, i) => 2 * v + b[i]);
    const right = a.map((v, i) => -v + b[i]);
    for (const channels of [[left, right], [left, right, c], [right, c, left]]) {
      const mean = left.map((v, i) =>
        (v + right[i] + (channels.length === 3 ? c[i] : 0)) / channels.length);
      const mixed = convertChannels(rate, channels, [128]);
      const expected = convert(rate, mean, [128]);
      assert.equal(mixed.length, expected.length);
      assert.equal(mixed.findIndex((v, i) => v !== expected[i]), -1);
    }
  });
}

for (const gain of [-1, -0.98]) {
  test(`opposite-polarity stereo preserves speech with right gain ${gain}`, () => {
    const rate = 48000;
    const left = Float32Array.from({ length: rate }, (_, i) =>
      0.47 * Math.sin(2 * Math.PI * 610 * i / rate));
    const right = left.map((sample) => gain * sample);
    const mono = convert(rate, left, [128]);
    const mixed = convertChannels(rate, [left, right], [128]);
    const ratio = rms(mixed) / rms(mono);
    assert.ok(ratio > 0.95 && ratio <= 1.01, `stereo/mono RMS ratio ${ratio}`);
  });
}

for (const rate of [16000, 44100, 48000]) {
  test(`${rate} Hz mixes opposite-polarity channels without losing other voices or changing gain`, () => {
    const speech = Float32Array.from({ length: rate / 5 }, (_, i) =>
      0.52 * Math.sin(2 * Math.PI * 523 * i / rate));
    const silent = new Float32Array(speech.length);
    const other = speech.map((_, i) => 0.34 * Math.sin(2 * Math.PI * 880 * i / rate));
    const inverted = speech.map((sample) => -sample);
    const near = speech.map((sample) => -0.98 * sample);
    for (const [channels, reference] of [
      [[speech, silent, inverted], speech.map((s) => 2 * s / 3)],
      [[speech, inverted, silent, silent], speech.map((s) => s / 2)],
      [[other, speech, silent, near], speech.map((s, i) => (other[i] + s - near[i]) / 4)],
      [[other, speech, silent, speech], speech.map((s, i) => (other[i] + 2 * s) / 4)],
    ]) {
      const expected = convert(rate, reference, [128]);
      const mixed = convertChannels(rate, channels, [128], { recycle: true });
      assert.equal(mixed.length, 3200);
      assert.ok(mixed.every((sample, i) => Math.abs(sample - expected[i]) <= 1),
        `${channels.length} channels: RMS ${rms(mixed)}, expected ${rms(expected)}`);
    }
  });
}

for (const rate of [16000, 48000]) {
  test(`${rate} Hz preserves a voice when the inverted channel carries the sum of two mics`, () => {
    const voice = Float32Array.from({ length: rate / 5 }, (_, i) =>
      0.29 * Math.sin(2 * Math.PI * 523 * i / rate));
    const inverted = voice.map((x) => -2 * x);
    const other = voice.map((_, i) => 0.19 * Math.sin(2 * Math.PI * 880 * i / rate));
    for (const [channels, reference] of [
      [[voice, voice, inverted], voice.map((x) => 4 * x / 3)],
      [[inverted, voice, voice], voice.map((x) => -4 * x / 3)],
      [[other, voice, inverted, voice], voice.map((x, i) => x + other[i] / 4)],
    ]) {
      const expected = convert(rate, reference, [128]);
      const mixed = convertChannels(rate, channels, [128], { recycle: true });
      assert.equal(mixed.length, 3200);
      assert.ok(mixed.every((sample, i) => Math.abs(sample - expected[i]) <= 1),
        `${channels.length} channels: RMS ${rms(mixed)}, expected ${rms(expected)}`);
    }
  });
}

test("a quiet shared voice survives a louder opposing signal with ultrasonic noise", () => {
  const rate = 48000;
  const wave = (f, i) => Math.sin(2 * Math.PI * f * i / rate);
  for (const level of [0.05, 0.025]) {
    const input = (sign) => Float32Array.from({ length: rate * 2 / 5 }, (_, i) => {
      const speech = i < rate / 5 ? 0 : level * (wave(250, i) + wave(750, i) / 4 + wave(1250, i) / 8)
        * (0.8 + 0.2 * wave(5, i));
      return speech + sign * 0.25 * wave(500, i) + 0.35 * wave(12000, i);
    });
    const left = input(1), right = input(-1);
    for (const channels of [[left, right], [left, right, new Float32Array(left.length)]]) {
      const output = convertChannels(rate, channels, [128]);
      assert.equal(output.length, 6400);
      for (const [hz, amplitude] of [[250, level], [750, level / 4], [1250, level / 8], [500, 0.25]]) {
        assert.ok(tailAmplitude(output, hz) > amplitude * 0.8 * 32767 / (2 * channels.length),
          `${level}, ${channels.length} channels, ${hz} Hz`);
      }
    }
  }
});

function tailAmplitude(output, hz) {
  let sine = 0, cosine = 0;
  for (let i = 3200; i < output.length; i++) {
    const angle = 2 * Math.PI * hz * i / 16000;
    sine += output[i] * Math.sin(angle);
    cosine += output[i] * Math.cos(angle);
  }
  return Math.hypot(sine, cosine) / 1600;
}

for (const rate of [16000, 44100, 48000]) {
  const wave = (f, i) => Math.sin(2 * Math.PI * f * i / rate);
  const signal = (fn) => Float32Array.from({ length: rate * 2 / 5 }, (_, i) => fn(i));

  test(`${rate} Hz quiet independent voices reach energy VAD in either microphone order`, () => {
    const voice = (f, gain) => signal((i) =>
      gain * (wave(f, i) + 0.5 * wave(2 * f, i) + 0.25 * wave(3 * f, i)));
    const a = voice(180, 0.008);
    const b = voice(200, 0.03);
    for (const pair of [[a, b], [b, a]]) {
      for (const channels of [pair, [...pair.map((ch) => ch.map((v) => 1.5 * v)), new Float32Array(a.length)]]) {
        const output = convertChannels(rate, channels, [128]);
        assert.equal(output.length, 6400);
        for (let start = 0; start < output.length; start += 1600) {
          const energy = rms(output, start, start + 1600);
          assert.ok(energy > 300, `${channels.length} channels, frame ${start / 1600}, RMS ${energy}`);
        }
        for (const [hz, level] of [[180, 0.008], [200, 0.03]]) {
          assert.ok(tailAmplitude(output, hz) > level * 32767 / 8, `${hz} Hz`);
        }
      }
    }
  });

  test(`${rate} Hz different gains on the same voice keep the arithmetic mean`, () => {
    const left = signal((i) => (wave(250, i) + wave(750, i) / 4 + wave(1250, i) / 8) / 4);
    const right = signal((i) => left[i] * 0.9);
    for (const channels of [[left, right], [left, right, new Float32Array(left.length)]]) {
      const reference = convert(rate, signal((i) => (left[i] + right[i]) / channels.length), [128]);
      const output = convertChannels(rate, channels, [128]);
      assert.equal(output.length, reference.length);
      assert.equal(output.findIndex((v, i) => v !== reference[i]), -1);
    }
  });

  test(`${rate} Hz the quieter voice survives either polarity of overlapping harmonics`, () => {
    const source = (f, h, i) => wave(f, i) + h * wave(2 * f, i) + h / 2 * wave(3 * f, i);
    for (const [f, g, gain = 2] of [
      [180, 215], [180, 220], [160, 200], [160, 200, 1], [160, 200, 0.9], [180, 215, 1],
    ]) {
      const a = signal((i) => gain * 0.125 * source(f, 0.3, i));
      const b = signal((i) => 0.125 * source(g, 0.5, i));
      const left = signal((i) => a[i] + b[i]);
      for (const sign of [1, -1]) {
        const right = signal((i) => sign * (a[i] - b[i]));
        for (const channels of [[left, right], [right, left, new Float32Array(a.length)]]) {
          const output = convertChannels(rate, channels, [128]);
          assert.equal(output.length, 6400);
          for (const [hz, level] of [[f, gain * 4096], [g, 4096], [2 * g, 2048], [3 * g, 1024]]) {
            assert.ok(tailAmplitude(output, hz) > level / (2 * channels.length),
              `${f}, ${g}, gain ${gain}, sign ${sign}, ${channels.length} channels, ${hz} Hz`);
          }
        }
      }
    }
  });

  test(`${rate} Hz a quiet third microphone cannot disable protection for two voices`, () => {
    const source = (f, h, i) => wave(f, i) + h * wave(2 * f, i) + h / 2 * wave(3 * f, i);
    const a = signal((i) => 0.25 * source(215, 0.3, i));
    const b = signal((i) => 0.125 * source(180, 0.5, i));
    const c = signal((i) => 0.01 * source(510, 0.2, i));
    const left = signal((i) => a[i] + b[i]);
    const right = signal((i) => b[i] - a[i]);
    for (const channels of [[left, right, c], [c, left, right], [right, c, left]]) {
      const output = convertChannels(rate, channels, [128]);
      assert.equal(output.length, 6400);
      for (const [hz, amplitude] of [[215, 8192], [180, 4096], [360, 2048], [540, 1024], [510, 328]]) {
        assert.ok(tailAmplitude(output, hz) > amplitude / 6, `${hz} Hz`);
      }
    }
  });

  test(`${rate} Hz a stronger common signal must not erase a quiet opposing voice`, () => {
    for (const [delay, background] of [[0, 0], [0.2, 0], [0.2, 0.08], [0.2, 0.125]]) {
      const common = signal((i) => wave(500, i) / 2);
      const voice = signal((i) => i < delay * rate ? 0 :
        (wave(250, i) + wave(750, i) / 4 + wave(1250, i) / 8) * (0.8 + 0.2 * wave(5, i)) / 8);
      const left = signal((i) => common[i] + voice[i] + background * wave(1000, i));
      const right = signal((i) => common[i] - voice[i]);
      for (const channels of [[left, right], [left, right, new Float32Array(left.length)]]) {
        const output = convertChannels(rate, channels, [128]);
        assert.equal(output.length, 6400);
        for (const [hz, amplitude] of [[250, 3276], [750, 819], [1250, 409], [500, 16384]]) {
          assert.ok(tailAmplitude(output, hz) > amplitude / (2 * channels.length),
            `${delay} s, background ${background}, ${channels.length} channels, ${hz} Hz`);
        }
      }
    }
  });
}

for (const rate of [16000, 48000]) {
  const frequencies = rate === 16000 ? [500, 1000, 2000] : [375, 750, 1500];
  const tone = (hz) => Float32Array.from({ length: 2 * rate / 5 }, (_, i) =>
    Math.sin(2 * Math.PI * hz * i / rate) / 8);
  const tones = frequencies.map(tone);
  const d = tone(3000).map((v) => v / 16);

  test(`${rate} Hz compensating a shared voice cannot cancel a different gain ratio`, () => {
    const [a, b, high] = tones;
    const c = tone(3 * frequencies[0]);
    const voice = a.map((v, i) => (v + high[i] / 4) / 2);
    const left = voice.map((v, i) => v + 2 * b[i] + c[i]);
    for (const gain of [4, 3.8, 4.2]) {
      const right = voice.map((v, i) => -gain * v - 2 * b[i] + c[i]);
      for (const pair of [[left, right], [right, left]]) {
        for (const channels of [pair, [...pair, new Float32Array(a.length)]]) {
          const output = convertChannels(rate, channels, [128]);
          assert.equal(output.length, 6400);
          for (const [hz, amplitude] of [[frequencies[0], 2048], [frequencies[2], 512],
            [frequencies[1], 8192], [3 * frequencies[0], 4096]]) {
            assert.ok(tailAmplitude(output, hz) > amplitude / (2 * channels.length),
              `${channels.length} inputs, gain ${gain}, ${hz} Hz`);
          }
        }
      }
    }
  });

  test(`${rate} Hz a late opposing voice remains audible beneath independent background sound`, () => {
    const [a, b, c] = tones;
    const upper = tone(3 * frequencies[0]);
    for (const delay of [0.08, 0.2]) {
      const early = delay === 0.08;
      const v = a.map((sample, i) => i < delay * rate ? 0 : sample + (early ? upper[i] / 4 : 0));
      const left = v.map((sample, i) => sample + (early ? 1.25 * b[i] : 2 * b[i] + 0.4 * upper[i]));
      const right = v.map((sample, i) => -sample + b[i] + (early ? c[i] / 4 : 0));
      for (const channels of [[left, right], [left, right, new Float32Array(a.length)]]) {
        const output = convertChannels(rate, channels, [128]);
        assert.equal(output.length, 6400);
        for (const hz of frequencies.slice(0, 2)) {
          assert.ok(tailAmplitude(output, hz) > 4096 / channels.length, `${delay} ${channels.length} ${hz}`);
        }
      }
    }
  });

  test(`${rate} Hz a sustained cycle releases the first independent microphone block`, () => {
    const [a, b, c] = tones;
    const split = a.length / 2;
    const inputs = [
      a.map((v, i) => i < split ? v + b[i] : v),
      b.map((v, i) => i < split ? c[i] - a[i] : v),
      c.map((v, i) => i < split ? -v - b[i] : v),
    ];
    const mixed = convertChannels(rate, inputs, [128]);
    const reference = convert(rate, a.map((x, i) => (x + b[i] + c[i]) / 3), [128]);
    assert.equal(mixed.length, reference.length);
    // 直前の区間が残る間引きフィルタの幅を除き、全標本が通常の平均に戻る。
    assert.deepEqual(mixed.subarray(rate === 16000 ? 3200 : 3216),
      reference.subarray(rate === 16000 ? 3200 : 3216));
  });

  test(`${rate} Hz a loud inverted sum keeps both independent voices at their original gains`, () => {
    const a = tones[0];
    const loud = tones[2].map((v) => 4 * v);
    const inverse = a.map((v, i) => -v - loud[i]);
    const expected = convert(rate, inverse.map((v) => -2 * v / 3), [128]);
    for (const channels of [[a, loud, inverse], [loud, inverse, a]]) {
      const mixed = convertChannels(rate, channels, [128]);
      assert.equal(mixed.length, 6400);
      assert.equal(mixed.findIndex((v, i) => i >= 3200 && Math.abs(v - expected[i]) > 1), -1);
    }
  });

  for (const extra of [null, 3000, "separate", ...frequencies]) {
    const fourth = extra === 3000;
    const separate = extra === "separate";
    const label = separate ? "with an independent microphone" :
      fourth ? "with a fourth tone" : extra ? `with ${extra} Hz four times louder` : "at equal gains";
    test(`${rate} Hz preserves each tone in a cycle of opposed microphones ${label}`, () => {
      const [a, b, c] = tones.map((ch, i) => frequencies[i] === extra ? ch.map((v) => 4 * v) : ch);
      const inputs = [
        a.map((v, i) => v + b[i] + (fourth ? d[i] : 0)),
        c.map((v, i) => v - a[i] + (fourth ? 3 * d[i] : 0)),
        b.map((v, i) => -v - c[i] - (fourth ? 4 * d[i] : 0)),
        separate ? d.map((v) => v / 8) : new Float32Array(a.length),
      ];
      for (const order of ["012", "021", "102", "120", "201", "210", "3012", "0312", "0132", "0123"]) {
        if (separate && order.length === 3) continue;
        const mixed = convertChannels(rate, Array.from(order, (k) => inputs[k]), [128]);
        assert.equal(mixed.length, 6400);
        for (const hz of fourth || separate ? [...frequencies, 3000] : frequencies) {
          let sine = 0;
          let cosine = 0;
          for (let i = 3200; i < mixed.length; i++) {
            const angle = 2 * Math.PI * hz * i / 16000;
            sine += mixed[i] * Math.sin(angle);
            cosine += mixed[i] * Math.cos(angle);
          }
          const amplitude = 2 * Math.hypot(sine, cosine) / 3200;
          const inputAmplitude = hz === 3000 ? (separate ? 32 : 256) : hz === extra ? 16384 : 4096;
          const singleMic = inputAmplitude / order.length;
          assert.ok(amplitude > singleMic / 4, `${order} ${hz} Hz amplitude ${amplitude}`);
        }
      }
    });
  }
}

for (const rate of [16000, 44100, 48000]) {
  const tone = (hz) => Float32Array.from({ length: rate / 5 }, (_, i) =>
    Math.round(4096 * Math.sin(2 * Math.PI * hz * i / rate)) / 32768);
  const a = tone(500);
  const b = tone(1000);
  const other = tone(1600);

  function expectMix(channels, reference, start = 0) {
    const expected = convert(rate, reference, [128]);
    const mixed = convertChannels(rate, channels, [128], { recycle: true });
    assert.equal(mixed.length, 3200);
    const mismatch = mixed.findIndex((sample, i) => i >= start && Math.abs(sample - expected[i]) > 1);
    assert.equal(mismatch, -1,
      `${channels.length}ch PCM[${mismatch}] = ${mixed[mismatch]}, expected ${expected[mismatch]}`);
  }

  test(`${rate} Hz retains opposite-polarity speech under common noise`, () => {
    const noise = a.map((_, i) => Math.imul(i ^ (i >>> 3), 2654435761) < 0 ? -1 / 64 : 1 / 64);
    const left = a.map((v, i) => v + noise[i]);
    const right = a.map((v, i) => -v + noise[i]);
    expectMix([left, right], a);
    expectMix([right, left], a.map((v) => -v));
    expectMix([left, right.map((v) => v / 2)], a.map((v, i) => (3 * v + noise[i]) / 4));
    expectMix([other, left, right], a.map((v, i) => (other[i] + 2 * v) / 3));
  });

  test(`${rate} Hz preserves sustained reverse polarity with a louder common signal`, () => {
    const left = a.map((v, i) => v + other[i] / 2);
    const right = a.map((v, i) => -v + other[i] / 2);
    expectMix([left, right], a, 1600);
  });

  test(`${rate} Hz extra channels cannot mask sustained reverse polarity`, () => {
    const left = a.map((v, i) => v + b[i] / 2);
    const right = a.map((v, i) => -v + b[i] / 2);
    expectMix([left, new Float32Array(a.length), right], a.map((v) => 2 * v / 3), 1600);
    expectMix([other, right, left], a.map((v, i) => (other[i] - 2 * v) / 3), 1600);
  });

  test(`${rate} Hz aligning a difference signal keeps the weaker voice too`, () => {
    const weak = a.map((v) => v / 4);
    const difference = weak.map((v, i) => v - b[i]);
    const both = difference.map((v) => 2 * v / 3);
    expectMix([weak, b, difference], both, 1600);
    expectMix([b, difference, weak], both.map((v) => -v), 1600);
  });

  test(`${rate} Hz correcting a pair cannot silence the mix with another inverted input`, () => {
    const negative = a.map((v) => -v);
    const inverted = a.map((v, i) => -2 * v - b[i]);
    const both = a.map((v, i) => v + b[i] / 2);
    expectMix([a, negative, b, inverted], both, 1600);
    expectMix([inverted, b, a, negative], both.map((v) => -v), 1600);
  });

  test(`${rate} Hz retains both distinct voices when a mic carries their inverted sum`, () => {
    const inverted = a.map((v, i) => -v - b[i]);
    const both = inverted.map((v) => -2 * v / 3);
    expectMix([a, b, inverted], both);
    expectMix([b, inverted, a], both);
    expectMix([inverted, a, b], both.map((v) => -v));
    expectMix([a, b, inverted.map((v) => v * 0.9)], inverted.map((v) => -1.9 * v / 3));
    expectMix([other, a, inverted, b], inverted.map((v, i) => (other[i] - 2 * v) / 4));
    expectMix([inverted, a, other, b], inverted.map((v, i) => (other[i] + 2 * v) / 4));
    expectMix([a, b, other], a.map((v, i) => (v + b[i] + other[i]) / 3));
  });

  test(`${rate} Hz a louder independent channel cannot mask cancellation of two voices`, () => {
    const loud = other.map((v) => 4 * v);
    const inverted = a.map((v, i) => -v - b[i]);
    expectMix([a, loud, inverted, b], inverted.map((v, i) => (loud[i] - 2 * v) / 4));
  });

  test(`${rate} Hz keeps both independent inverted pairs and all duplicates`, () => {
    const inverseA = a.map((v) => -v);
    const inverseB = b.map((v) => -v);
    const both = a.map((v, i) => (v + b[i]) / 2);
    expectMix([a, inverseA, b, inverseB], both);
    expectMix([a, b, inverseA, inverseB], both);
    expectMix([a, inverseA, inverseA], a);
  });

  test(`${rate} Hz the weaker voice survives even when the inverted sum has smaller peaks`, () => {
    const weak = tone(1500).map((v) => v / 4);
    const inverted = a.map((v, i) => -v - weak[i]);
    expectMix([a, weak, inverted], inverted.map((v) => -2 * v / 3), 1600);
  });

  if (rate === 16000) {
    test("opposite-polarity speech survives a shared signal above half the speech level", () => {
      for (const gain of [5 / 8, 3 / 4]) {
        const left = a.map((v, i) => v + gain * b[i]);
        const right = a.map((v, i) => -v + gain * b[i]);
        expectMix([left, new Float32Array(a.length), right], a.map((v) => 2 * v / 3), 1600);
        expectMix([other, left, right], a.map((v, i) => (other[i] + 2 * v) / 3), 1600);
      }
    });

    test("one opposed block in independent microphones leaves every sample unchanged", () => {
      const left = a.map((v, i) => i >= 1024 && i < 1152 ? v + 5 * b[i] / 8 : v);
      const right = b.map((v, i) => i >= 1024 && i < 1152 ? -a[i] + 5 * v / 8 : v);
      const mean = left.map((v, i) => (v + right[i] + other[i]) / 3);
      assert.deepEqual(convertChannels(rate, [left, other, right], [128]), convert(rate, mean, [128]));
    });

    for (const count of [5, 7]) {
      test(`an inverted sum cannot silence ${count} distinct voices`, () => {
        const voices = Array.from({ length: count }, (_, i) => tone(500 * (i + 1)));
        const sum = a.map((_, i) => voices.reduce((v, ch) => v + ch[i], 0));
        const inverted = sum.map((v) => -v);
        const combined = sum.map((v) => 2 * v / (count + 1));
        expectMix([...voices, inverted], combined, 1600);
        expectMix([inverted, ...voices], combined.map((v) => -v), 1600);
        expectMix(voices, sum.map((v) => v / count));
      });
    }
  }

  if (rate === 48000) {
    test("a difference microphone retains a voice 32 times quieter than its partner", () => {
      const weak = tone(375).map((v) => v / 8);
      const loud = tone(750).map((v) => 4 * v);
      const difference = weak.map((v, i) => v - loud[i]);
      expectMix([weak, loud, difference], difference.map((v) => 2 * v / 3), 1600);
      expectMix([loud, difference, weak], difference.map((v) => -2 * v / 3), 1600);
      expectMix([weak, loud, loud.map((v) => -v)], weak.map((v, i) => (v + 2 * loud[i]) / 3));
    });
  }
}

test("independent microphones after a source change do not inherit sustained opposition", () => {
  const rate = 44100;
  const cut = Math.floor(rate / 4 / 128) * 128;
  const tone = (hz) => Float32Array.from({ length: rate / 2 }, (_, i) =>
    Math.round(4096 * Math.sin(2 * Math.PI * hz * i / rate)) / 32768);
  const a = tone(437);
  const b = tone(610);
  const other = tone(1790);
  const left = a.map((v, i) => i < cut ? v + b[i] / 2 : v);
  const right = b.map((v, i) => i < cut ? -a[i] + v / 2 : v);
  const mean = a.map((v, i) => (v + (i < cut ? v : b[i]) + other[i]) / 3);
  const mixed = convertChannels(rate, [left, right, other], [128]);
  const expected = convert(rate, mean, [128]);
  assert.equal(mixed.length, 8000);
  assert.equal(mixed.findIndex((v, i) => i >= 1600 && Math.abs(v - expected[i]) > 1), -1);
});

for (const rate of [16000, 44100, 48000, 88200, 96000]) {
  test(`${rate} Hz ordinary stereo keeps both voices and silence`, () => {
    const left = Float32Array.from({ length: rate }, (_, i) =>
      i < rate / 2 ? 0.5 * Math.sin(2 * Math.PI * 437 * i / rate) : 0);
    const right = left.map((_, i) =>
      i < rate / 2 ? 0.4 * Math.sin(2 * Math.PI * 610 * i / rate) : 0);
    const mono = left.map((sample, i) => (sample + right[i]) / 2);
    assert.deepEqual(convertChannels(rate, [left, right], [128]), convert(rate, mono, [128]));
  });
}

function independentNoise(count, seed) {
  return Array.from({ length: count }, () => Float32Array.from({ length: 32000 }, () => {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return ((seed >>> 20) - 2048) / 4096;
  }));
}

test("brief negative correlation in independent stereo noise leaves the average unchanged", () => {
  const [left, right] = independentNoise(2, 271828);
  const expected = convert(16000, left.map((v, i) => (v + right[i]) / 2), [128]);
  const mixed = convertChannels(16000, [left, right], [128]);
  assert.equal(mixed.length, 32000);
  assert.equal(mixed.findIndex((v, i) => v !== expected[i]), -1);
});

test("brief negative correlation in independent multichannel noise leaves every sample unchanged", () => {
  const channels = independentNoise(8, 314159);
  const mean = channels[0].map((_, i) => channels.reduce((sum, ch) => sum + ch[i], 0) / channels.length);
  const expected = convert(16000, mean, [128]);
  const mixed = convertChannels(16000, channels, [128]);
  assert.equal(mixed.length, 32000);
  assert.equal(mixed.findIndex((v, i) => v !== expected[i]), -1);
});

test("process() performs zero Float32Array/ArrayBuffer allocations in steady state with recycling", () => {
  let float32Allocations = 0;
  let float64Allocations = 0;
  let arrayBufferAllocations = 0;
  let tracking = false;
  const transfers = [];

  class TrackedFloat32Array extends Float32Array {
    constructor(...args) {
      super(...args);
      if (tracking) float32Allocations++;
    }
  }
  class TrackedArrayBuffer extends ArrayBuffer {
    constructor(...args) {
      super(...args);
      if (tracking) arrayBufferAllocations++;
    }
  }
  class TrackedFloat64Array extends Float64Array {
    constructor(...args) {
      super(...args);
      if (tracking) float64Allocations++;
    }
  }

  const { processor, getPostedCount } = instantiate(48000, {
    recycle: true,
    copyChunks: false,
    trackTransfers: transfers,
    extraGlobals: {
      Float32Array: TrackedFloat32Array,
      Float64Array: TrackedFloat64Array,
      ArrayBuffer: TrackedArrayBuffer,
    },
  });

  const block = new Float32Array(128);
  for (let i = 0; i < 128; i++) block[i] = 0.3 * Math.sin(2 * Math.PI * 440 * i / 48000);
  const inputs = [[block]];
  const inverted = block.map((sample) => -sample);
  const other = block.map((_, i) => 0.3 * Math.sin(2 * Math.PI * 1000 * i / 48000));
  const layouts = [inputs, [[block, inverted]], [[block, new Float32Array(128), inverted]],
    [[block, other, inverted.map((v, i) => v - other[i])]]];

  // Warm up 10 chunks, then track 400 steady-state quanta (>10 chunks)
  for (let q = 0; q < 400; q++) processor.process(inputs);
  const chunksBefore = getPostedCount();
  tracking = true;
  for (let q = 0; q < 400; q++) {
    assert.equal(processor.process(layouts[q % layouts.length]), true);
  }
  tracking = false;

  assert.ok(getPostedCount() - chunksBefore >= 10, "expected >=10 chunks during tracked window");
  assert.equal(float32Allocations, 0, "process() must not allocate Float32Array");
  assert.equal(float64Allocations, 0, "process() must not allocate Float64Array");
  assert.equal(arrayBufferAllocations, 0, "process() must recycle ArrayBuffers without allocation");
  for (const entry of transfers) {
    assert.ok(Array.isArray(entry.transfer) && entry.transfer.length === 1);
    assert.equal(entry.transfer[0], entry.buffer);
  }

  processor.port.onmessage({ data: "stop" });
  assert.equal(processor.process(inputs), false);
});

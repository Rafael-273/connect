const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const rate = 48000;
const processors = new Map();
vm.runInNewContext(readFileSync(path.join(__dirname, '../external_media_audio_worklet.js'), 'utf8'), {
    AudioWorkletProcessor: class { port = {}; }, sampleRate: rate,
    registerProcessor: (id, processor) => processors.set(id, processor),
});

function processAudio(processor, source, parameters) {
    const result = new Float32Array(source.length);
    const params = Object.fromEntries(processor.constructor.parameterDescriptors.map(({name, defaultValue}) =>
        [name, [parameters[name] ?? defaultValue]]));
    for (let offset = 0; offset < source.length; offset += 128) {
        assert.equal(processor.process([[source.subarray(offset, offset + 128)]],
            [[result.subarray(offset, offset + 128)]], params), true);
    }
    return result;
}

function tonePower(samples, frequency) {
    let real = 0, imaginary = 0;
    for (let i = 5000; i < samples.length; i++) {
        const phase = 2 * Math.PI * frequency * i / rate;
        real += samples[i] * Math.cos(phase);
        imaginary += samples[i] * Math.sin(phase);
    }
    return real ** 2 + imaginary ** 2;
}

test('pitch worklet changes tonal frequency without changing sample count', () => {
    const source = Float32Array.from({length: rate}, (_, index) => .4 * Math.sin(2 * Math.PI * 440 * index / rate));
    for (const semitones of [-12, -4, -3, .5, 12]) {
        const pitch = new (processors.get('connect-clip-pitch'))();
        const result = processAudio(pitch, source, {semitones});
        const target = 440 * 2 ** (semitones / 12);
        assert.equal(result.length, source.length);
        const frequencies = Array.from({length: 25}, (_, index) => Math.round(target) - 12 + index);
        const peak = frequencies.reduce((best, frequency) => tonePower(result, frequency) > tonePower(result, best) ? frequency : best);
        assert.ok(Math.abs(peak - target) < 3, `pitch ${semitones}: measured ${peak}, expected ${target}`);
    }
});

test('reverb and limiting apply a controlled reflection and cap peaks without auto gain', () => {
    const post = new (processors.get('connect-clip-dynamics'))({processorOptions:{taps:[[.17,.3],[1,.06]]}});
    const source = new Float32Array(rate);
    source[0] = .5;
    source[20000] = 2;
    const result = processAudio(post, source, {mix:.25, intensity:.8, size:100, ceiling:.8});
    assert.ok(Math.abs(result[0] - .375) < 1e-6);
    assert.ok(Math.abs(result[816] - .03) < 1e-6);
    assert.ok(Math.abs(result[4800] - .006) < 1e-6);
    assert.ok(Math.max(...result.map(Math.abs)) <= .800001);
});

test('compressor controls peaks without automatic gain below threshold', () => {
    const dynamics = new (processors.get('connect-clip-dynamics'))({processorOptions:{taps:[]}});
    const source = Float32Array.from({length:rate}, (_, i) => i < rate / 2 ? .1 : .8);
    const output = processAudio(dynamics, source, {threshold:.2, ratio:4, attack:15, release:180});
    assert.ok(Math.abs(output[1000] - .1) < 1e-6);
    const expected = .2 * Math.pow(.8 / .2, .25);
    assert.ok(Math.abs(output[rate - 1] - expected) < 1e-5);
});

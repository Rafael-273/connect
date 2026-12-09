/* The media element supplies duration-preserving tempo. This processor shifts
 * pitch on its already time-stretched PCM, using two crossfaded delay heads. */
class ClipPitch extends AudioWorkletProcessor {
    static get parameterDescriptors() {
        return [{name: 'semitones', defaultValue: 0, minValue: -12, maxValue: 12, automationRate: 'k-rate'}];
    }

    constructor() {
        super();
        this.hop = Math.round(sampleRate * .021);
        this.search = Math.round(sampleRate * .008);
        this.comparison = Math.round(sampleRate * .006);
        this.length = this.hop * 4 + this.search * 2 + 4;
        this.buffers = Array.from({length: 2}, () => new Float32Array(this.length));
        this.cursor = 0;
        this.samplesSeen = 0;
        this.phase = 0;
        this.previous = 0;
        this.current = 0;
        this.hasGrain = false;
        this.port.onmessage = ({data}) => {
            this.disposed = data === 'dispose';
            this.buffers.forEach(buffer => buffer.fill(0));
            this.phase = this.samplesSeen = 0;
            this.hasGrain = false;
        };
    }

    read(buffer, position) {
        const left = Math.floor(position);
        const wrapped = (left + this.length) % this.length;
        const value = buffer[wrapped];
        return value + (buffer[(wrapped + 1) % this.length] - value) * (position - left);
    }

    findGrain(previous, nominal, ratio) {
        const buffer = this.buffers[0];
        // Match the leading edge of the incoming grain to the outgoing one.
        // Search a bounded neighborhood to keep speech transients in time.
        let referenceEnergy = 0;
        for (let index = 0; index < this.comparison; index += 8) {
            const reference = this.read(buffer, previous + index * ratio);
            referenceEnergy += reference * reference;
        }
        if (referenceEnergy < 1e-6) return nominal;
        let best = nominal, bestScore = -Infinity;
        for (let offset = -this.search; offset <= this.search; offset += 8) {
            let energy = 1e-8, correlation = 0;
            for (let index = 0; index < this.comparison; index += 8) {
                const reference = this.read(buffer, previous + index * ratio);
                const candidate = this.read(buffer, nominal + offset + index * ratio);
                energy += candidate * candidate;
                correlation += reference * candidate;
            }
            const score = correlation / Math.sqrt(energy * referenceEnergy) - .07 * Math.abs(offset) / this.search;
            if (score > bestScore) {
                bestScore = score;
                best = nominal + offset;
            }
        }
        return best;
    }

    process([input], [output], parameters) {
        if (this.disposed) return false;
        if (!input.length) return true;
        const ratio = 2 ** (parameters.semitones[0] / 12);
        const delay = Math.round(sampleRate * .018 + Math.max(0, ratio - 1) * this.hop * 2);
        for (let index = 0; index < output[0].length; index++) {
            const ready = this.samplesSeen >= delay + this.search;
            if (ready && (!this.phase || !this.hasGrain)) {
                const nominal = this.cursor - delay;
                this.previous = this.hasGrain ? this.current : nominal;
                this.current = this.hasGrain ? this.findGrain(this.previous, nominal, ratio) : nominal;
                this.hasGrain = true;
            }
            const weight = .5 - .5 * Math.cos(Math.PI * this.phase / this.hop);
            for (let channel = 0; channel < output.length; channel++) {
                const value = input[channel]?.[index] ?? input[0]?.[index] ?? 0;
                const buffer = this.buffers[channel];
                buffer[this.cursor] = value;
                output[channel][index] = this.hasGrain
                    ? (1 - weight) * this.read(buffer, this.previous) + weight * this.read(buffer, this.current) : 0;
            }
            if (this.hasGrain) {
                this.previous = (this.previous + ratio + this.length) % this.length;
                this.current = (this.current + ratio + this.length) % this.length;
                this.phase = (this.phase + 1) % this.hop;
            }
            this.cursor = (this.cursor + 1) % this.length;
            this.samplesSeen++;
        }
        return true;
    }
}

class ClipDynamics extends AudioWorkletProcessor {
    static get parameterDescriptors() {
        return [
            {name: 'threshold', defaultValue: 1, automationRate: 'k-rate'},
            {name: 'ratio', defaultValue: 1, automationRate: 'k-rate'},
            {name: 'attack', defaultValue: 15, automationRate: 'k-rate'},
            {name: 'release', defaultValue: 180, automationRate: 'k-rate'},
            {name: 'makeup', defaultValue: 1, automationRate: 'k-rate'},
            {name: 'mix', defaultValue: 0, automationRate: 'k-rate'},
            {name: 'intensity', defaultValue: 0, automationRate: 'k-rate'},
            {name: 'size', defaultValue: 220, automationRate: 'k-rate'},
            {name: 'ceiling', defaultValue: 0, automationRate: 'k-rate'},
        ];
    }

    constructor({processorOptions}) {
        super();
        this.taps = processorOptions.taps;
        this.delays = new Int32Array(this.taps.length);
        this.length = Math.ceil(sampleRate * .65) + 1;
        this.buffers = Array.from({length: 2}, () => new Float32Array(this.length));
        this.samples = new Float32Array(2);
        this.cursor = 0;
        this.envelope = 0;
        this.gain = 1;
        this.limiterRelease = 1 - Math.exp(-1 / (.06 * sampleRate));
        this.port.onmessage = ({data}) => {
            this.disposed = data === 'dispose';
            this.buffers.forEach(buffer => buffer.fill(0));
            this.envelope = 0;
            this.gain = 1;
        };
    }

    process([input], [output], parameters) {
        if (this.disposed) return false;
        if (!input.length) return true;
        const mix = parameters.mix[0], wet = mix * parameters.intensity[0];
        const ceiling = parameters.ceiling[0];
        const ratio = parameters.ratio[0], threshold = parameters.threshold[0], makeup = parameters.makeup[0];
        // Match the peak detector and hard knee used by the FFmpeg export.
        const attack = Math.min(1, 4000 / (sampleRate * parameters.attack[0]));
        const release = Math.min(1, 4000 / (sampleRate * parameters.release[0]));
        for (let tap = 0; wet && tap < this.taps.length; tap++) {
            this.delays[tap] = Math.round(sampleRate * Math.round(parameters.size[0] * this.taps[tap][0]) / 1000);
        }
        for (let index = 0; index < output[0].length; index++) {
            let gain = makeup;
            if (ratio > 1) {
                const inputPeak = Math.max(Math.abs(input[0]?.[index] ?? 0), Math.abs(input[1]?.[index] ?? 0));
                this.envelope += (inputPeak - this.envelope) * (inputPeak > this.envelope ? attack : release);
                if (this.envelope > threshold) gain *= (threshold / this.envelope) ** (1 - 1 / ratio);
            }
            let peak = 0;
            for (let channel = 0; channel < output.length; channel++) {
                const value = (input[channel]?.[index] ?? input[0]?.[index] ?? 0) * gain;
                const buffer = this.buffers[channel];
                buffer[this.cursor] = value;
                let reflections = 0;
                if (wet) {
                    for (let tap = 0; tap < this.taps.length; tap++) {
                        reflections += this.taps[tap][1] * buffer[(this.cursor + this.length - this.delays[tap]) % this.length];
                    }
                }
                const sample = value * (1 - mix) + wet * reflections;
                this.samples[channel] = sample;
                peak = Math.max(peak, Math.abs(sample));
            }
            const target = ceiling > 0 && peak > ceiling ? ceiling / peak : 1;
            this.gain = Math.min(target, this.gain + (1 - this.gain) * this.limiterRelease);
            for (let channel = 0; channel < output.length; channel++) {
                output[channel][index] = this.samples[channel] * (ceiling ? this.gain : 1);
            }
            this.cursor = (this.cursor + 1) % this.length;
        }
        return true;
    }
}

registerProcessor('connect-clip-pitch', ClipPitch);
registerProcessor('connect-clip-dynamics', ClipDynamics);

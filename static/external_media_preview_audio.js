/* Shared audio clock for the interactive media editor.
 *
 * Keep it framework-free: the preview page owns its timeline data while this
 * module owns only the HTMLAudioElement state.  That boundary makes pauses,
 * seeks and music replacements deterministic and independently testable.
 */
window.ConnectPreviewAudio = class ConnectPreviewAudio {
    constructor(audio, {useAudioGraph = false, loop = true} = {}) {
        this.audio = audio;
        this.useAudioGraph = useAudioGraph;
        this.loop = loop;
        this.audioContext = null;
        this.audioNodes = new WeakMap();
        this.channels = [audio];
        this.tracks = [];
        this.signature = '';
        this.position = {index: 0, local: 0, overlap: 0};
        this.isPlaying = false;
        this.bedCache = null;
        this.automationCache = new WeakMap();
        this.globalMs = 0;
        this.playbackRate = 1;
        this.sequenceDurationMs = 0;
        this.captions = [];
        this.sourceDurations = new Map();
        this.activeChannels = new Set();
        this.preparedEntries = new WeakMap();
        this.auditionOriginal = null;
        this.config = null;
        this.needsEffects = false;
        this.workletReady = false;
    }

    invalidateTiming() { this.bedCache=null; this.automationCache=new WeakMap(); }

    unlock() {
        if (!this.useAudioGraph && !this.needsEffects && !this.audioContext) return;
        const AudioContext = window.AudioContext || window.webkitAudioContext;
        if (!AudioContext) return;
        try {
            if (!this.audioContext) {
                this.audioContext = new AudioContext();
                if (this.config) this.sync(this.config, this.globalMs);
                else this.channels.forEach(channel => this.connectChannel(channel));
            }
            if (this.audioContext.state !== 'running') this.audioContext.resume().catch(() => {});
            if (this.needsEffects && !this.workletLoading) {
                this.workletLoading = window.ConnectAudioEffects.load(this.audioContext).then(ready => {
                    this.workletReady = ready;
                    if (this.config) this.sync(this.config, this.globalMs);
                    return ready;
                });
            }
        } catch (_) { /* Keep native playback if Web Audio is unavailable. */ }
    }

    connectChannel(channel) {
        if (!this.audioContext) return null;
        const existing = this.audioNodes.get(channel);
        if (existing) {
            if (existing.detached) {
                existing.source.connect(existing.gain);
                existing.gain.connect(this.audioContext.destination);
                existing.detached = false;
            }
            return existing;
        }
        const source = this.audioContext.createMediaElementSource(channel);
        const gain = this.audioContext.createGain();
        channel.addEventListener?.('seeking', () => window.ConnectAudioEffects?.reset(this.audioNodes.get(channel)));
        gain.gain.value = Number.isFinite(channel.volume) ? channel.volume : 1;
        source.connect(gain);
        gain.connect(this.audioContext.destination);
        const nodes = {source, gain};
        this.audioNodes.set(channel, nodes);
        channel.volume = 1;
        return nodes;
    }

    releaseChannel(channel, discard = false) {
        const nodes = this.audioNodes.get(channel);
        if (nodes) {
            window.ConnectAudioEffects?.release(nodes);
            if (!nodes.detached) {
                nodes.source.disconnect();
                nodes.gain.disconnect();
                nodes.detached = true;
            }
            if (discard) this.audioNodes.delete(channel);
        }
    }

    configure(config) {
        this.config = config;
        this.invalidateTiming();
        if (!config) {
            this.pause();
            this.channels.forEach(channel => {
                this.releaseChannel(channel, channel !== this.audio);
                if (channel.dataset?.loadedSource) {
                    channel.removeAttribute('src');
                    channel.load();
                    delete channel.dataset.loadedSource;
                }
            });
            this.tracks = [];
            this.needsEffects = false;
            this.signature = '';
            this.position = {index: -1, local: 0, overlap: 0, active: []};
            this.audio.removeAttribute('src');
            this.audio.dataset.source = '';
            return;
        }
        const tracks = (config.tracks?.length ? config.tracks : [config])
            .filter(track => track?.url);
        const signature = JSON.stringify(tracks.map(track => [
            track.clip_id || track.id || track.url, track.url,
        ]));
        this.tracks = tracks;
        this.needsEffects = tracks.some(track => window.ConnectAudioEffects?.needsGraph(track.audio_effects));
        if (this.audioContext && this.needsEffects && !this.workletLoading) this.unlock();
        if (this.signature !== signature) {
            this.pause();
            this.channels.forEach(channel => {
                this.releaseChannel(channel, channel !== this.audio);
                if (!channel.dataset.loadedSource) return;
                const duration = Number(channel.duration);
                if (duration > 0 && Number.isFinite(duration)) this.sourceDurations.set(channel.dataset.loadedSource, duration);
                channel.removeAttribute('src');
                channel.load();
                delete channel.dataset.loadedSource;
            });
            this.signature = signature;
            this.position = {index: -1, local: 0, overlap: 0, active: []};
            this.tracks = tracks;
            this.channels = tracks.map((track, index) => index === 0 ? this.audio : new Audio());
            this.channels.forEach((channel, index) => {
                channel.loop = this.loop;
                if ('preservesPitch' in channel) channel.preservesPitch = true;
                else if ('webkitPreservesPitch' in channel) channel.webkitPreservesPitch = true;
                channel.playbackRate = this.playbackRate;
                channel.preload = 'none';
                channel.dataset.source = tracks[index].url;
            });
        }
        this.prepareNear(this.globalMs);
        this.applyVolumes(config, this.globalMs, this.volumeFactorAt(config, this.globalMs));
    }

    setSourceDuration(source, durationMs) {
        if(Number.isFinite(durationMs)&&durationMs>0)this.sourceDurations.set(source,durationMs/1000);
    }

    isScheduled() {
        return this.tracks.every(track => track.start_ms != null && track.end_ms != null
            && Number.isFinite(Number(track.start_ms)) && Number.isFinite(Number(track.end_ms))
            && Number(track.end_ms) > Number(track.start_ms));
    }

    prepareNear(globalMs) {
        const now=Number(globalMs)||0,needed=new Set();
        const ranges = this.isScheduled() ? this.scheduledRanges(now) : null;
        if(ranges){
            ranges.forEach((range,index)=>{if(range.start<=now+10000&&range.end>now-10000)needed.add(index)});
            const next=ranges.findIndex(range=>range.start>now+10000);
            if(next>=0&&ranges[next].start<=now+20000)needed.add(next);
        }else this.tracks.forEach((_,index)=>needed.add(index));
        this.channels.forEach((channel,index)=>{
            const source=this.tracks[index]?.url;
            if(!source)return;
            if(needed.has(index)){
                const current=this.position.index>=0?this.position.index:0;
                channel.preload=ranges||index===current||index===current+1?'auto':'metadata';
                const graph = this.useAudioGraph || this.audioNodes.has(channel)
                    || window.ConnectAudioEffects?.needsGraph(this.tracks[index].audio_effects) ? '1' : '';
                const needsLoad = channel.dataset.loadedSource !== source || (channel.dataset.audioGraph || '') !== graph;
                if (needsLoad) {
                    this.preparedEntries.delete(channel);
                    channel.dataset.loadedSource = source;
                    channel.dataset.audioGraph = graph;
                    if (graph) {
                        const url = new URL(source, window.location.href);
                        url.searchParams.set('audio_graph', '1');
                        channel.src = url.href;
                    } else channel.src = source;
                    channel.load();
                }
                const range = ranges?.[index];
                const upcoming = range && now < range.start && range.start <= now+4000;
                const loadingActive = range && needsLoad && range.start <= now && now < range.end;
                if ((upcoming && channel.paused) || loadingActive) {
                    const duration = this.duration(index);
                    const offset = Math.max(0, (range.source + Math.max(0, now - range.start) * range.rate) / 1000);
                    const target = this.loop && duration > 0 ? offset % duration : offset;
                    const previous = this.preparedEntries.get(channel);
                    if ((this.loop || !duration || target < duration) && previous !== target
                        && (previous === undefined || !channel.seeking)) {
                        this.preparedEntries.set(channel, target);
                        // Before metadata this sets the initial playback position.
                        // A paused decoder can then buffer at the incoming cut.
                        if (Math.abs(channel.currentTime - target) > .025) channel.currentTime = target;
                    }
                }
            }else if(channel.dataset.loadedSource){
                const duration=Number(channel.duration);
                if(duration>0&&Number.isFinite(duration))this.sourceDurations.set(source,duration);
                channel.pause();channel.removeAttribute('src');channel.load();delete channel.dataset.loadedSource;channel.preload='none';
                this.releaseChannel(channel);
                this.preparedEntries.delete(channel);
            }
        });
        return ranges;
    }

    sync(config, globalMs, {force = false} = {}) {
        if (!config || !this.channels.length) return;
        const ranges = this.prepareNear(globalMs);
        const position = this.positionAt(globalMs, ranges);
        if (!position) return;
        this.position = position;
        this.globalMs = Math.max(0, Number(globalMs) || 0);
        const targets = position.active ?? (position.index < 0 ? [] : [
            {index: position.index, local: position.local},
            ...(position.overlap > 0 ? [{index: position.index + 1, local: position.nextLocal ?? Math.max(0, position.local - this.duration(position.index) + position.overlap)}] : []),
        ]);
        const nextChannels = new Set(targets.map(({index}) => this.channels[index]));
        for (const channel of this.activeChannels) {
            if (!nextChannels.has(channel) && !channel.paused) channel.pause();
        }
        this.activeChannels = nextChannels;
        // Apply the final gain before starting a newly active channel.
        this.applyVolumes(config, this.globalMs, this.volumeFactorAt(config, this.globalMs));
        for (const {index, local} of targets) {
            const channel = this.channels[index];
            this.preparedEntries.delete(channel);
            this.applyPlaybackRate(channel, index);
            if (channel.readyState === 0) continue;
            // A running channel short on data needs to finish buffering. A
            // new seek every time the video moves can prolong that underrun.
            const canCorrect = force || (!channel.seeking && (channel.readyState >= 3 || channel.paused && channel.readyState >= 2));
            if (canCorrect && Math.abs(channel.currentTime - local) > (force ? .025 : .12)) channel.currentTime = local;
            if (this.isPlaying && channel.paused && (!position.active || channel.readyState >= 2 && !channel.seeking)) channel.play().catch(() => {});
        }
    }

    updateVolume(config, sequenceDurationMs, globalMs, captions) {
        if (!config) return;
        this.sequenceDurationMs = Math.max(1, Number(sequenceDurationMs) || 1);
        this.captions = captions || [];
        this.sync(config, globalMs);
    }

    volumeFactorAt(config, globalMs) {
        const nowMs = Math.max(0, Number(globalMs) || 0);
        let factor = 1;
        const fadeInMs = Math.max(0, Number(config.fade_in_seconds) || 0) * 1000;
        const fadeOutMs = Math.max(0, Number(config.fade_out_seconds) || 0) * 1000;
        if (fadeInMs) factor = Math.min(factor, nowMs / fadeInMs);
        if (fadeOutMs && this.sequenceDurationMs) factor = Math.min(factor, Math.max(0, (this.sequenceDurationMs - nowMs) / fadeOutMs));
        factor *= this.duckingAt(config, nowMs);
        factor *= this.manualAutomationFactor(config.audio_mix?.music_keyframes, nowMs);
        return factor;
    }

    duckingAt(config, time) {
        const points = config.editorDucking;
        if (Array.isArray(points)) {
            if (!points.length) return 1;
            let low = 0, high = points.length - 1;
            while (low < high) {
                const middle = (low + high) >>> 1;
                if (points[middle][0] < time) low = middle + 1;
                else high = middle;
            }
            const [end, gain] = points[low];
            if (!low || time >= end) return gain;
            const [start, previous] = points[low - 1];
            return previous + (gain - previous) * (time - start) / (end - start);
        }
        return config.ducking_enabled ? this.duckingFactor(config, time, this.captions) : 1;
    }

    effectsAt(index) {
        const track = this.tracks[index];
        return this.auditionOriginal !== null && String(track?.clip_id || track?.id) === this.auditionOriginal
            ? null : track?.audio_effects;
    }

    clipRate(index) {
        return window.ConnectAudioEffects?.speed(this.effectsAt(index)) || 1;
    }

    applyPlaybackRate(channel, index) {
        const rate = this.playbackRate * this.clipRate(index);
        if (channel.playbackRate !== rate) channel.playbackRate = rate;
    }

    setPlaybackRate(rate) {
        this.playbackRate = Number.isFinite(rate) && rate > 0 ? rate : 1;
        this.channels.forEach((channel, index) => this.applyPlaybackRate(channel, index));
    }

    pause() {
        this.isPlaying = false;
        this.channels.forEach(channel => {
            channel.pause();
            const nodes = this.audioNodes.get(channel);
            if (nodes) nodes.gain.gain.value = 0;
        });
    }

    play() {
        this.isPlaying = true;
        if (this.config) this.applyVolumes(this.config, this.globalMs, this.volumeFactorAt(this.config, this.globalMs));
        if (this.position.index < 0) return Promise.resolve();
        if (this.position.active) return Promise.all(this.position.active.filter(item => {
            const channel = this.channels[item.index];
            return channel.readyState >= 2 && !channel.seeking;
        })
            .map(item => this.channels[item.index].play())).then(() => undefined);
        const current = this.channels[this.position.index] || this.audio;
        const next = this.channels[this.position.index + 1];
        const promises = [current.play()];
        if (next && this.position.overlap > 0) promises.push(next.play());
        return Promise.all(promises).then(() => undefined);
    }

    duration(index) {
        const duration = this.channels[index]?.duration;
        return Number.isFinite(duration) && duration > 0 ? duration : (this.sourceDurations.get(this.tracks[index]?.url)||0);
    }

    scheduledRanges(nowMs) {
        const ranges = this.tracks.map((track, index) => {
            const rate = this.clipRate(index);
            const start = Number(track.start_ms);
            const editedRate = window.ConnectAudioEffects?.speed(track.audio_effects) || 1;
            const end = rate === editedRate ? Number(track.end_ms)
                : start + Math.round((Number(track.audio_edit_end_ms ?? track.end_ms) - start) * editedRate);
            return {
                start, end,
                source: Number(track.source_in_ms) || 0, gain: Math.max(0, Math.min(1, Number(track.volume ?? 1))),
                rate,
            };
        });
        this.tracks.slice(1).forEach((track, offset) => {
            const index=offset+1,left=this.tracks[offset];
            if (track.layer !== left.layer) return;
            let fadeWindow = track.audio_transition ? window.ConnectMusicTransitions?.windowFor(
                {...left, end_ms: ranges[offset].end, rate: ranges[offset].rate},
                {...track, end_ms: ranges[index].end, rate: ranges[index].rate},
                this.duration(offset) * 1000, this.duration(index) * 1000,
            ) : null;
            if (!track.audio_transition && String(track.transition||'NONE').toUpperCase()==='CONSTANT_POWER') {
                const start=Math.max(Number(left.start_ms),Number(track.start_ms));
                const duration=Math.min(Math.max(0,Number(left.end_ms)-start),Number(track.end_ms)-start,Math.max(0,Number(track.transition_duration_ms??2000)));
                if(duration>0)fadeWindow={start_ms:start,end_ms:start+duration,duration_ms:duration};
            }
            if(!fadeWindow)return;
            if(track.audio_transition){
                ranges[offset].end=fadeWindow.end_ms;
                ranges[index].source-=Math.round((Number(track.start_ms)-fadeWindow.start_ms)*ranges[index].rate);
                ranges[index].start=fadeWindow.start_ms;
            }
            const progress=Math.max(0,Math.min(1,(nowMs-fadeWindow.start_ms)/fadeWindow.duration_ms));
            ranges[offset].gain*=Math.cos(progress*Math.PI/2);
            ranges[index].gain*=Math.sin(progress*Math.PI/2);
        });
        return ranges;
    }

    positionAt(globalMs, ranges = this.isScheduled() ? this.scheduledRanges(Math.max(0, Number(globalMs) || 0)) : null) {
        if (!this.tracks.length) return null;
        const nowMs = Math.max(0, Number(globalMs) || 0);
        if (ranges) {
            const active = ranges.flatMap((range, index) => {
                if (nowMs < range.start || nowMs >= range.end) return [];
                const duration = this.duration(index);
                if (!duration) return [];
                const track = this.tracks[index];
                const elapsed = nowMs - range.start;
                const local = (range.source + elapsed * range.rate) / 1000;
                if (!this.loop && local >= duration) return [];
                const length = range.end - range.start;
                const fadeIn = track.fade_in_ms ? Math.min(1, elapsed / Math.min(length, track.fade_in_ms)) : 1;
                const fadeOut = track.fade_out_ms ? Math.min(1, (range.end - nowMs) / Math.min(length, track.fade_out_ms)) : 1;
                return [{
                    index, local: this.loop ? local % duration : local,
                    gain: track.muted ? 0 : range.gain * fadeIn * fadeOut,
                }];
            });
            return {index:active[0]?.index??-1,local:active[0]?.local??0,overlap:0,active};
        }
        if(this.channels.some((_,index)=>!this.duration(index)))return null;
        const spans = this.channels.map((_, index) => this.duration(index));
        const overlaps = spans.map((_, index) => index && String(this.tracks[index].transition||'CONSTANT_POWER').toUpperCase()==='CONSTANT_POWER' ? Math.max(0,Math.min(
            spans[index - 1] - .05, spans[index] - .05,
            Math.max(0, Number(this.tracks[index].transition_duration_ms ?? 2000) / 1000),
        )) : 0);
        const playlistDuration = spans.reduce((total, value) => total + value, 0) - overlaps.reduce((total, value) => total + value, 0);
        const target = nowMs / 1000 % Math.max(.01, playlistDuration);
        let start=0;
        for(let index=0;index<spans.length;index++){
            const end=start+spans[index],overlap=overlaps[index+1]||0;
            if(target<end){
                const inOverlap=overlap>0&&target>=end-overlap;
                return {index,local:target-start,overlap:inOverlap?overlap:0,nextLocal:inOverlap?target-(end-overlap):0,overlapProgress:inOverlap?(target-(end-overlap))/overlap:0};
            }
            start=end-overlap;
        }
        return {index:0,local:0,overlap:0};
    }

    applyVolumes(config, globalMs, factor = 1) {
        const base = this.baseVolume(config) * factor;
        const volumes = this.channels.map(() => 0);
        if (this.position.active) {
            this.position.active.forEach(item => { volumes[item.index] = base * item.gain; });
        } else if (this.channels[this.position.index]) {
            if (this.position.overlap > 0) {
                const progress = this.position.overlapProgress ?? Math.max(0, Math.min(1, (this.position.local - (this.duration(this.position.index) - this.position.overlap)) / this.position.overlap));
                volumes[this.position.index] = base * Math.cos(progress * Math.PI / 2);
                volumes[this.position.index + 1] = base * Math.sin(progress * Math.PI / 2);
            } else volumes[this.position.index] = base;
        }
        this.channels.forEach((channel, index) => {
            const gain = volumes[index];
            const volume = Number.isFinite(gain) ? Math.max(0, Math.min(1, gain)) : 0;
            // Repeated HTMLMediaElement.volume writes reach the browser audio
            // mixer. Write only the final value, and only when it changes.
            const active = volumes[index] !== 0 || this.activeChannels.has(channel);
            const nodes = active && this.audioContext && (!this.config || channel.dataset?.audioGraph === '1' && channel.dataset.loadedSource)
                ? this.connectChannel(channel) : this.audioNodes.get(channel);
            if (nodes) {
                if (active && channel.dataset?.loadedSource) {
                    window.ConnectAudioEffects?.update(nodes, this.audioContext, this.effectsAt(index), this.workletReady);
                }
                const target = this.config && !this.isPlaying ? 0 : volume;
                if (nodes.gain.gain.value !== target) nodes.gain.gain.value = target;
            } else if (channel.volume !== volume) channel.volume = volume;
        });
    }

    baseVolume(config) {
        return Math.max(0, Math.min(1, Number(config?.busVolume ?? config?.volume ?? .15)));
    }

    duckingFactor(config, nowMs, captions) {
        const attack = Math.max(1, Number(config.attack_ms) || 140);
        const hold = Math.max(0, Number(config.hold_ms) || 300);
        const release = Math.max(1, Number(config.release_ms) || 850);
        const gap = Math.max(0, Number(config.speech_gap_hold_ms) || 1800);
        const duck = Math.pow(10, -Math.max(0, Number(config.duck_db) || 14) / 20);
        let beds = this.bedCache?.captions === captions && this.bedCache.gap === gap ? this.bedCache.beds : null;
        if (!beds) {
            beds = [];
            [...(captions || [])]
                .sort((left, right) => Number(left.start_ms) - Number(right.start_ms))
                .forEach(cue => {
                    const start = Number(cue.start_ms), end = Number(cue.end_ms);
                    if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return;
                    const previous = beds.at(-1);
                    if (previous && start - previous.end <= gap) previous.end = Math.max(previous.end, end);
                    else beds.push({start, end});
                });
            this.bedCache = {captions, gap, beds};
        }
        let low = 0, high = beds.length;
        while (low < high) {
            const middle = (low + high) >>> 1;
            if (beds[middle].end + hold + release < nowMs) low = middle + 1;
            else high = middle;
        }
        const bed = beds[low];
        if (bed && nowMs >= bed.start) {
            if (nowMs < bed.start + attack) return 1 - (1 - duck) * ((nowMs - bed.start) / attack);
            if (nowMs <= bed.end + hold) return duck;
            return duck + (1 - duck) * ((nowMs - bed.end - hold) / release);
        }
        return Math.max(0, Number(config.between_speech_gain ?? 1));
    }

    manualAutomationFactor(keyframes, nowMs) {
        if (!Array.isArray(keyframes) || !keyframes.length) return 1;
        let points = this.automationCache.get(keyframes);
        if (!points) {
            points = [...keyframes]
                .map(point => ({time: Number(point.time_ms), gain: Math.pow(10, Number(point.gain_db || 0) / 20)}))
                .filter(point => Number.isFinite(point.time) && Number.isFinite(point.gain))
                .sort((left, right) => left.time - right.time);
            this.automationCache.set(keyframes, points);
        }
        if (!points.length) return 1;
        if (nowMs <= points[0].time) return points[0].gain;
        let low = 1, high = points.length;
        while (low < high) {
            const middle = (low + high) >>> 1;
            if (points[middle].time < nowMs) low = middle + 1;
            else high = middle;
        }
        if (low < points.length) {
            const right = points[low], left = points[low - 1];
            const progress = (nowMs - left.time) / Math.max(1, right.time - left.time);
            return left.gain + (right.gain - left.gain) * progress;
        }
        return points.at(-1).gain;
    }
};

/* The soundtrack follows decoded video frames, not the user's play intent.
 * A watchdog also covers decoder freezes that emit no waiting event. */
window.ConnectPreviewSoundtrackClock = class ConnectPreviewSoundtrackClock {
    constructor(controller, {sync, setTimer = (callback, delay) => setTimeout(callback, delay), clearTimer = timer => clearTimeout(timer), timeoutMs = 400} = {}) {
        this.controller = controller;
        this.sync = sync;
        this.setTimer = setTimer;
        this.clearTimer = clearTimer;
        this.timeoutMs = timeoutMs;
        this.bound = new WeakSet();
        this.video = null;
        this.loading = false;
        this.playing = false;
        this.advancing = false;
        this.lastTime = null;
        this.timer = null;
    }

    stop({retainTime = false} = {}) {
        this.advancing = false;
        if (!retainTime) this.lastTime = null;
        this.clearTimer(this.timer);
        this.timer = null;
        this.controller.pause();
    }

    setVideo(video, {continuous = false} = {}) {
        this.handoff = continuous && !this.loading && this.controller.isPlaying;
        if (!this.handoff) this.stop();
        else { this.lastTime = null; this.advancing = false; }
        this.controller.setPlaybackRate?.(video.playbackRate);
        this.video = video;
        this.playing = false;
        if (this.bound.has(video)) return;
        this.bound.add(video);
        const block = () => {
            if (video !== this.video) return;
            this.handoff = false;
            this.playing = false;
            this.stop();
        };
        for (const name of ['pause', 'waiting', 'seeking', 'loadstart', 'emptied', 'error', 'ended']) video.addEventListener(name, block);
        video.addEventListener('play', () => { if (video === this.video && !this.handoff) block(); });
        video.addEventListener('ratechange', () => { if (video === this.video) this.controller.setPlaybackRate?.(video.playbackRate); });
        for (const name of ['playing', 'seeked']) video.addEventListener(name, () => {
            if (video === this.video && !video.paused && !video.seeking && !video.error) this.playing = true;
            if (video === this.video) this.handoff = false;
        });
        // A stalled download can still present frames. Stop on an actual
        // waiting event or when the frame watchdog detects no progress.
    }

    setLoading(value) {
        this.loading = value;
        if (value) this.stop();
    }

    canPlay() {
        return this.playing && this.advancing && !this.loading && this.video
            && !this.video.paused && !this.video.seeking && !this.video.error && this.video.readyState >= 2;
    }

    frame(video, time) {
        if (video !== this.video || !this.playing || this.loading || video.paused || video.seeking || video.error || video.readyState < 2) return;
        if (!Number.isFinite(time) || time === this.lastTime) return;
        this.lastTime = time;
        this.advancing = true;
        this.clearTimer(this.timer);
        this.timer = this.setTimer(() => this.stop({retainTime:true}), this.timeoutMs);
        if (!this.controller.isPlaying) {
            this.sync();
            this.controller.play().then(() => {
                if (!this.canPlay()) this.controller.pause();
            }).catch(() => {});
        }
    }
};

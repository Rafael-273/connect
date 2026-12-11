/* Source switching for the interactive timeline player.
 *
 * Browser media events from an old source can arrive after a newer seek. A
 * monotonically increasing request token makes those events harmless and keeps
 * a fast scrub from showing a stale frame or resuming the wrong take.
 */
window.ConnectPreviewSource = class ConnectPreviewSource {
    constructor(video, {holdFrame = () => {}, releaseFrame = () => {}, onLoading = () => {}, onVideoChange = () => {}, onTransition = () => {}, onError = () => {}, frameTolerance = 1 / 30, play = () => {}, progressTimeoutMs = 5000, maxLoadMs = 30000, maxTimeoutRetries = 0, fallbackPreloadOnTimeout = false, deepPreloadTimeoutMs = 0, explicitLoad = false, setTimer = (callback, delay) => setTimeout(callback, delay), clearTimer = timer => clearTimeout(timer), now = () => Date.now()} = {}) {
        this.video = video;
        this.holdFrame = holdFrame;
        this.releaseFrame = releaseFrame;
        this.onLoading = onLoading;
        this.onVideoChange = onVideoChange;
        this.play = play;
        this.onTransition = onTransition;
        this.frameTolerance = frameTolerance;
        this.onError = onError;
        this.progressTimeoutMs = progressTimeoutMs;
        this.maxLoadMs = maxLoadMs;
        this.maxTimeoutRetries = maxTimeoutRetries;
        this.fallbackPreloadOnTimeout = fallbackPreloadOnTimeout;
        this.deepPreloadTimeoutMs = deepPreloadTimeoutMs;
        this.warmWatch = null;
        this.explicitLoad = explicitLoad;
        this.timeoutRetries = 0;
        this.setTimer = setTimer;
        this.clearTimer = clearTimer;
        this.now = now;
        this.loadWatch = null;
        this.failure = null;
        this.requestId = 0;
        this.loadId = 0;
        this.target = null;
        this.loadController = null;
        this.waitController = null;
        this.finishSwap = null;
        this.pendingFrameCheck = null;
        this.frameCallback = null;
        this.warmController = null;
        this.preloader = document.createElement('video');
        this.preloader.muted = true;
        this.preloader.playsInline = true;
        this.preloader.preload = 'auto';
        this.video.preload = 'auto';
        this.video.classList.add('preview-source-buffer');
        this.video.style.zIndex = '1';
        this.preloader.className = 'preview-source-buffer';
        this.preloader.style.opacity = '0';
        this.preloader.style.zIndex = '0';
        video.parentNode?.append(this.preloader);
        this.preloadRequestId = 0;
        this.preloadedSource = '';
        this.preloadedTime = 0;
        this.switching = false;
        this.queuedWarm = null;
        this.waitingForPreload = null;
        this.resumePreload = null;
        this.failedSources = new Map();
    }

    seek(source, timeSeconds, {autoplay = false, freeze = true, recovery = false} = {}) {
        if (!recovery) this.timeoutRetries = 0;
        const time = Math.max(0, Number(timeSeconds) || 0);
        this.stopLoadWatch();
        if (this.finishSwap) this.finishSwap();
        this.cancelFrameCallback();
        if (this.waitingForPreload && (!autoplay || this.target?.source !== source || Math.abs(this.target.time - time) > .001)) this.queuedWarm = null;
        const wasWaiting = Boolean(this.waitingForPreload);
        const requestId = ++this.requestId;
        this.target = {source, time, autoplay};
        this.waitController?.abort();
        this.resumePreload = null;
        this.waitingForPreload = null;
        if (!autoplay && !this.video.paused) this.video.pause();
        if (!source) { this.stopWarmWatch(); this.loadController?.abort(); this.loadId++; this.pendingFrameCheck=null; this.failure=null; this.onError(null); this.onLoading(false); this.releaseFrame(); return; }
        if ((this.failedSources.get(source)||0)>Date.now()) {
            if(this.pendingFrameCheck){this.loadController?.abort();this.loadId++;this.pendingFrameCheck=null;this.releaseFrame()}
            this.failure={source,time,reason:this.failure?.source===source?this.failure.reason:'media'};
            this.target.autoplay=false;this.video.pause();this.onLoading(false);this.onError(this.failure);return;
        }
        if (this.failure) {
            // A timed-out decoder may still report its previous readyState.
            // Force a fresh load, rather than treating it as a usable source.
            if (this.video.dataset.source === source) this.video.dataset.source = '';
            this.failure = null;
        }
        this.onError(null);
        // A reserved decoder belongs to this transition until it is consumed.
        // canplay/seeked alone are not proof that the requested frame is ready.
        const matchesWarm = this.preloader.dataset.source === source
            && Math.abs(this.preloadedTime - time) < .001 && !this.preloader.error;
        if (autoplay && matchesWarm && !this.isPrepared(source, time, true)) {
            const warmWatch = this.warmWatch;
            this.stopWarmWatch();
            const waiting = `${source}:${time}`;
            this.waitingForPreload = waiting;
            this.waitController = new AbortController();
            const waitOptions = {signal:this.waitController.signal};
            this.onLoading(true);
            this.video.pause();
            this.onTransition({phase:'waiting', source, time});
            const resume = () => {
                if (requestId !== this.requestId || this.waitingForPreload !== waiting) return;
                if (!this.preloader.error && !this.isPrepared(source, time, true)) return;
                this.seek(source, time, {autoplay:true, freeze});
            };
            this.resumePreload = resume;
            for (const event of ['seeked', 'loadeddata', 'canplay', 'progress', 'error']) {
                this.preloader.addEventListener(event, resume, waitOptions);
            }
            const deep = this.isDeepPreload(time);
            this.watchLoad(this.preloader, () => {
                if (!this.fallbackPreloadOnTimeout) return this.failLoad(source, 'timeout');
                this.onTransition({phase:'recovering', source, time, reason:'preload-timeout'});
                this.warmController?.abort();this.preloader.pause();
                this.preloader.removeAttribute('src');this.preloader.load();
                this.preloader.dataset.source='';this.preloadedSource='';
                this.seek(source, time, {autoplay:this.target?.autoplay, freeze, recovery:true});
            }, deep ? {targetTime:time, timeout:this.deepPreloadTimeoutMs, previous:warmWatch} : undefined);
            // Readiness may have changed while the listeners were installed.
            resume();
            return;
        }
        if (this.isPrepared(source, time, autoplay)) {
            this.stopWarmWatch();
            this.loadController?.abort();
            this.pendingFrameCheck=null;
            this.warmController?.abort();
            this.loadId++;
            const outgoing = this.video, incoming = this.preloader;
            const outgoingMuted = outgoing.muted;
            // The requested frame is already decoded by warm(). Do not wait
            // for playing and then another video frame: that freezes the old
            // image and discards the beginning of the incoming dialogue.
            incoming.muted = true;
            incoming.volume = outgoing.volume;
            incoming.playbackRate = outgoing.playbackRate;
            incoming.dataset.source = source;
            this.video = incoming;
            this.preloader = outgoing;
            this.preloadedSource = '';
            this.switching = true;
            this.onTransition({phase:'swap', source, time, actualTime:incoming.currentTime, bufferedAhead:this.bufferedAhead(incoming, time)});
            this.onVideoChange(incoming, outgoing, {continuous:autoplay && !outgoing.paused});
            const finishReveal = () => {
                if (this.finishSwap !== finishReveal) return;
                this.finishSwap = null;
                // `playing` can precede compositing by one frame. Put the
                // confirmed incoming frame above the outgoing one and do
                // a hard cut, matching the final render's boundary.
                incoming.style.transition = 'none';
                outgoing.style.transition = 'none';
                incoming.style.opacity = '1'; incoming.style.zIndex = '2';
                outgoing.pause();
                outgoing.style.opacity = '0'; outgoing.style.zIndex = '0';
                incoming.muted = outgoingMuted;
                requestAnimationFrame(() => {
                    incoming.style.zIndex = '1';
                });
                this.preloader = outgoing;
                this.preloader.muted = true;
                this.switching = false;
                this.onLoading(false);
                this.flushWarm();
            };
            this.finishSwap = finishReveal;
            finishReveal();
            if (autoplay) {
                this.play();
            }
            return;
        }
        if (this.video.dataset.source === source && !this.video.error) {
            if (wasWaiting && !this.pendingFrameCheck) this.onLoading(false);
            // A second scrub can arrive before metadata for the first one.
            // The metadata callback below reads this.target, never its old time.
            if (this.video.readyState >= HTMLMediaElement.HAVE_METADATA) {
                this.video.currentTime = time;
            }
            if (autoplay && this.video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA) this.play();
            if (this.pendingFrameCheck) this.watchLoad(this.video, () => this.handleLoadTimeout(source, freeze));
            this.flushWarm();
            return;
        }
        const loadId = ++this.loadId;
        this.loadController?.abort();
        this.loadController = new AbortController();
        const options = {signal:this.loadController.signal};
        const decoder = this.video;
        this.onTransition({phase:'cold', source, time});
        if (freeze) this.holdFrame();
        this.onLoading(true);
        this.video.dataset.source = source;
        let completed = false, paintPending = false;
        const complete = () => {
            paintPending = false;
            if (loadId !== this.loadId || completed) return;
            if (!hasTargetFrame()) return;
            completed = true;
            this.stopLoadWatch();
            this.cancelFrameCallback();
            this.pendingFrameCheck=null;
            this.loadController.abort();
            this.onLoading(false);
            if (freeze) this.releaseFrame();
            if (this.target.autoplay && decoder.paused) this.play();
            this.flushWarm();
        };
        const fail = () => {
            if (loadId !== this.loadId) return;
            this.failLoad(source, 'media');
        };
        const hasTargetFrame = () => !decoder.seeking
            && decoder.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA
            && Math.abs(decoder.currentTime-this.target.time) <= .06;
        const completeWhenFramePaints = () => {
            if (loadId !== this.loadId || completed || paintPending || !hasTargetFrame()) return;
            if (!decoder.paused && this.target.autoplay) {
                complete();
                return;
            }
            paintPending = true;
            // `canplay` is not sufficient on all browsers: it may precede the
            // first composited frame after a source switch. Keep the outgoing
            // frame frozen until the incoming image is actually decoded.
            if (typeof decoder.requestVideoFrameCallback === 'function') {
                this.cancelFrameCallback();
                this.frameCallback = {video:decoder, id:decoder.requestVideoFrameCallback(() => complete())};
                // A paused decoder may have already submitted its only frame
                // before this callback was registered. It will not produce a
                // second callback until play(), which itself waits for complete.
                // seeked + HAVE_CURRENT_DATA confirm the target; allow two paint
                // opportunities to break that startup deadlock without playing
                // any frames ahead of the requested edit point.
                requestAnimationFrame(() => requestAnimationFrame(complete));
            } else {
                requestAnimationFrame(complete);
            }
        };
        this.pendingFrameCheck=completeWhenFramePaints;
        decoder.addEventListener('loadedmetadata', () => {
            if (loadId !== this.loadId) return;
            if (Math.abs(decoder.currentTime-this.target.time) > .001) decoder.currentTime = this.target.time;
            completeWhenFramePaints();
        }, {...options, once:true});
        // WebKit can reach the requested frame without emitting loadeddata or seeked.
        for (const event of ['seeked', 'loadeddata', 'canplay', 'playing', 'progress']) {
            decoder.addEventListener(event, completeWhenFramePaints, options);
        }
        decoder.addEventListener('error', fail, {...options, once:true});
        decoder.src = source;
        if (this.explicitLoad) decoder.load();
        if (this.isDeepPreload(time) && decoder.readyState < HTMLMediaElement.HAVE_METADATA) decoder.currentTime = time;
        this.watchLoad(decoder, () => this.handleLoadTimeout(source, freeze));
    }

    handleLoadTimeout(source, freeze) {
        if (this.timeoutRetries < this.maxTimeoutRetries && this.target?.source === source) {
            this.timeoutRetries++;
            const {time, autoplay} = this.target;
            this.onTransition({phase:'recovering', source, time, reason:'load-timeout'});
            // A timed-out decoder may retain stale metadata. Force a fresh load.
            this.video.dataset.source = '';
            this.seek(source, time, {autoplay, freeze, recovery:true});
            return;
        }
        this.failLoad(source, 'timeout');
    }

    stopLoadWatch() {
        if (this.loadWatch) this.clearTimer(this.loadWatch.timer);
        this.loadWatch = null;
    }

    watchLoad(decoder, fail, {targetTime = null, timeout = this.progressTimeoutMs, previous = null} = {}) {
        this.stopLoadWatch();
        const started = this.now();
        // Give the standby decoder a brief chance to finish after the cut,
        // even if its last useful progress happened before the handoff.
        const progressed = previous ? Math.max(previous.progressed, started - Math.max(0, timeout - 400)) : started;
        const watch = {started, progressed, signature:previous?.signature ?? null, timer:null};
        this.loadWatch = watch;
        const check = () => {
            if (this.loadWatch !== watch) return;
            const at = this.now();
            if (document.hidden) {
                watch.started = watch.progressed = at;
                watch.timer = this.setTimer(check, 250);
                return;
            }
            if (decoder === this.video) this.pendingFrameCheck?.();
            if (this.loadWatch !== watch) return;
            // Events such as progress/canplay can repeat without useful data.
            const signature = this.bufferProgress(decoder, targetTime);
            if (signature !== watch.signature) { watch.signature = signature; watch.progressed = at; }
            if (at-watch.progressed >= timeout || at-watch.started >= this.maxLoadMs) {
                this.stopLoadWatch();
                fail();
                return;
            }
            watch.timer = this.setTimer(check, Math.min(250, timeout));
        };
        check();
    }

    resumeLoad() {
        if (!this.loadWatch) return;
        this.loadWatch.started = this.loadWatch.progressed = this.now();
        this.pendingFrameCheck?.();
        this.resumePreload?.();
    }

    failLoad(source, reason) {
        this.stopLoadWatch();
        this.stopWarmWatch();
        this.requestId++; this.loadId++; this.preloadRequestId++;
        this.loadController?.abort(); this.waitController?.abort(); this.warmController?.abort();
        this.cancelFrameCallback();
        this.pendingFrameCheck = null;
        this.waitingForPreload = null;
        this.resumePreload = null;
        this.queuedWarm = null;
        this.preloadedSource = '';
        this.preloader.dataset.source = '';
        this.failedSources.set(source, Date.now()+10000);
        if (this.target) this.target.autoplay = false;
        this.video.pause(); this.preloader.pause();
        this.onLoading(false);
        this.releaseFrame();
        this.failure = {source, time:this.target?.time || 0, reason};
        this.onTransition({phase:'error', ...this.failure});
        this.onError(this.failure);
    }

    retry({autoplay = false} = {}) {
        if (!this.failure) return;
        const {source, time} = this.failure;
        this.failedSources.delete(source);
        this.seek(source, time, {autoplay});
    }

    isAt(source, time) {
        return this.video.dataset.source === source && !this.video.error && !this.video.seeking
            && !this.pendingFrameCheck && !this.waitingForPreload
            && this.video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA
            && Math.abs(this.video.currentTime - time) <= this.frameTolerance;
    }

    flushWarm() {
        if (this.switching || this.waitingForPreload || !this.queuedWarm) return;
        const queued = this.queuedWarm;
        this.queuedWarm = null;
        this.warm(queued.source, queued.time);
    }

    cancelFrameCallback() {
        if (this.frameCallback) this.frameCallback.video.cancelVideoFrameCallback?.(this.frameCallback.id);
        this.frameCallback = null;
    }

    pause() {
        // A loading transition has a paused outgoing element but still has play
        // intent. Cancel that intent without discarding the prepared decoder.
        this.requestId++;
        if (this.target) this.target.autoplay = false;
        this.waitController?.abort();
        this.resumePreload = null;
        this.waitingForPreload = null;
        this.queuedWarm = null;
        this.stopWarmWatch();
        if (!this.pendingFrameCheck) this.stopLoadWatch();
        this.video.pause();
        if (!this.pendingFrameCheck) this.onLoading(false);
    }

    bufferedAhead(video, time) {
        const ranges = video.buffered;
        for (let index = 0; index < (ranges?.length || 0); index++) {
            if (ranges.start(index) <= time && time < ranges.end(index)) return ranges.end(index) - time;
        }
        return 0;
    }

    isDeepPreload(time) {
        return this.deepPreloadTimeoutMs > 0 && time >= 2;
    }

    bufferProgress(decoder, targetTime) {
        const ranges = decoder.buffered;
        const nearby = [];
        for (let index = 0; index < (ranges?.length || 0); index++) {
            const start = ranges.start(index), end = ranges.end(index);
            // Include the preceding keyframe interval used by the proxy encoder.
            const from = targetTime === null ? start : Math.max(start, targetTime - 2.1);
            const to = targetTime === null ? end : Math.min(end, targetTime + .5);
            if (to > from) nearby.push(`${from.toFixed(3)}-${to.toFixed(3)}`);
        }
        return [decoder.readyState, decoder.seeking, ...nearby].join(':');
    }

    stopWarmWatch() {
        if (this.warmWatch) this.clearTimer(this.warmWatch.timer);
        this.warmWatch = null;
    }

    watchWarm(source, time, decoder, valid, retried) {
        const watch = {progressed:this.now(), signature:this.bufferProgress(decoder,time), timer:null};
        this.warmWatch = watch;
        const check = () => {
            if (this.warmWatch !== watch) return;
            if (!valid() || this.isPrepared(source, time, true)) return this.stopWarmWatch();
            const at = this.now(), signature = this.bufferProgress(decoder, time);
            if (signature !== watch.signature || document.hidden || this.video.paused || this.video.readyState < 3) {
                watch.signature = signature;
                watch.progressed = at;
            }
            if (!retried && at - watch.progressed >= this.deepPreloadTimeoutMs) {
                this.onTransition({phase:'recovering', source, time, reason:'standby-no-progress'});
                this.warm(source, time, {retry:true});
                return;
            }
            watch.timer = this.setTimer(check, 250);
        };
        watch.timer = this.setTimer(check, 250);
    }

    isPrepared(source, time, autoplay) {
        const incoming = this.preloader;
        if (this.preloadedSource !== source || incoming.error || incoming.seeking
            || incoming.readyState < HTMLMediaElement.HAVE_CURRENT_DATA
            || Math.abs(incoming.currentTime - time) > this.frameTolerance) return false;
        if (!autoplay) return true;
        // A decoded still frame is insufficient for a running handoff. Keep a
        // small future window, bounded by the remaining resource duration.
        const remaining = Number.isFinite(incoming.duration) ? incoming.duration - time : .12;
        const needed = Math.min(.12 * Math.max(1, this.video.playbackRate), Math.max(0, remaining));
        return incoming.readyState >= 3 && this.bufferedAhead(incoming, time) + .001 >= needed;
    }

    warm(source, timeSeconds = 0, {retry = false} = {}) {
        const time = Math.max(0, Number(timeSeconds) || 0);
        if (this.switching || this.waitingForPreload) {
            this.queuedWarm = {source, time};
            return;
        }
        if (!source) return;
        if ((this.failedSources.get(source)||0)>Date.now()) return;
        if (!retry && source === this.preloader.dataset.source && Math.abs(this.preloadedTime - time) < .001 && !this.preloader.error) return;
        this.stopWarmWatch();
        const requestId = ++this.preloadRequestId;
        this.warmController?.abort();this.warmController=new AbortController();
        const warmOptions={signal:this.warmController.signal},preloader=this.preloader;
        const reuseSource = !retry && preloader.dataset.source === source && !preloader.error;
        preloader.pause();
        this.preloadedSource = '';
        this.preloadedTime = time;
        this.preloader.dataset.source = source;
        // At zero there is no seek to prime the decoder. Briefly start it
        // muted, then restore the edit's first frame while still hidden.
        let priming = time === 0 && !reuseSource && typeof preloader.requestVideoFrameCallback === 'function';
        const valid = () => requestId === this.preloadRequestId && preloader === this.preloader;
        const markReady = () => {
            if (!valid() || priming) return;
            if (preloader.seeking || preloader.readyState < HTMLMediaElement.HAVE_CURRENT_DATA) return;
            if (Math.abs(preloader.currentTime - time) > this.frameTolerance) return;
            this.preloadedSource = source;
            if (this.isPrepared(source, time, true)) this.stopWarmWatch();
            this.resumePreload?.();
        };
        const prepareAtMetadata = () => {
            if (!valid()) return;
            const target = Math.min(time, Math.max(0, preloader.duration - .001));
            // Assigning zero to an already-zero decoder may never emit seeked.
            if (Math.abs(preloader.currentTime - target) > .001) preloader.currentTime = target;
            if (priming) {
                preloader.play().then(() => {
                    if (!valid()) return;
                    preloader.pause();
                    priming = false;
                    if (Math.abs(preloader.currentTime - target) > .001) preloader.currentTime = target;
                    markReady();
                }).catch(() => { if (valid()) { priming = false; markReady(); } });
            } else markReady();
        };
        preloader.addEventListener('loadedmetadata', prepareAtMetadata, {...warmOptions,once:true});
        this.preloader.addEventListener('seeked', markReady, warmOptions);
        this.preloader.addEventListener('loadeddata', markReady, warmOptions);
        this.preloader.addEventListener('canplay', markReady, warmOptions);
        this.preloader.addEventListener('progress', markReady, warmOptions);
        this.onTransition({phase:'warm', source, time});
        if (!reuseSource) {
            // The media fragment tells the browser where to start fetching
            // without changing the HTTP URL or the editor's source identity.
            preloader.src = this.isDeepPreload(time) && !retry && !source.includes('#') ? `${source}#t=${time}` : source;
            if (this.explicitLoad) preloader.load();
        }
        if (preloader.readyState >= HTMLMediaElement.HAVE_METADATA) {
            prepareAtMetadata();
        } else if (time > 0) {
            // Before metadata, currentTime sets the browser's initial playback
            // position. Give it the cut point before it requests video data.
            preloader.currentTime = time;
        }
        if (this.isDeepPreload(time) && !this.isPrepared(source, time, true)) this.watchWarm(source, time, preloader, valid, retry);
    }
};

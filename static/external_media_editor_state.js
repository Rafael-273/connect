/* One ordered persistence stream for the existing, framework-free editor. */
(function (root) {
    'use strict';
    class EditorHistory {
        static limit = 30;

        constructor(version, revision, timeline) {
            this.undo = [];
            this.redo = [];
            this.reset(version, revision, timeline);
        }

        reset(version, revision, timeline) {
            this.version = Number(version);
            this.current = {revision:Number(revision), timeline:structuredClone(timeline)};
            this.undo.length = 0;
            this.redo.length = 0;
        }

        confirm(operation, data) {
            const version = Number(data.editorial_version);
            const revision = Number(data.revision);
            if (!Number.isFinite(version) || version <= this.version) return;
            if (operation.base !== this.version || version !== this.version + 1 ||
                !revision || revision === this.current.revision) {
                this.reset(version, revision, data.timeline);
                return;
            }
            const direction = operation.projection?.history;
            if (direction) {
                const source = this[direction];
                const destination = direction === 'undo' ? this.redo : this.undo;
                const expected = source.pop();
                if (expected && expected.revision !== revision) {
                    this.reset(version, revision, data.timeline);
                    return;
                }
                destination.push(this.current);
                destination.splice(0, Math.max(0, destination.length - EditorHistory.limit));
            } else {
                this.undo.push(this.current);
                if (this.undo.length > EditorHistory.limit) this.undo.shift();
                this.redo.length = 0;
            }
            this.version = version;
            this.current = {revision, timeline:structuredClone(data.timeline)};
            if (data.history?.can_undo === false) this.undo.length = 0;
            if (data.history?.can_redo === false) this.redo.length = 0;
        }

        entries(direction) {
            const stack = this[direction];
            return stack.map((state, index) => {
                const adjacent = (stack[index + 1] || this.current).timeline;
                return direction === 'undo'
                    ? {before:state.timeline, after:adjacent}
                    : {before:adjacent, after:state.timeline};
            });
        }
    }

    class EditorPersistence {
        static History = EditorHistory;
        static operationId() {
            if (root.crypto.randomUUID) return root.crypto.randomUUID();
            // getRandomValues also works on HTTP LAN development hosts, where
            // randomUUID is unavailable outside a secure context.
            const bytes = root.crypto.getRandomValues(new Uint8Array(16));
            bytes[6] = (bytes[6] & 15) | 64;
            bytes[8] = (bytes[8] & 63) | 128;
            const hex = [...bytes].map(value => value.toString(16).padStart(2, '0')).join('');
            return `${hex.slice(0,8)}-${hex.slice(8,12)}-${hex.slice(12,16)}-${hex.slice(16,20)}-${hex.slice(20)}`;
        }
        static frameLatest(callback, requestFrame = root.requestAnimationFrame.bind(root), cancelFrame = root.cancelAnimationFrame.bind(root)) {
            let frame = null, latest = null;
            const flush = () => {
                if (frame !== null) cancelFrame(frame);
                frame = null;
                if (latest !== null) { const value = latest; latest = null; callback(value); }
            };
            const update = value => { latest = value; if (frame === null) frame = requestFrame(flush); };
            update.flush = flush;
            return update;
        }
        constructor({version = 0, send, journal, retryDelays = [750, 1500, 3000, 6000, 12000], onRestore = () => {}, onRecovered = () => {}, onConfirm = () => {}, onState = () => {}, onIdle = () => {}, onMetrics = () => {}}) {
            this.version = Number(version);
            this.send = send;
            this.onState = onState;
            this.onIdle = onIdle;
            this.onMetrics = onMetrics;
            this.queue = [];
            this.timers = new Map();
            this.gestures = 0;
            this.running = false;
            this.error = null;
            this.waiters = [];
            this.idleScheduled = false;
            this.journal = journal;
            this.retryDelays = retryDelays;
            this.onRecovered = onRecovered;
            this.onConfirm = onConfirm;
            this.restoring = Boolean(journal);
            this.storageError = null;
            this.checkpoints = 0;
            this.retryTimer = null;
            this.aliases = {};
            this.ready = journal ? this.restore(onRestore) : Promise.resolve();
        }
        async restore(onRestore) {
            try {
                const record = await this.journal.open();
                if (record?.operations.length) {
                    this.version = record.version;
                    this.aliases = record.aliases || {};
                    const recovered = record.operations.map(operation => ({...operation,
                        body:this.journal.constructor.body(operation), attempts:0, resolve:this.onRecovered,
                    }));
                    this.queue.unshift(...recovered);
                    try { onRestore(recovered, record.version, this.aliases); } catch (error) { root.reportError?.(error); }
                }
            } catch (error) {
                this.storageError = error;
                this.journal = null;
            } finally {
                this.restoring = false;
                this.changed();
                this.pump();
            }
        }
        async checkpoint() {
            if (!this.journal || this.restoring) return;
            this.checkpoints++;
            try {
                await this.journal.save(this.version, this.queue, this.aliases);
                this.storageError = null;
            } catch (error) {
                this.storageError = error;
            } finally {
                this.checkpoints--;
            }
            this.changed();
        }
        get busy() { return this.restoring || this.running || this.queue.length > 0 || this.timers.size > 0 || this.gestures > 0; }
        get offline() { return root.navigator?.onLine === false; }
        get unjournaled() { return this.restoring || this.checkpoints > 0; }
        get retryable() { return this.error && this.error.transient; }
        changed() {
            this.onState({busy:this.busy, error:this.error, pending:this.queue.length, offline:this.offline,
                saving:this.restoring || this.running || this.queue.length > 0 || this.timers.size > 0,
                retryable:this.retryable, storageError:this.storageError});
            if (this.error || (this.offline && this.queue.length)) {
                const error = this.error || new Error('Aguardando conexão para salvar as alterações.');
                this.waiters.splice(0).forEach(waiter => waiter.reject(error));
            }
            // Let callers consume their response before committing the final snapshot.
            if (!this.busy && !this.idleScheduled) {
                this.idleScheduled = true;
                queueMicrotask(() => {
                    this.idleScheduled = false;
                    if (this.busy) return;
                    this.onIdle();
                    this.waiters.splice(0).forEach(waiter => waiter.resolve());
                });
            }
        }
        beginGesture() { this.gestures++; this.changed(); }
        endGesture() { this.gestures = Math.max(0, this.gestures - 1); this.changed(); }
        schedule(key, callback, delay) {
            const previous = this.timers.get(key);
            if (previous) clearTimeout(previous.timer);
            const run = () => {
                this.timers.delete(key);
                // callback must enqueue synchronously, before returning its promise.
                Promise.resolve(callback()).catch(() => {});
                this.changed();
            };
            this.timers.set(key, {timer: setTimeout(run, delay), run});
            this.changed();
        }
        flush() {
            this.flushScheduled();
            if (!this.busy) return Promise.resolve();
            if (this.error || (this.offline && this.queue.length)) return Promise.reject(this.error || new Error('Aguardando conexão para salvar as alterações.'));
            return new Promise((resolve, reject) => this.waiters.push({resolve,reject}));
        }
        flushScheduled() {
            [...this.timers.values()].forEach(entry => { clearTimeout(entry.timer); entry.run(); });
        }
        enqueue(url, body, coalesceKey = null, {id = EditorPersistence.operationId(), projection = null, dropValidation = false} = {}) {
            return new Promise((resolve,reject) => {
                const last = this.queue.at(-1);
                // Never alter an operation that may already have reached the server,
                // nor coalesce across a cut/delete/history/other ordering barrier.
                if (coalesceKey && last?.key === coalesceKey && last.base === null && !projection && !last.projection) {
                    for (const [key, value] of Object.entries(body)) {
                        const partial = ['content','position','style','animation','transform','entry','exit','motion'].includes(key);
                        last.body[key] = partial && value && typeof value === 'object' && !Array.isArray(value)
                            ? {...(last.body[key] || {}), ...value} : value;
                    }
                    const previousResolve = last.resolve;
                    last.resolve = data => { previousResolve(data); resolve(data); };
                } else {
                    this.queue.push({url, body, key:coalesceKey, id, projection, resolve, reject, dropValidation, base:null, enqueuedAt:Date.now(), attempts:0});
                }
                this.changed();
                if (!this.pumpable) this.checkpoint();
                else this.pump();
            });
        }
        get pumpable() { return !this.running && !this.restoring && !this.error && !this.offline && this.queue.length > 0; }
        async pump() {
            if (!this.pumpable) return;
            this.running = true;
            const operation = this.queue[0];
            if (operation.base === null) operation.base = this.version;
            const startedAt = Date.now();
            operation.attempts++;
            this.changed();
            try {
                // Save the immutable UUID and base before a request can commit.
                if (this.journal) await this.checkpoint();
                const requestAt = Date.now();
                const data = await this.send(operation, operation.base, this.queue.length > 1);
                const requestMs = Date.now()-requestAt;
                this.version = Math.max(this.version, Number(data.editorial_version ?? this.version));
                this.queue.shift();
                try { Object.assign(this.aliases,this.onConfirm(operation,data)); } catch (error) { root.reportError?.(error); }
                if (this.journal) await this.checkpoint();
                operation.resolve(data);
                if (!this.queue.length) this.aliases = {};
                // Telemetry must not turn a successful commit into a failed operation.
                try { this.onMetrics({operationId:operation.id, queueMs:startedAt-operation.enqueuedAt, requestMs, totalMs:Date.now()-operation.enqueuedAt, attempts:operation.attempts}); } catch (_) {}
            } catch (error) {
                if (operation.dropValidation && error.status === 400) {
                    this.queue.shift();
                    await this.checkpoint();
                    operation.reject?.(error);
                    return;
                }
                // Dependencies can include elements and clocks created by this
                // command. Even validation errors must stop the ordered stream.
                error.transient = !error.status || error.status >= 500 || [408,425,429].includes(error.status);
                this.error = error;
                const delay = this.retryDelays[operation.attempts - 1];
                if (error.transient && delay !== undefined && !this.offline) {
                    this.retryTimer = setTimeout(() => this.retry(false), delay);
                }
            } finally {
                this.running = false;
                this.changed();
                if (!this.error) this.pump();
            }
        }
        connectivityChanged() {
            if (!this.offline && this.retryable) this.retry();
            this.changed();
            this.pump();
        }
        retry(resetAttempts = true) {
            if (this.error && !this.retryable) return;
            clearTimeout(this.retryTimer);
            this.retryTimer = null;
            if (resetAttempts && this.queue.length) this.queue[0].attempts = 0;
            this.error = null;
            this.pump();
        }
        async discard() {
            if (this.running) throw new Error('Aguarde a confirmação do salvamento em andamento.');
            clearTimeout(this.retryTimer);
            if (this.journal) await this.journal.save(this.version, []);
        }
    }
    root.ConnectEditorPersistence = EditorPersistence;
    if (typeof module !== 'undefined') module.exports = EditorPersistence;
})(typeof window !== 'undefined' ? window : globalThis);

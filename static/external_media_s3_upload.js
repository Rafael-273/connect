/* Direct upload transport shared by takes, extra cameras and B-roll. */
(function (root) {
    'use strict';
    const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
    const retryable = status => !status || status === 408 || status === 429 || status >= 500;
    function error(message, status) { const result = new Error(message); result.status = status; return result; }

    async function post(url, body, csrfToken, signal) {
        const response = await fetch(url, {
            method:'POST', credentials:'same-origin', signal,
            headers:{'Content-Type':'application/json', 'X-CSRFToken':csrfToken, 'X-Requested-With':'XMLHttpRequest'},
            body:JSON.stringify(body),
        });
        const data = await response.json().catch(() => null);
        if (!response.ok) throw error(data?.detail || 'Não foi possível preparar o upload.', response.status);
        if (response.redirected || !data || typeof data !== 'object') throw error('A sessão retornou uma resposta inesperada. Atualize a página e tente novamente.', 401);
        return data;
    }

    function put(url, blob, progress, requests) {
        return new Promise((resolve, reject) => {
            const xhr = new XMLHttpRequest(); requests.add(xhr);
            const done = callback => { requests.delete(xhr); callback(); };
            xhr.open('PUT', url); xhr.timeout = 30 * 60 * 1000;
            xhr.upload.addEventListener('progress', event => { if (event.lengthComputable) progress(event.loaded); });
            xhr.addEventListener('load', () => done(() => {
                if (xhr.status >= 200 && xhr.status < 300) { progress(blob.size); resolve(); return; }
                // Never include signed URLs or the complete S3 response in UI errors.
                let message = `O S3 recusou o envio (HTTP ${xhr.status}).`;
                if (/EntityTooLarge/.test(xhr.responseText || '')) message = 'O arquivo excede o limite de um envio único ao S3. Recarregue a página e tente novamente.';
                if (xhr.status === 403) message = 'O acesso ao S3 expirou ou não tem permissão. Tente novamente.';
                reject(error(message, xhr.status));
            }));
            xhr.addEventListener('error', () => done(() => reject(error('A conexão com o S3 foi interrompida.'))));
            xhr.addEventListener('timeout', () => done(() => reject(error('O envio desta parte demorou demais.'))));
            xhr.addEventListener('abort', () => done(() => reject(error('Envio interrompido.', 499))));
            xhr.send(blob);
        });
    }

    async function upload(file, presign, {csrfToken='', onProgress=()=>{}, received=[], resumable=false, beforePart}={}) {
        const requests = new Set(), controller = new AbortController();
        if (presign.upload_mode !== 'multipart') {
            if (file.size > 5 * 1024 ** 3) throw error('Este arquivo precisa de envio em partes. Recarregue a página para usar o novo upload.', 400);
            if (!presign.upload_url) throw error('Não foi possível obter o destino do upload. Atualize a página.', 400);
            await put(presign.upload_url, file, loaded => onProgress(Math.min(100, Math.floor(loaded / file.size * 100))), requests);
            return;
        }
        const partSize = presign.part_size, count = Math.ceil(file.size / partSize);
        if (!Number.isSafeInteger(partSize) || partSize <= 0 || count > 10000 || !presign.multipart_url) throw error('Configuração de upload em partes inválida.', 400);
        const auth = {allocation:presign.allocation, allocation_sig:presign.allocation_sig};
        const loaded = new Map(); let next = 1, stopped = false;
        const progress = (number, bytes) => {
            loaded.set(number, bytes);
            onProgress(Math.min(100, Math.floor([...loaded.values()].reduce((sum, value) => sum + value, 0) / file.size * 100)));
        };
        for (const number of received) {
            if (Number.isInteger(number) && number >= 1 && number <= count) {
                loaded.set(number, Math.min(partSize, file.size - (number - 1) * partSize));
            }
        }
        const confirmed = new Set(loaded.keys());
        if (confirmed.size) {
            onProgress(Math.floor([...loaded.values()].reduce((sum, bytes) => sum + bytes, 0) / file.size * 100));
        }
        async function worker() {
            while (!stopped && next <= count) {
                const number = next++;
                if (confirmed.has(number)) continue;
                const start = (number - 1) * partSize;
                // Blob.slice retains a bounded view; never read the 8 GB file into JS memory.
                const blob = file.slice(start, Math.min(file.size, start + partSize));
                if (beforePart) await beforePart(number, blob);
                for (let attempt = 0; attempt < 3; attempt++) {
                    if (stopped) return;
                    try {
                        const signed = await post(presign.multipart_url, {...auth, action:'part', part_number:number}, csrfToken, controller.signal);
                        if (stopped) return;
                        if (!signed.upload_url) throw error('Não foi possível obter o destino desta parte. Atualize a página.', 400);
                        await put(signed.upload_url, blob, bytes => progress(number, bytes), requests);
                        break;
                    } catch (failure) {
                        if (stopped) return;
                        if (attempt === 2 || !(retryable(failure.status) || failure.status === 403)) throw failure;
                        progress(number, 0);
                        await sleep(500 * 2 ** attempt);
                    }
                }
            }
        }
        const mobile = root.matchMedia?.('(pointer: coarse)').matches;
        const workers = Array.from({length: Math.min(mobile ? 1 : 3, count)}, () => worker());
        try { await Promise.all(workers); }
        catch (failure) {
            stopped = true;
            controller.abort();
            for (const xhr of [...requests]) xhr.abort();
            await Promise.allSettled(workers);
            // Abort after in-flight PUTs stop; otherwise a late part could arrive
            // after cleanup. Bucket lifecycle rules cover browser/tab termination.
            if (!resumable) await post(presign.multipart_url, {...auth, action:'abort'}, csrfToken).catch(() => {});
            throw failure;
        }
    }

    async function complete(presign, csrfToken='') {
        for (let attempt = 0; attempt < 3; attempt++) {
            try {
                const result = await post(presign.complete_url, {allocation:presign.allocation, allocation_sig:presign.allocation_sig}, csrfToken);
                if (result.id == null) throw error('O servidor não confirmou o registro do arquivo. Atualize a página.', 400);
                return result;
            }
            catch (failure) {
                // Only multipart registration supports lost-response retries.
                if (presign.upload_mode !== 'multipart' || attempt === 2 || !retryable(failure.status)) throw failure;
                await sleep(500 * 2 ** attempt);
            }
        }
    }
    const active = new Set();
    let awakeUsers = 0, screenLock, requestingLock = false, allowLock = true;
    const panel = () => root.document?.querySelector('[data-resumable-uploads]');
    const wakeButton = () => panel()?.querySelector('[data-release-upload-screen]');
    async function keepScreenOn() {
        if (!awakeUsers || !allowLock || requestingLock || screenLock || !root.navigator?.wakeLock
            || root.document.visibilityState !== 'visible') return;
        requestingLock = true;
        try {
            const lock = await root.navigator.wakeLock.request('screen');
            if (!awakeUsers || !allowLock) {
                await lock.release();
                return;
            }
            screenLock = lock;
            if (wakeButton()) wakeButton().hidden = false;
            lock.addEventListener('release', () => {
                if (screenLock === lock) screenLock = null;
                if (wakeButton()) wakeButton().hidden = true;
            });
        } catch {
            // Wake lock is optional, including in low power mode.
        } finally {
            requestingLock = false;
        }
    }

    async function withScreenOn(operation) {
        if (!awakeUsers++) allowLock = true;
        void keepScreenOn();
        try {
            return await operation();
        } finally {
            if (!--awakeUsers && screenLock) void screenLock.release().catch(() => {});
        }
    }

    function sessionPrefix() {
        return panel() ? 'connect:uploads:v1:' + panel().dataset.resumableUploads + ':' : '';
    }

    function sessionKey(presign) {
        return sessionPrefix() + presign.allocation.multipart.token;
    }

    function forget(key) {
        try { root.localStorage.removeItem(key); } catch { /* Storage may be disabled. */ }
    }

    async function fingerprint(file, onProgress = () => {}, chunkSize = 16 * 1024 ** 2) {
        // Hash every byte in bounded chunks, then hash the ordered chunk digests.
        // A reselected file must match even if its name, dates and size collide.

        const digests = new Uint8Array(32 * Math.ceil(file.size / chunkSize));
        let percent = -1;
        for (let start = 0, index = 0; start < file.size; start += chunkSize, index++) {
            const bytes = await file.slice(start, start + chunkSize).arrayBuffer();
            const digest = await root.crypto.subtle.digest('SHA-256', bytes);
            digests.set(new Uint8Array(digest), index * 32);
            const current = Math.min(100, Math.floor((start + bytes.byteLength) / file.size * 100));
            if (current !== percent) {
                percent = current;
                onProgress(current);
            }
        }
        const result = await root.crypto.subtle.digest('SHA-256', digests);
        return Array.from(new Uint8Array(result), byte => byte.toString(16).padStart(2, '0')).join('');
    }

    // Persist each digest before its PUT. After a reload, only reuse parts
    // whose full contents were checked against the newly selected file.
    function partRecorder(key, session) {
        return async (number, blob) => {
            const digest = await fingerprint(blob, undefined, 2 * 1024 ** 2);
            session.parts[number] = digest;
            root.localStorage.setItem(key, JSON.stringify(session));
        };
    }

    async function fileSample(file) {
        const length = 64 * 1024;
        const first = await fingerprint(file.slice(0, length));
        if (file.size <= length) return first;
        return first + await fingerprint(file.slice(file.size - length));
    }

    async function withSession(key, operation) {
        if (active.has(key)) throw error('Este upload já está em andamento.');
        active.add(key);
        try {
            if (root.navigator?.locks) {
                return await root.navigator.locks.request(key, {ifAvailable: true}, lock => {
                    if (!lock) throw error('Este upload já está em andamento em outra aba.');
                    return operation();
                });
            }
            return await operation();
        } finally {
            active.delete(key);
        }
    }

    async function transfer(file, presign, options = {}) {
        return withScreenOn(async () => {
            const {csrfToken = '', onStatus = () => {}} = options;
            let saved = false;
            const canResume = presign.upload_mode === 'multipart' && presign.expires_at
                && sessionPrefix() && root.crypto?.subtle;
            const key = canResume ? sessionKey(presign) : null;

            async function send() {
                let beforePart;
                if (key) {
                    onStatus('Preparando a primeira parte…');
                    const session = {presign, filename: file.name, size: file.size, parts: {}};
                    try {
                        session.sample = await fileSample(file);
                    } catch {
                        throw error('O navegador não conseguiu ler o vídeo. Selecione uma cópia local pelo app Arquivos.');
                    }
                    try {
                        root.localStorage.setItem(key, JSON.stringify(session));
                        saved = true;
                        beforePart = partRecorder(key, session);
                    } catch {
                        onStatus('Enviando sem retomada neste navegador…');
                    }
                }
                try {
                    await upload(file, presign, {...options, resumable: saved, beforePart});
                    onStatus('Concluindo envio…');
                    const result = await complete(presign, csrfToken);
                    if (saved) forget(key);
                    return result;
                } catch (failure) {
                    if (saved) {
                        const interrupted = error(failure.message + ' Use “Uploads pendentes” para retomar.', failure.status);
                        interrupted.resumable = true;
                        throw interrupted;
                    }
                    throw failure;
                }
            }

            try {
                return await (key ? withSession(key, send) : send());
            } finally {
                if (saved) showPending();
            }
        });
    }

    function pendingSessions() {
        const prefix = sessionPrefix(), sessions = [];
        try {
            for (const key of Object.keys(root.localStorage)) {
                if (!key.startsWith(prefix)) continue;
                const session = JSON.parse(root.localStorage.getItem(key));
                if (session.presign.expires_at * 1000 <= Date.now()) {
                    forget(key);
                } else if (!active.has(key)
                    && Boolean(session.presign.allocation.editor_only) === (panel().dataset.editorUploads === 'true')) {
                    sessions.push([key, session]);
                }
            }
        } catch { /* Uploads still work when local storage is unavailable. */ }
        return sessions;
    }

    function showPending() {
        const container = panel();
        if (!container) return;
        const list = container.querySelector('[data-pending-upload-list]');
        if (list.querySelector('[aria-busy="true"]')) return;
        list.replaceChildren();
        const sessions = pendingSessions();
        list.hidden = !sessions.length;
        if (sessions.length) {
            const heading = root.document.createElement('strong');
            heading.textContent = 'Uploads pendentes';
            list.append(heading);
        }
        for (const [key, session] of sessions) {
            const {presign, digest, filename, size} = session;
            const row = root.document.createElement('div');
            const name = root.document.createElement('p');
            const resume = root.document.createElement('button');
            const discard = root.document.createElement('button');
            const picker = root.document.createElement('input');
            const status = root.document.createElement('p');
            name.textContent = filename;
            resume.textContent = 'Selecionar o mesmo arquivo para retomar';
            discard.textContent = 'Descartar';
            resume.type = discard.type = 'button';
            resume.className = discard.className = 'underline mr-4';
            picker.type = 'file';
            picker.hidden = true;
            status.setAttribute('aria-live', 'polite');
            row.className = 'mt-2 break-words';
            row.append(name, resume, discard, picker, status);
            list.append(row);
            const csrfToken = container.querySelector('[name=csrfmiddlewaretoken]').value;
            const auth = {allocation: presign.allocation, allocation_sig: presign.allocation_sig};

            async function run(operation) {
                row.setAttribute('aria-busy', 'true');
                resume.disabled = discard.disabled = true;
                try {
                    await withSession(key, operation);
                } catch (failure) {
                    status.textContent = failure.message;
                } finally {
                    resume.disabled = discard.disabled = false;
                    row.removeAttribute('aria-busy');
                    if (!row.isConnected) showPending();
                }
            }

            resume.onclick = () => picker.click();
            picker.onchange = () => {
                const file = picker.files[0];
                picker.value = '';
                if (!file) return;
                return run(() => withScreenOn(async () => {
                    status.textContent = 'Conferindo o arquivo selecionado…';
                    const mismatch = error('Escolha o mesmo arquivo usado no início do envio.');
                    if (file.size !== size) throw mismatch;
                    if (session.parts) {
                        if (await fileSample(file) !== session.sample) throw mismatch;
                    } else {
                        // Sessions started by older pages used a whole-file digest.
                        const original = await fingerprint(file, percent => {
                            status.textContent = `Conferindo arquivo… ${percent}%`;
                        });
                        if (original !== digest) throw mismatch;
                    }
                    const remote = await post(presign.multipart_url, {...auth, action: 'status'}, csrfToken);
                    if (!remote.completed) {
                        let beforePart;
                        if (session.parts) {
                            for (const [index, number] of remote.parts.entries()) {
                                status.textContent = `Conferindo parte ${index + 1} de ${remote.parts.length}…`;
                                const start = (number - 1) * presign.part_size;
                                const blob = file.slice(start, start + presign.part_size);
                                if (await fingerprint(blob, undefined, 2 * 1024 ** 2) !== session.parts[number]) {
                                    throw mismatch;
                                }
                            }
                            beforePart = partRecorder(key, session);
                        }
                        await upload(file, presign, {csrfToken, received: remote.parts, resumable: true, beforePart,
                            onProgress: percent => { status.textContent = `Enviando ${percent}%`; },
                        });
                    }
                    status.textContent = 'Concluindo envio…';
                    const result = await complete(presign, csrfToken);
                    forget(key);
                    if (presign.allocation.editor_only) {
                        root.dispatchEvent(new CustomEvent('labareda:upload-resumed', {detail: result}));
                        row.remove();
                    } else {
                        root.location.reload();
                    }
                }));
            };
            discard.onclick = () => void run(async () => {
                status.textContent = 'Descartando upload…';
                await post(presign.multipart_url, {...auth, action: 'abort'}, csrfToken);
                forget(key);
                row.remove();
            });
        }
    }

    if (panel()) {
        showPending();
        root.document.addEventListener('visibilitychange', keepScreenOn);
        root.addEventListener('storage', event => {
            if (event.key?.startsWith(sessionPrefix())) showPending();
        });
        wakeButton().onclick = () => {
            allowLock = false;
            if (screenLock) void screenLock.release().catch(() => {});
        };
    }

    const api = {upload, complete, transfer, withScreenOn};
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    else root.ConnectS3Upload = api;
})(typeof window !== 'undefined' ? window : globalThis);

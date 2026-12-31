(function (root) {
    'use strict';

    function bind({dialog, triggers, endpoint, layerEndpoint, uploadUrl, presignUrl, directUpload, csrf,
        canAddVisual, insert, uploadLayer, position, stock, pendingKey}) {
        const list = dialog.querySelector('[data-media-items]');
        const status = dialog.querySelector('[data-media-status]');
        const upload = dialog.querySelector('[data-media-upload]');
        const visual = dialog.querySelector('[data-library-visual]');
        const rows = new Map();
        let timer;
        let generation = 0, target = 'main', tab = 'library';
        let pending = [];
        try { pending = JSON.parse(localStorage.getItem(pendingKey) || '[]'); } catch (_) {}
        if (!Array.isArray(pending)) pending = [];
        let pendingTimer, checkingPending = false;
        function savePending() {
            try { localStorage.setItem(pendingKey, JSON.stringify(pending)); } catch (_) {}
        }
        async function checkPending() {
            if (checkingPending || !pending.length) return;
            checkingPending = true;
            clearTimeout(pendingTimer);
            try {
                const {items} = await request(endpoint, {headers: {'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json'}});
                while (pending.length) {
                    const item = items.find(value => String(value.id) === String(pending[0].id));
                    if (!item || item.in_timeline) {
                        pending.shift();
                        savePending();
                        continue;
                    }
                    if (item.status === 'ERROR' || item.captions === 'error') {
                        status.textContent = `${item.name} — ${item.error || 'Falha ao preparar o vídeo.'}`;
                        pending.shift();
                        savePending();
                        continue;
                    }
                    if (item.status !== 'READY' || !item.duration_ms || ['pending', 'running'].includes(item.captions)) break;
                    await insert(item, 'main', true);
                    pending.shift();
                    savePending();
                    status.textContent = `${item.name} adicionado à timeline.`;
                }
            } catch (error) {
                status.textContent = error.message;
            } finally {
                checkingPending = false;
                if (pending.length) pendingTimer = setTimeout(checkPending, 2500);
            }
        }
        const main = dialog.querySelector('[data-library-main]');
        const mainUpload = dialog.querySelector('[data-media-main-upload]');
        const layerUpload = dialog.querySelector('[data-media-layer-upload]');
        const stockPanel = dialog.querySelector('[data-media-panel="stock"]');
        const external = stockPanel && root.ConnectStockMedia.create(stockPanel, {
            ...stock, csrf, position, dialog, request, target: () => target,
        });

        async function request(url, options) {
            const response = await fetch(url, {credentials: 'same-origin', ...options});
            if (response.redirected || response.status === 401 || response.status === 403) {
                const error = new Error('Sua sessão pode ter expirado. Atualize a página e entre novamente.');
                error.status = response.redirected ? 401 : response.status;
                throw error;
            }
            let data;
            try {
                data = await response.json();
            } catch (_) {
                throw new Error('Não foi possível carregar a biblioteca de mídia. Atualize a página e tente novamente.');
            }
            if (!response.ok) {
                const error = new Error(data.detail || data.error || 'Não foi possível carregar a mídia.');
                error.status = response.status;
                throw error;
            }
            return data;
        }

        function makeRow(item) {
            const row = document.createElement('form');
            row.className = 'editor-media-item';
            const name = document.createElement('strong');
            name.textContent = item.name;
            const message = document.createElement('small');
            const button = document.createElement('button');
            button.type = 'submit';
            button.className = 'media-btn media-primary';
            button.textContent = 'Adicionar à timeline';
            row.append(name, message, button);
            row.onsubmit = async event => {
                event.preventDefault();
                button.disabled = true;
                try {
                    await insert(item, target);
                    ++generation;
                    clearTimeout(timer);
                    row.remove();
                    rows.delete(item.id);
                    status.textContent = 'Mídia adicionada à timeline.';
                    if (dialog.open) refresh();
                } catch (error) {
                    status.textContent = error.message;
                } finally {
                    button.disabled = false;
                }
            };
            list.append(row);
            return {row, message, button};
        }

        async function refresh() {
            const requestGeneration = ++generation;
            clearTimeout(timer);
            try {
                const {items} = await request(target === 'layer' ? layerEndpoint : endpoint, {headers: {'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json'}});
                if (!dialog.open || tab !== 'library' || requestGeneration !== generation) return;
                visual.disabled = !canAddVisual();
                for (const item of items) {
                    if (item.in_timeline) {
                        rows.get(item.id)?.row.remove();
                        rows.delete(item.id);
                        continue;
                    }
                    if (!rows.has(item.id)) rows.set(item.id, makeRow(item));
                    const {message, button} = rows.get(item.id);
                    const waitingCaptions = ['pending', 'running'].includes(item.captions);
                    button.disabled = item.status !== 'READY' || !item.duration_ms || waitingCaptions;
                    message.textContent = item.status === 'ERROR' ? item.error || 'Falha ao preparar o vídeo.'
                        : item.status !== 'READY' ? 'Preparando vídeo…'
                        : waitingCaptions ? 'Preparando legendas…'
                        : ['error', 'unavailable'].includes(item.captions) ? 'Legendas indisponíveis para este vídeo.'
                        : '';
                }
                if (!rows.size) status.textContent = target === 'layer'
                    ? 'Nenhuma camada disponível na biblioteca.'
                    : 'Nenhum vídeo disponível na biblioteca.';
                if (items.some(item => !item.in_timeline && (item.status === 'PENDING' || ['pending', 'running'].includes(item.captions)))) {
                    timer = setTimeout(refresh, 2500);
                }
            } catch (error) {
                if (requestGeneration === generation && dialog.open) status.textContent = error.message;
            }
        }

        function show(next) {
            tab = next;
            ++generation;
            clearTimeout(timer);
            rows.clear();
            list.replaceChildren();
            status.textContent = '';
            dialog.querySelectorAll('[data-media-tab]').forEach(button =>
                button.setAttribute('aria-pressed', String(button.dataset.mediaTab === tab)));
            dialog.querySelectorAll('[data-media-panel]').forEach(panel => { panel.hidden = panel.dataset.mediaPanel !== tab; });
            if (tab === 'library') refresh();
            if (tab === 'stock') external?.show();
            else external?.hide();
        }

        function open(destination = 'main', source = 'upload') {
            target = destination;
            main.setAttribute('aria-pressed', String(target === 'main'));
            visual.setAttribute('aria-pressed', String(target === 'layer'));
            mainUpload.hidden = target !== 'main';
            layerUpload.hidden = target !== 'layer';
            visual.disabled = !canAddVisual();
            if (!dialog.open) dialog.showModal();
            show(source);
            external?.poll();
        }

        for (const trigger of triggers) trigger.addEventListener('click', () => open());
        for (const button of dialog.querySelectorAll('[data-media-tab]')) {
            button.onclick = () => show(button.dataset.mediaTab);
        }
        main.onclick = () => open('main', tab);
        visual.onclick = () => open('layer', tab);
        dialog.addEventListener('close', () => {
            ++generation;
            clearTimeout(timer);
            external?.hide();
        });
        dialog.addEventListener('click', event => {
            if (event.target !== dialog) return;
            const box = dialog.getBoundingClientRect();
            if (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom) {
                dialog.close();
            }
        });
        layerUpload.querySelector('input[type="file"]').onchange = async event => {
            const field = event.currentTarget;
            const files = [...field.files];
            if (!files.length) return;
            field.disabled = true;
            const failures = [];
            let startMs = Math.round(position());
            try {
                for (const [index, file] of files.entries()) {
                    status.textContent = `Enviando ${index + 1} de ${files.length} — ${file.name}…`;
                    try {
                        startMs = await uploadLayer(file, startMs);
                    } catch (error) {
                        failures.push(`${file.name}: ${error.message}`);
                    }
                }
                if (failures.length) {
                    const completed = files.length - failures.length;
                    status.textContent = `${completed} de ${files.length} enviados. ${failures.join(' ')}`;
                } else if (dialog.open) {
                    dialog.close();
                }
            } finally {
                field.value = '';
                field.disabled = false;
            }
        };
        upload.onchange = async () => {
            const files = [...upload.files];
            upload.disabled = true;
            const headers = {'X-CSRFToken': csrf, 'X-Requested-With': 'XMLHttpRequest'};
            const failures = [];
            for (const file of files) {
                status.textContent = `Enviando ${file.name}…`;
                try {
                    let result;
                    if (directUpload) {
                        const presign = await request(presignUrl, {
                            method: 'POST', headers: {...headers, 'Content-Type': 'application/json'},
                            body: JSON.stringify({filename: file.name, size: file.size, content_type: file.type}),
                        });
                        result = await root.ConnectS3Upload.transfer(file, presign, {csrfToken: csrf,
                            onStatus: message => { status.textContent = message; },
                            onProgress: percent => { status.textContent = `Enviando ${file.name} (${percent}%)`; },
                        });
                    } else {
                        const body = new FormData();
                        body.append('file', file);
                        result = await request(uploadUrl, {method: 'POST', headers, body});
                    }
                    const item = result.items?.[0] || result;
                    if (item.id != null && !pending.some(entry => String(entry.id) === String(item.id))) {
                        pending.push({id: item.id, name: file.name});
                        savePending();
                    }
                } catch (error) {
                    failures.push(`${file.name} — ${error.message}`);
                }
                if (dialog.open && tab === 'library') refresh();
            }
            status.textContent = failures.join(' · ') || 'Vídeo enviado. Ele será adicionado após o processamento.';
            upload.value = '';
            upload.disabled = false;
            checkPending();
        };
        root.addEventListener('labareda:upload-resumed', event => {
            const item = event.detail.items?.[0] || event.detail;
            if (item.id == null || pending.some(entry => String(entry.id) === String(item.id))) return;
            pending.push({id: item.id, name: item.name});
            savePending();
            checkPending();
            if (dialog.open && tab === 'library') refresh();
        });
        checkPending();
        return {open};
    }

    root.ConnectEditorMedia = {bind};
})(window);

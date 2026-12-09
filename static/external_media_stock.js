(function (root) {
    'use strict';

    const stages = {
        validating: 'Validando mídia…', download: 'Preparando arquivo original…',
        proxy: 'Gerando prévia…', captions: 'Preparando legendas…',
        timeline: 'Adicionando à timeline…', ready: 'Adicionado à timeline.',
    };

    function create(panel, options) {
        const form = panel.querySelector('form');
        const field = name => form.elements.namedItem(name);
        const grid = panel.querySelector('[data-stock-results]');
        const message = panel.querySelector('[data-stock-message]');
        const more = panel.querySelector('[data-stock-more]');
        const attribution = panel.querySelector('[data-stock-attribution]');
        const tasks = options.dialog.querySelector('[data-stock-imports]');
        let generation = 0, searchTimer, controller, cursor = '', initialized = false;
        let previewRequest = 0, activeVideo = null, currentPoll = null, pollTimer;
        let active = false, providerKnown = false, displayed = new Set(), pendingImports = false;
        let importOverlayDismissed = false;
        const observedImports = new Set();
        let latestImports = [];
        const submitted = new Map();
        const filterNames = ['provider', 'kind', 'orientation', 'resolution', 'min_seconds', 'max_seconds'];
        const filterPanel = panel.querySelector('.editor-stock-filters');
        let appliedFilters = Object.fromEntries(filterNames.map(name => [name, field(name).value]));

        function stopPreview() {
            previewRequest++;
            if (!activeVideo) return;
            activeVideo.pause();
            activeVideo.removeAttribute('src');
            activeVideo.load();
            activeVideo.remove();
            activeVideo = null;
        }

        function refreshProviders(providers) {
            const select = field('provider');
            const value = select.value;
            select.replaceChildren(new Option('Todos os fornecedores', ''));
            for (const provider of providers) {
                const option = new Option(provider.name, provider.code);
                option.disabled = !provider.kinds.includes(field('kind').value);
                select.add(option);
            }
            if ([...select.options].some(option => option.value === value && !option.disabled)) select.value = value;
            attribution.querySelectorAll('[data-provider]').forEach(link => {
                link.hidden = !providers.some(provider => provider.code === link.dataset.provider);
            });
            providerKnown = true;
        }

        function button(text, className) {
            const node = document.createElement('button');
            node.type = 'button';
            node.className = 'media-btn ' + className;
            node.textContent = text;
            return node;
        }

        async function play(item, cell, trigger) {
            stopPreview();
            const version = previewRequest;
            trigger.disabled = true;
            try {
                const endpoint = new URL(options.preview, location.href);
                endpoint.searchParams.set('asset', item.token);
                const {preview: url} = await options.request(endpoint);
                if (version !== previewRequest || !active || !cell.isConnected) return;
                const video = document.createElement('video');
                video.controls = true;
                video.playsInline = true;
                video.preload = 'metadata';
                video.setAttribute('aria-label', `Prévia de ${item.title}`);
                video.onerror = () => { message.textContent = 'O fornecedor não conseguiu reproduzir a prévia.'; };
                activeVideo = video;
                options.pauseEditor();
                cell.append(video);
                video.src = url;
                video.play().catch(() => {});
            } catch (error) {
                if (version === previewRequest) message.textContent = error.message;
            } finally { trigger.disabled = false; }
        }

        function showResult(item) {
            const identity = `${item.provider}:${item.id}`;
            if (displayed.has(identity)) return;
            displayed.add(identity);
            const card = document.createElement('article');
            card.className = 'editor-stock-card';
            const visual = document.createElement('div');
            visual.className = 'editor-stock-card__visual';
            if (item.thumbnail) {
                const img = new Image();
                img.loading = 'lazy';
                img.alt = '';
                img.referrerPolicy = 'no-referrer';
                img.src = item.thumbnail;
                visual.append(img);
            }
            const title = document.createElement('strong');
            title.textContent = item.title;
            title.title = item.title;
            const source = document.createElement('a');
            source.href = item.source;
            source.target = '_blank';
            source.rel = 'noopener noreferrer';
            source.textContent = item.author_url ? item.provider_name : [item.author, item.provider_name].filter(Boolean).join(' · ');
            const credit = document.createElement('div');
            credit.className = 'editor-stock-credit';
            if (item.author && item.author_url) {
                const author = source.cloneNode();
                author.href = item.author_url;
                author.textContent = item.author;
                credit.append(author, ' · ');
            }
            credit.append(source);
            const details = document.createElement('small');
            const resolution = item.width && item.height ? `${item.width} × ${item.height}` : '';
            details.textContent = [resolution, item.duration ? `${Number(item.duration.toFixed(1))} s` : ''].filter(Boolean).join(' · ');
            const controls = document.createElement('div');
            controls.className = 'editor-stock-card__actions';
            if (item.kind === 'video') {
                const preview = button('Ver prévia', 'media-muted');
                preview.onclick = () => play(item, visual, preview);
                controls.append(preview);
            }
            const add = button('Importar', 'media-primary');
            add.setAttribute('aria-label', `Importar ${item.title}`);
            add.onclick = async () => {
                add.disabled = true;
                const target = options.target(), position = Math.round(options.position());
                const retryKey = `${identity}:${target}:${position}`;
                const requestId = submitted.get(retryKey) || root.ConnectEditorPersistence.operationId();
                submitted.set(retryKey, requestId);
                try {
                    await options.beforeImport();
                    const {import: job} = await options.request(options.imports, {
                        method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRFToken': options.csrf},
                        body: JSON.stringify({
                            request_id: requestId, asset: item.token, target, position_ms: position,
                        }),
                    });
                    submitted.delete(retryKey);
                    importOverlayDismissed = false;
                    observedImports.add(job.id);
                    report([job]);
                    poll();
                } catch (error) {
                    if (error.status && error.status < 500) submitted.delete(retryKey);
                    message.textContent = error.message;
                } finally { add.disabled = false; }
            };
            controls.append(add);
            card.append(visual, title, credit, details, controls);
            grid.append(card);
        }

        async function search(append = false) {
            if (!active) return;
            initialized = true;
            clearTimeout(searchTimer);
            const requestGeneration = ++generation;
            stopPreview();
            controller?.abort();
            controller = new AbortController();
            if (!append) {
                grid.replaceChildren();
                displayed = new Set();
                cursor = '';
            }
            more.hidden = true;
            message.textContent = 'Buscando mídias…';
            const url = new URL(options.search, location.href);
            const params = new FormData(form);
            for (const name of filterNames) {
                if (appliedFilters[name] && !(appliedFilters.kind === 'image' && ['min_seconds', 'max_seconds'].includes(name))) params.set(name, appliedFilters[name]);
                else params.delete(name);
            }
            if (append && cursor) params.set('cursor', cursor);
            url.search = new URLSearchParams(params).toString();
            try {
                const data = await options.request(url, {signal: controller.signal});
                if (requestGeneration !== generation || !active) return;
                refreshProviders(data.providers);
                data.items.forEach(showResult);
                cursor = data.next_cursor;
                more.hidden = !cursor;
                message.textContent = data.unavailable.length
                    ? `Indisponível no momento: ${data.unavailable.join(', ')}.`
                    : !data.providers.length ? 'Nenhum fornecedor disponível.'
                    : grid.children.length ? '' : 'Nenhuma mídia encontrada.';
            } catch (error) {
                if (requestGeneration === generation && error.name !== 'AbortError') message.textContent = error.message;
                if (append && cursor && requestGeneration === generation) more.hidden = false;
            }
        }

        form.onsubmit = event => { event.preventDefault(); search(); };
        function updateFilterCount() {
            const count = ['provider', 'orientation', 'resolution', 'min_seconds', 'max_seconds']
                .filter(name => field(name).value && !field(name).disabled).length + (field('kind').value !== 'video' ? 1 : 0);
            const badge = panel.querySelector('[data-stock-filter-count]');
            badge.textContent = count;
            badge.hidden = !count;
        }
        panel.querySelector('[data-stock-clear]').onclick = () => {
            for (const name of ['provider', 'orientation', 'resolution', 'min_seconds', 'max_seconds']) field(name).value = '';
            field('kind').value = 'video';
            for (const name of ['min_seconds', 'max_seconds']) {
                field(name).disabled = false;
                field(name).closest('label').hidden = false;
            }
        };
        panel.querySelector('[data-stock-apply]').onclick = () => {
            appliedFilters = Object.fromEntries(filterNames.map(name => [name, field(name).value]));
            updateFilterCount();
            filterPanel.open = false;
            search();
        };
        field('q').oninput = () => {
            ++generation;
            controller?.abort();
            stopPreview();
            grid.replaceChildren();
            more.hidden = true;
            message.textContent = '';
            clearTimeout(searchTimer);
            searchTimer = setTimeout(() => search(), 800);
        };
        form.onchange = event => {
            if (event.target === field('q')) return;
            const video = field('kind').value === 'video';
            if (!video && field('provider').value === 'coverr') field('provider').value = '';
            for (const name of ['min_seconds', 'max_seconds']) {
                field(name).disabled = !video;
                field(name).closest('label').hidden = !video;
            }
        };
        document.addEventListener('click', event => {
            if (filterPanel.open && !filterPanel.contains(event.target)) filterPanel.open = false;
        });
        filterPanel.addEventListener('toggle', () => {
            if (!filterPanel.open) {
                for (const name of filterNames) field(name).value = appliedFilters[name];
                const video = field('kind').value === 'video';
                for (const name of ['min_seconds', 'max_seconds']) {
                    field(name).disabled = !video;
                    field(name).closest('label').hidden = !video;
                }
                updateFilterCount();
            }
        });
        more.onclick = () => search(true);

        function report(jobs) {
            latestImports = jobs;
            for (const job of jobs) {
                if (['queued', 'running'].includes(job.status)) observedImports.add(job.id);
            }
            pendingImports = jobs.some(job => ['queued', 'running'].includes(job.status));
            if (!tasks) return;
            tasks.replaceChildren();
            const showOverlay = pendingImports && !importOverlayDismissed;
            const visibleJobs = jobs.filter(job => ['queued', 'running'].includes(job.status)
                || job.status === 'error' && observedImports.has(job.id));
            for (const job of jobs) if (job.status === 'ready') observedImports.delete(job.id);
            tasks.hidden = !visibleJobs.length || (!showOverlay && !active);
            tasks.classList.toggle('is-loading-overlay', showOverlay);
            const content = document.createElement('div');
            content.className = showOverlay ? 'editor-stock-import-overlay__card' : 'editor-stock-import-status';
            if (showOverlay) {
                const icon = document.createElement('span');
                icon.className = 'editor-stock-import-overlay__spinner';
                icon.setAttribute('aria-hidden', 'true');
                const title = document.createElement('strong');
                title.textContent = 'Preparando mídia';
                content.append(icon, title);
            }
            for (const job of (showOverlay ? visibleJobs.filter(item => ['queued', 'running'].includes(item.status)) : visibleJobs).slice(0, 5)) {
                const line = document.createElement('p');
                line.textContent = job.status === 'error' ? job.error : job.status === 'queued' ? 'Importação na fila…'
                    : stages[job.stage] || 'Importando…';
                if (job.status === 'error') {
                    const retry = button('Tentar novamente', 'media-muted');
                    retry.onclick = async () => {
                        retry.disabled = true;
                        try {
                            const {import: updated} = await options.request(options.imports, {
                                method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRFToken': options.csrf},
                                body: JSON.stringify({action: 'retry', request_id: job.request_id}),
                            });
                            importOverlayDismissed = false;
                            report([updated]);
                            poll();
                        } catch (error) {
                            message.textContent = error.message;
                            retry.disabled = false;
                        }
                    };
                    line.append(' ', retry);
                }
                if (job.credit?.source) {
                    const credit = document.createElement('a');
                    credit.href = job.credit.source;
                    credit.target = '_blank';
                    credit.rel = 'noopener noreferrer';
                    credit.textContent = [job.credit.author, job.credit.attribution].filter(Boolean).join(' · ');
                    line.append(' ', credit);
                }
                if (job.status === 'running') {
                    const bar = document.createElement('progress');
                    bar.setAttribute('aria-label', 'Progresso da importação');
                    bar.max = 100;
                    bar.value = job.progress;
                    line.append(bar);
                }
                content.append(line);
            }
            if (showOverlay) {
                const dismiss = button('Continuar editando', 'media-muted');
                dismiss.onclick = () => { importOverlayDismissed = true; report(jobs); };
                content.append(dismiss);
            } else if (!pendingImports) {
                importOverlayDismissed = false;
            }
            tasks.append(content);
        }

        async function poll() {
            if (currentPoll) return currentPoll;
            clearTimeout(pollTimer);
            currentPoll = (async () => {
                let again = false, delay = 1800;
                try {
                    const url = new URL(options.imports, location.href);
                    url.searchParams.set('version', String(options.version()));
                    const data = await options.request(url);
                    if (data.timeline && !options.apply(data)) again = true;
                    report(data.imports);
                    again ||= pendingImports;
                } catch (error) {
                    if (active) message.textContent = error.message;
                    again = pendingImports && ![401, 403].includes(error.status);
                    delay = 5000;
                } finally {
                    currentPoll = null;
                    if (again) pollTimer = setTimeout(poll, delay);
                }
            })();
            return currentPoll;
        }

        return {
            show() {
                active = true;
                report(latestImports);
                if (!initialized || !providerKnown || !grid.children.length) search();
                poll();
            },
            hide() {
                active = false;
                report(latestImports);
                clearTimeout(searchTimer);
                controller?.abort();
                ++generation;
                stopPreview();
            },
            poll,
        };
    }

    root.ConnectStockMedia = {create};
})(window);

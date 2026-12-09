(function () {
    const categories = {
        music: {'Cinematográficas':'cinematic', 'Emocionais':'emotional', 'Épicas':'epic', 'Inspiradoras':'inspiring', 'Instrumentais':'instrumental', Piano:'piano', 'Acústicas':'acoustic', Ambiente:'ambient', Suspense:'suspense', Alegres:'happy', 'Adoração':'worship', Motivacionais:'motivational'},
        sfx: {Impactos:'impact', Whooshes:'whoosh', 'Transições':'transition', Risers:'riser', 'Ambientes naturais':'nature ambience', Vinhetas:'stinger', 'Efeitos cinematográficos':'cinematic sound effect', 'Efeitos digitais':'digital sound effect', 'Sons de interface':'UI sound'},
    };
    const providers = {jamendo:'Jamendo', openverse:'Openverse', freesound:'Freesound'};
    const stages = {validating:'Preparando importação…', download:'Baixando áudio…', processing:'Processando áudio…', saving:'Salvando na biblioteca…', inserting:'Adicionando à timeline…'};
    const active = job => ['queued', 'running'].includes(job?.status);

    function bind(panel, modal, options) {
        const find = key => panel.querySelector('[data-audio-' + key + ']');
        const form = find('search'), rows = find('results'), message = find('message');
        const more = find('more'), retry = find('retry'), jobMessage = find('import-message');
        const overlay = modal.querySelector('[data-audio-overlay]');
        const stage = modal.querySelector('[data-audio-stage]');
        const audio = new Audio();
        audio.preload = 'none';
        let player, cursor, criteria, controller, loaded, timer, job, pending, dismissed;
        let appliedFilters = {provider:'', kind:''};
        let importRequest = null;
        let importGeneration = 0;

        const button = (label, action) => {
            const node = document.createElement('button');
            node.type = 'button';
            node.className = 'media-btn media-muted';
            node.textContent = label;
            node.onclick = action;
            return node;
        };

        async function request(url, init) {
            const response = await fetch(url, {cache:'no-store', ...init});
            const data = await response.json();
            if (!response.ok) throw new Error(data.error || 'O banco de áudios está indisponível.');
            return data;
        }

        function stop() {
            if (!player) return;
            const previous = player;
            player = null;
            audio.pause();
            audio.removeAttribute('src');
            audio.load();
            previous.play.textContent = 'Ouvir';
            previous.seek.hidden = true;
        }

        function renderItem(item) {
            const row = document.createElement('article');
            row.className = 'audio-result';
            const title = document.createElement('strong');
            title.textContent = item.title || 'Áudio sem título';
            const meta = document.createElement('small');
            meta.textContent = [item.author, providers[item.provider], item.kind === 'sfx' ? 'Efeito' : 'Música',
                item.duration ? Number(item.duration.toFixed(1)) + ' s' : ''].filter(Boolean).join(' · ');
            const seek = document.createElement('input');
            seek.type = 'range';
            seek.min = 0;
            seek.value = 0;
            seek.step = 0.05;
            seek.hidden = true;
            seek.setAttribute('aria-label', 'Posição da prévia');
            seek.oninput = () => { if (Number.isFinite(audio.duration)) audio.currentTime = Number(seek.value); };
            const play = button('Ouvir', async () => {
                try {
                    if (player?.play === play && !audio.paused) { audio.pause(); return; }
                    if (player?.play !== play) {
                        stop();
                        player = {play, seek};
                        audio.src = item.preview;
                    }
                    options.pauseEditor();
                    await audio.play();
                } catch {
                    if (player?.play === play) message.textContent = 'Não foi possível reproduzir a prévia.';
                }
            });
            play.disabled = !item.preview;
            const footer = document.createElement('footer');
            const add = button('Adicionar à timeline', () => {
                if (pending || active(job)) return;
                confirmation.hidden = !confirmation.hidden;
            });
            add.disabled = !item.can_import;
            const confirmation = document.createElement('div');
            confirmation.className = 'audio-confirm';
            confirmation.hidden = true;
            const label = document.createElement('label');
            const checkbox = document.createElement('input');
            checkbox.type = 'checkbox';
            label.append(checkbox, ' Confirmo que esta licença permite o uso no meu vídeo.');
            const confirm = button('Importar', () => {
                if (checkbox.checked) submitImport(importRequest ||= {
                    asset:item.token, position_ms:options.position(), request_id:crypto.randomUUID(), license_confirmed:true,
                });
            });
            confirm.disabled = true;
            checkbox.onchange = () => { confirm.disabled = !checkbox.checked; };
            confirmation.append(label, confirm);
            footer.append(play, add);
            for (const [url, label] of [[item.license_url, 'Licença'], [item.source, 'Origem']]) {
                if (!/^https?:\/\//i.test(url)) continue;
                const link = document.createElement('a');
                link.href = url;
                link.target = '_blank';
                link.rel = 'noopener noreferrer';
                link.textContent = label;
                footer.append(link);
            }
            if (item.attribution) {
                const details = document.createElement('details');
                const summary = document.createElement('summary');
                summary.textContent = 'Atribuição';
                const credit = document.createElement('small');
                credit.textContent = item.attribution;
                details.append(summary, credit);
                footer.append(details);
            }
            if (!item.can_import) {
                const unavailable = document.createElement('small');
                unavailable.textContent = item.provider === 'freesound' ? 'Original indisponível. Verifique a autorização Freesound.' : 'Original indisponível para importação.';
                row.append(title, meta, unavailable, footer, seek);
            } else row.append(title, meta, footer, seek, confirmation);
            rows.append(row);
        }

        audio.onplay = () => { if (player) player.play.textContent = 'Pausar'; };
        audio.onpause = () => { if (player) player.play.textContent = 'Ouvir'; };
        audio.onended = stop;
        audio.ontimeupdate = () => {
            if (!player || !Number.isFinite(audio.duration)) return;
            player.seek.max = audio.duration;
            player.seek.value = audio.currentTime;
            player.seek.hidden = false;
        };

        async function search(append = false) {
            controller?.abort();
            const current = new AbortController();
            controller = current;
            if (!append) {
                stop();
                criteria = new URLSearchParams(new FormData(form));
                criteria.set('provider', appliedFilters.provider);
                criteria.set('kind', appliedFilters.kind);
                rows.replaceChildren();
                cursor = null;
            }
            const params = new URLSearchParams(criteria);
            if (append && cursor) params.set('cursor', cursor);
            more.disabled = true;
            message.textContent = 'Buscando áudios…';
            try {
                const result = await request(panel.dataset.search + '?' + params, {signal:current.signal});
                if (controller !== current) return;
                result.items.forEach(renderItem);
                cursor = result.next_cursor;
                more.hidden = !cursor;
                const unavailable = result.unavailable.map(code => providers[code]).join(', ');
                message.textContent = [rows.children.length ? '' : 'Nenhum áudio encontrado.',
                    unavailable ? 'Indisponíveis no momento: ' + unavailable : ''].filter(Boolean).join(' ');
            } catch (error) {
                if (error.name !== 'AbortError') message.textContent = error.message;
            } finally {
                if (controller === current) more.disabled = false;
            }
        }

        function updateJob(current, data) {
            job = current;
            overlay.hidden = dismissed || !(pending || active(job));
            stage.textContent = stages[job?.stage] || 'Preparando importação…';
            retry.hidden = job?.status !== 'error';
            jobMessage.textContent = job?.error || (job?.status === 'ready' ? 'Áudio adicionado à timeline.' : active(job) ? stage.textContent : '');
            if (job?.status === 'ready' && data?.timeline) options.apply(data);
        }

        async function poll() {
            clearTimeout(timer);
            const generation = importGeneration;
            try {
                const data = await request(panel.dataset.imports);
                if (!pending && generation === importGeneration) updateJob(data.imports[0], data);
            } catch {
                jobMessage.textContent = 'Não foi possível atualizar a importação.';
                if (active(job)) stage.textContent = 'Reconectando…';
            }
            if (active(job)) timer = setTimeout(poll, 2500);
        }

        async function submitImport(payload) {
            if (pending || active(job)) return;
            ++importGeneration;
            pending = true;
            dismissed = false;
            stop();
            updateJob(null);
            try {
                await options.flush();
                const data = await request(panel.dataset.imports, {
                    method:'POST', headers:{'Content-Type':'application/json','X-CSRFToken':options.csrf},
                    body:JSON.stringify(payload),
                });
                importRequest = null;
                pending = false;
                updateJob(data.import);
                poll();
            } catch (error) {
                pending = false;
                updateJob(null);
                jobMessage.textContent = error.message;
                if (error instanceof SyntaxError || error instanceof TypeError) return;
                importRequest = null;
                poll();
            }
        }

        modal.querySelector('[data-audio-dismiss]').onclick = () => {
            dismissed = true;
            overlay.hidden = true;
            options.close();
        };
        retry.onclick = () => submitImport({action:'retry', request_id:job.request_id});
        form.onsubmit = event => { event.preventDefault(); loaded = true; search(); };
        const filters = find('filters');
        const filterCount = find('filter-count');
        function updateFilterCount() {
            const count = Number(Boolean(appliedFilters.provider)) + Number(Boolean(appliedFilters.kind));
            filterCount.hidden = count === 0;
            filterCount.textContent = count || '';
        }
        find('apply').onclick = () => {
            appliedFilters = {provider:form.elements.provider.value, kind:form.elements.kind.value};
            updateFilterCount();
            filters.open = false;
            loaded = true;
            search();
        };
        find('clear').onclick = () => {
            form.elements.provider.value = '';
            form.elements.kind.value = '';
            appliedFilters = {provider:'', kind:''};
            updateFilterCount();
            filters.open = false;
            loaded = true;
            search();
        };
        document.addEventListener('click', event => {
            if (filters.open && !filters.contains(event.target)) filters.open = false;
        });
        filters.addEventListener('keydown', event => {
            if (event.key === 'Escape' && filters.open) {
                filters.open = false;
                filters.querySelector('summary').focus();
            }
        });
        more.onclick = () => search(true);
        for (const [kind, entries] of Object.entries(categories)) {
            for (const [name, term] of Object.entries(entries)) {
                const categoryButton = button(name, () => {
                    form.elements.q.value = term;
                    form.elements.kind.value = kind;
                    appliedFilters.kind = kind;
                    updateFilterCount();
                    find('categories').querySelectorAll('button').forEach(item => item.classList.remove('is-active'));
                    categoryButton.classList.add('is-active');
                    loaded = true;
                    search();
                });
                find('categories').append(categoryButton);
            }
        }
        return {stop, open() { if (!loaded) { loaded = true; search(); } poll(); }};
    }

    window.ConnectAudioCatalog = {bind};
}());

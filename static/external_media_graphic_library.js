(function (root) {
    'use strict';
    const {element, button, field, GROUP} = root.ConnectTextGraphics;

    function create(dialog, options) {
        const title = dialog.querySelector('h2'), content = dialog.querySelector('[data-library-content]');
        const status = dialog.querySelector('[data-library-status]');
        const faces = new Map([400, 600, 700].map(weight => [`montserrat-${weight}`, {family: 'Montserrat', weight}]));
        const loaded = new Map(), googleSamples = new Map(), descriptions = new Map();
        let requestVersion = 0, member = '', selected = null, applyFace = null;
        let favorites = [], recent = [], previousFocus = null, uploadInProgress = false;
        let fontSource = 'library', fontFilter = 'all', fontQuery = '', presetQuery = '', presetKind = '';

        function preferences() {
            const key = `connect.graphic-fonts.${member}`;
            try {
                const values = JSON.parse(localStorage.getItem(key) || '{}');
                favorites = Array.isArray(values.favorites) ? values.favorites : [];
                recent = Array.isArray(values.recent) ? values.recent : [];
            } catch (_) { favorites = []; recent = []; }
        }
        function remember() {
            try { localStorage.setItem(`connect.graphic-fonts.${member}`, JSON.stringify({favorites, recent})); } catch (_) { /* Private storage is optional. */ }
        }

        function open(name) {
            if (!dialog.open) {
                previousFocus = document.activeElement;
                dialog.showModal();
            }
            title.textContent = name;
            dialog.classList.toggle('is-font-library', name === 'Biblioteca de fontes');
            dialog.classList.toggle('is-font-upload', name === 'Enviar fonte');
            dialog.classList.toggle('is-preset-form', ['Salvar como preset', 'Editar preset'].includes(name));
            dialog.querySelector('[data-library-description]').textContent = name === 'Biblioteca de fontes' ? 'Encontre a fonte certa para o seu texto.' : name === 'Enviar fonte' ? 'Adicione fontes à sua biblioteca para usar nos seus vídeos.' : name === 'Presets de texto' ? 'Reutilize estilos e composições de texto.' : ['Salvar como preset', 'Editar preset'].includes(name) ? 'Organize suas criações para usar novamente quando quiser.' : '';
            content.replaceChildren();
            status.textContent = '';
        }
        dialog.querySelector('[data-library-close]').onclick = () => dialog.close();
        dialog.addEventListener('cancel', event => { if (uploadInProgress) event.preventDefault(); });
        dialog.addEventListener('close', () => {
            requestVersion += 1;
            previousFocus?.focus();
        });

        async function request(url, data) {
            const headers = {'X-CSRFToken': options.csrf, 'X-Requested-With': 'XMLHttpRequest'};
            if (data && !(data instanceof FormData)) headers['Content-Type'] = 'application/json';
            const response = await fetch(url, data ? {
                method: 'POST', headers, body: data instanceof FormData ? data : JSON.stringify(data),
            } : {headers});
            let payload;
            try { payload = await response.json(); }
            catch (_) { throw new Error('A biblioteca está indisponível.'); }
            if (!response.ok) throw new Error(payload.error || 'A operação não pôde ser concluída.');
            return payload;
        }

        function busy(action) {
            return async event => {
                const control = event.currentTarget;
                if (control.disabled) return;
                control.disabled = true;
                status.textContent = '';
                try { await action(); }
                catch (error) { status.textContent = error.message; }
                finally { control.disabled = false; }
            };
        }

        function search(value, onChange) {
            const input = element('input', 'preview-input graphic-search');
            input.type = 'search';
            input.placeholder = 'Pesquisar';
            input.setAttribute('aria-label', 'Pesquisar na biblioteca');
            input.value = value;
            let timer;
            input.oninput = () => {
                clearTimeout(timer);
                timer = setTimeout(() => { if (input.isConnected) onChange(input.value); }, 230);
            };
            return input;
        }

        function sampleFont(face, sample) {
            const family = `connect-graphic-${face.id}`;
            if (!loaded.has(face.id)) {
                const font = new FontFace(family, `url("${face.url}")`);
                const pending = font.load().then(value => {
                    document.fonts.add(value);
                    if (loaded.size > 32) {
                        const [key, entry] = loaded.entries().next().value;
                        loaded.delete(key);
                        entry.then(old => document.fonts.delete(old), () => {});
                    }
                    return value;
                });
                loaded.set(face.id, pending);
            }
            loaded.get(face.id).then(() => { sample.style.fontFamily = family; })
                .catch(() => { loaded.delete(face.id); sample.textContent = 'Amostra indisponível.'; });
        }

        function sampleGoogle(family, variant, sample) {
            const italic = variant.includes('italic') ? 1 : 0;
            const weight = parseInt(variant, 10) || 400;
            const params = new URLSearchParams({
                family: `${family}:ital,wght@${italic},${weight}`, text: sample.textContent, display: 'swap',
            });
            const key = params.toString();
            if (!googleSamples.has(key)) {
                const link = element('link');
                link.rel = 'stylesheet';
                link.href = `https://fonts.googleapis.com/css2?${key}`;
                document.head.append(link);
                googleSamples.set(key, link);
                if (googleSamples.size > 8) {
                    const [oldKey, old] = googleSamples.entries().next().value;
                    old.remove();
                    googleSamples.delete(oldKey);
                }
            }
            sample.style.fontFamily = JSON.stringify(family);
            sample.style.fontStyle = italic ? 'italic' : 'normal';
            sample.style.fontWeight = weight;
        }

        function useFace(face) {
            faces.set(face.id, face);
            recent = [face.id, ...recent.filter(id => id !== face.id)].slice(0, 20);
            remember();
            applyFace?.(face);
            dialog.close();
        }

        async function showFontsResults(result) {
            const version = ++requestVersion;
            result.replaceChildren();
            status.textContent = 'Carregando fontes…';
            const url = new URL(options.fonts, location.href);
            url.searchParams.set('q', fontQuery);
            if (fontSource === 'google') url.searchParams.set('source', 'google');
            try {
                const data = await request(url);
                if (version !== requestVersion) return;
                status.textContent = '';
                if (fontSource === 'google') {
                    if (!data.configured) status.textContent = 'O catálogo do Google Fonts precisa ser configurado.';
                    for (const family of data.families) {
                        const row = element('article', 'graphic-library-row graphic-font-row');
                        const variant = element('select', 'preview-input');
                        variant.setAttribute('aria-label', `Peso e estilo de ${family.family}`);
                        for (const name of family.variants) variant.add(new Option(name, name));
                        const sample = element('span', 'graphic-font-sample', 'Aa • Filadélfia');
                        variant.onchange = () => { sample.style.fontFamily = ''; };
                        const actions = element('div', 'graphic-actions');
                        actions.append(button('Ver amostra', () => sampleGoogle(family.family, variant.value, sample)),
                            button('Adicionar à biblioteca', busy(async () => {
                                const {font} = await request(options.fonts, {family: family.family, variant: variant.value});
                                if (applyFace) useFace(font);
                                else { fontSource = 'library'; fontQuery = family.family; fonts(); }
                            })));
                        const heading=element('div','graphic-font-heading');
                        heading.append(element('strong', '', family.family),variant);
                        row.append(heading, sample, actions);
                        result.append(row);
                    }
                } else {
                    member = data.member;
                    preferences();
                    for (const face of data.fonts) faces.set(face.id, face);
                    const groups = new Map();
                    for (const face of data.fonts) {
                        if (fontFilter === 'favorites' && !favorites.includes(face.id)) continue;
                        if (fontFilter === 'recent' && !recent.includes(face.id)) continue;
                        if (!groups.has(face.family)) groups.set(face.family, []);
                        groups.get(face.family).push(face);
                    }
                    if (!groups.size) status.textContent = 'Nenhuma fonte encontrada.';
                    const ranked = [...groups];
                    if (fontFilter === 'recent') ranked.sort(([, a], [, b]) => recent.indexOf(a[0].id) - recent.indexOf(b[0].id));
                    for (const [family, variants] of ranked) {
                        const row = element('article', 'graphic-library-row graphic-font-row');
                        const variant = element('select', 'preview-input');
                        variant.setAttribute('aria-label', `Peso e estilo de ${family}`);
                        for (const face of variants) variant.add(new Option(`${face.weight} · ${face.italic ? 'Itálico' : 'Normal'}`, face.id));
                        const savedFace = selected?.style?.font_face;
                        if (variants.some(face => face.id === savedFace)) variant.value = savedFace;
                        const sample = element('span', 'graphic-font-sample', 'Aa • Filadélfia');
                        const actions = element('div', 'graphic-actions');
                        const favorite = button('Favoritar', () => {
                            favorites = favorites.includes(variant.value) ? favorites.filter(id => id !== variant.value) : [...favorites, variant.value];
                            remember();
                            update();
                        });
                        const remove = button('Remover da biblioteca', busy(async () => {
                            if (!confirm('Remover esta fonte da biblioteca? Projetos e presets já salvos continuarão usando a versão original.')) return;
                            await request(options.fonts, {action: 'remove', id: variant.value});
                            await showFontsResults(result);
                        }));
                        function update() {
                            favorite.textContent = favorites.includes(variant.value) ? 'Remover favorito' : 'Favoritar';
                            remove.hidden = !faces.get(variant.value).removable;
                            sample.style.fontFamily = '';
                            sample.textContent = 'Aa • Filadélfia';
                        }
                        variant.onchange = update;
                        update();
                        actions.append(button('Ver amostra', () => sampleFont(faces.get(variant.value), sample)), favorite, remove);
                        if (applyFace) {const use=button('Usar fonte', () => useFace(faces.get(variant.value)));use.classList.add('graphic-font-use');actions.append(use)}
                        const heading=element('div','graphic-font-heading');
                        heading.append(element('strong', '', family),variant);
                        row.append(heading, sample, actions);
                        result.append(row);
                    }
                }
                if (!result.children.length && !status.textContent) status.textContent = 'Nenhuma fonte encontrada.';
            } catch (error) { if (version === requestVersion) status.textContent = error.message; }
        }

        function fonts(item = selected, callback = applyFace) {
            selected = item;
            applyFace = callback;
            open('Biblioteca de fontes');
            const actions = element('div', 'graphic-actions graphic-font-tabs');
            const results = element('div', 'graphic-library-results');
            const filter = element('select', 'preview-input graphic-font-filter');
            filter.setAttribute('aria-label', 'Filtrar fontes');
            for (const [id, name] of [['all', 'Todas'], ['favorites', 'Favoritas'], ['recent', 'Recentes']]) filter.add(new Option(name, id));
            filter.value = fontFilter;
            filter.hidden = fontSource !== 'library';
            filter.onchange = () => { fontFilter = filter.value; showFontsResults(results); };
            for (const [id, name] of [['library', 'Minha biblioteca'], ['google', 'Google Fonts']]) {
                const tab = button(name, () => { fontSource = id; fontQuery = ''; fonts(); });
                tab.setAttribute('aria-pressed', String(fontSource === id));
                actions.append(tab);
            }
            actions.append(button('Enviar fonte', upload));
            const filters=element('div','graphic-font-filters');
            const queryInput=search(fontQuery, query => { fontQuery = query; showFontsResults(results); });
            queryInput.placeholder='Buscar fonte pelo nome';
            filters.append(queryInput,filter);
            content.append(actions, filters, results);
            showFontsResults(results);
        }

        function upload() {
            ++requestVersion;
            open('Enviar fonte');
            const form = element('div', 'graphic-font-upload');
            const file = element('input', 'graphic-font-upload__input');
            file.type = 'file';
            file.accept = '.ttf,.otf,.woff,.woff2';
            file.multiple = true;
            file.setAttribute('aria-label', 'Arquivos de fontes');
            let pending = [], uploaded = [];
            const picker = element('label', 'graphic-font-upload__picker');
            const icon = element('span', 'graphic-font-upload__icon');
            icon.innerHTML = '<i class="fas fa-arrow-up-from-bracket" aria-hidden="true"></i>';
            const fileName = element('strong', '', 'Escolher arquivos de fonte');
            const fileHelp = element('span', 'graphic-font-upload__hint', 'Formatos aceitos: TTF, OTF, WOFF e WOFF2');
            const results = element('ul', 'graphic-font-upload__files');
            results.setAttribute('aria-label', 'Arquivos selecionados');
            results.setAttribute('aria-live', 'polite');
            picker.append(file, icon, fileName, fileHelp);
            function renderFiles() {
                const items = [...uploaded, ...pending];
                results.replaceChildren(...items.map(item => {
                    const row = element('li', 'graphic-font-upload__file');
                    row.append(element('span', '', item.file.name), element('span', '', item.error ? `Erro: ${item.error}` : item.done ? 'Enviada' : 'Aguardando'));
                    return row;
                }));
                fileName.textContent = items.length ? `${items.length} arquivo${items.length === 1 ? '' : 's'} selecionado${items.length === 1 ? '' : 's'}` : 'Escolher arquivos de fonte';
                fileHelp.textContent = items.length ? 'Clique para alterar a seleção' : 'Formatos aceitos: TTF, OTF, WOFF e WOFF2';
                picker.classList.toggle('has-file', Boolean(items.length));
            }
            const uploadClick = () => submit.onclick = submitUpload;
            file.addEventListener('change', () => {
                uploadClick();
                submit.textContent = 'Enviar fontes';
                pending = Array.from(file.files, selectedFile => ({file: selectedFile}));
                uploaded = [];
                renderFiles();
                status.textContent = '';
            });
            const license = element('input');
            license.type = 'checkbox';
            const label = element('label', 'graphic-font-upload__license');
            label.append(license, element('span', '', 'Tenho licença para compartilhar e renderizar todas as fontes selecionadas.'));
            const detailsLabel = element('label', 'graphic-font-upload__details');
            detailsLabel.append(element('span', '', 'Licença ou referência (opcional)'));
            const details = element('input', 'preview-input');
            details.placeholder = 'Ex.: link ou nome da licença';
            details.setAttribute('aria-label', 'Licença ou referência');
            detailsLabel.append(details);
            const actions = element('div', 'graphic-font-upload__actions');
            const back = button('Voltar', () => fonts());
            const submit = button('Enviar fontes', busy(async () => {
                if (!pending.length || !license.checked) throw new Error('Escolha os arquivos e confirme a licença de uso.');
                const originalCount = pending.length + uploaded.length;
                const close = dialog.querySelector('[data-library-close]');
                uploadInProgress = true;
                file.disabled = license.disabled = details.disabled = back.disabled = close.disabled = true;
                try {
                    let attempted = uploaded.length;
                    for (const item of [...pending]) {
                        status.textContent = `Enviando ${++attempted} de ${originalCount}…`;
                        const data = new FormData();
                        data.append('font', item.file);
                        data.append('license', 'confirmed');
                        data.append('license_details', details.value);
                        try {
                            const {font} = await request(options.fonts, data);
                            item.done = true; item.error = ''; item.font = font;
                            uploaded.push(item);
                            pending = pending.filter(value => value !== item);
                        } catch (error) { item.error = error.message; }
                        renderFiles();
                    }
                    if (pending.length) {
                        status.textContent = `${uploaded.length} enviada${uploaded.length === 1 ? '' : 's'}; ${pending.length} não enviada${pending.length === 1 ? '' : 's'}. Corrija a seleção ou tente novamente.`;
                        submit.textContent = 'Tentar novamente';
                    } else if (originalCount === 1 && applyFace) {
                        useFace(uploaded[0].font);
                    } else {
                        status.textContent = `${uploaded.length} fonte${uploaded.length === 1 ? '' : 's'} adicionada${uploaded.length === 1 ? '' : 's'} à biblioteca.`;
                        submit.textContent = 'Ver biblioteca';
                        submit.onclick = () => { fontSource = 'library'; fontQuery = ''; fonts(); };
                    }
                } finally {
                    uploadInProgress = false;
                    file.disabled = license.disabled = details.disabled = back.disabled = close.disabled = false;
                }
            }));
            const submitUpload = submit.onclick;
            submit.classList.add('graphic-font-upload__submit');
            actions.append(back, submit);
            form.append(picker, results, label, detailsLabel, actions);
            content.append(form);
        }

        function presetForm(item, existing = null) {
            ++requestVersion;
            open(existing ? 'Editar preset' : 'Salvar como preset');
            const data = {kind: item?.type === GROUP ? 'COMPOSITION' : 'STYLE', name: '', description: '', category: '', ...existing};
            const form = element('div', 'graphic-library-form graphic-preset-form');
            if (!existing && item?.type !== GROUP) {
                const kind = field(['kind', 'Tipo de preset', 'select', data.kind,
                    [['STYLE', 'Estilo de texto'], ['COMPOSITION', 'Composição de texto']]], data.kind, value => { data.kind = value; });
                const hint = element('small', 'graphic-preset-hint');
                const updateHint = () => { hint.textContent = data.kind === 'STYLE'
                    ? 'Salva a formatação para aplicar em outros textos.'
                    : 'Salva o texto e sua aparência para inserir novamente.'; };
                kind.querySelector('select').addEventListener('change', updateHint);
                updateHint();kind.append(hint);form.append(kind);
            }
            const labels = [
                ['name', 'Nome do preset', 120, 'Ex.: Título de destaque'],
                ['description', 'Descrição (opcional)', 500, 'Descreva quando usar este preset'],
                ['category', 'Categoria (opcional)', 80, 'Ex.: Títulos'],
            ];
            for (const [key, label, limit, placeholder] of labels) {
                const wrapper = element('label', 'graphic-field', label);
                const input = element(key === 'description' ? 'textarea' : 'input', 'preview-input');
                input.dataset.graphicField = key;
                if (key === 'description') input.rows = 3;
                else input.type = 'text';
                input.value = data[key] || '';input.maxLength = limit;input.placeholder = placeholder;
                input.addEventListener('input', () => { data[key] = input.value; });
                wrapper.append(input);form.append(wrapper);
            }
            const actions = element('div', 'graphic-preset-actions');
            const back = button('Voltar', () => presets(item));
            const save = button('Salvar', busy(async () => {
                if (!data.name.trim()) throw new Error('Informe o nome do preset.');
                await options.flush();
                await request(options.presets, {
                    action: existing ? 'edit' : 'create', id: existing?.id, kind: data.kind,
                    name: data.name, description: data.description, category: data.category,
                    project: options.project, overlay_id: item?.id,
                });
                presets(item);
            }));
            save.classList.add('graphic-preset-save');
            actions.append(back, save);form.append(actions);
            content.append(form);
        }

        async function presets(item = null, save = false) {
            if (save && item) return presetForm(item);
            open('Presets de texto');
            const version = ++requestVersion;
            const actions = element('div', 'graphic-actions'), result = element('div', 'graphic-library-results');
            const types = element('select', 'preview-input');
            types.setAttribute('aria-label', 'Tipo de preset');
            for (const [id, name] of [['', 'Todos os tipos'], ['STYLE', 'Estilos'], ['COMPOSITION', 'Composições']]) types.add(new Option(name, id));
            types.value = presetKind;
            if (item) actions.append(button('Salvar seleção como preset', () => presetForm(item)));
            content.append(actions, search(presetQuery, query => { presetQuery = query; draw(); }), types, result);
            const entries = [];
            function draw() {
                if (version !== requestVersion) return;
                const query = presetQuery.trim().toLocaleLowerCase('pt-BR');
                result.replaceChildren();
                for (const entry of entries) {
                    if ((presetKind && entry.kind !== presetKind) ||
                        ![entry.name, entry.description, entry.category].some(value => value.toLocaleLowerCase('pt-BR').includes(query))) continue;
                    const row = element('article', 'graphic-library-row');
                    const thumbnail = element('img', 'graphic-thumbnail');
                    thumbnail.src = entry.thumbnail;
                    thumbnail.alt = '';
                    thumbnail.loading = 'lazy';
                    row.append(thumbnail, element('strong', '', entry.name));
                    if (entry.category || entry.description) row.append(element('small', '', [entry.category, entry.description].filter(Boolean).join(' · ')));
                    const actions = element('div', 'graphic-actions');
                    const action = (name, label, extra = {}) => button(label, busy(async () => {
                        if (name === 'delete' && !confirm(`Excluir o preset “${entry.name}”?`)) return;
                        await options.flush();
                        await request(options.presets, {action: name, id: entry.id, ...extra});
                        await presets(item);
                    }));
                    if (entry.kind === 'COMPOSITION' || item?.type === 'TEXT' && options.canEdit(item)) {
                        actions.append(button(entry.kind === 'STYLE' ? 'Aplicar ao texto' : 'Inserir no cursor', busy(async () => {
                            await options.insert(entry, item);
                            dialog.close();
                        })));
                    }
                    actions.append(action('favorite', entry.favorite ? 'Remover favorito' : 'Favoritar'),
                        button('Editar', () => presetForm(item, entry)), action('duplicate', 'Duplicar'), action('delete', 'Excluir'));
                    if (item && (entry.kind === 'COMPOSITION' || item.type === 'TEXT')) {
                        actions.append(action('replace', 'Atualizar com a seleção', {project: options.project, overlay_id: item.id}));
                    }
                    row.append(actions);
                    result.append(row);
                }
                status.textContent = result.children.length ? '' : 'Nenhum preset encontrado.';
            }
            types.onchange = () => { presetKind = types.value; draw(); };
            status.textContent = 'Carregando presets…';
            try {
                const payload = await request(options.presets);
                entries.push(...payload.presets);
                draw();
            } catch (error) { if (version === requestVersion) status.textContent = error.message; }
        }

        function describeFace(id, {caption = false} = {}) {
            if (!caption && faces.has(id)) return Promise.resolve(faces.get(id));
            const key = caption ? `caption-${id}` : id;
            if (!descriptions.has(key)) {
                const url = new URL(options.fonts, location.href);
                url.searchParams.set('face', id);
                if (caption) url.searchParams.set('caption', '1');
                descriptions.set(key, request(url).then(({font}) => {
                    if (!caption) faces.set(id, font);
                    return font;
                }).finally(() => descriptions.delete(key)));
            }
            return descriptions.get(key);
        }

        return {fonts, presets, face: describeFace};
    }

    root.ConnectGraphicLibrary = {create};
})(globalThis);

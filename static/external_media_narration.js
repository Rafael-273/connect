/* The generation request runs independently of the editor's save queue. */
window.ConnectNarrationDialog = function ConnectNarrationDialog(dialog, {csrf, operationId, insert, insertError = () => '', hasVideo = () => true, stateChanged, pauseEditor, useAudioGraph = false}) {
    const find = selector => dialog.querySelector(selector);
    const all = selector => [...dialog.querySelectorAll(selector)];
    const script = find('#narration-script');
    const status = find('[data-narration-status]');
    const sample = find('[data-sample]');
    const audio = find('[data-result]');
    const previewVolume = find('[data-preview-volume]');
    const previewAudio = useAudioGraph ? new window.ConnectPreviewAudio(audio, {useAudioGraph: true, loop: false}) : null;
    const modelSelect = find('[data-model]');
    const preset = find('[data-preset]');
    const search = find('[data-search]');
    const favoriteIds = new Set();
    const pendingKey = 'connect:narration:' + dialog.dataset.library;
    const stages = ['script', 'voice', 'settings', 'preview', 'library'];
    const labels = {
        speed: 'Velocidade', stability: 'Estabilidade', similarity_boost: 'Similaridade',
        style: 'Intensidade de estilo',
    };
    const presets = {
        natural: {speed: 1, stability: .5, similarity_boost: .75, style: 0},
        cinematic: {speed: .9, stability: .4, similarity_boost: .75, style: .4},
        emotional: {speed: .95, stability: .3, similarity_boost: .75, style: .5},
        institutional: {speed: 1, stability: .75, similarity_boost: .8, style: .1},
        dynamic: {speed: 1.12, stability: .45, similarity_boost: .75, style: .3},
    };
    let stage = 'script';
    let flowStage = 'script';
    let enabled = false;
    let disabledReason = '';
    let characterLimit = 2000;
    let voice = null;
    let models = [];
    let modelConfig = {};
    let voiceMode = 'all';
    let voicePage = null;
    let voiceRequest = 0;
    let libraryPage = 0;
    let libraryRequest = 0;
    let moreLibrary = false;
    let selected = null;
    let groupId = null;
    let baseVersion = null;
    let replacement = null;
    let pending = null;
    let inserting = false;
    let viewRevision = 0;
    let voiceTimer;
    let modelRequest;

    const feedback = (message = '', error = false) => {
        status.textContent = message;
        status.dataset.error = String(error);
    };
    const api = async (url, body, timeout = 15000) => {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), timeout);
        const options = {credentials: 'same-origin', signal: controller.signal};
        if (body) Object.assign(options, {
            method: 'POST', body: JSON.stringify(body),
            headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf, 'X-Requested-With': 'XMLHttpRequest'},
        });
        let response, result;
        try {
            response = await fetch(url, options);
            result = await response.json();
        } finally {
            clearTimeout(timer);
        }
        if (!response.ok) {
            const error = new Error(result.error || 'Não foi possível concluir a solicitação.');
            error.confirmed = true;
            throw error;
        }
        return result;
    };
    const urlWith = (url, params) => url + '?' + new URLSearchParams(params);
    const duration = milliseconds => {
        const seconds = Math.max(0, Math.round(milliseconds / 1000));
        return Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0');
    };
    const textLength = () => [...script.value.trim()].length;
    const selectedModel = () => models.find(model => model.id === modelSelect.value);
    const maxCharacters = () => Math.min(characterLimit, selectedModel()?.max_characters || characterLimit);
    const estimatedTime = () => script.value.trim() ? script.value.trim().split(/\s+/).length / (145 * (modelConfig.speed || 1)) * 60000 : 0;
    const stopAudio = player => {
        player.pause();
        player.removeAttribute('src');
        player.load();
    };

    function updateSummary() {
        const count = textLength();
        const model = selectedModel();
        const factor = model?.credit_factor;
        const estimate = factor ? Math.ceil(count * factor).toLocaleString('pt-BR') + ' créditos estimados' : 'Estimativa de créditos indisponível';
        const summary = count.toLocaleString('pt-BR') + ' de ' + maxCharacters().toLocaleString('pt-BR') + ' caracteres · ' + duration(estimatedTime()) + ' estimados';
        find('[data-script-summary]').textContent = summary;
        find('[data-estimate]').textContent = [voice?.name || 'Escolha uma voz', model?.name || 'Escolha um modelo', summary, estimate].join(' · ');
        find('[data-generation-cost]').textContent = disabledReason || 'Uma nova geração pode consumir créditos adicionais da sua conta ElevenLabs.';
        find('[data-generate-audio]').disabled = Boolean(pending || !enabled || !voice || !model || !count || count > maxCharacters());
    }

    function show(target) {
        if (!stages.includes(target)) return;
        if (target !== 'voice' && !sample.hidden) {
            stopAudio(sample);
            sample.hidden = true;
        }
        if (target !== 'preview') audio.pause();
        if (target === 'library' && stage !== 'library') flowStage = stage;
        stage = target;
        all('[data-panel]').forEach(panel => panel.hidden = panel.dataset.panel !== stage);
        all('[data-step]').forEach(step => {
            if (step.dataset.step === stage) step.setAttribute('aria-current', 'step');
            else step.removeAttribute('aria-current');
        });
        all('[data-stage]').forEach(button => {
            if (button.dataset.stage === stage) button.setAttribute('aria-current', 'step');
            else button.removeAttribute('aria-current');
        });
        if (stage === 'voice') loadVoices();
        if (stage === 'settings') loadModels();
        if (stage === 'library') loadLibrary();
        if (stage === 'preview') renderPreview();
        find('.narration-body').scrollTop = 0;
    }

    function button(label, callback, selectedState) {
        const node = document.createElement('button');
        node.type = 'button';
        node.className = 'media-btn media-muted';
        node.textContent = label;
        node.addEventListener('click', callback);
        if (selectedState !== undefined) node.setAttribute('aria-pressed', String(selectedState));
        return node;
    }

    function modelFields(custom = null) {
        const model = selectedModel();
        const container = find('[data-model-fields]');
        container.replaceChildren();
        modelConfig = {};
        const fields = Object.entries(model?.fields || {});
        find('[data-advanced]').hidden = !fields.length;
        preset.disabled = !fields.length;
        fields.forEach(([name, [min, max, fallback]]) => {
            const expressive = model.expressive && name === 'stability';
            const label = document.createElement('label');
            label.className = 'narration-field';
            label.textContent = expressive ? 'Expressividade' : labels[name] || name;
            const input = document.createElement(expressive ? 'select' : 'input');
            if (expressive) {
                input.add(new Option('Criativa', '0'));
                input.add(new Option('Natural', '.5'));
                input.add(new Option('Estável', '1'));
            } else {
                input.type = 'number';
                input.min = min;
                input.max = max;
                input.step = '.01';
            }
            const config = presets[preset.value] || presets.natural;
            const expressiveValue = config.stability < .5 ? 0 : config.stability > .5 ? 1 : .5;
            const preferred = custom?.[name] ?? (expressive ? expressiveValue : config[name] ?? fallback);
            const value = Math.max(min, Math.min(max, preferred));
            input.value = expressive && value === .5 ? '.5' : String(value);
            modelConfig[name] = value;
            input.addEventListener('change', () => {
                const next = input.value === '' ? fallback : Number(input.value);
                modelConfig[name] = Math.max(min, Math.min(max, next));
                if (!expressive) input.value = modelConfig[name];
                preset.value = 'custom';
                updateSummary();
            });
            label.append(input);
            container.append(label);
        });
        updateSummary();
    }

    async function loadModels() {
        if (models.length) return;
        if (modelRequest) return modelRequest;
        modelRequest = (async () => {
            try {
                const data = await api(urlWith(dialog.dataset.catalog, {view: 'models'}));
                models = data.models;
                modelSelect.replaceChildren(...models.map(model => new Option(model.name, model.id)));
                if (models.some(model => model.id === data.default_model)) modelSelect.value = data.default_model;
                modelFields();
                if (!models.length) feedback('Nenhum modelo de narração está disponível nesta conta.', true);
            } catch (error) {
                if (stage === 'settings') feedback(error.message, true);
            } finally {
                modelRequest = null;
            }
        })();
        return modelRequest;
    }

    function selectVoice(item) {
        voice = item;
        find('[data-voice-selected]').textContent = item ? 'Voz selecionada · ' + item.name : 'Selecione uma voz';
        all('[data-select-voice]').forEach(node => {
            const active = node.dataset.selectVoice === item?.id;
            node.setAttribute('aria-pressed', String(active));
            node.textContent = active ? 'Selecionada' : 'Selecionar voz';
            node.closest('article')?.classList.toggle('is-selected', active);
        });
        updateSummary();
    }

    function voiceCard(item) {
        const row = document.createElement('article');
        row.className = 'narration-voice-card';
        row.classList.toggle('is-selected', voice?.id === item.id);
        const title = document.createElement('strong');
        title.textContent = item.name;
        const metadata = document.createElement('p');
        metadata.className = 'narration-voice-meta';
        const gender = {female: 'Feminino', male: 'Masculino', neutral: 'Neutro'};
        const languageNames = new Intl.DisplayNames(['pt-BR'], {type: 'language'});
        const languages = item.languages.map(language => {
            try { return languageNames.of(language) || language; } catch { return language; }
        });
        metadata.textContent = [gender[item.gender] || item.gender, languages.slice(0, 3).join(', '),
            languages.length > 3 ? '+' + (languages.length - 3) + ' idiomas' : ''].filter(Boolean).join(' · ');
        row.append(title, metadata);
        let description;
        if (item.description) {
            description = document.createElement('p');
            description.className = 'narration-voice-description';
            description.textContent = item.description;
            row.append(description);
        }
        const details = document.createElement('details');
        details.className = 'narration-voice-details';
        const summary = document.createElement('summary');
        summary.textContent = 'Detalhes da voz';
        const detailText = document.createElement('p');
        detailText.textContent = [languages.join(', '), item.accents.join(', '), item.characteristics.join(', ')].filter(Boolean).join(' · ');
        details.append(summary, detailText);
        if (detailText.textContent) row.append(details);
        const actions = document.createElement('div');
        actions.className = 'narration-actions';
        const active = voice?.id === item.id;
        const choose = button(active ? 'Selecionada' : 'Selecionar voz', () => selectVoice(item), active);
        choose.dataset.selectVoice = item.id;
        actions.append(choose);
        const playSample = url => {
            pauseEditor();
            sample.hidden = false;
            sample.src = url;
            sample.play().catch(() => { find('[data-voice-feedback]').textContent = 'Não foi possível iniciar a amostra. Use o player para tentar novamente.'; });
        };
        if (item.portuguese_preview_url) actions.append(button('Ouvir em português', () => playSample(item.portuguese_preview_url)));
        if (item.preview_url) actions.append(button(item.portuguese_preview_url ? 'Ouvir amostra original' : 'Ouvir amostra', () => playSample(item.preview_url)));
        const translate = button('Traduzir informações', async () => {
            translate.disabled = true;
            translate.textContent = 'Traduzindo…';
            try {
                const {translation} = await api(dialog.dataset.catalog, {action: 'translate_voice', voice_id: item.id}, 30000);
                if (typeof translation.name === 'string') title.textContent = translation.name;
                if (description && typeof translation.description === 'string') description.textContent = translation.description;
                const accents = Array.isArray(translation.accents) ? translation.accents.filter(value => typeof value === 'string') : item.accents;
                const characteristics = Array.isArray(translation.characteristics) ? translation.characteristics.filter(value => typeof value === 'string') : item.characteristics;
                detailText.textContent = [languages.join(', '), accents.join(', '), characteristics.join(', ')].filter(Boolean).join(' · ');
                translate.textContent = 'Traduzido';
            } catch (error) {
                feedback(error.message, true);
                translate.textContent = 'Traduzir informações';
                translate.disabled = false;
            }
        });
        actions.append(translate);
        const favorited = favoriteIds.has(item.id);
        const favorite = button(favorited ? 'Remover dos favoritos' : 'Favoritar', async () => {
            favorite.disabled = true;
            try {
                const add = !favoriteIds.has(item.id);
                await api(dialog.dataset.catalog, {voice_id: item.id, favorite: add});
                if (add) favoriteIds.add(item.id);
                else favoriteIds.delete(item.id);
                favorite.setAttribute('aria-pressed', String(add));
                favorite.textContent = add ? 'Remover dos favoritos' : 'Favoritar';
                if (!add && voiceMode === 'favorites') loadVoices();
            } catch (error) {
                feedback(error.message, true);
            } finally {
                favorite.disabled = false;
            }
        }, favorited);
        actions.append(favorite);
        row.append(actions);
        return row;
    }

    async function loadVoices(append = false) {
        const request = ++voiceRequest;
        const list = find('[data-voice-list]');
        const note = find('[data-voice-feedback]');
        const more = find('[data-more-voices]');
        const params = voiceMode === 'all' ? {
            search: search.value.trim(), language: find('[data-language]').value,
            gender: find('[data-gender]').value, accent: find('[data-accent]').value,
        } : {view: voiceMode};
        if (append && voicePage) params.page = voicePage;
        if (!append) list.replaceChildren();
        more.hidden = true;
        note.textContent = 'Carregando vozes…';
        try {
            let data = await api(urlWith(dialog.dataset.catalog, params));
            if (request !== voiceRequest) return;
            let broadened = false;
            if (!append && voiceMode === 'all' && params.language && !data.voices.length && !data.next_page) {
                const language = find('[data-language]');
                language.value = '';
                delete params.language;
                data = await api(urlWith(dialog.dataset.catalog, params));
                if (request !== voiceRequest) return;
                broadened = true;
            }
            if (data.favorites) {
                favoriteIds.clear();
                data.favorites.forEach(id => favoriteIds.add(id));
            }
            list.append(...data.voices.map(voiceCard));
            voicePage = data.next_page;
            more.hidden = !voicePage;
            note.textContent = list.children.length ? (broadened ? 'Nenhuma voz encontrada com esse idioma cadastrado. Exibindo todos os idiomas.' : '') : voiceMode === 'all'
                ? 'Nenhuma voz encontrada. Experimente alterar os filtros ou confira as vozes disponíveis na conta ElevenLabs.'
                : voiceMode === 'favorites' ? 'Você ainda não tem vozes favoritas.' : 'Você ainda não usou nenhuma voz.';
        } catch (error) {
            if (request === voiceRequest) note.textContent = error.message;
        }
    }

    function applyLibrary(data) {
        enabled = data.enabled;
        disabledReason = data.disabled_reason || '';
        characterLimit = data.max_characters;
        updateSummary();
    }

    function versionCard(version) {
        const row = document.createElement('article');
        const heading = document.createElement('strong');
        heading.textContent = version.voice_name + ' · v' + version.version;
        const info = document.createElement('p');
        const date = new Date(version.created_at).toLocaleString('pt-BR');
        const state = {ready: duration(version.duration_ms) + ' · Disponível', processing: 'Gerando…', failed: 'Falhou'};
        const credits = version.actual_credits ?? version.estimated_credits;
        const consumption = credits == null ? 'Consumo indisponível' : credits.toLocaleString('pt-BR') + (version.actual_credits == null ? ' créditos estimados' : ' créditos registrados');
        info.textContent = [state[version.status], date, consumption].join(' · ');
        const excerpt = document.createElement('p');
        excerpt.textContent = version.script.length > 150 ? version.script.slice(0, 150) + '…' : version.script;
        row.append(heading, info, excerpt);
        const actions = document.createElement('div');
        actions.className = 'narration-actions';
        const action = version.status === 'ready' ? 'Ouvir versão' : 'Ver detalhes';
        actions.append(
            button(action, () => { selected = version; show('preview'); }),
            button('Usar roteiro e ajustes', () => useVersion(version)),
        );
        row.append(actions);
        return row;
    }

    async function loadLibrary(append = false) {
        const request = ++libraryRequest;
        const list = find('[data-library-list]');
        const more = find('[data-more-library]');
        const note = find('[data-library-feedback]');
        const filter = find('[data-group-only]');
        const group = selected?.group_id || groupId;
        filter.disabled = !group;
        if (!append) {
            libraryPage = 0;
            list.replaceChildren();
        }
        more.hidden = true;
        note.textContent = 'Carregando narrações…';
        try {
            const params = {page: libraryPage};
            if (filter.checked && group) params.group = group;
            const data = await api(urlWith(dialog.dataset.library, params));
            if (request !== libraryRequest) return;
            applyLibrary(data);
            list.append(...data.versions.map(versionCard));
            moreLibrary = data.has_more;
            more.hidden = !moreLibrary;
            note.textContent = list.children.length ? '' : 'Nenhuma narração gerada.';
        } catch (error) {
            if (request === libraryRequest) note.textContent = error.message;
        }
    }

    function drawWaveform() {
        const canvas = find('[data-waveform]');
        const context = canvas.getContext('2d');
        const data = selected?.waveform || [];
        const {width, height} = canvas;
        context.clearRect(0, 0, width, height);
        const step = width / Math.max(1, data.length);
        const ratio = audio.duration > 0 ? audio.currentTime / audio.duration : 0;
        data.forEach((peak, index) => {
            const amplitude = Math.max(1, peak * height * .9);
            context.fillStyle = index / data.length <= ratio ? '#b3d6ff' : '#6587b4';
            context.fillRect(index * step, (height - amplitude) / 2, Math.max(1, step - 1), amplitude);
        });
    }

    function refreshInsertState() {
        const control = find('[data-approve]');
        const reason = selected?.status === 'ready' ? insertError(replacement) : '';
        control.disabled = inserting || selected?.status !== 'ready' || Boolean(reason);
        find('[data-insert-note]').textContent = reason || (replacement
            ? 'A substituição afeta somente o trecho selecionado.'
            : hasVideo() ? 'A narração começa na posição do cursor e é limitada ao fim do vídeo.'
                : 'A narração começa na posição do cursor e pode estender a timeline.');
    }

    function renderPreview() {
        const ready = selected?.status === 'ready';
        find('[data-preview-player]').hidden = !ready;
        find('[data-version-details]').hidden = !selected;
        find('[data-version-script]').textContent = selected?.script || '';
        find('[data-preview-info]').textContent = ready
            ? selected.voice_name + ' · v' + selected.version + ' · ' + duration(selected.duration_ms)
            : selected?.error || (pending || selected?.status === 'processing' ? 'Gerando narração…' : 'Gere ou selecione uma narração em Minhas narrações.');
        if (!ready) {
            if (audio.hasAttribute('src')) stopAudio(audio);
            return;
        }
        const source = useAudioGraph ? urlWith(selected.url, {audio_graph: 1}) : selected.url;
        if (audio.getAttribute('src') !== source) audio.src = source;
        find('[data-approve]').textContent = replacement ? 'Substituir nesta timeline' : 'Adicionar à timeline';
        refreshInsertState();
        drawWaveform();
    }

    async function useVersion(version) {
        show('script');
        script.value = version.script;
        groupId = version.group_id;
        baseVersion = version.id;
        selectVoice({id: version.voice_id, name: version.voice_name});
        await loadModels();
        if (baseVersion !== version.id) return;
        if (models.some(model => model.id === version.model_id)) {
            modelSelect.value = version.model_id;
            preset.value = 'custom';
            modelFields(version.settings);
        }
        script.focus();
    }

    function remember(key) {
        try {
            if (key) sessionStorage.setItem(pendingKey, key);
            else sessionStorage.removeItem(pendingKey);
        } catch (_) { /* The project library also carries the generation state. */ }
    }

    function setPending(value) {
        pending = value;
        remember(value?.key);
        stateChanged(Boolean(value));
        updateSummary();
    }

    function finish(version, work) {
        if (pending !== work) return;
        setPending(null);
        if (work.revision === viewRevision && version) {
            selected = version;
            groupId = version.group_id;
            baseVersion = version.id;
            if (stage === 'settings' || stage === 'preview') show('preview');
        }
        if (stage === 'library') loadLibrary();
        if (stage === 'preview') renderPreview();
        if (version?.status === 'ready') feedback('Narração disponível para ouvir.');
        else feedback(version?.error || 'Não foi possível confirmar a geração. Consulte Minhas narrações antes de tentar novamente.', true);
    }

    async function poll(work) {
        if (pending !== work) return;
        if (Date.now() > work.until) {
            finish(null, work);
            return;
        }
        try {
            const data = await api(urlWith(dialog.dataset.library, {request_key: work.key}));
            if (data.version && data.version.status !== 'processing') {
                finish(data.version, work);
                return;
            }
        } catch (_) { /* Only status reads are retried. */ }
        setTimeout(() => poll(work), 2500);
    }

    async function generate() {
        if (find('[data-generate-audio]').disabled) return;
        const work = {key: operationId(), revision: viewRevision, until: Date.now() + 210000};
        const body = {
            request_key: work.key, script: script.value.trim(), voice_id: voice.id, model_id: modelSelect.value,
            settings: {...modelConfig}, group_id: groupId, base_version: baseVersion,
        };
        setPending(work);
        feedback('Gerando narração… Você pode fechar esta janela e continuar editando.');
        try {
            const data = await api(dialog.dataset.generate, body, 75000);
            if (data.version?.status === 'processing') poll(work);
            else finish(data.version, work);
        } catch (error) {
            if (error.confirmed) {
                setPending(null);
                feedback(error.message, true);
            } else {
                feedback('Verificando o status da geração…');
                poll(work);
            }
        }
    }

    all('[data-stage]').forEach(node => node.onclick = () => show(node.dataset.stage));
    all('[data-go]').forEach(node => node.onclick = () => {
        const target = node.dataset.go;
        if (stage === 'script' && target === 'voice' && (!textLength() || textLength() > maxCharacters())) {
            feedback('Escreva um roteiro dentro do limite de caracteres para continuar.', true);
            script.focus();
            return;
        }
        if (stage === 'voice' && target === 'settings' && !voice) {
            feedback('Escolha uma voz para continuar.', true);
            return;
        }
        feedback();
        show(target);
    });
    find('[data-return-flow]').onclick = () => { feedback(); show(flowStage); };
    all('[data-voices]').forEach(node => node.onclick = () => {
        voiceMode = node.dataset.voices;
        all('[data-voices]').forEach(option => option.setAttribute('aria-pressed', String(option === node)));
        [search, find('[data-language]'), find('[data-gender]'), find('[data-accent]')].forEach(filter => {
            filter.disabled = voiceMode !== 'all';
        });
        loadVoices();
    });
    all('[data-voice-tone]').forEach(node => node.onclick = () => {
        clearTimeout(voiceTimer);
        const selected = search.value === node.dataset.voiceTone;
        search.value = selected ? '' : node.dataset.voiceTone;
        all('[data-voice-tone]').forEach(option => option.setAttribute('aria-pressed', String(!selected && option === node)));
        if (voiceMode !== 'all') find('[data-voices="all"]').click();
        else loadVoices();
    });
    search.oninput = () => {
        all('[data-voice-tone]').forEach(option => option.setAttribute('aria-pressed', String(search.value === option.dataset.voiceTone)));
        clearTimeout(voiceTimer);
        voiceTimer = setTimeout(() => loadVoices(), 250);
    };
    ['language', 'gender', 'accent'].forEach(filter => {
        find('[data-' + filter + ']').onchange = () => loadVoices();
    });
    find('[data-more-voices]').onclick = () => loadVoices(true);
    find('[data-group-only]').onchange = () => loadLibrary();
    find('[data-more-library]').onclick = () => { if (moreLibrary) { libraryPage++; loadLibrary(true); } };
    find('[data-new]').onclick = () => {
        selected = groupId = baseVersion = replacement = null;
        viewRevision++;
        script.value = '';
        show('script');
        updateSummary();
        script.focus();
    };
    script.oninput = updateSummary;
    find('[data-insert-pause]').onclick = () => {
        const position = script.selectionEnd;
        script.setRangeText('\n\n', position, position, 'end');
        script.focus();
        updateSummary();
    };
    modelSelect.onchange = () => {
        if (preset.value === 'custom') preset.value = 'natural';
        modelFields();
    };
    preset.onchange = () => { if (preset.value !== 'custom') modelFields(); };
    find('[data-generate-audio]').onclick = generate;
    find('[data-load-version]').onclick = () => { if (selected) useVersion(selected); };
    audio.addEventListener('timeupdate', drawWaveform);
    function applyPreviewVolume() {
        previewAudio?.unlock();
        const gain = previewAudio?.connectChannel(audio)?.gain;
        if (gain) gain.gain.value = Number(previewVolume.value);
        else audio.volume = Number(previewVolume.value);
    }
    audio.addEventListener('play', () => {
        pauseEditor();
        applyPreviewVolume();
    });
    previewVolume.oninput = applyPreviewVolume;
    find('[data-approve]').onclick = async () => {
        if (inserting || selected?.status !== 'ready') return;
        const reason = insertError(replacement);
        if (reason) {
            refreshInsertState();
            feedback(reason, true);
            return;
        }
        inserting = true;
        refreshInsertState();
        try {
            await insert(selected.id, replacement);
            replacement = null;
            dialog.close();
        } catch (error) {
            feedback(error.message, true);
        } finally {
            inserting = false;
            refreshInsertState();
        }
    };
    all('[data-script-action]').forEach(control => control.onclick = async () => {
        const actions = all('[data-script-action]');
        actions.forEach(action => action.disabled = true);
        const original = script.value;
        const editingRevision = viewRevision;
        const suggestion = find('[data-script-suggestion]');
        suggestion.hidden = true;
        feedback('Preparando roteiro…');
        try {
            const data = await api(dialog.dataset.script, {
                action: control.dataset.scriptAction, script: original, context: find('[data-context]').value,
                goal: find('[data-goal]').value, tone: find('[data-tone]').value, seconds: Number(find('[data-seconds]').value),
            }, 60000);
            if (viewRevision !== editingRevision) return;
            const tooLong = [...data.script].length > maxCharacters();
            if (script.value !== original || tooLong) {
                find('[data-suggestion-text]').textContent = data.script;
                suggestion.hidden = false;
                feedback(tooLong ? 'A sugestão excede o limite. Ajuste o texto antes de gerar o áudio.' : 'O roteiro foi editado durante a geração. A sugestão está disponível abaixo.');
            } else {
                script.value = data.script;
                feedback('Roteiro pronto para editar.');
                updateSummary();
            }
        } catch (error) {
            feedback(error.message, true);
        } finally {
            actions.forEach(action => action.disabled = false);
        }
    });
    find('[data-apply-script]').onclick = () => {
        script.value = find('[data-suggestion-text]').textContent;
        find('[data-script-suggestion]').hidden = true;
        updateSummary();
        script.focus();
    };
    dialog.addEventListener('close', () => { if (!sample.hidden) stopAudio(sample); sample.hidden = true; audio.pause(); });
    sample.addEventListener('error', () => { if (!sample.hidden) find('[data-voice-feedback]').textContent = 'A amostra desta voz está indisponível.'; });
    audio.addEventListener('error', () => { if (audio.hasAttribute('src')) feedback('Não foi possível carregar o áudio desta versão.', true); });

    let saved;
    try { saved = sessionStorage.getItem(pendingKey); } catch (_) { /* Optional browser state. */ }
    if (saved) {
        const work = {key: saved, revision: viewRevision, until: Date.now() + 190000};
        setPending(work);
        poll(work);
    }
    updateSummary();

    return {
        refreshInsertState,
        async open(source = null) {
            if (!dialog.open) dialog.showModal();
            if (pending) feedback('Gerando narração… Você pode continuar editando.');
            if (!source) {
                replacement = null;
                show(stage);
                try { applyLibrary(await api(dialog.dataset.library)); } catch (error) { feedback(error.message, true); }
                return;
            }
            const revision = ++viewRevision;
            replacement = source.clipId;
            selected = null;
            show('preview');
            try {
                const data = await api(urlWith(dialog.dataset.library, {version: source.narrationId}));
                if (viewRevision !== revision) return;
                selected = data.version;
                renderPreview();
                applyLibrary(await api(dialog.dataset.library));
            } catch (error) {
                if (viewRevision === revision) feedback(error.message, true);
            }
        },
    };
};

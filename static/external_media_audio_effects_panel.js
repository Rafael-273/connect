(() => {
    'use strict';

    const audio = window.ConnectAudioEffects;
    if (!audio) return;
    const schema = audio.schema;
    let custom = JSON.parse(document.getElementById('editor-audio-effects-presets').textContent);

    function element(tag, text, className) {
        const node = document.createElement(tag);
        if (text) node.textContent = text;
        if (className) node.className = className;
        return node;
    }

    function button(text, action, className = 'media-btn media-muted') {
        const node = element('button', text, className);
        node.type = 'button';
        node.onclick = action;
        return node;
    }

    function build(clip, {preview, save, audition, isOriginal, togglePlayback, updatePresets, beginGesture, endGesture}) {
        const card = element('article', '', 'preview-decision audio-effects-inspector');
        card.dataset.audioEffectsPanel = '';
        let effects = {...clip.audio_effects};
        const status = element('small', '', 'text-gray-400');
        status.setAttribute('role', 'status');
        const selector = element('select', '', 'preview-input');
        selector.id = 'audio-effect-preset';
        const presetLabel = element('label', 'Preset', 'narration-field');
        presetLabel.append(selector);
        const name = element('input', '', 'preview-input');
        name.type = 'text';
        name.placeholder = 'Nome do preset';
        name.setAttribute('aria-label', 'Nome do preset personalizado');
        name.maxLength = 80;

        const refreshPresets = (value = '') => {
            selector.replaceChildren(new Option('Personalizado', ''));
            const group = element('optgroup');
            group.label = 'Meus presets';
            for (const [id, preset] of Object.entries(custom)) group.append(new Option(preset.name, id));
            for (const [id, preset] of Object.entries(schema.presets)) selector.append(new Option(preset.name, id));
            if (group.children.length) selector.append(group);
            selector.value = value;
            updatePresetActions();
        };
        let updatingPresets = false;
        const runPresetAction = async action => {
            if (updatingPresets) return;
            updatingPresets = true;
            const id = selector.value;
            try {
                const data = await updatePresets({action, id, name: name.value, effects});
                custom = data.presets;
                refreshPresets(action === 'delete' ? '' : data.id);
                status.textContent = action === 'delete' ? 'Preset excluído.' : 'Preset salvo.';
            } catch (error) {
                status.textContent = error.message;
            } finally {
                updatingPresets = false;
            }
        };
        const rename = button('Renomear', () => runPresetAction('rename'));
        const remove = button('Excluir preset', () => runPresetAction('delete'));
        const updatePresetActions = (keepName = false) => {
            const preset = custom[selector.value];
            rename.disabled = remove.disabled = !preset;
            if (!keepName) name.value = preset?.name || '';
        };
        const commit = () => save(effects, status);
        const set = (next, {immediate = false, fromPreset = false} = {}) => {
            effects = next;
            if (!fromPreset) selector.value = '';
            if (!fromPreset) updatePresetActions(true);
            preview(effects);
            if (immediate) {
                drawEffects();
                commit();
            }
        };
        selector.onchange = () => {
            const preset = schema.presets[selector.value] || custom[selector.value];
            updatePresetActions();
            if (!preset) return;
            const next = Object.fromEntries(Object.keys(preset.effects).map(key => [key, audio.settings(key, preset.effects)]));
            if (clip.link_group_id && next.speed) next.speed.enabled = false;
            set(next, {immediate: true, fromPreset: true});
        };
        const presetActions = element('div', '', 'narration-actions');
        presetActions.append(button('Salvar novo preset', () => runPresetAction('create')), rename, remove);
        refreshPresets(Object.keys(effects).length ? '' : 'none');

        const setup = element('div', '', 'audio-effects-section');
        setup.append(presetLabel, name, presetActions);
        const comparison = element('div', '', 'narration-actions');
        comparison.setAttribute('role', 'group');
        comparison.setAttribute('aria-label', 'Comparação A/B');
        const compare = (text, original) => button(text, () => {
            audition(original);
            syncComparison();
        });
        const original = compare('A · Original', true);
        const processed = compare('B · Processado', false);
        const syncComparison = () => {
            original.setAttribute('aria-pressed', String(isOriginal()));
            processed.setAttribute('aria-pressed', String(!isOriginal()));
            original.classList.toggle('is-active', isOriginal());
            processed.classList.toggle('is-active', !isOriginal());
        };
        comparison.append(original, processed, button('Ouvir / pausar', togglePlayback));
        syncComparison();

        const effectList = element('div', '', 'audio-effects-section');
        let advancedOpen = false;
        function drawEffects() {
            effectList.replaceChildren();
            for (const [key, definition] of Object.entries(schema.effects)) {
                const state = audio.settings(key, effects);
                const fieldset = element('fieldset', '', 'audio-effect');
                const legend = element('legend', definition.name, 'text-sm font-bold');
                const controls = element('div', '', 'audio-effect-controls');
                const toggleLabel = element('label', 'Ativar ');
                const toggle = element('input');
                toggle.type = 'checkbox';
                toggle.checked = state.enabled;
                toggle.id = 'audio-effect-' + key;
                toggle.setAttribute('aria-label', 'Ativar ' + definition.name.toLowerCase());
                toggleLabel.append(toggle);
                const reset = button('Restaurar', () => {
                    const defaults = audio.settings(key, {});
                    defaults.enabled = state.enabled;
                    set({...effects, [key]: defaults}, {immediate: true});
                }, 'text-xs font-bold text-gray-400');
                controls.append(toggleLabel, reset);
                fieldset.append(legend, controls);
                const sliders = element('div');
                const advanced = element('details');
                advanced.append(element('summary', 'Configurações avançadas', 'text-sm'));
                advanced.open = advancedOpen;
                advanced.ontoggle = () => { if (advanced.isConnected) advancedOpen = advanced.open; };
                const disabled = key === 'speed' && Boolean(clip.link_group_id);
                const inputs = [];
                for (const [field, spec] of Object.entries(definition.fields)) {
                    const label = element('label', '', 'audio-effect-slider');
                    const title = element('span', spec.label);
                    const value = element('output', state[field] + spec.unit);
                    const input = element('input', '', 'preview-range');
                    Object.assign(input, {type: 'range', min: spec.min, max: spec.max, step: spec.step,
                        value: state[field], id: `audio-effect-${key}-${field}`});
                    value.htmlFor = input.id;
                    input.disabled = disabled || !state.enabled;
                    inputs.push(input);
                    input.oninput = () => {
                        state[field] = Number(input.value);
                        value.textContent = input.value + spec.unit;
                        set({...effects, [key]: {...state}});
                    };
                    input.onchange = commit;
                    input.onpointerdown = event => {
                        if (event.button !== 0) return;
                        beginGesture();
                        const controller = new AbortController();
                        const finish = () => {
                            controller.abort();
                            endGesture();
                        };
                        for (const type of ['pointerup', 'pointercancel']) {
                            window.addEventListener(type, finish, {signal: controller.signal, once: true});
                        }
                        window.addEventListener('blur', finish, {signal: controller.signal, once: true});
                    };
                    label.htmlFor = input.id;
                    label.append(title, value, input);
                    (key === 'compressor' && field !== 'intensity' ? advanced : sliders).append(label);
                }
                toggle.disabled = reset.disabled = disabled;
                toggle.onchange = () => {
                    state.enabled = toggle.checked;
                    inputs.forEach(input => { input.disabled = !state.enabled; });
                    set({...effects, [key]: {...state}});
                    commit();
                };
                fieldset.append(sliders);
                if (key === 'compressor') fieldset.append(advanced);
                if (disabled) fieldset.append(element('small', 'Desvincule o áudio do vídeo para alterar a velocidade.', 'text-gray-400'));
                effectList.append(fieldset);
            }
        }
        drawEffects();
        const footer = element('div', '', 'narration-actions');
        footer.append(button('Remover todos os efeitos', () => set({}, {immediate: true})), status);
        card.append(setup, comparison, effectList, footer);
        if (!window.AudioWorkletNode) {
            card.append(element('small', 'Neste navegador, tonalidade, compressão, reverberação e limitador estão disponíveis na exportação.', 'text-gray-400'));
        }
        return card;
    }

    window.ConnectAudioEffectsPanel = {build};
})();

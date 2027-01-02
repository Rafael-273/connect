(function (root) {
    'use strict';
    const GROUP = 'TEXT_GROUP';
    const base = {x: .5, y: .5, scale: 1, rotation: 0, opacity: 1};
    const visibleStart = item => item.start_ms + Math.max(0, Number(item.animation?.delay || 0) * 1000);
    const isGraphic = item => item?.graphic_version === 1;
    const active = (item, time) => !item.hidden && visibleStart(item) <= time && time < item.end_ms;
    const clamp = (value, min, max) => Math.max(min, Math.min(max, value));

    function pose(item, elapsed) {
        const initial = {...base, ...item.position};
        const points = item.keyframes || [];
        if (!points.length) return initial;
        const after = points.findIndex(point => point.time_ms > elapsed);
        const previous = after === 0 ? {time_ms: 0} : points[after < 0 ? points.length - 1 : after - 1];
        const next = points[after];
        for (const key of Object.keys(base)) {
            const from = previous[key] ?? initial[key];
            initial[key] = next ? from + ((next[key] ?? initial[key]) - from) *
                (elapsed - previous.time_ms) / (next.time_ms - previous.time_ms) : from;
        }
        return initial;
    }

    function signature(item) {
        return JSON.stringify([item.content || {}, item.style || {}, item.position?.box_width, item.position?.box_height]);
    }

    function create(options) {
        const nodes = new Map(), drafts = new Map(), signatures = new WeakMap(), rasterUrls = new Map();
        const warmedImages = new Map();
        let collection = null, children = new Map(), lookup = new Map(), upcoming = [], warming = false;
        let lastWarmCheck = -Infinity;
        const scene = options.stage;
        function index() {
            const items = options.timeline().overlays || [];
            if (items === collection) return;
            collection = items;
            upcoming = items.filter(item => isGraphic(item) && item.type !== GROUP)
                .sort((a, b) => visibleStart(a) - visibleStart(b));
            children = new Map();
            lookup = new Map(items.map(item => [item.id, item]));
            for (const item of items) {
                if (!item.parent_id) continue;
                if (!children.has(item.parent_id)) children.set(item.parent_id, []);
                children.get(item.parent_id).push(item);
            }
            for (const [id, node] of nodes) {
                if (!isGraphic(lookup.get(id))) {
                    node.remove();
                    nodes.delete(id);
                }
            }
        }

        function dimensions() {
            const width = scene.clientWidth, height = scene.clientHeight;
            const sequence = options.timeline().sequence;
            return {width, height, unit: Math.min(width, height) / 1080,
                    imageRatio: Math.min(width, height) / Math.min(sequence.width, sequence.height)};
        }

        function ensureNode(item, container) {
            let node = nodes.get(item.id);
            if (!node) {
                node = document.createElement('div');
                node.className = `preview-overlay-item graphic-overlay${item.type === GROUP ? ' graphic-overlay--group' : ''}`;
                node.dataset.overlayId = item.id;
                const legacy = container.querySelector(`:scope > [data-overlay-id="${CSS.escape(item.id)}"]:not(.graphic-overlay)`);
                if (legacy) legacy.remove();
                node.addEventListener('click', event => {
                    event.stopPropagation();
                    const target = lookup.get(node.dataset.overlayId);
                    if (target) options.select(target.parent_id && !options.expanded.has(target.parent_id)
                        ? lookup.get(target.parent_id) : target, event);
                });
                nodes.set(item.id, node);
            }
            if (node.parentElement !== container) container.append(node);
            return node;
        }

        function rasterKey(item) {
            if (!signatures.has(item)) signatures.set(item, signature(item));
            return signatures.get(item);
        }

        function rasterUrl(item, key) {
            if (!rasterUrls.has(key)) {
                if (rasterUrls.size >= 128) rasterUrls.delete(rasterUrls.keys().next().value);
                rasterUrls.set(key, `${options.asset(item.preview_asset_id || item.id)}?r=${options.revision()}`);
            }
            return rasterUrls.get(key);
        }

        function warmNext(time) {
            if (warming || Math.abs(time - lastWarmCheck) < 250) return;
            lastWarmCheck = time;
            for (const item of upcoming) {
                const start = visibleStart(item);
                if (start > time + 3000 || start <= time || item.hidden || item.pending_asset) continue;
                let visible = true;
                for (let parent = lookup.get(item.parent_id); parent; parent = lookup.get(parent.parent_id)) {
                    if (!active(parent, start)) { visible = false; break; }
                }
                if (!visible) continue;
                const key = rasterKey(item);
                if (drafts.get(item.id)?.key === key) continue;
                const url = rasterUrl(item, key);
                if (warmedImages.has(url)) continue;
                if (warmedImages.size >= 8) warmedImages.delete(warmedImages.keys().next().value);
                const image = new Image();
                image.fetchPriority = 'low';
                image.decoding = 'async';
                warmedImages.set(url, image);
                warming = true;
                image.src = url;
                image.decode().catch(() => {}).finally(() => { warming = false; });
                return;
            }
        }

        function sprite(item, node) {
            if(node.firstElementChild?.hasAttribute('data-graphic-draft'))node.firstElementChild.remove();
            let image = node.firstElementChild;
            if (!image) {
                image = new Image();
                image.draggable = false;
                image.decoding = 'async';
                node.append(image);
                image.onload = options.repaint;
                image.onerror = () => {
                    if (rasterUrls.get(node._rasterKey) === image.getAttribute('src')) rasterUrls.delete(node._rasterKey);
                    node.dataset.assetError = 'true';
                };
            }
            const alt = item.content?.text || 'Texto';
            if (image.alt !== alt) image.alt = alt;
            const key = rasterKey(item);
            if (node._rasterKey !== key || node.dataset.assetError === 'true' && node._revision !== options.revision()) {
                node._rasterKey = key;
                node._revision = options.revision();
                delete node.dataset.assetError;
                const draft = drafts.get(item.id);
                if (draft?.key === key) {
                    if (draft.url) image.src = draft.url;
                } else {
                    image.src = rasterUrl(item, key);
                }
            }
            return image;
        }

        function pendingText(item, node, frame) {
            let label = node.querySelector('[data-graphic-draft]');
            if (!label) {
                label = document.createElement('span');
                label.dataset.graphicDraft = '';
                label.style.cssText = 'display:block;white-space:pre-wrap;text-align:center;overflow-wrap:anywhere;font-weight:700';
                node.append(label);
            }
            const text = item.content?.text || '';
            if (label.textContent !== text) label.textContent = text;
            label.style.fontSize = `${(item.style?.font_size || 64) * frame.unit}px`;
            label.style.color = item.style?.fill_color || '#fff';
        }

        function paint(item, time, container, frame, origin = null, order = 0) {
            if (!active(item, time)) {
                const previous = nodes.get(item.id);
                if (previous) previous.hidden = true;
                return null;
            }
            const node = ensureNode(item, container);
            node.hidden = false;
            node.style.zIndex = order;
            node.style.mixBlendMode = origin ? 'normal' : (root.ConnectBlendModes?.mode(item) || 'normal');
            const position = pose(item, time - item.start_ms);
            const group = item.type === GROUP;
            if (item.pending_asset) pendingText(item, node, frame);
            const image = group || item.pending_asset ? null : sprite(item, node);
            let width = (position.box_width || 720) * frame.unit;
            let height = (item.pending_asset && node.firstElementChild?.offsetHeight) || (position.box_height || 96) * frame.unit;
            if (image?.naturalWidth) {
                width = image.naturalWidth * frame.imageRatio;
                height = image.naturalHeight * frame.imageRatio;
            }
            const left = position.x * frame.width - (origin?.x || 0);
            const top = position.y * frame.height - (origin?.y || 0);
            const setPixels = (key, value) => {
                const formatted = `${value}px`;
                if (node.style[key] !== formatted) node.style[key] = formatted;
            };
            setPixels('left', left);
            setPixels('top', top);
            setPixels('width', width);
            setPixels('height', height);
            root.ConnectVisualTransitions.apply(node, item, time - visibleStart(item), item.end_ms - visibleStart(item), {
                x: '-50%', y: '-50%', scale: position.scale, centerX: position.x, centerY: position.y,
                rotation: position.rotation, opacity: position.opacity * (item.opacity ?? 1), width, height, stage: scene,
            });
            if (group) {
                const origin = {x: item.origin.x * frame.width - width / 2, y: item.origin.y * frame.height - height / 2};
                (children.get(item.id) || []).forEach((child, order) => paint(child, time, node, frame, origin, order));
                for (const child of node.children) {
                    if (lookup.get(child.dataset.overlayId)?.parent_id !== item.id) child.remove();
                }
            }
            return node;
        }

        function render(activeRoots, time, depth) {
            index();
            const visible = new Set();
            if (!activeRoots.some(item => isGraphic(item) && !item.parent_id)) return visible;
            const frame = dimensions();
            if (!frame.width || !frame.height) return visible;
            for (const [order, item] of activeRoots.entries()) {
                if (!isGraphic(item) || item.parent_id) continue;
                if (paint(item, time, options.layer, frame, null, depth(item, order))) visible.add(item.id);
            }
            return visible;
        }

        function draft(item) {
            index();
            signatures.delete(item);
            if (item.pending_asset) return;
            const key = rasterKey(item);
            const old = drafts.get(item.id);
            if (old?.key === key) return;
            clearTimeout(old?.timer);
            old?.controller?.abort();
            if (old?.url) URL.revokeObjectURL(old.url);
            if (drafts.size >= 24 && !drafts.has(item.id)) {
                const [first, entry] = drafts.entries().next().value;
                clearTimeout(entry.timer);
                entry.controller?.abort();
                if (entry.url) URL.revokeObjectURL(entry.url);
                drafts.delete(first);
            }
            const controller = new AbortController();
            const entry = {key, controller};
            drafts.set(item.id, entry);
            entry.timer = setTimeout(async () => {
                try {
                    const response = await fetch(options.asset(item.id), {
                        method: 'POST', signal: controller.signal, headers: {
                            'Content-Type': 'application/json', 'X-CSRFToken': options.csrf,
                        },
                        body: JSON.stringify({
                            text: item.content?.text ?? Object.values(item.content || {})[0] ?? '',
                            style: item.style || {}, box_width: item.position?.box_width, box_height: item.position?.box_height,
                        }),
                    });
                    if (!response.ok) throw new Error('Imagem temporária indisponível.');
                    const blob = await response.blob();
                    if (drafts.get(item.id) !== entry) return;
                    entry.url = URL.createObjectURL(blob);
                    const image = nodes.get(item.id)?.querySelector('img');
                    if (image && rasterKey(lookup.get(item.id) || item) === key) image.src = entry.url;
                } catch (error) {
                    if (controller.signal.aborted) return;
                    drafts.delete(item.id);
                    const node = nodes.get(item.id);
                    if (node) node.dataset.assetError = 'true';
                }
            }, 125);
        }

        function model(id) {
            index();
            return lookup.get(id);
        }
        function isLocked(item) {
            return item?.locked || model(item?.parent_id)?.locked;
        }
        function localDelta(item, dx, dy, time) {
            const parent = model(item.parent_id);
            if (!parent) return [dx, dy];
            const position = pose(parent, time - parent.start_ms);
            const angle = position.rotation * Math.PI / 180;
            const transition = root.ConnectVisualTransitions.sample(parent.transitions,
                time - visibleStart(parent), parent.end_ms - visibleStart(parent));
            const scale = position.scale * transition.scale;
            return [(Math.cos(angle) * dx + Math.sin(angle) * dy) / scale,
                    (-Math.sin(angle) * dx + Math.cos(angle) * dy) / scale];
        }

        return {render, warmNext, draft, model, bounds: id => {
            const node = nodes.get(id);
            return node?.isConnected && !node.closest('[hidden]') ? node.getBoundingClientRect() : null;
        }, isLocked, localDelta};
    }

    const typeFields = [
        ['font_size', 'Tamanho', 'number', 64, 4, 600, 1],
        ['letter_spacing', 'Espaçamento entre caracteres', 'number', 0, -20, 100, .1],
        ['line_height', 'Altura da linha', 'number', 1.25, .5, 4, .05],
        ['alignment', 'Alinhamento horizontal', 'select', 'center', [['left', 'Esquerda'], ['center', 'Centro'], ['right', 'Direita']]],
        ['vertical_alignment', 'Alinhamento vertical', 'select', 'middle', [['top', 'Topo'], ['middle', 'Centro'], ['bottom', 'Base']]],
        ['text_case', 'Maiúsculas e minúsculas', 'select', 'none', [['none', 'Original'], ['upper', 'Maiúsculas'], ['lower', 'Minúsculas']]],
        ['wrap', 'Quebra automática', 'checkbox', true],
        ['underline', 'Sublinhado', 'checkbox', false],
        ['strike', 'Tachado', 'checkbox', false],
    ];
    const paintFields = [
        ['color', 'Preenchimento', 'color', '#ffffff'],
        ['fill_opacity', 'Opacidade do preenchimento', 'number', 1, 0, 1, .01],
    ];
    const effectFields = [
        ['Contorno', [
            ['stroke_enabled', 'Ativar contorno', 'checkbox', false],
            ['stroke_color', 'Cor do contorno', 'color', '#000000'],
            ['stroke_width', 'Espessura', 'number', 2, 0, 40, .5],
            ['stroke_opacity', 'Opacidade do contorno', 'number', 1, 0, 1, .01],
        ]],
        ['Sombra', [
            ['shadow_enabled', 'Ativar sombra', 'checkbox', false],
            ['shadow_color', 'Cor da sombra', 'color', '#000000'],
            ['shadow_opacity', 'Intensidade', 'number', .8, 0, 1, .01],
            ['shadow_distance', 'Distância', 'number', 6, 0, 120, .5],
            ['shadow_angle', 'Direção (°)', 'number', 45, -360, 360, 1],
            ['shadow_blur', 'Desfoque', 'number', 4, 0, 60, .5],
        ]],
        ['Fundo', [
            ['background_enabled', 'Ativar fundo', 'checkbox', false],
            ['background', 'Cor do fundo', 'color', '#000000'],
            ['background_opacity', 'Opacidade do fundo', 'number', .72, 0, 1, .01],
            ['padding', 'Espaçamento interno', 'number', 16, 0, 200, .5],
            ['border_radius', 'Arredondamento', 'number', 0, 0, 300, .5],
        ]],
    ];
    const transformFields = [
        ['x', 'Horizontal', 'number', .5, -4, 5, .001], ['y', 'Vertical', 'number', .5, -4, 5, .001],
        ['scale', 'Escala', 'number', 1, .05, 8, .01], ['rotation', 'Rotação (°)', 'number', 0, -3600, 3600, 1],
        ['opacity', 'Opacidade', 'number', 1, 0, 1, .01],
    ];

    function element(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    function button(label, action) {
        const node = element('button', 'media-btn media-muted graphic-action', label);
        node.type = 'button';
        node.onclick = action;
        return node;
    }

    function field(schema, value, change) {
        const [key, label, type, initial, min, max, step] = schema;
        const wrapper = element('label', 'graphic-field', label);
        const input = element(type === 'select' || type === 'textarea' ? type : 'input', 'preview-input');
        input.dataset.graphicField = key;
        if (type === 'select') {
            for (const [id, name] of min) input.add(new Option(name, id));
        } else if (type !== 'textarea') {
            input.type = type;
            if (type === 'number') {
                input.min = min;
                input.max = max;
                input.step = step;
            }
        }
        if (type === 'checkbox') input.checked = value ?? initial;
        else input.value = value ?? initial;
        input.addEventListener(type === 'textarea' ? 'input' : 'change', () => {
            const value = type === 'number' ? (input.value === '' ? null : clamp(Number(input.value), min, max))
                : type === 'checkbox' ? input.checked : input.value;
            if (value === null && key !== 'box_height') return;
            change(value);
        });
        wrapper.append(input);
        return wrapper;
    }

    function section(label, open = false) {
        const panel = element('details', 'graphic-section');
        panel.open = open;
        panel.append(element('summary', '', label));
        const content = element('div', 'graphic-section__content');
        panel.append(content);
        return [panel, content];
    }

    function inspector(item, options) {
        const group = item.type === GROUP, locked = options.locked;
        const card = element('article', 'preview-decision graphic-inspector');
        card.dataset.start = item.start_ms;
        card.dataset.end = item.end_ms;
        const title = element('strong', 'graphic-inspector__title', item.purpose || (group ? 'Grupo de textos' : 'Texto'));
        const status = element('small', 'text-gray-400', 'Salvo');
        status.dataset.saved = '';
        status.setAttribute('role', 'status');
        const actions = element('div', 'graphic-actions graphic-layer-actions');
        function save(patch) {
            status.textContent = 'Salvando…';
            options.save(card, patch);
        }
        function act(payload, select = true) {
            return options.action(payload, select).catch(error => { status.textContent = error.message; });
        }
        function add(label, handler, enabled = !locked) {
            const control = button(label, handler);
            control.disabled = !enabled;
            actions.append(control);
            return control;
        }
        add(item.locked ? 'Desbloquear' : 'Bloquear', () => act({locked: !item.locked}, false), !options.parentLocked);
        add(item.hidden ? 'Mostrar' : 'Ocultar', () => act({hidden: !item.hidden}, false));
        add('Duplicar', () => act({duplicate: true}), !options.parentLocked);
        add('Salvar como preset', () => options.presets(item, true), true);
        add('Remover', () => options.remove(item.id));
        if (options.selection.length >= 2) {
            add('Agrupar textos selecionados', () => act({graphic_action: 'group', ids: options.selection}));
        }
        if (group) {
            add(options.expanded ? 'Recolher camadas' : 'Expandir camadas', options.toggle, true);
            add('Adicionar novo texto', () => act({graphic_action: 'add_text'}));
            add('Desagrupar', () => act({graphic_action: 'ungroup'}));
        }
        if (item.parent_id) {
            add('Selecionar grupo', options.parent, true);
            add('Retirar do grupo', () => act({graphic_action: 'detach'}));
        }
        const [more, moreBody] = section('Ações do texto');
        moreBody.append(actions);
        if (group) card.append(title);
        const [textPanel, textBody] = section(group ? 'Grupo' : 'Texto', true);
        if (!group) textPanel.querySelector('summary').classList.add('sr-only');
        if (group) {
            const layers = element('div', 'graphic-actions');
            for (const child of options.children) layers.append(button(child.purpose || child.content?.text || 'Texto', () => options.selectChild(child)));
            textBody.append(layers);
            if (options.attachable.length && !locked) {
                const select = element('select', 'preview-input');
                select.setAttribute('aria-label', 'Texto existente para adicionar');
                for (const child of options.attachable) select.add(new Option(child.purpose || child.content?.text || 'Texto', child.id));
                textBody.append(select, button('Adicionar texto existente', () => act({graphic_action: 'attach', child_id: select.value})));
            }
        } else {
            const content = field(['content', 'Conteúdo', 'textarea', ''], item.content?.text ?? Object.values(item.content || {})[0],
                value => save({content: {text: value}}));
            content.querySelector('textarea').maxLength = 2048;
            const presetsButton = button('Explorar presets de texto', () => options.presets(options.current() || item));
            presetsButton.classList.add('graphic-text-presets');
            textBody.append(content, presetsButton);
            const [typePanel, typeBody] = section('Tipografia', true);
            typeBody.classList.add('graphic-typography');
            const labelFace = face => { fontButton.textContent = `${face.family} · ${face.weight}${face.italic ? ' · Itálico' : ''}`; };
            const fontButton = button('Biblioteca de fontes', () => options.fonts(options.current() || item, face => {
                labelFace(face);
                save({style: {font_face: face.id}});
            }));
            fontButton.dataset.fontFamily = '';
            fontButton.setAttribute('aria-label', 'Biblioteca de fontes');
            options.face(item.style?.font_face || 'montserrat-700').then(labelFace, () => {});
            typeBody.append(fontButton);
            const primaryTypeFields = new Set(['font_size', 'alignment']);
            for (const schema of typeFields.filter(schema => primaryTypeFields.has(schema[0])))
                typeBody.append(field(schema, item.style?.[schema[0]], value => save({style: {[schema[0]]: value}})));
            const [typeAdvanced, typeAdvancedBody] = section('Mais ajustes de tipografia');
            for (const schema of typeFields.filter(schema => !primaryTypeFields.has(schema[0])))
                typeAdvancedBody.append(field(schema, item.style?.[schema[0]], value => save({style: {[schema[0]]: value}})));
            typeBody.append(typeAdvanced);
            const [paintPanel, paintBody] = section('Aparência');
            for (const schema of paintFields) paintBody.append(field(schema, item.style?.[schema[0]], value => save({style: {[schema[0]]: value}})));
            for (const [name, schemas] of effectFields) {
                const [effect, body] = section(name);
                for (const schema of schemas) body.append(field(schema, item.style?.[schema[0]], value => save({style: {[schema[0]]: value}})));
                paintBody.append(effect);
            }
            card.append(textPanel, typePanel, paintPanel);
        }
        if (group) card.append(textPanel);
        const [transform, transformBody] = section('Transformação');
        for (const schema of transformFields) transformBody.append(field(schema, item.position?.[schema[0]], value => save({position: {[schema[0]]: value}})));
        const align = element('div', 'graphic-actions');
        align.append(button('Centralizar na horizontal', () => save({position: {x: .5}})),
            button('Centralizar na vertical', () => save({position: {y: .5}})));
        align.append(button('Ajustar ao quadro', () => save({position: options.fit(item)})));
        transformBody.append(align);
        if (!group) {
            transformBody.append(
                field(['box_width', 'Largura da caixa', 'number', 720, 16, 4096, 1], item.position?.box_width, value => save({position: {box_width: value}})),
                field(['box_height', 'Altura da caixa (vazio para automática)', 'number', '', 16, 4096, 1], item.position?.box_height, value => save({position: {box_height: value}})),
            );
        }
        const [timing, timingBody] = section('Tempo');
        for (const [key, name] of [['start_ms', 'Início (s)'], ['end_ms', 'Fim (s)']]) {
            timingBody.append(field([key, name, 'number', 0, 0, options.duration / 1000, .001],
                item[key] / 1000, value => save({[key]: Math.round(value * 1000)})));
        }
        timingBody.append(field(['duration', 'Duração (s)', 'number', 1, .001, options.duration / 1000, .001],
            (item.end_ms - item.start_ms) / 1000, value => save({end_ms: options.current().start_ms + Math.round(value * 1000)})));
        const [animation, animationBody] = section('Animações');
        animationBody.append(button('Adicionar ou atualizar keyframe no cursor', () => {
            const time = Math.round(clamp(options.time() - item.start_ms, 0, item.end_ms - item.start_ms));
            const position = pose(item, time);
            const point = {time_ms: time};
            for (const key of Object.keys(base)) point[key] = item.position?.[key] ?? position[key];
            act({keyframes: [...(item.keyframes || []).filter(frame => frame.time_ms !== time), point]}, false);
        }));
        for (const point of item.keyframes || []) {
            const row = element('div', 'graphic-actions');
            row.append(button(`${(point.time_ms / 1000).toFixed(3)} s`, () => options.seek(item.start_ms + point.time_ms)),
                button('Excluir keyframe', () => act({keyframes: item.keyframes.filter(frame => frame !== point)}, false)));
            animationBody.append(row);
            for (const schema of transformFields) {
                animationBody.append(field(schema, point[schema[0]] ?? item.position?.[schema[0]], value => {
                    const model = options.current();
                    save({keyframes: model.keyframes.map(frame => frame.time_ms === point.time_ms ? {...frame, [schema[0]]: value} : frame)});
                }));
            }
        }
        const [advanced, advancedBody] = section('Ajustes avançados');
        advancedBody.append(transform, timing, animation, more);
        card.append(advanced, status);
        if (locked) {
            for (const input of card.querySelectorAll('.graphic-section input,.graphic-section textarea,.graphic-section select,.graphic-section button')) {
                if (!input.closest('.graphic-actions') || !group || input.tagName !== 'BUTTON') input.disabled = true;
            }
            align.querySelectorAll('button').forEach(node => { node.disabled = true; });
            animationBody.querySelectorAll('button').forEach(node => { node.disabled = true; });
        }
        return card;
    }

    root.ConnectTextGraphics = {GROUP, isGraphic, active, pose, create, inspector, element, button, field};
})(globalThis);

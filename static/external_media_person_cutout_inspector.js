/* Read-only coverage checks and explicit generation are separate from editor mutations. */
(function (root) {
    function create({url, edit, csrf, getTimeline, flush, onRangeChange = () => {}, onTimelineAdjust = () => {}, maxMs = 15000}) {
        let pollTimer = 0;
        let coverageTimer = 0;
        const coverageCache = new Map();
        let currentRange = null;
        let generationTimer = 0;
        let generation = 0;
        const labels = {
            queued: 'Aguardando processamento', dispatch_uncertain: 'Confirmando envio ao Render',
            processing: 'Processando', ready: 'Máscara pronta', cancelled: 'Solicitação cancelada',
            partial: 'Cobertura parcial', failed: 'Falha no processamento', uncertain: 'Resultado do envio incerto',
        };
        async function request(path, payload) {
            const options = payload === undefined ? {} : {
                method:'POST', headers:{'Content-Type':'application/json', 'X-CSRFToken':csrf},
                body:JSON.stringify(payload),
            };
            const response = await fetch(path, options);
            let data;
            try { data = await response.json(); }
            catch { throw new Error('Serviço de recorte indisponível.'); }
            if (!response.ok) throw new Error(data.error || 'Serviço de recorte indisponível.');
            return data;
        }

        function monitorGeneration(initial, selected, revision, onUpdate) {
            clearTimeout(generationTimer);
            const token=++generation;
            async function update(data) {
                if(token!==generation)return;
                onUpdate(data);
                if(data.status==='ready'){
                    const timeline=getTimeline();
                    const clip=timeline.clips?.find(item=>item.id===selected.clip_id);
                    if(!clip||timeline.timeline_revision!==revision)return;
                    try { await edit({...selected,action:'apply',request_id:data.id}); }
                    catch(error) { onUpdate({...data,error:error.message}); }
                    return;
                }
                if(['queued','processing','dispatch_uncertain'].includes(data.status)){
                    generationTimer=setTimeout(async()=>{
                        try { await update(await request(`${url}${data.id}/`)); }
                        catch(error) { onUpdate({...data,error:error.message}); }
                    },5000);
                }
            }
            update(initial);
        }

        function append(list, clip, selection) {
            clearTimeout(pollTimer);
            clearTimeout(coverageTimer);
            currentRange = null;
            const card = document.createElement('article');
            card.className = 'preview-decision person-cutout-card';
            card.dataset.personCutout = '';
            if (!clip) {
                if (!['broll','overlay'].includes(selection?.kind)) return;
                const key = `${selection.kind}:${selection.id}`;
                card.innerHTML = `<label class="block text-sm font-bold">Profundidade
                    <select class="preview-input w-full mt-1">
                    <option value="front">À frente da pessoa</option><option value="behind">Atrás da pessoa</option>
                    </select></label><small role="status"></small>`;
                const select = card.querySelector('select');
                select.value = getTimeline().person_depth?.[key] || 'front';
                select.onchange = async () => {
                    select.disabled = true;
                    try {
                        await edit({action:'depth', kind:selection.kind, id:selection.id, position:select.value});
                    } catch (error) { card.querySelector('small').textContent = error.message; }
                    finally { select.disabled = false; }
                };
                list.append(card);
                return;
            }
            const duration = clip.timeline_out_ms - clip.timeline_in_ms;
            const span = clip.source_out_ms - clip.source_in_ms;
            const segments = (getTimeline().person_cutouts || []).filter(item => item.source_id === clip.asset_id
                && item.start_ms < clip.source_out_ms && item.end_ms > clip.source_in_ms);
            const applied = selection?.kind === 'person-mask'
                ? segments.find(item => item.enabled && item.request_id === selection.requestId
                    && item.start_ms < selection.sourceEnd && item.end_ms > selection.sourceStart)
                : segments.find(item => item.enabled) || segments[0];
            const fromSource = time => Math.round((time - clip.source_in_ms) * duration / span);
            const start = applied ? Math.max(0, fromSource(selection?.kind === 'person-mask' ? selection.sourceStart : applied.start_ms)) : 0;
            const end = applied ? Math.min(duration, fromSource(selection?.kind === 'person-mask' ? selection.sourceEnd : applied.end_ms)) : Math.min(duration, 5000, maxMs);
            card.innerHTML = `
                <div class="person-cutout-card__header">
                    <div>
                        <span class="preview-pill">Recorte</span>
                        <strong>Recorte de pessoas</strong>
                    </div>
                    <i class="fas fa-user" aria-hidden="true"></i>
                </div>
                <p class="person-cutout-card__hint">O recorte pode incluir várias pessoas na mesma máscara.</p>
                <div class="person-cutout-card__section">
                    <div class="person-cutout-card__section-heading">
                        <span>Intervalo no clipe</span>
                        <output></output>
                    </div>
                    <div class="broll-fields">
                        <label class="broll-field">Início (s)<input type="number" min="0" step=".001" max="${duration/1000}" value="${start/1000}"></label>
                        <label class="broll-field">Fim (s)<input type="number" min="0" step=".001" max="${duration/1000}" value="${end/1000}"></label>
                    </div>
                </div>
                <p class="person-cutout-card__hint">Arraste os marcadores sobre o vídeo na timeline para ajustar o intervalo.</p>
                <button type="button" class="media-btn media-muted person-cutout-card__timeline" data-timeline-range>Ajustar na timeline</button>
                <p class="person-cutout-card__coverage" data-coverage aria-live="polite"></p>
                <p class="person-cutout-card__status" role="status" aria-live="polite"></p>
                <div class="person-cutout-card__actions">
                    <button type="button" class="media-btn media-primary person-cutout-card__generate" data-generate>Gerar recorte</button>
                    <button type="button" class="media-btn media-muted" data-preview hidden>Ver máscara</button>
                    <button type="button" class="media-btn media-primary" data-apply hidden>Ativar recorte</button>
                    <button type="button" class="media-btn media-muted" data-disable ${applied?.enabled?'':'hidden'}>Desativar</button>
                    <button type="button" class="media-btn media-muted" data-cancel hidden>Cancelar solicitação</button>
                </div>`;
            list.append(card);
            card.querySelector('[data-timeline-range]').onclick = onTimelineAdjust;
            const [left, right] = card.querySelectorAll('input');
            const status = card.querySelector('[role=status]');
            const coverage = card.querySelector('[data-coverage]');
            const output = card.querySelector('output');
            const buttons = Object.fromEntries(['generate','preview','apply','disable','cancel'].map(key =>
                [key, card.querySelector(`[data-${key}]`)]));
            const local = () => ({clip_id:clip.id, start_ms:Math.round(left.valueAsNumber*1000),
                                  end_ms:Math.round(right.valueAsNumber*1000)});
            currentRange = {card, clip, left, right};
            const seconds = value => `${(value/1000).toLocaleString('pt-BR', {maximumFractionDigits:3})} s`;
            let version = 0, result, busy = false, missing;
            const valid = () => {
                const {start_ms:startMs,end_ms:endMs} = local();
                return startMs >= 0 && endMs <= duration && endMs > startMs && endMs-startMs<=maxMs;
            };
            function sync() {
                const value = local(), needsGeneration = missing === undefined || missing > 0;
                output.textContent = valid() ? `Duração: ${seconds(value.end_ms-value.start_ms)}` : 'Intervalo inválido';
                output.title = valid() ? '' : 'Escolha um intervalo de até '+seconds(maxMs)+' dentro do clipe.';
                buttons.generate.disabled = busy || !valid();
                buttons.generate.textContent = needsGeneration ? 'Gerar recorte' : 'Reutilizar cobertura';
                buttons.preview.hidden = !result?.preview_url;
                buttons.apply.hidden = result?.status !== 'ready';
                buttons.apply.disabled = busy || !valid();
                buttons.cancel.hidden = !['queued','processing','dispatch_uncertain'].includes(result?.status);
                buttons.cancel.disabled = busy;
                buttons.disable.disabled = busy || !valid();
            }
            function show(data, id, poll=true) {
                if (id !== version || !card.isConnected) return;
                result = data;
                if (!poll && ['queued','processing','dispatch_uncertain','ready'].includes(data.status)) {
                    const available = Math.min(data.duration_ms, data.ready_ms || 0);
                    const remaining = Math.max(0, data.duration_ms - available);
                    coverage.textContent = [
                        `${seconds(available)} disponíveis`,
                        remaining ? `${seconds(remaining)} em processamento` : '',
                        '0 s a processar',
                    ].filter(Boolean).join(' · ');
                }
                status.textContent = [labels[data.status], data.status === 'processing' ? `${data.progress}%` : '',
                    data.ready_ms ? `${seconds(data.ready_ms)} disponíveis` : '',
                    data.quality_uncertain ? 'A máscara pode estar vazia ou incompleta.' : '', data.error].filter(Boolean).join(' · ');
                sync();
                if (poll && ['queued','processing','dispatch_uncertain'].includes(data.status)) {
                    pollTimer = setTimeout(() => {
                        if (!card.isConnected || id !== version) return;
                        request(`${url}${data.id}/`).then(value => show(value,id)).catch(error => {
                            status.textContent = error.message;
                        });
                    }, 5000);
                }
            }
            function invoke(fn) {
                return async () => {
                    clearTimeout(pollTimer);
                    const id = ++version;
                    busy = true;
                    sync();
                    try { await fn(id); }
                    catch (error) { if (id === version) status.textContent = error.message; }
                    finally { busy = false; sync(); }
                };
            }
            function scheduleCoverage() {
                clearTimeout(coverageTimer);
                if (!valid()) {
                    coverage.textContent = '';
                    return;
                }
                const id = version;
                const query = new URLSearchParams(local()).toString();
                coverage.textContent = 'Consultando cobertura…';
                coverageTimer = setTimeout(async () => {
                    if (!card.isConnected || id !== version) return;
                    try {
                        const cached = coverageCache.get(query);
                        const data = cached && Date.now() - cached.at < 5000
                            ? cached.data : await request(`${url}?${query}`);
                        if (!card.isConnected || id !== version) return;
                        coverageCache.set(query, {data, at:Date.now()});
                        missing = data.missing_ms;
                        coverage.textContent = [
                            `${seconds(data.ready_ms)} disponíveis`,
                            data.queued_ms ? `${seconds(data.queued_ms)} em processamento` : '',
                            `${seconds(data.missing_ms)} a processar`,
                        ].filter(Boolean).join(' · ');
                        if (data.request && !['failed','partial','uncertain'].includes(data.request.status)) {
                            show(data.request, id);
                        } else {
                            sync();
                        }
                    } catch (error) {
                        if (card.isConnected && id === version) coverage.textContent = error.message;
                    }
                }, 350);
            }
            buttons.generate.onclick = invoke(async id => {
                await flush();
                if (id !== version || !card.isConnected) return;
                const revision = getTimeline().timeline_revision;
                clearTimeout(coverageTimer);
                coverageCache.clear();
                const data = await request(url, {...local(), revision, confirmed:true});
                monitorGeneration(data,local(),revision,value=>show(value,id,false));
            });
            buttons.preview.onclick = () => {
                const existing = card.querySelector('video');
                if (existing) {
                    existing.pause();
                    existing.removeAttribute('src');
                    existing.load();
                    existing.remove();
                    return;
                }
                const video=document.createElement('video');
                video.controls=true;
                video.muted=true;
                video.playsInline=true;
                video.preload='metadata';
                video.className='mt-3 w-full';
                video.src=result.preview_url;
                video.setAttribute('aria-label','Prévia da máscara em tons de cinza');
                card.append(video);
            };
            buttons.apply.onclick = invoke(() => edit({...local(), action:'apply', request_id:result.id}));
            buttons.disable.onclick = invoke(() => edit({...local(), action:'disable'}));
            buttons.cancel.onclick = invoke(async () => {
                clearTimeout(generationTimer); generation++;
                await request(`${url}${result.id}/`, {});
                result = null;
                coverageCache.clear();
                status.textContent = 'Solicitação cancelada';
                scheduleCoverage();
            });
            for (const field of [left,right]) field.oninput = () => {
                clearTimeout(pollTimer);
                version++;
                clearTimeout(generationTimer); generation++;
                result = null;
                missing = undefined;
                const preview=card.querySelector('video');
                if (preview) {
                    preview.pause();
                    preview.removeAttribute('src');
                    preview.load();
                    preview.remove();
                }
                status.textContent = '';
                sync();
                scheduleCoverage();
                onRangeChange();
            };
            if (applied && !applied.enabled) result = {id:applied.request_id, status:'ready'};
            sync();
            scheduleCoverage();
        }
        function getRange() {
            if (!currentRange?.card.isConnected) return null;
            const {clip,left,right} = currentRange;
            const start = Math.round(left.valueAsNumber * 1000);
            const end = Math.round(right.valueAsNumber * 1000);
            if (!Number.isFinite(start) || !Number.isFinite(end) || start < 0 || start >= end
                || end > clip.timeline_out_ms - clip.timeline_in_ms || end - start > maxMs) return null;
            return {clip, start, end, maxMs};
        }
        function setRange(start, end) {
            if (!currentRange?.card.isConnected) return;
            currentRange.left.value = start / 1000;
            currentRange.right.value = end / 1000;
            currentRange.left.dispatchEvent(new Event('input', {bubbles:true}));
        }
        return {append, getRange, setRange};
    }
    root.ConnectPersonCutoutInspector = {create};
})(window);

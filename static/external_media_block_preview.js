(() => {
    const dialog = document.createElement('dialog');
    dialog.className = 'block-sequence-preview';
    dialog.setAttribute('aria-labelledby', 'block-sequence-title');
    dialog.innerHTML = `
        <div style="display:flex;align-items:center;justify-content:space-between;gap:1rem">
            <h2 id="block-sequence-title" style="font-size:1.15rem;font-weight:700">Prévia do bloco</h2>
            <button type="button" class="media-btn media-muted" data-close aria-label="Fechar">×</button>
        </div>
        <video controls playsinline preload="metadata" style="display:block;width:100%;max-height:65vh;background:#000;margin-top:1rem"></video>
        <p data-status role="status" aria-live="polite" style="margin-top:.75rem"></p>
    `;
    Object.assign(dialog.style, {
        width: 'min(94vw, 960px)', maxWidth: '960px', border: '1px solid #454650',
        borderRadius: '16px', padding: '20px', background: '#202125', color: '#f5f5f5',
    });
    document.body.append(dialog);
    const player = dialog.querySelector('video');
    const status = dialog.querySelector('[data-status]');
    const title = dialog.querySelector('h2');
    let segments = [], index = 0, frame = null;

    function stop() {
        if (frame !== null) cancelAnimationFrame(frame);
        frame = null;
        player.pause();
        player.removeAttribute('src');
        player.load();
        segments = [];
    }
    function checkEnd() {
        if (player.paused || !segments.length) {
            frame = null;
            return;
        }
        const segment = segments[index];
        if (segment.end !== null && player.currentTime >= segment.end) {
            next();
            return;
        }
        frame = requestAnimationFrame(checkEnd);
    }
    function showSegment() {
        const segment = segments[index];
        status.textContent = `${segment.name} · trecho ${index + 1} de ${segments.length}`;
        const source = new URL(segment.url, location.href).href;
        if (player.src === source && player.readyState >= 1) {
            player.currentTime = segment.start;
            player.play().catch(() => { status.textContent = 'Toque em reproduzir para continuar a prévia.'; });
            if (!player.paused && frame === null) frame = requestAnimationFrame(checkEnd);
        } else {
            player.src = source;
            player.load();
        }
    }
    function next() {
        if (frame !== null) cancelAnimationFrame(frame);
        frame = null;
        if (++index >= segments.length) {
            player.pause();
            status.textContent = 'Prévia do bloco concluída.';
            return;
        }
        showSegment();
    }
    player.addEventListener('loadedmetadata', () => {
        if (!segments.length) return;
        player.currentTime = segments[index].start;
        player.play().catch(() => { status.textContent = 'Toque em reproduzir para iniciar a prévia.'; });
    });
    player.addEventListener('play', () => {
        if (segments.length && index >= segments.length) {
            index = 0;
            showSegment();
            return;
        }
        if (frame === null && segments.length) frame = requestAnimationFrame(checkEnd);
    });
    player.addEventListener('pause', () => {
        if (frame !== null) cancelAnimationFrame(frame);
        frame = null;
    });
    player.addEventListener('ended', () => { if (index < segments.length) next(); });
    player.addEventListener('error', () => {
        if (segments.length) status.textContent = `Não foi possível carregar ${segments[index].name}. Feche a prévia e tente novamente.`;
    });
    player.addEventListener('seeking', () => {
        if (!segments.length || !player.duration) return;
        const segment = segments[index];
        if (player.currentTime < segment.start) player.currentTime = segment.start;
        if (segment.end !== null && player.currentTime > segment.end) player.currentTime = segment.end;
    });
    dialog.querySelector('[data-close]').addEventListener('click', () => dialog.close());
    dialog.addEventListener('close', stop);
    dialog.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });

    function addButtons() {
        document.querySelectorAll('[data-project-block-id]').forEach(block => {
            const rows = block.querySelectorAll('[data-media-sortable] [data-media-id], [data-block-preview-direct] [data-block-preview-item]');
            const controls = block.querySelector('.project-media-block__controls');
            if (!rows.length || !controls || controls.querySelector('[data-block-preview]')) return;
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'media-btn media-muted text-sm';
            button.dataset.blockPreview = '';
            button.textContent = '▶ Assistir bloco';
            controls.prepend(button);
        });
    }
    document.addEventListener('click', event => {
        const button = event.target.closest('[data-block-preview]');
        if (!button) return;
        const block = button.closest('[data-project-block-id]');
        const rows = [...block.querySelectorAll('[data-media-sortable] [data-media-id], [data-block-preview-direct] [data-block-preview-item]')];
        segments = [];
        index = 0;
        title.textContent = `Prévia · ${block.querySelector('.project-media-block__title')?.textContent.trim() || 'Bloco'}`;
        for (const row of rows) {
            const trim = row.querySelector('[data-media-trim]');
            if (!trim) {
                status.textContent = rows.some(item => item.querySelector('[data-preview-deferred]'))
                    ? 'A prévia deste bloco será preparada quando você clicar em Gerar vídeo.'
                    : 'Aguarde todos os vídeos do bloco ficarem prontos para assistir à sequência.';
                segments = [];
                dialog.showModal();
                return;
            }
            let ranges;
            try { ranges = JSON.parse(trim.dataset.mediaTrimRanges || '[]'); }
            catch (_) { ranges = []; }
            if (!Array.isArray(ranges)) ranges = [];
            ranges = ranges.filter(range => Number(range.end_ms) > Number(range.start_ms));
            if (!ranges.length) ranges = [{
                start_ms: Number(trim.dataset.mediaTrimStart) || 0,
                end_ms: trim.dataset.mediaTrimEnd ? Number(trim.dataset.mediaTrimEnd) : null,
            }];
            for (const range of ranges) {
                segments.push({
                    name: trim.dataset.mediaName || 'Vídeo', url: trim.dataset.mediaUrl,
                    start: Number(range.start_ms) / 1000,
                    end: range.end_ms === null ? null : Number(range.end_ms) / 1000,
                });
            }
        }
        dialog.showModal();
        if (!segments.length) {
            status.textContent = 'Nenhum vídeo disponível neste bloco.';
            return;
        }
        showSegment();
    });
    addButtons();
    new MutationObserver(addButtons).observe(document.querySelector('main') || document.body, {childList: true, subtree: true});
})();

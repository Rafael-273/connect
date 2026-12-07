(() => {
    const dialog = document.getElementById('paid-group-dialog');
    if (!dialog) return;
    document.querySelectorAll('[data-open-group]').forEach(link => {
        link.addEventListener('click', event => { event.preventDefault(); dialog.showModal(); });
    });
    dialog.querySelectorAll('[data-close-group]').forEach(button => {
        button.addEventListener('click', () => dialog.close());
    });
    dialog.addEventListener('click', event => {
        if (event.target !== dialog) return;
        const rect = dialog.getBoundingClientRect();
        if (event.clientX < rect.left || event.clientX > rect.right ||
            event.clientY < rect.top || event.clientY > rect.bottom) dialog.close();
    });
    const search = dialog.querySelector('[data-group-location]');
    const input = search.querySelector('input[type="search"]');
    const options = search.querySelector('select');
    const add = search.querySelector('[data-location-add]');
    const status = search.querySelector('[data-location-status]');
    const regions = dialog.querySelector('[name="regions"]');
    async function lookup() {
        if (input.value.trim().length < 2) { status.textContent = 'Digite pelo menos duas letras.'; return; }
        status.textContent = 'Buscando localidades…';
        options.replaceChildren(new Option('Selecione uma localidade', ''));
        add.disabled = true;
        try {
            const response = await fetch(search.dataset.url + '?q=' + encodeURIComponent(input.value.trim()));
            const data = await response.json();
            if (!response.ok) throw new Error(data.error || 'Não foi possível consultar as localidades.');
            data.results.forEach(place => options.add(new Option(place.name + (place.type === 'region' ? ' · estado' : ' · cidade'), place.name)));
            status.textContent = data.results.length ? 'Selecione uma localidade e clique em Adicionar.' : 'Nenhuma localidade encontrada.';
        } catch (error) { status.textContent = error.message; }
    }
    search.querySelector('[data-location-fetch]').addEventListener('click', lookup);
    input.addEventListener('keydown', event => { if (event.key === 'Enter') { event.preventDefault(); lookup(); } });
    options.addEventListener('change', () => { add.disabled = !options.value; });
    add.addEventListener('click', () => {
        const names = regions.value.split(',').map(name => name.trim()).filter(Boolean);
        if (options.value && !names.some(name => name.toLocaleLowerCase('pt-BR') === options.value.toLocaleLowerCase('pt-BR'))) names.push(options.value);
        regions.value = names.join(', ');
        status.textContent = options.value + ' adicionada.';
    });
    if (dialog.hasAttribute('data-open-initially')) dialog.showModal();
})();

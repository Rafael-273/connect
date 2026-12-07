(() => {
    const dialog = document.getElementById('paid-campaign-dialog');
    if (!dialog) return;

    document.querySelectorAll('[data-open-campaign]').forEach(button => {
        button.addEventListener('click', () => {
            dialog.showModal();
            dialog.querySelectorAll('form:not([hidden]) select').forEach(select => select.dispatchEvent(new Event('change')));
        });
    });
    dialog.querySelectorAll('[data-close-campaign]').forEach(button => {
        button.addEventListener('click', () => dialog.close());
    });
    dialog.querySelectorAll('[data-campaign-mode]').forEach(button => {
        button.addEventListener('click', () => {
            const mode = button.dataset.campaignMode;
            dialog.querySelectorAll('[data-campaign-mode]').forEach(choice => {
                choice.setAttribute('aria-pressed', String(choice === button));
            });
            dialog.querySelectorAll('[data-submit-mode]').forEach(submit => {
                submit.hidden = submit.dataset.submitMode !== mode;
            });
            dialog.querySelectorAll('[data-campaign-form]').forEach(form => {
                form.hidden = form.dataset.campaignForm !== mode;
                if (!form.hidden) form.querySelectorAll('select').forEach(select => select.dispatchEvent(new Event('change')));
            });
        });
    });
    dialog.querySelectorAll('[data-selection-for]').forEach(label => {
        const select = document.getElementById(label.dataset.selectionFor);
        if (!select) return;
        function updateSelection() {
            label.textContent = select.selectedOptions[0]?.textContent.trim() || '';
            const style = window.getComputedStyle(select);
            const canvas = document.createElement('canvas');
            const context = canvas.getContext('2d');
            context.font = style.font;
            const available = select.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
            label.hidden = !select.value || context.measureText(label.textContent).width <= available;
        }
        select.addEventListener('change', updateSelection);
        window.addEventListener('resize', updateSelection);
        updateSelection();
    });

    dialog.querySelectorAll('[data-campaign-form]').forEach(form => {
        const basis = form.querySelector('[name$="budget_basis"]');
        const amount = form.querySelector('[name$="budget"]');
        const starts = form.querySelector('[name$="starts_at"]');
        const ends = form.querySelector('[name$="ends_at"]');
        const preview = form.querySelector('[data-budget-preview]');
        function updateBudget() {
            const daily = basis.value === 'daily';
            form.querySelector('[data-budget-daily]').hidden = !daily;
            form.querySelector('[data-budget-total]').hidden = daily;
            preview.textContent = '';
            const startDay = starts.value.slice(0, 10);
            const endDay = ends.value.slice(0, 10);
            const value = Number(amount.value);
            if (!daily || !startDay || !endDay || endDay < startDay || !Number.isFinite(value) || value <= 0) return;
            const days = Math.round((Date.parse(endDay + 'T00:00:00Z') - Date.parse(startDay + 'T00:00:00Z')) / 86400000) + 1;
            preview.textContent = 'Total planejado para ' + days + (days === 1 ? ' dia: ' : ' dias: ') +
                new Intl.NumberFormat('pt-BR', {style: 'currency', currency: 'BRL'}).format(value * days);
        }
        [basis, amount, starts, ends].forEach(field => field.addEventListener('input', updateBudget));
        basis.addEventListener('change', updateBudget);
        updateBudget();
    });
    dialog.querySelectorAll('[data-location-search]').forEach(section => {
        const search = section.querySelector('input');
        const select = section.querySelector('select');
        const add = section.querySelector('[data-location-add]');
        const status = section.querySelector('[data-location-status]');
        const regions = section.closest('.paid-field').querySelector('input[name$="regions"]');
        async function lookup() {
            if (search.value.trim().length < 2) {
                status.textContent = 'Digite pelo menos duas letras.';
                return;
            }
            status.textContent = 'Buscando localidades…';
            select.replaceChildren(new Option('Selecione uma localidade', ''));
            add.disabled = true;
            try {
                const response = await fetch(section.dataset.url + '?q=' + encodeURIComponent(search.value.trim()));
                const data = await response.json();
                if (!response.ok) throw new Error(data.error || 'Não foi possível buscar as localidades.');
                data.results.forEach(place => select.add(new Option(place.name + (place.type === 'region' ? ' · estado' : ' · cidade'), place.name)));
                status.textContent = data.results.length ? 'Selecione uma localidade e clique em Adicionar.' : 'Nenhuma localidade encontrada. Você pode digitá-la acima.';
            } catch (error) {
                status.textContent = error.message || 'Não foi possível buscar as localidades. Você pode digitá-las acima.';
            }
        }
        section.querySelector('[data-location-fetch]').addEventListener('click', lookup);
        search.addEventListener('keydown', event => {
            if (event.key === 'Enter') { event.preventDefault(); lookup(); }
        });
        select.addEventListener('change', () => { add.disabled = !select.value; });
        add.addEventListener('click', () => {
            const names = regions.value.split(',').map(name => name.trim()).filter(Boolean);
            if (select.value && !names.some(name => name.toLocaleLowerCase('pt-BR') === select.value.toLocaleLowerCase('pt-BR'))) names.push(select.value);
            regions.value = names.join(', ');
            status.textContent = select.value + ' adicionada.';
        });
    });
    dialog.addEventListener('click', event => {
        if (event.target !== dialog) return;
        const box = dialog.getBoundingClientRect();
        if (event.clientX < box.left || event.clientX > box.right ||
            event.clientY < box.top || event.clientY > box.bottom) dialog.close();
    });
    if (dialog.hasAttribute('data-open-initially')) dialog.showModal();
})();

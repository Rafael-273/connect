(() => {
    const root = document.querySelector('[data-publicity]');
    if (!root) return;

    const dialog = root.querySelector('[data-publication-dialog]');
    const body = dialog.querySelector('[data-publication-body]');
    const dialogError = dialog.querySelector('[data-dialog-error]');
    const pickerSection = dialog.querySelector('[data-picker-section]');
    const main = root.querySelector('[data-main-calendar]');
    const demandDialog = root.querySelector('[data-demand-dialog]');
    const demandBody = demandDialog?.querySelector('[data-demand-body]');
    const confirmDialog = root.querySelector('[data-confirm-dialog]');
    let demandUrl;
    let demandChanged = false;
    let demandRequest;
    const params = new URLSearchParams(location.search);
    const views = ['dayGridMonth', 'timeGridWeek', 'timeGridDay', 'listWeek'];
    let picker;
    let scheduleForm;
    let warningRequest;
    let detailRequest;

    function confirmPublished(reopen = false) {
        return new Promise(resolve => {
            confirmDialog.querySelector('[data-confirm-title]').textContent = reopen ? 'Desmarcar publicação' : 'Confirmar publicação';
            confirmDialog.querySelector('[data-confirm-message]').textContent = reopen ? 'Deseja desfazer a confirmação desta publicação?' : 'Esta publicação já foi realizada?';
            confirmDialog.querySelector('[data-confirm-accept]').textContent = reopen ? 'Desmarcar publicação' : 'Sim, foi publicada';
            confirmDialog.returnValue = '';
            confirmDialog.addEventListener('close', () => resolve(confirmDialog.returnValue === 'confirmed'), {once: true});
            confirmDialog.showModal();
        });
    }
    confirmDialog?.querySelector('[data-confirm-cancel]').addEventListener('click', () => confirmDialog.close());
    confirmDialog?.querySelector('[data-confirm-accept]').addEventListener('click', () => confirmDialog.close('confirmed'));

    function report(element, message = '') {
        element.textContent = message;
        element.hidden = !message;
    }

    async function readResponse(response) {
        if (response.redirected || !response.headers.get('content-type')?.includes('application/json')) {
            throw new Error(response.status === 403 ? 'Você não tem permissão para esta ação.' : 'Não foi possível concluir a operação.');
        }
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || 'Não foi possível concluir a operação.');
        return data;
    }

    function calendarFor(element, isPicker, options = {}) {
        return new FullCalendar.Calendar(element, {
            // The API sends Brasília wall time. UTC mode keeps the display independent of the browser's time zone.
            timeZone: 'UTC',
            now: () => new Date(new Date().toLocaleString('sv-SE', {timeZone: 'America/Sao_Paulo'}).replace(' ', 'T') + 'Z'),
            locale: 'pt-br',
            firstDay: 1,
            buttonText: {today: 'Hoje', month: 'Mês', week: 'Semana', day: 'Dia'},
            headerToolbar: isPicker ? {left: 'prev,next today', center: 'title', right: 'dayGridMonth,timeGridWeek,timeGridDay'} : false,
            allDaySlot: false,
            dayMaxEvents: isPicker ? 2 : true,
            moreLinkText: 'mais',
            noEventsText: 'Nenhuma publicação',
            height: isPicker ? (innerWidth < 640 ? 340 : 440) : 'auto',
            selectable: isPicker,
            selectMirror: false,
            unselectAuto: !isPicker,
            eventTimeFormat: {hour: '2-digit', minute: '2-digit', hour12: false},
            slotLabelFormat: {hour: '2-digit', minute: '2-digit', hour12: false},
            editable: !isPicker,
            eventDurationEditable: false,
            events: async (info, success, failure) => {
                const query = new URLSearchParams();
                query.set('start', info.startStr.slice(0, 10));
                query.set('end', info.endStr.slice(0, 10));
                const error = isPicker ? dialogError : root.querySelector('[data-calendar-error]');
                try {
                    const data = await readResponse(await fetch(root.dataset.calendarUrl + '?' + query));
                    report(error);
                    success(data.events.map(event => ({...event, editable: !isPicker && event.editable})));
                } catch (err) {
                    report(error, err.message);
                    failure(err);
                }
            },
            ...options,
        });
    }

    function setSchedule(value) {
        if (!scheduleForm) return;
        const field = scheduleForm.elements.scheduled_at;
        field.value = value;
        field.dispatchEvent(new Event('change', {bubbles: true}));
    }

    function markSelectedTime(value) {
        if (!picker || !value) return;
        if (!['timeGridDay', 'timeGridWeek'].includes(picker.view.type)) return;
        const start = new Date(`${value.slice(0, 16)}:00Z`);
        if (Number.isNaN(start.getTime())) return;
        picker.select({start, end: new Date(start.getTime() + 30 * 60 * 1000)});
    }

    async function suggestSchedule(form) {
        const deadlineLabel = form.querySelector('[data-publication-deadline]');
        const suggestion = form.querySelector('[data-schedule-suggestion]');
        deadlineLabel.parentElement.hidden = false;
        const deadline = form.dataset.deadline;
        suggestion.replaceChildren();
        deadlineLabel.textContent = deadline ? 'Prazo final: ' + deadline.slice(0, 10).split('-').reverse().join('/') + ' às ' + deadline.slice(11, 16) : 'Prazo final não definido';
        if (!deadline) return;
        const nowText = new Date().toLocaleString('sv-SE', {timeZone: 'America/Sao_Paulo'}).replace(' ', 'T').slice(0, 16);
        if (deadline <= nowText) return;
        const start = nowText.slice(0, 10);
        const endDate = new Date(start + 'T00:00:00Z');
        endDate.setUTCDate(endDate.getUTCDate() + 15);
        const end = endDate.toISOString().slice(0, 10);
        try {
            const data = await readResponse(await fetch(root.dataset.calendarUrl + '?' + new URLSearchParams({start, end})));
            if (form !== scheduleForm || pickerSection.hidden) return;
            const occupied = data.events.filter(event => String(event.id) !== form.dataset.publication).map(event => new Date(event.start.slice(0, 16) + ':00Z').getTime());
            let candidate;
            for (let i = 0; i < 14 && !candidate; i++) {
                const day = new Date(start + 'T00:00:00Z');
                day.setUTCDate(day.getUTCDate() + i);
                for (const hour of ['09:00', '12:00', '15:00', '18:00']) {
                    const value = day.toISOString().slice(0, 10) + 'T' + hour;
                    const timestamp = new Date(value + ':00Z').getTime();
                    if (value > nowText && value <= deadline && occupied.every(existing => Math.abs(existing - timestamp) >= 3600000)) { candidate = value; break; }
                }
            }
            if (!candidate) { suggestion.textContent = 'Nenhum horário sugerido nos próximos 14 dias.'; return; }
            const button = document.createElement('button');
            button.type = 'button';
            button.textContent = 'Usar sugestão: ' + candidate.slice(0, 10).split('-').reverse().join('/') + ' às ' + candidate.slice(11);
            button.addEventListener('click', () => { setSchedule(candidate); picker.changeView('timeGridDay', candidate.slice(0, 10)); markSelectedTime(candidate); });
            suggestion.append(button);
        } catch { suggestion.textContent = 'Não foi possível consultar horários para sugestão.'; }
    }

    function openPicker(form) {
        scheduleForm = form;
        if (!window.FullCalendar) {
            report(dialogError, 'O calendário não pôde ser carregado. Digite a data e o horário no formulário.');
            return;
        }
        pickerSection.hidden = false;
        suggestSchedule(form);
        const date = form.elements.scheduled_at.value;
        if (picker) picker.destroy();
        picker = calendarFor(pickerSection.querySelector('[data-picker-calendar]'), true, {
            initialView: 'dayGridMonth',
            initialDate: date.slice(0, 10) || root.dataset.today,
            eventContent(info) {
                const label = document.createElement('span');
                label.className = 'publicity-picker-event-label';
                label.textContent = `${info.timeText} · ${info.event.title}`;
                label.title = `${info.timeText} · ${info.event.title}`;
                return {domNodes: [label]};
            },
            moreLinkClick: 'day',
            dateClick(info) {
                if (info.allDay) {
                    const currentTime = form.elements.scheduled_at.value.slice(11) || '12:00';
                    setSchedule(info.dateStr + 'T' + currentTime);
                    picker.changeView('timeGridDay', info.dateStr);
                } else {
                    const selected = info.dateStr.slice(0, 16);
                    setSchedule(selected);
                    markSelectedTime(selected);
                    form.elements.scheduled_at.focus();
                }
            },
            eventClick(info) {
                info.jsEvent.preventDefault();
                if (info.view.type === 'dayGridMonth') picker.changeView('timeGridDay', info.event.startStr.slice(0, 10));
                report(dialogError, '');
            },
        });
        picker.render();
    }

    function resetDialog(title) {
        detailRequest?.abort();
        warningRequest?.abort();
        picker?.destroy();
        picker = null;
        scheduleForm = null;
        pickerSection.hidden = true;
        body.replaceChildren();
        report(dialogError);
        dialog.querySelector('[data-dialog-title]').textContent = title;
        if (!dialog.open) dialog.showModal();
    }

    async function openDetails(url, newTime, editImmediately = false) {
        resetDialog('Publicação');
        const controller = new AbortController();
        detailRequest = controller;
        body.setAttribute('aria-busy', 'true');
        body.textContent = 'Carregando publicação…';
        try {
            const response = await fetch(url, {signal: controller.signal});
            if (!response.ok || response.redirected) throw new Error('Não foi possível carregar a publicação.');
            const html = await response.text();
            if (controller.signal.aborted) return;
            body.innerHTML = html;
            if (newTime || editImmediately) {
                const edit = body.querySelector('[data-edit-publication]');
                if (edit) {
                    scheduleForm = edit.querySelector('form');
                    if (editImmediately) {
                        const description = body.querySelector('p.text-sm.text-gray-600')?.textContent.trim();
                        dialog.querySelector('[data-dialog-title]').textContent = 'Editar publicação' + (description ? ' · ' + description : '');
                        scheduleForm.classList.remove('mt-3');
                        const fields = scheduleForm.querySelector('.sm\\:grid-cols-2');
                        fields?.classList.remove('grid', 'sm:grid-cols-2');
                        fields?.classList.add('space-y-3');
                        scheduleForm.querySelector('[data-pick-date]')?.remove();
                        body.replaceChildren(scheduleForm);
                        openPicker(scheduleForm);
                        updateWarnings(scheduleForm);
                    } else {
                        edit.open = true;
                    }
                    if (newTime) setSchedule(newTime);
                    if (!editImmediately) scheduleForm.elements.scheduled_at.focus();
                }
            }
        } catch (err) {
            if (err.name !== 'AbortError') {
                body.replaceChildren();
                report(dialogError, err.message);
            }
        } finally {
            if (!controller.signal.aborted) body.removeAttribute('aria-busy');
        }
    }

    async function updateWarnings(form) {
        const list = form.querySelector('[data-warnings]');
        warningRequest?.abort();
        list.replaceChildren();
        list.hidden = true;
        const time = form.elements.scheduled_at.value;
        if (!time) return;
        const query = new URLSearchParams({
            scheduled_at: time, channel: form.elements.channel.value, requirement: form.dataset.requirement,
        });
        if (form.dataset.publication) query.set('publication', form.dataset.publication);
        const controller = new AbortController();
        warningRequest = controller;
        let warnings = [];
        try {
            const data = await readResponse(await fetch(root.dataset.warningsUrl + '?' + query, {signal: controller.signal}));
            warnings = data.warnings.filter(text => text !== 'A divulgação está prevista depois do prazo principal da demanda.');
        } catch (err) {
            if (err.name === 'AbortError') return;
            warnings.push('Não foi possível consultar os conflitos neste horário.');
        }
        if (controller.signal.aborted) return;
        warnings.forEach(text => {
            const entry = document.createElement('li');
            entry.className = 'px-3 py-2';
            entry.textContent = text;
            list.append(entry);
        });
        list.hidden = !warnings.length;
    }

    async function loadDemand(url) {
        demandRequest?.abort();
        const controller = new AbortController();
        demandRequest = controller;
        const headerTitle = demandDialog.querySelector('[data-demand-title]');
        const headerSummary = demandDialog.querySelector('[data-demand-summary]');
        const headerMenu = demandDialog.querySelector('[data-demand-menu]');
        headerTitle.textContent = 'Carregando demanda…';
        headerSummary.replaceChildren();
        headerMenu.replaceChildren();
        demandBody.setAttribute('aria-busy', 'true');
        try {
            const response = await fetch(url, {
                headers: {'X-Requested-With': 'XMLHttpRequest'}, signal: controller.signal,
            });
            if (!response.ok || response.redirected) throw new Error('Não foi possível carregar a demanda.');
            const html = await response.text();
            if (!controller.signal.aborted) {
                demandBody.innerHTML = html;
                const summaryFragment = demandBody.querySelector('[data-demand-summary-fragment]');
                const facts = summaryFragment?.querySelector('[data-demand-facts]');
                const title = facts?.querySelector('[data-demand-title-fragment]');
                if (title) headerTitle.textContent = title.textContent.trim();
                const sourceIcon = facts?.querySelector('.type-icon-box i');
                const headerIcon = demandDialog.querySelector('[data-demand-type-icon]');
                if (sourceIcon && headerIcon) headerIcon.className = sourceIcon.className;
                facts?.querySelector('.type-icon-box')?.remove();
                title?.remove();
                const statusRow = facts?.querySelector(':scope > div:first-child');
                if (statusRow) headerSummary.append(...statusRow.querySelectorAll('.publicity-status-pill'));
                const options = summaryFragment?.querySelector('.publicity-demand-options');
                if (options) headerMenu.append(options);
                summaryFragment?.remove();
            }
        } catch (error) {
            if (error.name !== 'AbortError') {
                demandBody.textContent = error.message;
                headerTitle.textContent = 'Demanda';
            }
        } finally {
            if (!controller.signal.aborted) demandBody.removeAttribute('aria-busy');
        }
    }

    if (demandDialog) {
        root.addEventListener('click', event => {
            const link = event.target.closest('[data-open-demand]');
            if (link && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey && event.button === 0) {
                event.preventDefault();
                demandUrl = link.href;
                demandChanged = false;
                demandBody.textContent = 'Carregando detalhes…';
                demandDialog.showModal();
                loadDemand(demandUrl);
            }
            if (event.target.closest('[data-close-demand]') || event.target === demandDialog) demandDialog.close();
        });
        demandDialog.addEventListener('close', () => {
            demandBody.querySelector('[data-format-dialog]')?.close();
            demandRequest?.abort();
            if (demandChanged) window.location.reload();
        });
        demandBody.addEventListener('submit', async event => {
            const form = event.target;
            if (form.method.toLowerCase() !== 'post') return;
            if (form.matches('[data-format-review]')) return;
            event.preventDefault();
            if (form.matches('[data-confirm-publication]') && !(await confirmPublished())) return;
            if (form.matches('[data-reopen-publication]') && !(await confirmPublished(true))) return;
            const button = event.submitter;
            const data = new FormData(form, button);
            if (button) button.disabled = true;
            try {
                const response = await fetch(form.getAttribute('action'), {
                    method: 'POST', body: data,
                    headers: {'X-Requested-With': 'XMLHttpRequest'},
                });
                await readResponse(response);
                demandChanged = true;
                demandBody.querySelector('[data-format-dialog]')?.close();
                await loadDemand(demandUrl);
            } catch (error) {
                const errorBox = form.querySelector('[data-format-error]');
                if (errorBox) {
                    errorBox.textContent = error.message;
                    errorBox.hidden = false;
                } else window.alert(error.message);
            } finally {
                if (button) button.disabled = false;
            }
        });
    }

    root.addEventListener('click', async event => {
        const button = event.target.closest('button');
        if (!button) return;
        if (button.matches('[data-add-publication]')) {
            resetDialog('Adicionar publicação · ' + button.dataset.title);
            const form = root.querySelector('[data-create-publication]').content.firstElementChild.cloneNode(true);
            form.dataset.scheduleForm = '';
            form.dataset.requirement = button.dataset.requirement;
            form.dataset.deadline = button.dataset.deadline;
            form.elements.requirement.value = button.dataset.requirement;
            form.elements.request_id.value = crypto.randomUUID();
            body.append(form);
            form.elements.scheduled_at.value = button.dataset.suggestion || '';
            openPicker(form);
            updateWarnings(form);
        } else if (button.matches('[data-edit-scheduled-publication]')) {
            openDetails(button.dataset.publicationUrl, null, true);
        } else if (button.matches('[data-open-format-request]')) {
            button.closest('.publicity-more-menu')?.removeAttribute('open');
            button.closest('[data-demand-content]')?.querySelector('[data-format-dialog]')?.showModal();
        } else if (button.matches('[data-close-format]')) {
            button.closest('[data-format-dialog]')?.close();
        } else if (button.matches('[data-publication-url]')) {
            openDetails(button.dataset.publicationUrl);
        } else if (button.matches('[data-close-dialog]')) {
            dialog.close();
        } else if (button.matches('[data-pick-date]')) {
            openPicker(button.form);
        } else if (button.matches('[data-copy-caption]')) {
            try {
                await navigator.clipboard.writeText(body.querySelector('[data-caption]').textContent);
                button.textContent = 'Legenda copiada';
            } catch {
                report(dialogError, 'Não foi possível copiar a legenda. Selecione o texto para copiá-lo.');
            }
        }
    });

    dialog.addEventListener('close', () => {
        detailRequest?.abort();
        warningRequest?.abort();
        body.removeAttribute('aria-busy');
    });
    dialog.addEventListener('change', event => {
        const form = event.target.form;
        if (form?.matches('[data-schedule-form]') && ['scheduled_at', 'channel'].includes(event.target.name)) {
            updateWarnings(form);
            if (picker && form === scheduleForm && event.target.name === 'scheduled_at' && event.target.value) {
                picker.gotoDate(event.target.value.slice(0, 10));
                markSelectedTime(event.target.value);
            }
        }
    });
    dialog.addEventListener('submit', async event => {
        const form = event.target.closest('[data-publication-form]');
        if (!form) return;
        event.preventDefault();
        const submitter = event.submitter;
        const data = new FormData(form, submitter);
        const action = data.get('action');
        if (action === 'cancelled' && !window.confirm('Cancelar esta publicação?')) return;
        if (action === 'confirmed' && !window.confirm('Confirmar que esta publicação foi realizada?')) return;
        if (action === 'reopened' && !window.confirm('Reabrir esta publicação e preservar o histórico da confirmação?')) return;
        if (submitter) submitter.disabled = true;
        report(dialogError);
        try {
            await readResponse(await fetch(form.action, {method: 'POST', body: data}));
            if (demandDialog?.open && demandUrl) {
                demandChanged = true;
                dialog.close();
                await loadDemand(demandUrl);
            } else {
                const next = new URL(location.href);
                next.searchParams.delete('publicacao');
                location.replace(next);
            }
        } catch (err) {
            report(dialogError, err.message);
            dialogError.scrollIntoView({block: 'nearest'});
        } finally {
            if (submitter) submitter.disabled = false;
        }
    });

    if (main && window.FullCalendar) {
        const view = params.get('vista');
        const initialDate = params.get('dia');
        const calendar = calendarFor(main, false, {
            initialView: views.includes(view) ? (view === 'timeGridWeek' && innerWidth < 640 ? 'listWeek' : view) : (innerWidth < 640 ? 'listWeek' : 'timeGridWeek'),
            headerToolbar: false,
            firstDay: 0,
            fixedWeekCount: false,
            dayMaxEvents: 3,
            noEventsContent: 'Nenhuma publicação neste período.',
            initialDate: /^\d{4}-\d{2}-\d{2}$/.test(initialDate || '') ? initialDate : root.dataset.today,
            datesSet(info) {
                root.querySelector('[data-publicity-title]').textContent = info.view.title;
                const activeView = info.view.type === 'listWeek' ? 'timeGridWeek' : info.view.type;
                root.querySelectorAll('[data-publicity-view]').forEach(button => {
                    const active = button.dataset.publicityView === activeView;
                    button.classList.toggle('is-active', active);
                    button.setAttribute('aria-pressed', String(active));
                });
                const url = new URL(location.href);
                url.searchParams.set('dia', info.view.calendar.getDate().toISOString().slice(0, 10));
                url.searchParams.set('vista', activeView);
                history.replaceState(null, '', url);
            },
            eventClick(info) {
                info.jsEvent.preventDefault();
                openDetails(info.event.url);
            },
            eventDrop(info) {
                const time = info.event.startStr.slice(0, 16);
                info.revert();
                openDetails(info.event.url, time);
            },
        });
        function resizeCalendar() {
            const legend = root.querySelector('.publicity-calendar-legend');
            const bottomSpace = legend.getBoundingClientRect().height + 40;
            const availableHeight = window.innerHeight - main.getBoundingClientRect().top - bottomSpace;
            calendar.setOption('height', Math.max(220, availableHeight));
        }
        calendar.render();
        resizeCalendar();
        root.querySelector('[data-publicity-prev]').addEventListener('click', () => calendar.prev());
        root.querySelector('[data-publicity-next]').addEventListener('click', () => calendar.next());
        root.querySelector('[data-publicity-today]').addEventListener('click', () => calendar.today());
        root.querySelectorAll('[data-publicity-view]').forEach(button => {
            button.addEventListener('click', () => {
                const selected = button.dataset.publicityView;
                calendar.changeView(selected === 'timeGridWeek' && innerWidth < 640 ? 'listWeek' : selected);
            });
        });
        window.addEventListener('resize', () => {
            if (calendar.view.type === 'timeGridWeek' && innerWidth < 640) calendar.changeView('listWeek');
            else if (calendar.view.type === 'listWeek' && innerWidth >= 640) calendar.changeView('timeGridWeek');
            resizeCalendar();
        });
        window.setInterval(() => {
            if (!document.hidden && !dialog.open) calendar.refetchEvents();
        }, 60000);
    } else if (main) {
        report(root.querySelector('[data-calendar-error]'), 'Não foi possível carregar o calendário. Atualize a página.');
    }
    const initial = root.querySelector('[data-initial-publication]');
    if (initial) openDetails(initial.dataset.initialPublication);
})();

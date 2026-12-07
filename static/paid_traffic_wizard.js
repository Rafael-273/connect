const wizard = document.querySelector('[data-paid-wizard]');
if (wizard) {
    const steps = [...wizard.querySelectorAll('[data-paid-step]')];
    const back = wizard.querySelector('[data-step-back]');
    const next = wizard.querySelector('[data-step-next]');
    const submit = wizard.querySelector('[data-step-submit]');
    const status = wizard.querySelector('[data-step-status]');
    let current = Math.max(0, steps.findIndex(step => step.querySelector('.errorlist')));
    function showStep(moveFocus = false) {
        steps.forEach((step, index) => { step.hidden = index !== current; });
        back.hidden = current === 0;
        next.hidden = current === steps.length - 1;
        submit.hidden = current !== steps.length - 1;
        status.hidden = false;
        status.textContent = `Etapa ${current + 1} de ${steps.length}`;
        if (moveFocus) steps[current].querySelector('input, select, textarea')?.focus();
    }
    next.addEventListener('click', () => {
        const invalid = [...steps[current].querySelectorAll('input, select, textarea')].find(field => !field.checkValidity());
        if (invalid) {
            invalid.reportValidity();
            return;
        }
        current += 1;
        showStep(true);
    });
    back.addEventListener('click', () => {
        current -= 1;
        showStep(true);
    });
    wizard.addEventListener('submit', event => {
        if (current < steps.length - 1) {
            event.preventDefault();
            next.click();
        }
    });
    showStep();
}

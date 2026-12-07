const progress = document.querySelector('[data-paid-research-status]');
if (progress) {
    async function readProgress() {
        try {
            const response = await fetch(progress.dataset.paidResearchStatus, { headers: { Accept: 'application/json' } });
            if (!response.ok || response.redirected) return;
            const result = await response.json();
            if (['done', 'failed', 'cancelled'].includes(result.status)) {
                window.location.reload();
                return;
            }
            if (result.progress) progress.textContent = result.progress + '.';
        } catch {
            // The current progress and the manual refresh stay available.
        }
        window.setTimeout(readProgress, 5000);
    }
    window.setTimeout(readProgress, 5000);
}

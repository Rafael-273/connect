const intro = document.getElementById('intro');
const result = document.getElementById('result');
const stage = document.getElementById('stage');
const envelope = document.getElementById('env');
const openButton = document.getElementById('open');
const footer = document.querySelector('.footer');

function openInvitation() {
    if (openButton.disabled) return;

    stage.classList.add('opening');
    envelope.disabled = true;
    openButton.disabled = true;
    const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)').matches;
    setTimeout(() => {
        intro.classList.add('hidden');
        footer.classList.remove('hidden');
        result.classList.remove('hidden');
        result.focus({ preventScroll: true });
        window.scrollTo(0, 0);
    }, reducedMotion ? 30 : 1400);
}

openButton.addEventListener('click', openInvitation);
envelope.addEventListener('click', openInvitation);

document.getElementById('close').addEventListener('click', () => {
    result.classList.add('hidden');
    intro.classList.remove('hidden');
    footer.classList.add('hidden');
    stage.classList.remove('opening');
    envelope.disabled = false;
    openButton.disabled = false;
    openButton.focus({ preventScroll: true });
    window.scrollTo(0, 0);
});

document.getElementById('share').addEventListener('click', async () => {
    const url = document.querySelector('link[rel="canonical"]').href;
    const text = 'Vamos celebrar o Natal juntos? A Igreja Filadélfia convida você e sua família '
        + 'para o Espetáculo de Natal, uma noite para reviver a história do nascimento de Jesus.\n\n'
        + 'Domingo, 20 de dezembro, às 19h, em Itaipuaçu.\n\nAbra o convite:';

    if (navigator.share) {
        try {
            await navigator.share({ title: document.title, text, url });
            return;
        } catch (error) {
            if (error.name === 'AbortError') return;
        }
    }

    window.location.assign('https://wa.me/?text=' + encodeURIComponent(text + ' ' + url));
});

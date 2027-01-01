const {chromium} = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE);
const {execFileSync} = require('node:child_process');
const {mkdtempSync, readFileSync, rmSync} = require('node:fs');
const {tmpdir} = require('node:os');
const {join} = require('node:path');
const assert = require('node:assert/strict');

(async () => {
    const directory = mkdtempSync(join(tmpdir(), 'block-preview-'));
    const video = join(directory, 'sample.mp4');
    execFileSync('ffmpeg', ['-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
        'color=red:s=64x64:r=30:d=1', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-y', video]);
    const browser = await chromium.launch({headless: true, executablePath: process.env.FILADELFIA_CHROME_PATH,
        args: ['--autoplay-policy=no-user-gesture-required']});
    try {
        const page = await browser.newPage();
        const source = 'data:video/mp4;base64,' + readFileSync(video).toString('base64');
        await page.setContent(`<main><section data-project-block-id="t-1">
            <div class="project-media-block__controls"></div>
            <h3 class="project-media-block__title">Cultos</h3>
            <div data-media-sortable>
                <div data-media-id="1"><button data-media-trim data-media-name="Primeiro" data-media-url="${source}" data-media-trim-ranges='[{"start_ms":100,"end_ms":300},{"start_ms":500,"end_ms":700}]'></button></div>
                <div data-media-id="2"><button data-media-trim data-media-name="Segundo" data-media-url="${source}#second" data-media-trim-ranges="[]" data-media-trim-start="200" data-media-trim-end="500"></button></div>
            </div></section></main>`);
        await page.addScriptTag({path: join(process.cwd(), 'static/external_media_block_preview.js')});
        await page.getByRole('button', {name: 'Assistir bloco'}).click();
        const dialog = page.locator('dialog.block-sequence-preview');
        await dialog.getByText('Primeiro · trecho 1 de 3').waitFor();
        await dialog.getByText('Primeiro · trecho 2 de 3').waitFor({timeout: 10000}).catch(async error => { console.error(await dialog.locator('video').evaluate(v => ({error: v.error?.message, code: v.error?.code, ready: v.readyState, paused:v.paused, src:v.src}))); throw error; });
        await dialog.getByText('Segundo · trecho 3 de 3').waitFor({timeout: 10000});
        await dialog.getByText('Prévia do bloco concluída.').waitFor({timeout: 10000});
        await dialog.getByRole('button', {name: 'Fechar'}).click();
        await page.locator('[data-media-id="2"] button').evaluate(node => node.remove());
        await page.getByRole('button', {name: 'Assistir bloco'}).click();
        await dialog.getByText('Aguarde todos os vídeos do bloco ficarem prontos para assistir à sequência.').waitFor();
        assert.equal(await dialog.locator('video').getAttribute('src'), null);
    } finally {
        await browser.close();
        rmSync(directory, {recursive: true, force: true});
    }
})().catch(error => {console.error(error); process.exitCode = 1});

const {chromium} = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE || 'playwright-core');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');

async function run() {
    const browser = await chromium.launch({
        headless: true, executablePath: process.env.FILADELFIA_CHROME_PATH || undefined,
    });
    const url = process.env.FILADELFIA_QA_URL;
    const session = {name: 'sessionid', value: process.env.FILADELFIA_QA_SESSION, domain: new URL(url).hostname, path: '/'};
    const errors = [];
    const desktop = await browser.newContext({viewport: {width: 1440, height: 900}});
    await desktop.addCookies([session]);
    const sourceVideo = readFileSync(process.env.FILADELFIA_QA_VIDEO);
    const sourceAudio = Buffer.from(process.env.FILADELFIA_QA_SAMPLE, 'base64');

    function serveMedia(route, content, contentType) {
        const range = /^bytes=(\d+)-(\d*)$/.exec(route.request().headers().range || '');
        if (!range) return route.fulfill({
            status: 200, contentType, headers: {'accept-ranges': 'bytes'}, body: content,
        });
        const from = Number(range[1]), to = Math.min(content.length - 1, Number(range[2]) || content.length - 1);
        return route.fulfill({
            status: 206, contentType,
            headers: {'accept-ranges': 'bytes', 'content-range': `bytes ${from}-${to}/${content.length}`},
            body: content.subarray(from, to + 1),
        });
    }

    async function serveSources(context) {
        await context.route('**/preview/sources/**', route => {
            if (new URL(route.request().url()).searchParams.has('thumbnail')) {
                return route.fulfill({status: 202, json: {status: 'PENDING'}});
            }
            if (new URL(route.request().url()).searchParams.has('waveform')) {
                return route.fulfill({status: 200, json: {durationMs: 10000, peaks: [.1, .2]}});
            }
            return serveMedia(route, sourceVideo, 'video/mp4');
        });
        await context.route('**/narrations/*/audio/**', route => serveMedia(route, sourceAudio, 'audio/mpeg'));
    }
    await serveSources(desktop);
    const page = await desktop.newPage();
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(() => {
        const play = HTMLMediaElement.prototype.play;
        window.narrationChannels = new Set();
        for (const [name, key] of [['ConnectPreviewAudio', 'audioControllers'], ['ConnectPreviewSoundtrackClock', 'audioClocks']]) {
            let klass;
            window[key] = [];
            Object.defineProperty(window, name, {
                configurable: true,
                get: () => klass,
                set: original => {
                    klass = class extends original {
                        constructor(...args) {
                            super(...args);
                            window[key].push(this);
                        }
                    };
                },
            });
        }
        HTMLMediaElement.prototype.play = function () {
            if (this instanceof HTMLAudioElement && /\/narrations\/.+\/audio\//.test(this.src)) {
                window.narrationChannels.add(this);
            }
            return play.call(this);
        };
    });
    await page.route('https://samples.example.com/test.mp3', route => serveMedia(route, sourceAudio, 'audio/mpeg'));
    try {
        await page.goto(url, {waitUntil: 'domcontentloaded'});
        await page.waitForFunction(() => document.querySelector('#preview-video').readyState >= 3);
        await page.locator('#editor-more-actions').click();
        await page.locator('#editor-more-menu').getByRole('menuitem', {name: 'Narração com IA'}).click();
        const dialog = page.locator('#narration-dialog');
        await dialog.waitFor({state: 'visible'});
        await dialog.locator('#narration-script').fill('Um roteiro para teste');
        await dialog.getByText('Roteiro com IA', {exact: true}).click();
        await dialog.getByRole('button', {name: 'Corrigir gramática'}).click();
        await page.waitForFunction(() => document.querySelector('#narration-script').value === 'Este é o roteiro revisado com IA.');
        await dialog.getByRole('button', {name: 'Escolher voz'}).click();
        await dialog.getByRole('button', {name: 'Ouvir amostra'}).click();
        await page.waitForFunction(() => document.querySelector('[data-sample]').readyState >= 2);
        await dialog.getByRole('button', {name: 'Favoritar', exact: true}).click();
        await dialog.getByRole('button', {name: 'Remover dos favoritos'}).waitFor();
        await dialog.getByRole('button', {name: 'Favoritas', exact: true}).click();
        await dialog.getByRole('button', {name: 'Selecionar voz'}).click();
        await dialog.getByRole('button', {name: 'Configurar narração'}).click();
        const generate = dialog.getByRole('button', {name: 'Gerar narração'});
        const waiting = page.waitForResponse(response => response.url().endsWith('/narrations/generate/'));
        await generate.click();
        await dialog.getByText('Gerando narração… Você pode fechar esta janela e continuar editando.').waitFor();
        assert.equal(await generate.isDisabled(), true);
        await dialog.getByRole('button', {name: 'Fechar narração'}).click();
        assert.equal(await dialog.isVisible(), false);
        assert.equal(await page.locator('.editor-track--narration [data-clip-key]').count(), 0);
        await page.locator('#preview-play').click();
        await page.waitForFunction(() => Number(document.querySelector('#preview-range').value) >= 400);
        await page.locator('#preview-play').click();
        await page.waitForFunction(() => document.querySelector('#preview-video').paused);
        await page.locator('#editor-more-actions').click();
        await page.locator('#editor-more-menu').getByRole('menuitem', {name: 'Narração com IA'}).click();
        await waiting;
        await dialog.getByRole('button', {name: 'Adicionar à timeline'}).waitFor();
        const preview = dialog.locator('[data-result]');
        await preview.evaluate(audio => audio.play());
        await page.waitForFunction(() => document.querySelector('[data-result]').currentTime > 0);
        assert.equal(await dialog.locator('[data-version-script]').textContent(), 'Este é o roteiro revisado com IA.');
        const playhead = Number(await page.locator('#preview-range').inputValue());
        assert.ok(playhead >= 400);
        await dialog.getByRole('button', {name: 'Adicionar à timeline'}).click();
        const clips = page.locator('.editor-track--narration [data-clip-key]');
        await clips.first().waitFor();
        assert.equal(await clips.first().evaluate(node => node._timeline.item.start), playhead);
        await page.evaluate(() => window.narrationChannels.clear());
        await page.locator('#preview-play').click();
        const clocks = await page.waitForFunction(() => {
            const audio = [...window.narrationChannels].find(channel => !channel.paused && channel.currentTime > .1);
            const video = [...document.querySelectorAll('.preview-stage video')].find(player => !player.paused);
            return audio && video ? [video.currentTime, audio.currentTime] : null;
        }, null, {timeout: 5000}).then(result => result.jsonValue()).catch(async error => {
            const diagnostics = await page.evaluate(() => {
                const media = channel => ({src: channel.src, paused: channel.paused, time: channel.currentTime,
                    ready: channel.readyState, error: channel.error?.code, load: channel.networkState});
                return {
                    range: document.querySelector('#preview-range').value,
                    videos: [...document.querySelectorAll('.preview-stage video')].map(media),
                    clocks: window.audioClocks.map(clock => ({playing: clock.playing, loading: clock.loading, advancing: clock.advancing})),
                    audio: window.audioControllers.map(controller => ({playing: controller.isPlaying, position: controller.position,
                        tracks: controller.tracks, channels: controller.channels.map(media)})),
                };
            });
            throw new Error(error.message + '\n' + JSON.stringify(diagnostics));
        });
        assert.ok(Math.abs(clocks[0] - clocks[1] - playhead / 1000) < .25, String(clocks));
        await page.locator('#preview-play').click();
        await page.locator('[data-history="undo"]').click();
        await clips.first().waitFor({state: 'detached'});
        await page.locator('[data-history="redo"]').click();
        await clips.first().waitFor();
        await page.reload({waitUntil: 'domcontentloaded'});
        await clips.first().waitFor();
        await clips.first().click();
        await page.getByRole('button', {name: 'Ver origem e versões'}).click();
        await dialog.getByRole('button', {name: 'Substituir nesta timeline'}).waitFor();
        assert.equal(await dialog.locator('[data-version-script]').textContent(), 'Este é o roteiro revisado com IA.');
        await dialog.getByRole('button', {name: 'Fechar narração'}).click();

        const mobile = await browser.newContext({viewport: {width: 390, height: 844}, isMobile: true, hasTouch: true, deviceScaleFactor: 1});
        await mobile.addCookies([session]);
        await serveSources(mobile);
        const phone = await mobile.newPage();
        phone.on('pageerror', error => errors.push(error.message));
        await phone.goto(url, {waitUntil: 'domcontentloaded'});
        await phone.locator('#mobile-add').tap();
        await phone.locator('#add-timeline-narration').tap();
        const sheet = phone.locator('#narration-dialog');
        await sheet.waitFor();
        await sheet.locator('#narration-script').fill('Roteiro em edição no celular.');
        await sheet.getByRole('button', {name: 'Minhas narrações'}).tap();
        await sheet.getByRole('button', {name: 'Ouvir versão'}).tap();
        await sheet.getByRole('button', {name: 'Adicionar à timeline'}).waitFor();
        const geometry = await sheet.evaluate(node => ({
            width: node.getBoundingClientRect().width, viewport: innerWidth, bodyWidth: node.querySelector('.narration-body').scrollWidth,
        }));
        assert.equal(geometry.width, geometry.viewport);
        assert.ok(geometry.bodyWidth <= geometry.width);
        await sheet.getByRole('button', {name: 'Roteiro', exact: true}).tap();
        assert.equal(await sheet.locator('#narration-script').inputValue(), 'Roteiro em edição no celular.');
        await sheet.getByRole('button', {name: 'Fechar narração'}).tap();
        const mobileClips = phone.locator('.editor-track--narration [data-clip-key]');
        assert.equal(await mobileClips.count(), 1);
        await mobileClips.first().tap();
        await phone.locator('.editor-mobile-actions [data-mobile-adjustment="audio"]').tap();
        await phone.getByRole('button', {name: 'Ver origem e versões'}).waitFor();
        assert.deepEqual(errors, []);
        console.log('Narração verificada em desktop e mobile, com aprovação, histórico e reabertura.');
    } finally {
        await browser.close();
    }
}
run().catch(error => { console.error(error); process.exitCode = 1; });

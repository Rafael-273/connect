const {chromium} = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE || 'playwright-core');
const assert = require('node:assert/strict');

const url = process.env.FILADELFIA_QA_URL;
const videoSelector = '.editor-track--video [data-clip-key]';
const audioSelector = '.editor-track--audio [data-clip-key]';
const linkSelector = '#source-av-link';

async function verify(page, mobile) {
    const video = page.locator(videoSelector).first();
    const audio = page.locator(audioSelector).first();
    const link = page.locator(linkSelector);
    const interact = (node) => mobile ? node.tap() : node.click();
    const save = async (path, edit) => {
        const response = page.waitForResponse(response =>
            response.url().includes(path) && response.request().method() === 'POST');
        await edit();
        assert.equal((await response).status(), 200);
    };
    const linked = (count) => page.waitForFunction(expected =>
        [...document.querySelectorAll('#editor-tracks [data-clip-key]')].filter(node => node._timeline?.item.linkGroupId).length === expected, count);
    await page.goto(url, {waitUntil: 'domcontentloaded'});
    await video.waitFor();
    assert.equal(await page.locator(audioSelector).count(), 1);
    assert.equal(await page.locator(videoSelector).count(), 2);
    await interact(video);
    await link.waitFor();
    assert.match(await link.getAttribute('aria-label'), /^Desvincular/);
    assert.equal(await page.locator('#editor-tracks .is-selected').count(), 2);

    await save('/source-audio/', () => interact(link));
    await linked(0);
    assert.equal(await page.locator('#editor-tracks .is-selected').count(), 2);
    await interact(audio);
    assert.equal(await page.locator('#editor-tracks .is-selected').count(), 1);
    if (mobile) {
        await interact(link);
        await interact(video);
    } else {
        await video.click({modifiers: ['Shift']});
    }
    assert.match(await link.getAttribute('aria-label'), /^Vincular/);
    await save('/source-audio/', () => interact(link));
    await linked(2);
    if (mobile) return;

    // Trimming the picture edge trims both linked clips in one revision.
    await save('/video-trim/', async () => {
        const box = await video.boundingBox();
        const x = box.x + box.width - 2, y = box.y + box.height / 2;
        await page.mouse.move(x, y);
        await page.mouse.down();
        await page.mouse.move(x - box.width / 5, y, {steps: 8});
        await page.mouse.up();
    });
    await page.waitForFunction(selector => document.querySelector(selector)._timeline.item.end < 2000, videoSelector);
    assert.equal(await video.evaluate(node => node._timeline.item.end), await audio.evaluate(node => node._timeline.item.end));
    await save('/undo/', () => page.locator('[data-history="undo"]').click());
    await page.waitForFunction(selector => document.querySelector(selector)._timeline.item.end === 2000, videoSelector);

    await interact(video);
    await save('/source-audio/', () => interact(link));
    await linked(0);
    await save('/source-audio/', async () => {
        const box = await audio.boundingBox();
        const x = box.x + box.width / 2, y = box.y + box.height / 2;
        await page.mouse.move(x, y);
        await page.mouse.down();
        await page.mouse.move(x + box.width, y, {steps: 8});
        await page.mouse.up();
    });
    await page.waitForFunction(selector => document.querySelector(selector)._timeline.item.start === 2000, audioSelector);
    assert.equal(await video.evaluate(node => node._timeline.item.start), 0);
    const seek = position => page.locator('#preview-range').evaluate((element, ms) => {
        element.value = ms;
        element.dispatchEvent(new Event('input'));
    }, position);
    await seek(2350);
    await page.locator('#preview-play').click();
    await page.waitForFunction(() => window.qaAudio.some(element => !element.paused && element.currentTime > .35));
    const clock = await page.evaluate(() => {
        const media = [...document.querySelectorAll('.preview-stage video')].find(element => !element.paused);
        return {muted: media.muted, difference: Math.abs(media.currentTime - window.qaAudio.find(element => !element.paused).currentTime)};
    });
    assert.equal(clock.muted, true);
    assert.ok(clock.difference < .18);
    await page.locator('#preview-play').click();
    await page.waitForFunction(() => window.qaAudio.every(element => element.paused));

    await interact(audio);
    await save('/source-audio/', () => page.locator('#delete-segment').click());
    await page.waitForFunction(selector => !document.querySelector(selector), audioSelector);
    assert.equal(await page.locator(videoSelector).count(), 2);
    await page.reload({waitUntil: 'domcontentloaded'});
    await video.waitFor();
    assert.equal(await page.locator(audioSelector).count(), 0);
    await save('/undo/', () => page.locator('[data-history="undo"]').click());
    await audio.waitFor();
    assert.equal(await audio.evaluate(node => node._timeline.item.start), 2000);
    await save('/redo/', () => page.locator('[data-history="redo"]').click());
    await page.waitForFunction(selector => !document.querySelector(selector), audioSelector);
}

(async () => {
    const browser = await chromium.launch({
        headless: true,
        executablePath: process.env.FILADELFIA_CHROME_PATH,
        args: ['--autoplay-policy=no-user-gesture-required'],
    });
    try {
        for (const mobile of [true, false]) {
            const context = await browser.newContext(mobile
                ? {isMobile: true, hasTouch: true, viewport: {width: 390, height: 844}}
                : {viewport: {width: 1440, height: 920}});
            await context.addCookies([{
                name: 'sessionid', value: process.env.FILADELFIA_QA_SESSION,
                domain: new URL(url).hostname, path: '/',
            }]);
            await context.addInitScript(() => {
                window.qaAudio = [];
                window.Audio = new Proxy(window.Audio, {
                    construct(Audio, args) {
                        const element = new Audio(...args);
                        window.qaAudio.push(element);
                        return element;
                    },
                });
            });
            const page = await context.newPage(), errors = [];
            page.on('pageerror', error => errors.push(error.message));
            page.on('dialog', async dialog => {
                errors.push(dialog.message());
                await dialog.dismiss();
            });
            await verify(page, mobile);
            assert.deepEqual(errors, []);
            console.log(mobile
                ? 'Mobile touch selection and linking passed.'
                : 'Desktop trim, move, seek, play, delete, reload, undo and redo passed.');
            await context.close();
        }
    } finally {
        await browser.close();
    }
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});

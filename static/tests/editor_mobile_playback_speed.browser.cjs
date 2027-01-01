const {chromium} = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE);
const assert = require('node:assert/strict');

(async () => {
    const browser = await chromium.launch({headless: true, executablePath: process.env.FILADELFIA_CHROME_PATH});
    try {
        const url = process.env.FILADELFIA_QA_URL;
        for (const width of [320, 375, 430]) {
            const context = await browser.newContext({viewport: {width, height: 844}, isMobile: true, hasTouch: true});
            await context.addCookies([{name: 'sessionid', value: process.env.FILADELFIA_QA_SESSION,
                domain: new URL(url).hostname, path: '/'}]);
            const page = await context.newPage();
            await page.goto(url);
            const speed = page.locator('#preview-playback-speed');
            await speed.waitFor({state: 'attached'});
            const dimensions = await page.evaluate(() => {
                const rect = selector => document.querySelector(selector).getBoundingClientRect().toJSON();
                return {current: rect('#preview-current-time'), total: rect('#preview-total-time'),
                    speed: rect('#preview-playback-speed'), previous: rect('#preview-previous'),
                    play: rect('#preview-play'), transport: rect('.editor-timeline__transport')};
            });
            assert.ok(dimensions.speed.left >= dimensions.current.right, JSON.stringify(dimensions));
            assert.ok(dimensions.speed.left >= dimensions.total.right, JSON.stringify(dimensions));
            assert.ok(dimensions.speed.right <= dimensions.previous.left, JSON.stringify(dimensions));
            assert.ok(dimensions.speed.height >= 40, JSON.stringify(dimensions));
            assert.ok(Math.abs(dimensions.play.x + dimensions.play.width / 2 - width / 2) <= 2);
            await speed.selectOption('1.5');
            assert.equal(await page.locator('#preview-video').evaluate(video => video.playbackRate), 1.5);
            await page.locator('#editor-more-actions').tap();
            const menu = page.locator('#editor-more-menu');
            assert.equal(await menu.locator('[data-open-audio-mixer], [data-open-narration]').count(), 0);
            assert.equal(await menu.getByRole('menuitem', {name: 'Revisar legendas'}).isVisible(), true);
            await page.locator('#editor-more-actions').tap();
            await page.locator('#mobile-tools').tap();
            assert.equal(await page.locator('#mobile-tools-modal [data-open-audio-mixer]').isVisible(), true);
            await page.locator('#mobile-tools-modal [data-open-audio-mixer]').tap();
            assert.equal(await page.locator('#editor-audio-mixer').evaluate(node => node.open), true);
            await page.getByRole('button', {name: 'Fechar mixagem'}).tap();
            await page.locator('#mobile-add').tap();
            assert.equal(await page.locator('#add-timeline-narration').isVisible(), true);
            await page.locator('#add-timeline-narration').tap();
            assert.equal(await page.locator('#narration-dialog').evaluate(node => node.open), true);
            await context.close();
        }
    } finally {
        await browser.close();
    }
})().catch(error => {console.error(error); process.exitCode = 1});

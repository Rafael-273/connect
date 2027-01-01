const {chromium} = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE);
const assert = require('node:assert/strict');

(async () => {
    const browser = await chromium.launch({headless: true, executablePath: process.env.FILADELFIA_CHROME_PATH});
    try {
        const url = process.env.FILADELFIA_QA_URL;
        for (const width of [320, 390, 430]) {
            const context = await browser.newContext({viewport: {width, height: 844}, isMobile: true, hasTouch: true});
            await context.addCookies([{name: 'sessionid', value: process.env.FILADELFIA_QA_SESSION,
                domain: new URL(url).hostname, path: '/'}]);
            const page = await context.newPage();
            await page.goto(url);
            const bar = page.locator('.editor-mobile-actions');
            const checkCenter = async () => {
                const box = await page.locator('#mobile-split').boundingBox();
                assert.ok(Math.abs(box.x + box.width / 2 - width / 2) <= 2);
            };
            const visible = () => bar.locator('button:visible').evaluateAll(nodes =>
                nodes.map(node => node.getAttribute('data-mobile-adjustment') || node.id || node.getAttribute('data-caption-edit')));
            await checkCenter();
            assert.ok((await visible()).includes('mobile-add'));
            for (const [selector, allowed, required] of [
                ['.editor-track--caption [data-clip-key]', ['caption-design', 'captions', 'mobile', 'mobile-split', 'delete-segment', 'mobile-properties'], 'mobile'],
                ['.editor-track--broll [data-clip-key]', ['framing', 'elements', 'transitions', 'mobile-split', 'delete-segment', 'mobile-properties'], 'framing'],
                ['.editor-track--overlay [data-clip-key]', ['text', 'elements', 'transitions', 'mobile-split', 'delete-segment', 'mobile-properties'], 'text'],
                ['.editor-track--music [data-clip-key]', ['audio', 'audio-effects', 'mobile-split', 'delete-segment', 'mobile-properties'], 'audio'],
                ['.editor-track--video [data-clip-key]', ['framing', 'color', 'cuts', 'audio', 'audio-effects', 'cutout', 'mobile-split', 'delete-segment', 'mobile-properties', 'source-av-link'], 'framing'],
            ]) {
                const item = page.locator(selector).first();
                await item.scrollIntoViewIfNeeded();
                await item.tap();
                await page.waitForTimeout(150);
                await checkCenter();
                const actions = await visible();
                assert.ok(actions.includes('mobile-split'));
                assert.ok(actions.includes(required), JSON.stringify(actions));
                assert.ok(actions.every(action => allowed.includes(action)), JSON.stringify(actions));
                assert.equal(actions.includes('mobile-add'), false);
                assert.equal(actions.includes('mobile-tools'), false);
            }
            await context.close();
        }
    } finally {
        await browser.close();
    }
})().catch(error => {console.error(error); process.exitCode = 1});

const {chromium} = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE);
const assert = require('node:assert/strict');

(async () => {
    const browser = await chromium.launch({headless: true, executablePath: process.env.FILADELFIA_CHROME_PATH});
    try {
        const url = process.env.FILADELFIA_QA_URL;
        const context = await browser.newContext({viewport: {width: 390, height: 844}, isMobile: true, hasTouch: true});
        await context.addCookies([{name: 'sessionid', value: process.env.FILADELFIA_QA_SESSION,
            domain: new URL(url).hostname, path: '/'}]);
        const page = await context.newPage();
        const edits = [];
        page.on('request', request => {
            if (request.method() === 'POST' && /\/subtitles\//.test(request.url())) edits.push(request.postData());
        });
        await page.goto(url);
        const clip = page.locator('.editor-track--caption [data-clip-key]').first();
        await clip.waitFor();
        await page.locator('#timeline-zoom-range').evaluate(input => {
            input.value = '4';
            input.dispatchEvent(new Event('input', {bubbles: true}));
        });
        await page.waitForTimeout(300);
        await clip.scrollIntoViewIfNeeded();
        const timing = () => clip.evaluate(node => ({start: node._timeline.item.start, end: node._timeline.item.end}));
        const original = await timing();
        const cdp = await context.newCDPSession(page);
        const touch = (type, points) => cdp.send('Input.dispatchTouchEvent', {
            type, touchPoints: points.map(([x, y]) => ({x, y, id: 1})),
        });
        let box = await clip.boundingBox();
        let x = box.x + box.width / 2, y = box.y + box.height / 2;
        await page.touchscreen.tap(x, y);
        await page.waitForFunction(() => !document.querySelector('[data-caption-edit="mobile"]').hidden);
        assert.equal(await page.locator('#review-panel').getAttribute('aria-hidden'), 'true');
        assert.equal(await page.locator('#subtitle-edit-modal').evaluate(node => node.classList.contains('is-open')), false);
        await page.waitForTimeout(500);
        await page.touchscreen.tap(x, y);
        await page.waitForTimeout(80);
        await page.touchscreen.tap(x, y);
        await page.locator('#subtitle-edit-modal.is-open').waitFor();
        assert.equal(await page.locator('#subtitle-edit-input').inputValue(), 'Um');
        await page.locator('#cancel-subtitle-edit').tap();
        await page.waitForTimeout(500);
        await touch('touchStart', [[x, y]]);
        await page.waitForTimeout(120);
        await touch('touchMove', [[x + 30, y]]);
        await touch('touchEnd', []);
        await page.waitForTimeout(250);
        assert.deepEqual(await timing(), original);
        assert.equal(edits.length, 0);
        await clip.scrollIntoViewIfNeeded();
        await page.waitForTimeout(200);
        box = await clip.boundingBox();
        x = box.x + box.width / 2; y = box.y + box.height / 2;
        await touch('touchStart', [[x, y]]);
        await page.waitForTimeout(700);
        await touch('touchMove', [[x + 30, y]]);
        await page.waitForTimeout(100);
        await touch('touchEnd', []);
        await page.waitForFunction(start => document.querySelector('.editor-track--caption [data-clip-key]')._timeline.item.start > start, original.start);
        await page.waitForFunction(() => document.getElementById('editor-save-status').textContent === 'Salvo');
        assert.equal(edits.length, 1);
        await clip.scrollIntoViewIfNeeded();
        box = await clip.boundingBox();
        x = box.x + box.width / 2; y = box.y + box.height / 2;
        await touch('touchStart', [[x, y]]);
        await page.waitForTimeout(700);
        await touch('touchEnd', []);
        await page.locator('#caption-context-menu:not([hidden])').waitFor();
        assert.equal(edits.length, 1);
        await context.close();
    } finally {
        await browser.close();
    }
})().catch(error => {console.error(error); process.exitCode = 1});

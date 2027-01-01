const {chromium} = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE);
const assert = require('node:assert/strict');

(async () => {
    const browser = await chromium.launch({headless: true, executablePath: process.env.FILADELFIA_CHROME_PATH});
    try {
        for (const mobile of [true, false]) {
            const url = process.env.FILADELFIA_QA_URL;
            const context = await browser.newContext({
                viewport: mobile ? {width: 390, height: 844} : {width: 1440, height: 900},
                isMobile: mobile, hasTouch: mobile,
            });
            await context.addCookies([{name: 'sessionid', value: process.env.FILADELFIA_QA_SESSION,
                domain: new URL(url).hostname, path: '/'}]);
            const page = await context.newPage();
            await page.goto(url);
            const clip = page.locator('.editor-track--caption [data-clip-key]').first();
            await clip.waitFor();
            assert.equal(Number(await page.locator('#timeline-zoom-range').inputValue()), mobile ? 2 : 1);
            if (mobile) {
                const label = clip.locator('.editor-clip__text');
                assert.equal(await label.evaluate(node => getComputedStyle(node).display), 'block');
                assert.equal(await label.textContent(), 'Um');
                await page.locator('#timeline-zoom-range').evaluate(node => {
                    node.value = '1';
                    node.dispatchEvent(new Event('input', {bubbles: true}));
                });
                await page.waitForFunction(() => Number(document.getElementById('timeline-zoom-range').value) === 1);
                assert.equal(await label.evaluate(node => getComputedStyle(node).display), 'block');
            }
            await context.close();
        }
    } finally {
        await browser.close();
    }
})().catch(error => {console.error(error); process.exitCode = 1});

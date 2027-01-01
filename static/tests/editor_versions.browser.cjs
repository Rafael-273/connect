const { chromium } = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE);
const assert = require('node:assert/strict');

(async () => {
    const url = process.env.FILADELFIA_QA_URL;
    const browser = await chromium.launch({ headless: true, executablePath: process.env.FILADELFIA_CHROME_PATH });
    try {
        for (const mobile of [false, true]) {
            const context = await browser.newContext({
                viewport: mobile ? { width: 390, height: 844 } : { width: 1440, height: 900 },
                isMobile: mobile, hasTouch: mobile, serviceWorkers: 'block',
            });
            await context.addCookies([{
                name: 'sessionid', value: process.env.FILADELFIA_QA_SESSION, domain: new URL(url).hostname, path: '/',
            }]);
            const page = await context.newPage();
            const errors = [];
            page.on('pageerror', error => errors.push(error.message));
            await page.goto(url);
            const openVersions = async () => {
                await page.locator('#editor-more-actions').click();
                await page.locator('#editor-versions-open').click();
                assert.equal(await page.locator('#editor-more-actions').getAttribute('aria-expanded'), 'false');
            };
            await openVersions();
            const dialog = page.locator('#editor-versions');
            const name = mobile ? 'Reels mobile' : 'Reels desktop';
            await dialog.locator('[name=action]').selectOption('adapt');
            await dialog.locator('[name=format]').selectOption('reels');
            await dialog.locator('[name=name]').fill(name);
            await dialog.getByRole('button', { name: 'Continuar' }).click();
            await page.waitForURL(address => address.href !== url);
            const branchURL = page.url();
            const readTimeline = () => page.locator('#preview-timeline').textContent().then(JSON.parse);
            assert.equal((await readTimeline()).sequence.height, 1920);

            const caption = page.locator('.editor-track--caption [data-clip-key]').first();
            await caption.dblclick();
            const message = 'Alteração salva em ' + name;
            await page.locator('#subtitle-edit-input').fill(message);
            let release;
            const gate = new Promise(resolve => { release = resolve; });
            let requested;
            const requestReceived = new Promise(resolve => { requested = resolve; });
            await page.route(/\/subtitles\/\d+\/$/, async route => {
                requested();
                await gate;
                await route.continue();
            });
            await page.locator('#save-subtitle-edit').click();
            await requestReceived;
            await openVersions();
            await dialog.getByRole('link', { name: 'Original', exact: true }).click();
            assert.equal(page.url(), branchURL);
            release();
            await page.waitForURL(url);
            assert.ok(!(await readTimeline()).captions.some(cue => cue.text === message));
            await openVersions();
            await dialog.getByRole('link', { name, exact: true }).click();
            await page.waitForURL(branchURL);
            assert.ok((await readTimeline()).captions.some(cue => cue.text === message));
            assert.deepEqual(errors, []);
            await context.close();
        }
        console.log('PASS version switching flushes pending saves on desktop and mobile');
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });

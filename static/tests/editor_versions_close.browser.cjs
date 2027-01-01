const {chromium} = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE);
const assert = require('node:assert/strict');

(async () => {
    const url = process.env.FILADELFIA_QA_URL;
    const browser = await chromium.launch({headless: true, executablePath: process.env.FILADELFIA_CHROME_PATH});
    try {
        for (const mobile of [false, true]) {
            const context = await browser.newContext({
                viewport: mobile ? {width: 390, height: 844} : {width: 1440, height: 900},
                isMobile: mobile, hasTouch: mobile,
            });
            await context.addCookies([{name: 'sessionid', value: process.env.FILADELFIA_QA_SESSION,
                domain: new URL(url).hostname, path: '/'}]);
            const page = await context.newPage();
            await page.goto(url);
            const openVersions = async () => {
                if (await page.locator('#editor-more-actions').count()) await page.locator('#editor-more-actions').click();
                await page.locator('#editor-versions-open').click();
            };
            await openVersions();
            await page.getByRole('button', {name: 'Fechar versões'}).click();
            assert.equal(await page.locator('#editor-versions').evaluate(dialog => dialog.open), false);
            assert.equal(await page.locator('[data-media-loading-overlay]').isVisible(), false);
            const projectOverlay = page.locator('[data-project-submit-overlay]');
            if (await projectOverlay.count()) assert.equal(await projectOverlay.isVisible(), false);
            await openVersions();
            assert.equal(await page.locator('#editor-versions').evaluate(dialog => dialog.open), true);
            await context.close();
        }
    } finally {
        await browser.close();
    }
})().catch(error => {console.error(error); process.exitCode = 1});

const {chromium} = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE);
const assert = require('node:assert/strict');

(async () => {
    const url = process.env.FILADELFIA_QA_URL;
    const browser = await chromium.launch({headless: true, executablePath: process.env.FILADELFIA_CHROME_PATH});
    try {
        for (const width of [1440, 390]) {
            const context = await browser.newContext({viewport: {width, height: 900}, hasTouch: width === 390});
            await context.addCookies([{name: 'sessionid', value: process.env.FILADELFIA_QA_SESSION,
                domain: new URL(url).hostname, path: '/'}]);
            const page = await context.newPage();
            await page.goto(url);
            await page.locator('.editor-track--caption [data-clip-key]').first().click();
            const panel = page.locator('.caption-design-inspector');
            await panel.waitFor({state: 'visible'});
            await panel.locator('[name=model]').selectOption({label: 'Modelo de legenda QA'});
            const field = panel.locator('[name=font_size]');
            assert.equal(await field.inputValue(), '61');
            const fontSize = width === 1440 ? 78 : 82;
            await field.fill(String(fontSize));
            const saved = page.waitForResponse(response => response.url().includes('/subtitles/design/'));
            await panel.getByRole('button', {name: 'Aplicar estilo'}).click();
            const response = await saved;
            assert.equal(response.status(), 200, await response.text());
            assert.equal((await response.json()).timeline.caption_styles.source.font_size, fontSize);
            await page.reload();
            await page.locator('.editor-track--caption [data-clip-key]').first().click();
            assert.equal(await field.inputValue(), String(fontSize));
            await context.close();
        }
    } finally {
        await browser.close();
    }
})().catch(error => {console.error(error); process.exitCode = 1});

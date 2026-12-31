const {chromium} = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE);
const assert = require('node:assert/strict');

(async () => {
    const browser = await chromium.launch({headless: true, executablePath: process.env.FILADELFIA_CHROME_PATH});
    try {
        const url = process.env.FILADELFIA_QA_URL;
        const context = await browser.newContext({viewport: {width: 1440, height: 900}});
        await context.addCookies([{name: 'sessionid', value: process.env.FILADELFIA_QA_SESSION, domain: new URL(url).hostname, path: '/'}]);
        const page = await context.newPage();
        await page.goto(url);
        await page.locator('#add-timeline-media').evaluate(button => button.click());
        const dialog = page.locator('#editor-media-library');
        await dialog.getByRole('button', {name: 'Camada visual'}).click();
        const input = dialog.locator('#add-element-file');
        assert.equal(await input.getAttribute('multiple'), '');
        const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGP8zwACTGCSAQANHQEDgslx/wAAAABJRU5ErkJggg==', 'base64');
        const responses = [];
        page.on('response', async response => {
            if (response.url().includes('/preview/brolls/new/')) responses.push(response);
        });
        await input.setInputFiles([
            {name: 'primeira.png', mimeType: 'image/png', buffer: png},
            {name: 'segunda.png', mimeType: 'image/png', buffer: png},
        ]);
        await dialog.waitFor({state: 'hidden'});
        assert.equal(responses.length, 2);
        const result = await responses[1].json();
        assert.equal(responses[1].status(), 200);
        const clips = result.timeline.brolls;
        assert.equal(clips.length, 2);
        assert.equal(clips[0].end_ms, clips[1].start_ms);
        await page.reload();
        await page.locator('.editor-track--broll [data-clip-key]').nth(1).waitFor();
        await context.close();
    } finally {
        await browser.close();
    }
})().catch(error => {console.error(error); process.exitCode = 1});

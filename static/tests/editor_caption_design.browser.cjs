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
            const before = await page.locator('#preview-caption-source').evaluate(node => node.style.fontSize);
            await field.fill(String(fontSize));
            await panel.locator('[name=font]').selectOption('Montserrat');
            await panel.locator('[name=max_characters]').fill('12');
            if(width===1440)assert.equal(await panel.locator('[name=split_captions]').isChecked(),true);
            await panel.locator('[name=scope]').selectOption('all');
            await page.waitForFunction(previousSize => {
                const caption = document.querySelector('#preview-caption-source');
                return caption?.style.fontFamily.includes('Montserrat') && caption.style.fontSize !== previousSize;
            }, before);
            const saved = page.waitForResponse(response => response.url().includes('/subtitles/design/'));
            await panel.getByRole('button', {name: 'Aplicar estilo'}).click();
            const response = await saved;
            assert.equal(response.status(), 200, await response.text());
            const {caption_styles: styles, captions} = (await response.json()).timeline;
            const parts=captions.filter(cue=>cue.start_ms>=1000&&cue.end_ms<=2000);
            assert.deepEqual(parts.map(cue=>cue.text),['Um texto','simples','sobre o','coração']);
            assert.equal(parts[0].start_ms,1000);
            assert.equal(parts.at(-1).end_ms,2000);
            for (const role of ['source', 'translated']) {
                assert.equal(styles[role].font_size, fontSize);
                assert.equal(styles[role].font, 'Montserrat');
                assert.equal(styles[role].max_characters, 12);
            }
            await page.reload();
            await page.locator('.editor-track--caption [data-clip-key]').first().click();
            assert.equal(await field.inputValue(), String(fontSize));
            await context.close();
        }
    } finally {
        await browser.close();
    }
})().catch(error => {console.error(error); process.exitCode = 1});

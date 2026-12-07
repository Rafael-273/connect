const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE);

(async () => {
    const browser = await chromium.launch({
        channel: 'chrome', headless: true, args: ['--no-sandbox'],
    });
    try {
        for (const width of [375, 768, 1440]) {
            const context = await browser.newContext({ viewport: { width, height: 900 } });
            const base = process.env.FILADELFIA_QA_URL;
            await context.addCookies([{ name: 'sessionid', value: process.env.FILADELFIA_QA_SESSION, url: base }]);
            const page = await context.newPage();
            const headingStyles = {};
            for (const [label, route] of Object.entries(JSON.parse(process.env.FILADELFIA_PAID_PAGES))) {
                const response = await page.goto(base + route, { waitUntil: 'load' });
                assert.equal(response.status(), 200, label);
                await page.locator('h1').first().waitFor();
                const documentWidth = await page.evaluate(() => document.documentElement.scrollWidth);
                assert.ok(documentWidth <= width + 1, `${label} overflows at ${width}px: ${documentWidth}px`);
                headingStyles[label] = await page.locator('h1').first().evaluate(element => {
                    const style = getComputedStyle(element);
                    return [style.fontFamily, style.fontSize, style.fontWeight, style.color];
                });
                if (label === 'campanhas') {
                    await page.locator('[data-open-campaign]').first().click();
                    await page.locator('#paid-campaign-dialog[open]').waitFor();
                    if (process.env.FILADELFIA_PAID_SCREENSHOTS) {
                        await page.screenshot({ path: path.join(process.env.FILADELFIA_PAID_SCREENSHOTS, `${width}-popup.png`) });
                    }
                    assert.equal(await page.locator('[data-campaign-mode="guided"]').getAttribute('aria-pressed'), 'true');
                    await page.locator('[data-campaign-mode="advanced"]').click();
                    assert.equal(await page.locator('[data-campaign-form="advanced"]').isVisible(), true);
                    await page.locator('[data-campaign-mode="guided"]').click();
                    assert.equal(await page.locator('[data-campaign-form="guided"]').isVisible(), true);
                    const guided = page.locator('[data-campaign-form="guided"]');
                    await guided.locator('[name="guided-starts_at"]').fill('2031-01-01T18:00');
                    await guided.locator('[name="guided-ends_at"]').fill('2031-01-03T20:00');
                    await guided.locator('[name="guided-budget_basis"]').selectOption('daily');
                    await guided.locator('[name="guided-budget"]').fill('20');
                    assert.match(await guided.locator('[data-budget-preview]').textContent(), /60,00/);
                    await guided.locator('[data-location-search]').scrollIntoViewIfNeeded();
                    assert.equal(await page.locator('[data-submit-mode="guided"]').isVisible(), true);
                    await page.locator('[data-close-campaign]').first().click();
                }
                if (label === 'campanha') {
                    await page.locator('[data-open-group]').first().click();
                    await page.locator('#paid-group-dialog[open]').waitFor();
                    assert.equal(await page.locator('#paid-group-form').isVisible(), true);
                    await page.locator('.paid-group-custom summary').click();
                    await page.locator('#paid-group-form [name="investment"]').scrollIntoViewIfNeeded();
                    assert.equal(await page.locator('button[form="paid-group-form"]').isVisible(), true);
                    await page.locator('[data-close-group]').first().click();
                }
                if (label === 'assistente') {
                    await page.locator('[data-step-next]').waitFor({ state: 'visible' });
                    await page.locator('#id_name').fill('Conferência em Maricá');
                    await page.locator('[data-step-next]').click();
                    assert.equal(await page.locator('[data-step-status]').textContent(), 'Etapa 2 de 6');
                    await page.locator('[data-step-back]').click();
                    assert.equal(await page.locator('[data-step-status]').textContent(), 'Etapa 1 de 6');
                }
                if (process.env.FILADELFIA_PAID_SCREENSHOTS) {
                    await page.screenshot({ path: path.join(process.env.FILADELFIA_PAID_SCREENSHOTS, `${width}-${label}.png`) });
                }
            }
            assert.deepEqual(headingStyles.secretaria, headingStyles.dashboard);
            assert.deepEqual(headingStyles.secretaria, headingStyles.pesquisa);
            await context.close();
        }
    } finally {
        await browser.close();
    }
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});

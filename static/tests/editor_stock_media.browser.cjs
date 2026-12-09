const {chromium} = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE || 'playwright-core');
const assert = require('node:assert/strict');

(async () => {
    const browser = await chromium.launch({headless: true, executablePath: process.env.FILADELFIA_CHROME_PATH});
    try {
        for (const mobile of [false, true]) {
            const context = await browser.newContext({
                viewport: mobile ? {width: 390, height: 844} : {width: 1440, height: 900},
                isMobile: mobile, hasTouch: mobile,
            });
            const url = process.env.FILADELFIA_QA_URL;
            await context.addCookies([{name: 'sessionid', value: process.env.FILADELFIA_QA_SESSION,
                domain: new URL(url).hostname, path: '/'}]);
            const page = await context.newPage();
            const errors = [];
            const network = [];
            page.on('pageerror', error => errors.push(error.message));
            await page.route('https://cdn.pixabay.com/**', route => {
                network.push(route.request().url());
                return route.fulfill({status: 200, body: ''});
            });
            await page.route('https://storage.coverr.co/**', route => {
                network.push(route.request().url());
                return route.fulfill({status: 200, body: ''});
            });
            await page.goto(url);
            await page.locator('.editor-track--video [data-clip-key]').first().waitFor();
            await page.locator('#add-timeline-media').evaluate(button => button.click());
            const dialog = page.locator('#editor-media-library');
            await dialog.getByRole('button', {name: 'Pesquisar mídias'}).click();
            const results = dialog.locator('.editor-stock-card');
            await page.waitForFunction(() => document.querySelectorAll('.editor-stock-card').length === 15);
            assert.equal(network.some(url => url.endsWith('.mp4')), false);
            await results.first().getByRole('button', {name: 'Ver prévia'}).click();
            await results.first().locator('video').waitFor();
            await results.nth(1).getByRole('button', {name: 'Ver prévia'}).click();
            await results.nth(1).locator('video').waitFor();
            assert.equal(await dialog.locator('video').count(), 1);
            const search = dialog.getByRole('searchbox', {name: 'Pesquisar mídias externas'});
            await search.fill('p.0.r.n');
            await dialog.getByText('Esta busca contém termos bloqueados.').waitFor();
            await search.fill('Natureza');
            await page.waitForFunction(() => document.querySelectorAll('.editor-stock-card').length === 15);
            await dialog.getByRole('button', {name: 'Carregar mais'}).click();
            await page.waitForFunction(() => document.querySelectorAll('.editor-stock-card').length === 30);
            await dialog.getByText('Filtros', {exact: true}).click();
            await dialog.getByLabel('Tipo', {exact: true}).selectOption('image');
            await page.waitForFunction(() => {
                const cards = [...document.querySelectorAll('.editor-stock-card')];
                return cards.length === 15 && !cards[0].textContent.includes('Ver prévia');
            });
            if (mobile) await dialog.getByRole('button', {name: 'Camada visual'}).click();
            else await dialog.getByRole('button', {name: 'Vídeo principal'}).click();
            await results.first().getByRole('button', {name: /^Importar/}).click();
            await dialog.getByText('Adicionado à timeline.').first().waitFor({timeout: 20000});
            await dialog.getByRole('button', {name: 'Fechar'}).click();
            await page.locator(mobile ? '.editor-track--broll [data-clip-key]' : '.editor-track--video [data-clip-key]').last().waitFor();
            const count = await page.locator(mobile ? '.editor-track--broll [data-clip-key]' : '.editor-track--video [data-clip-key]').count();
            assert.equal(count, mobile ? 1 : 2);
            await page.reload();
            await page.locator(mobile ? '.editor-track--broll [data-clip-key]' : '.editor-track--video [data-clip-key]').last().waitFor();
            assert.deepEqual(errors, []);
            await context.close();
        }
        console.log('PASS banco externo, busca, filtros, prévia única e importação no desktop e no mobile');
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });

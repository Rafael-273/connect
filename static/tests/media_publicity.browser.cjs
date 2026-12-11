const assert = require('node:assert/strict');
const { chromium } = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE);

(async () => {
    const browser = await chromium.launch({channel: 'chrome', headless: true, args: ['--no-sandbox']});
    const urls = JSON.parse(process.env.FILADELFIA_PUBLICITY_ROUTES);
    const base = process.env.FILADELFIA_QA_URL;
    const schedule = process.env.FILADELFIA_QA_SCHEDULE;
    const day = schedule.slice(0, 10);
    try {
        for (const width of [1440, 375]) {
            const context = await browser.newContext({viewport: {width, height: 900}, timezoneId: 'Asia/Tokyo', ignoreHTTPSErrors: true});
            await context.addCookies([{name: 'sessionid', value: process.env.FILADELFIA_QA_SESSION, url: base}]);
            if (process.env.FILADELFIA_FULLCALENDAR_FIXTURE) {
                await context.route('**/fullcalendar@6.1.10/index.global.min.js', route =>
                    route.fulfill({path: process.env.FILADELFIA_FULLCALENDAR_FIXTURE, contentType: 'application/javascript'}));
            }
            const page = await context.newPage();
            page.on('pageerror', error => console.error(error));
            page.on('requestfailed', request => console.error(request.url(), request.failure().errorText));
            page.setDefaultTimeout(15000);
            await page.goto(base + urls.secretariat);
            await page.getByRole('link', {name: /Planejamento/}).click();
            await page.getByRole('link', {name: /Abrir planejamento de Arte da conferência/}).click();
            await page.getByRole('button', {name: 'Adicionar publicação'}).first().click();
            const dialog = page.getByRole('dialog');
            const picker = dialog.locator('[data-picker-calendar]');
            await dialog.waitFor();
            await picker.locator('.fc-dayGridMonth-view').waitFor().catch(async error => {
                console.error(await dialog.textContent(), await page.evaluate(() => typeof window.FullCalendar));
                throw error;
            });
            await picker.getByText(/Arte da conferência · Instagram · Feed/).first().waitFor();
            await picker.getByRole('button', {name: 'Semana', exact: true}).click();
            await picker.locator('.fc-timeGridWeek-view').waitFor();
            await picker.getByRole('button', {name: 'Mês', exact: true}).click();
            await picker.locator(`.fc-daygrid-day[data-date="${day}"] .fc-daygrid-day-top`).click();
            await picker.locator('.fc-timeGridDay-view').waitFor();
            const inputs = dialog.locator('form');
            const dateInput = inputs.getByLabel('Data e horário');
            await picker.locator('.fc-timegrid-col[data-date] .fc-timegrid-col-frame').first().click({position: {x: 40, y: 310}});
            assert.ok((await dateInput.inputValue()).startsWith(day));
            await dateInput.fill(schedule);
            await inputs.getByLabel('Canal').selectOption('instagram');
            await inputs.getByLabel('Responsável').selectOption(process.env.FILADELFIA_QA_RESPONSIBLE);
            await dialog.getByText(/antes do prazo de produção/).waitFor();
            await dialog.getByText(/mesmo canal/).waitFor();
            const dialogBounds = await dialog.boundingBox();
            assert.ok(dialogBounds.width <= width);
            assert.equal(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth + 1), true);
            await dialog.getByRole('button', {name: 'Salvar publicação'}).click();
            await dialog.waitFor({state: 'hidden'});

            await page.getByRole('navigation', {name: 'Secretaria da Mídia'}).getByRole('link', {name: 'Calendário de Divulgação'}).click();
            await page.goto(base + urls.calendar + '?dia=' + day + '&vista=timeGridDay');
            const calendar = page.locator('[data-main-calendar]');
            await calendar.getByText(/Arte da conferência · Instagram · Feed/).first().click();
            await dialog.getByText('Aguardando material', {exact: true}).waitFor();
            assert.equal(await dialog.getByRole('link', {name: 'Baixar arquivo'}).count(), 0);
            await dialog.getByText('Editar ou reagendar').click();
            await dialog.getByRole('button', {name: 'Selecionar horário no calendário'}).click();
            await picker.locator('.fc-dayGridMonth-view').waitFor();
            await dialog.getByRole('button', {name: 'Fechar'}).click();
            assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1));
            await context.close();
        }
    } finally {
        await browser.close();
    }
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});

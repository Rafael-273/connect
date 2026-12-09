const {chromium}=require(process.env.FILADELFIA_PLAYWRIGHT_MODULE||'playwright-core');
const assert=require('node:assert/strict');

(async()=>{
    const browser=await chromium.launch({executablePath:process.env.FILADELFIA_CHROME_PATH||undefined});
    try {
        const address=new URL(process.env.FILADELFIA_QA_URL);
        const page=await browser.newPage({viewport:{width:390,height:844},hasTouch:true});
        await page.context().addCookies([{name:'sessionid',value:process.env.FILADELFIA_QA_SESSION,domain:address.hostname,path:'/'}]);
        let job;
        await page.route('**/preview/music/catalog/?*',route=>route.fulfill({json:{
            items:[{title:'Impacto da biblioteca',provider:'freesound',author:'Artista',kind:'sfx',duration:.15,
                can_import:true,token:'ticket',source:'',license_url:'',preview:''}],
            unavailable:[],next_cursor:null,
        }}));
        await page.route('**/preview/music/catalog/imports/',async route=>{
            if(route.request().method()==='POST'){
                assert.equal(route.request().postDataJSON().license_confirmed,true);
                job={id:1,status:'running',stage:'download'};
                await route.fulfill({json:{import:job}});
            }else await route.fulfill({json:{imports:job?[job]:[]}});
        });
        await page.goto(address.href);
        await page.locator('#add-timeline-music').evaluate(button=>button.click());
        await page.getByRole('tab',{name:'Banco de Áudios'}).click();
        await page.getByText('Impacto da biblioteca').waitFor();
        await page.getByRole('button',{name:'Adicionar à timeline'}).click();
        await page.getByRole('checkbox',{name:/Confirmo que esta licença/}).check();
        await page.getByRole('button',{name:'Importar',exact:true}).click();
        await page.getByText('Baixando áudio…',{exact:true}).last().waitFor();
        job={id:1,status:'ready'};
        await page.getByText('Áudio adicionado à timeline.').waitFor();
        assert.equal(await page.locator('[data-audio-overlay]').isVisible(),false);
    }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});

/* Chromium verification with FFmpeg-generated source and mask fixtures. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const {chromium} = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE || 'playwright-core');
const {PNG} = require(process.env.FILADELFIA_PNG_MODULE || 'pngjs');

const fixtures = process.env.FILADELFIA_CUTOUT_FIXTURES;
const html = `<!doctype html><title>Recorte Inteligente</title>
<style>
body{margin:0}
#stage{position:relative;width:160px;height:90px;background:#000;overflow:hidden}
#source,#rear,#front{position:absolute;inset:0;width:100%;height:100%}
#source{object-fit:cover}
#rear{z-index:1000;background:blue}
#front{z-index:4000;background:#00ff00;inset:auto 0 0;width:100%;height:15px}
</style>
<link rel="stylesheet" href="/style.css">
<div id="stage"><video id="source" muted playsinline src="/source.mp4"></video><div id="rear"></div><div id="front"></div></div>
<script src="/cutout.js"></script>
<script>
const video=document.getElementById('source'),stage=document.getElementById('stage');
const compositor=ConnectPersonCutout.create(stage,()=>draw());
const segment={url:'/mask.mp4',asset_start_ms:0};
let enabled=true;
function draw(){
    compositor.render(enabled&&segment,video,video.currentTime*1000,1,false,160/90);
}
video.style.objectPosition='50% 50%';
for(const event of ['loadeddata','seeked','pause','play'])video.addEventListener(event,draw);
stage.addEventListener('person-cutout-error',()=>stage.dataset.failed='true');
function tick(){if(!video.paused)draw();requestAnimationFrame(tick)}
requestAnimationFrame(tick);
</script>`;

const content = {
    '/': ['text/html', Buffer.from(html)],
    '/cutout.js': ['text/javascript', fs.readFileSync(path.join(__dirname, '../external_media_person_cutout.js'))],
    '/style.css': ['text/css', fs.readFileSync(path.join(__dirname, '../external_media_person_cutout.css'))],
    '/source.mp4': ['video/mp4', fs.readFileSync(path.join(fixtures, 'browser-source.mp4'))],
    '/mask.mp4': ['video/mp4', fs.readFileSync(path.join(fixtures, 'browser-mask.mp4'))],
};

async function run() {
    const server = http.createServer((request, response) => {
        const file = content[request.url];
        if (!file) return response.writeHead(404).end();
        const [type, bytes] = file;
        const range = /^bytes=(\d+)-(\d*)$/.exec(request.headers.range || '');
        response.setHeader('Content-Type', type);
        response.setHeader('Accept-Ranges', 'bytes');
        if (range) {
            const start = Number(range[1]);
            const end = range[2] ? Math.min(Number(range[2]), bytes.length-1) : bytes.length-1;
            response.setHeader('Content-Range', `bytes ${start}-${end}/${bytes.length}`);
            response.setHeader('Content-Length', end-start+1);
            return response.writeHead(206).end(bytes.subarray(start,end+1));
        }
        response.setHeader('Content-Length', bytes.length);
        response.end(bytes);
    });
    await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
    let browser;
    try {
        browser = await chromium.launch({
            ...(process.env.FILADELFIA_CHROME_BINARY ? {executablePath:process.env.FILADELFIA_CHROME_BINARY} : {}),
            args:['--use-angle=swiftshader','--enable-unsafe-swiftshader','--autoplay-policy=no-user-gesture-required'],
        });
        const page = await browser.newPage({viewport:{width:360,height:220}});
        const errors=[];
        page.on('pageerror',error=>errors.push(error.message));
        await page.goto(`http://127.0.0.1:${server.address().port}/`);
        const stage=page.locator('#stage');
        const canvas=stage.locator('.preview-person-matte');
        await canvas.waitFor({state:'visible'});
        await page.evaluate(async()=>{
            video.currentTime=.7;
            await new Promise(resolve=>video.addEventListener('seeked',resolve,{once:true}));
        });
        await canvas.waitFor({state:'visible'});
        const image=PNG.sync.read(await stage.screenshot());
        const pixel=(x,y)=>[...image.data.subarray((y*image.width+x)*4,(y*image.width+x)*4+3)];
        assert.ok(pixel(34,30)[2]>190, `Background pixel ${pixel(34,30)}`);
        assert.ok(pixel(120,30)[0]>190, `Foreground pixel ${pixel(120,30)}`);
        assert.ok(pixel(110,82)[1]>190, `Front layer pixel ${pixel(110,82)}`);
        async function playSample(withCutout) {
            return page.evaluate(async useMask=>{
                enabled=useMask;
                video.currentTime=0;
                await new Promise(resolve=>video.addEventListener('seeked',resolve,{once:true}));
                const old=video.getVideoPlaybackQuality();
                const start=performance.now();
                await video.play();
                await new Promise(resolve=>setTimeout(resolve,3000));
                video.pause();
                const end=video.getVideoPlaybackQuality();
                return {elapsed:Math.round(performance.now()-start),
                    frames:end.totalVideoFrames-old.totalVideoFrames,
                    dropped:end.droppedVideoFrames-old.droppedVideoFrames};
            },withCutout);
        }
        const baseline=await playSample(false);
        const composed=await playSample(true);
        assert.equal(errors.length,0,errors.join('\n'));
        assert.equal(await stage.getAttribute('data-failed'),null);
        await page.evaluate(()=>{enabled=false;draw()});
        await canvas.waitFor({state:'hidden'});
        console.log(JSON.stringify({baseline,composed}));
    } finally {
        await browser?.close();
        server.closeAllConnections();
        server.close();
    }
}
run().catch(error=>{console.error(error);process.exitCode=1});

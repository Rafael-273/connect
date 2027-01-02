const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE || 'playwright-core');

const root = path.resolve(__dirname, '../..');
const ffmpeg = process.env.FFMPEG_BINARY || 'ffmpeg';
const template = fs.readFileSync(path.join(root, 'templates/member/external_media/preview.html'), 'utf8');
const stageRules = template.match(/\.preview-stage\{isolation:isolate\}[^\n]*\n[^\n]*display:contents\}/)?.[0];
assert.ok(stageRules);

const graphs = JSON.parse(execFileSync(process.env.PYTHON || 'python3', ['-c', `
import json, runpy
module = runpy.run_path('website/external_media/blend_modes.py')
compose = module['composite_layer']
print(json.dumps({
    mode: ';'.join(compose('[0:v]', '[1:v]', '[mixed]',
        {'blend_mode': 'plus-lighter', 'opacity': .4}, 'x=0:y=0')
        + compose('[mixed]', '[2:v]', '[out]', {'blend_mode': mode, 'opacity': .6},
        'x=8:y=8' + (':format=auto' if mode == 'normal' else '')))
    for mode in module['BLEND_MODES']
}))
`], {cwd: root, encoding: 'utf8'}));

function pixels(args, input) {
    return execFileSync(ffmpeg, ['-v', 'error', '-filter_complex_threads', '1',
        ...args, '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'], {input});
}
const sample = (frame, x, y) => [...frame.subarray((y * 32 + x) * 3, (y * 32 + x) * 3 + 3)];

(async () => {
    const browser = await chromium.launch({headless: true, executablePath: process.env.FILADELFIA_CHROME_PATH});
    try {
        const page = await browser.newPage({deviceScaleFactor: 1});
        await page.setContent(`<style>
            .preview-stage {position:relative;width:32px;height:32px;background:rgb(65,100,140);overflow:hidden}
            .preview-broll-layer,.preview-overlay-layer {position:absolute;inset:0;z-index:3}
            .light {position:absolute;inset:0;background:rgb(15,25,5);z-index:1000;mix-blend-mode:plus-lighter;opacity:.4}
            #sprite {position:absolute;left:8px;top:8px;width:16px;height:16px;z-index:2000;background:rgba(180,60,30,.75)}
            ${stageRules}
        </style><div class="preview-stage"><div class="preview-broll-layer"><div class="light"></div></div>
        <div class="preview-overlay-layer"><div id="sprite"></div></div></div><div id="inspector"></div>`);
        await page.addScriptTag({path: path.join(root, 'static/external_media_blend_modes.js')});
        await page.evaluate(() => {
            const item = {};
            const sprite = document.getElementById('sprite');
            const controls = ConnectBlendModes.controls(item, patch => {
                Object.assign(item, patch);
                sprite.style.mixBlendMode = ConnectBlendModes.mode(item);
                sprite.style.opacity = ConnectBlendModes.opacity(item);
            });
            document.getElementById('inspector').append(controls);
        });
        assert.equal(await page.locator('[data-layer-blend]').inputValue(), 'normal');
        assert.equal(await page.locator('[data-layer-opacity]').inputValue(), '100');
        assert.deepEqual(await page.locator('[data-layer-blend] option').evaluateAll(options =>
            options.map(option => option.value)), Object.keys(graphs));
        await page.locator('[data-layer-opacity]').fill('60');
        for (const [mode, graph] of Object.entries(graphs)) {
            await page.locator('[data-layer-blend]').selectOption(mode);
            const shot = await page.locator('.preview-stage').screenshot();
            const actual = pixels(['-i', 'pipe:0'], shot);
            const expected = pixels([
                '-f', 'lavfi', '-i', 'color=0x41648c:s=32x32,format=rgba',
                '-f', 'lavfi', '-i', 'color=0x0f1905:s=32x32,format=rgba',
                '-f', 'lavfi', '-i', 'color=0xb43c1e@0.75:s=16x16,format=rgba',
                '-filter_complex', graph, '-map', '[out]',
            ]);
            for (const [x, y] of [[2, 2], [12, 12]]) {
                const browserRGB = sample(actual, x, y);
                const renderRGB = sample(expected, x, y);
                assert.ok(browserRGB.every((channel, index) => Math.abs(channel - renderRGB[index]) <= 3),
                    `${mode} em ${x},${y}: navegador ${browserRGB}, FFmpeg ${renderRGB}`);
            }
        }
        // A small emissive sprite on a black video imitates the relevant
        // pixels of footage such as fireworks and light particles.
        const video = execFileSync(ffmpeg, ['-v', 'error', '-f', 'lavfi', '-i',
            'color=black:s=32x32:r=15,drawbox=x=0:y=0:w=16:h=16:color=white:t=fill',
            '-t', '0.5', '-c:v', 'libvpx-vp9', '-f', 'webm', '-']);
        await page.locator('#sprite').evaluate(async (sprite, uri) => {
            const video = document.createElement('video');
            video.style.cssText = sprite.style.cssText;
            video.style.mixBlendMode = 'screen';
            video.style.opacity = '.8';
            video.id = sprite.id;
            video.muted = true;
            const ready = new Promise((resolve, reject) => {
                video.addEventListener('loadeddata', resolve, {once: true});
                video.addEventListener('error', reject, {once: true});
            });
            video.src = uri;
            sprite.replaceWith(video);
            await ready;
        }, `data:video/webm;base64,${video.toString('base64')}`);
        const videoFrame = pixels(['-i', 'pipe:0'], await page.locator('.preview-stage').screenshot());
        assert.deepEqual(sample(videoFrame, 22, 22), sample(videoFrame, 2, 2));
        assert.ok(sample(videoFrame, 10, 10).every(channel => channel > 200));
        console.log(`Composição Chromium/FFmpeg verificada em ${Object.keys(graphs).length} modos, com teste de vídeo em Tela.`);
    } finally {
        await browser.close();
    }
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});

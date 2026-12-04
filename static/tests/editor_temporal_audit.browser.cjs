// Run against the synthetic MP4s and Django responses from website.test_temporal_audit.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE || 'playwright-core');

const staticRoot = path.resolve(__dirname, '..');
const fixtureRoot = process.env.TEMPORAL_AUDIT_BROWSER_DIR;
const types = {'.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml'};

async function runCase(browser, name) {
    const directory = path.join(fixtureRoot, name);
    const routes = JSON.parse(fs.readFileSync(path.join(directory, 'routes.json')));
    const page = await browser.newPage({viewport: {width: 1440, height: 1000}});
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', async route => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.hostname !== 'temporal.test') return route.abort();
        if (url.pathname === routes.page) {
            return route.fulfill({path: path.join(directory, 'preview.html'), contentType: 'text/html'});
        }
        const media = routes.media[url.pathname];
        if (media) {
            const bytes = fs.readFileSync(path.join(directory, media));
            const range = /^bytes=(\d+)-(\d*)/.exec(request.headers().range || '');
            if (!range) return route.fulfill({contentType: 'video/mp4', body: bytes});
            const start = Number(range[1]), end = range[2] ? Math.min(Number(range[2]), bytes.length - 1) : bytes.length - 1;
            return route.fulfill({
                status: 206, contentType: 'video/mp4', body: bytes.subarray(start, end + 1),
                headers: {'Content-Range': `bytes ${start}-${end}/${bytes.length}`, 'Accept-Ranges': 'bytes'},
            });
        }
        if (url.pathname.startsWith('/static/')) {
            const file = path.join(staticRoot, url.pathname.slice('/static/'.length));
            if (fs.existsSync(file) && fs.statSync(file).isFile()) {
                return route.fulfill({path: file, contentType: types[path.extname(file)]});
            }
        }
        return route.fulfill({status: 404, body: ''});
    });
    try {
        const url = 'http://temporal.test' + routes.page;
        await page.goto(url);
        const collect = async () => page.evaluate(() => {
            const timeline = JSON.parse(document.getElementById('preview-timeline').textContent);
            const range = document.getElementById('preview-range');
            const canvas = document.createElement('canvas');
            canvas.width = canvas.height = 1;
            const context = canvas.getContext('2d', {willReadFrequently: true});
            function sample() {
                const video = [...document.querySelectorAll('.preview-stage video.preview-source-buffer')]
                    .find(node => node.readyState >= 2 && getComputedStyle(node).opacity === '1');
                if (!video || video.seeking) return null;
                context.drawImage(video, video.videoWidth / 2, video.videoHeight / 2, 2, 2, 0, 0, 1, 1);
                const rgb = Array.from(context.getImageData(0, 0, 1, 1).data).slice(0, 3);
                return {
                    ms: Number(range.value), paused: video.paused, mediaMs: Math.round(video.currentTime * 1000),
                    color: ['red', 'green', 'blue'][rgb.indexOf(Math.max(...rgb))],
                    caption: document.getElementById('preview-caption-source').textContent.trim(),
                };
            }
            window.temporalQA = {timeline, sample, seek(ms) {
                range.value = ms;
                range.dispatchEvent(new Event('input', {bubbles: true}));
            }};
            return timeline;
        });
        const first = await collect();
        const colors = name === 'fractional' ? ['red', 'red', 'green', 'blue'] : ['red', 'green', 'blue'];
        const scrubs = [];
        for (const [i, clip] of first.clips.entries()) {
            const ms = clip.timeline_in_ms;
            for (const [position, color] of i ? [[ms - 1, colors[i - 1]], [ms, colors[i]]] : [[0, colors[0]]]) {
                await page.evaluate(ms => temporalQA.seek(ms), position);
                await page.waitForFunction(({position, color}) => {
                    const sample = temporalQA.sample();
                    return sample?.ms === position && sample.color === color;
                }, {position, color}, {timeout: 4000});
                scrubs.push(await page.evaluate(() => temporalQA.sample()));
            }
        }
        await page.reload();
        const reloaded = await collect();
        assert.deepEqual(reloaded.clips, first.clips);
        assert.deepEqual(reloaded.captions, first.captions);
        await page.waitForFunction(start => {
            const sample = temporalQA.sample();
            return sample?.color === 'red' && sample.ms === 0 && Math.abs(sample.mediaMs - start) <= 33;
        }, first.clips[0].source_in_ms, {timeout: 5000});
        const playback = await page.evaluate(async () => {
            const {timeline, sample} = temporalQA, frames = [], transitions = [];
            window.addEventListener('connect:preview-transition', ({detail}) => {
                const {phase, time, actualTime, bufferedAhead, excessCallbackGapMs} = detail;
                transitions.push({phase, time, actualTime, bufferedAhead, excessCallbackGapMs});
            });
            document.getElementById('preview-play').click();
            await new Promise(resolve => {
                const deadline = performance.now() + timeline.sequence.duration_ms + 3000;
                function next() {
                    const current = sample();
                    if (current) frames.push(current);
                    if (performance.now() > deadline || current?.ms >= timeline.sequence.duration_ms - 1) resolve();
                    else requestAnimationFrame(next);
                }
                requestAnimationFrame(next);
            });
            const decoders = [...document.querySelectorAll('.preview-stage video.preview-source-buffer')].map(video => ({
                time: video.currentTime, duration: video.duration, paused: video.paused, seeking: video.seeking,
                readiness: video.readyState,
                buffered: Array.from({length: video.buffered.length}, (_, i) => [video.buffered.start(i), video.buffered.end(i)]),
            }));
            return {frames, transitions, decoders};
        });
        const {frames, transitions, decoders} = playback;
        assert.ok(frames.length > 10);
        const mismatches = frames.filter(frame => {
            const index = first.clips.findIndex(clip => clip.timeline_in_ms <= frame.ms && frame.ms < clip.timeline_out_ms);
            return index >= 0 && frame.color !== colors[index];
        });
        const changes = frames.filter((frame, i) => !i || frames[i - 1].color !== frame.color);
        assert.deepEqual(errors, []);
        return {scrubs, changes, mismatches, samples: frames.length, lastMs: frames.at(-1).ms, transitions, decoders};
    } finally {
        await page.close();
    }
}

(async () => {
    const browser = await chromium.launch({
        headless: true, executablePath: process.env.FILADELFIA_CHROME_PATH ||
            '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
        args: ['--autoplay-policy=no-user-gesture-required'],
    });
    try {
        for (const name of ['integer', 'fractional', 'unequal_av']) {
            console.log(name, JSON.stringify(await runCase(browser, name)));
        }
    } finally {
        await browser.close();
    }
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});

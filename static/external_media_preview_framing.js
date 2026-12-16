/* Keep automatic framing on untouched takes when another take uses raw media. */
(function (root) {
    const reportedFallbacks = new Set();
    function decisionAt(decisions, sourceId, masterMs, includeDisabled = false) {
        const all = (decisions || []).filter(item => item.type === 'reframe'
            && String(item.source_id || item.related_source_id) === String(sourceId));
        const scoped = all.filter(item => {
            const meta = item.metadata || {};
            return meta.segment_start_ms !== undefined
                && Number(meta.segment_start_ms) <= masterMs && masterMs < Number(meta.segment_end_ms);
        });
        return [...scoped].reverse().find(item => item.enabled === false || Boolean(item.metadata?.manual_transform))
            || scoped.at(-1)
            || [...all].reverse().find(item => (includeDisabled || item.enabled !== false) && item.metadata?.segment_start_ms === undefined)
            || null;
    }

    // Plans are expressed in the original source clock and analysis geometry.
    // Do not infer dimensions for legacy plans: their baked master remains the
    // only verified representation until they can be regenerated.
    function sourcePlan(timeline, clip, masterMs) {
        if (!clip || (clip.effects || []).some(effect => effect.type === 'transform')) return null;
        const decision = decisionAt(timeline.decisions, clip.asset_id, masterMs, true);
        if (!decision || decision.enabled === false || decision.metadata?.manual_transform) return null;
        const fallback = (timeline.decisions || []).find(item => item.type === 'reframe'
            && String(item.source_id || item.related_source_id) === String(clip.asset_id)
            && item.enabled !== false && item.metadata?.segment_start_ms === undefined && item.plan_reference?.plan);
        const reference = decision.plan_reference?.plan ? decision.plan_reference : fallback?.plan_reference;
        const plan = reference?.plan, width = Number(reference?.analysis_width), height = Number(reference?.analysis_height);
        const cropWidth = Number(plan?.crop_width), cropHeight = Number(plan?.crop_height);
        const outputWidth = Number(timeline.sequence?.width), outputHeight = Number(timeline.sequence?.height);
        const keyframes = plan?.keyframes;
        if (![width,height,cropWidth,cropHeight,outputWidth,outputHeight].every(value => Number.isFinite(value) && value > 0)
            || cropWidth > width || cropHeight > height || !Array.isArray(keyframes) || !keyframes.length
            || Math.abs(cropWidth/cropHeight - outputWidth/outputHeight) > .02 * outputWidth/outputHeight
            || keyframes.some((frame,index) => ![frame.time_seconds,frame.x,frame.y].every(value => Number.isFinite(Number(value)))
                || (index > 0 && Number(frame.time_seconds) <= Number(keyframes[index-1].time_seconds)))) return null;
        // Match AutoReframePlan.limit_keyframes_for_ffmpeg, including
        // Python's ties-to-even rounding, so long plans use the same path.
        const roundEven = value => { const floor=Math.floor(value), fraction=value-floor;
            return fraction===.5 ? floor+(floor%2) : Math.round(value); };
        const frames = keyframes.length <= 48 ? keyframes : Array.from({length:48},
            (_, index) => keyframes[roundEven(index * (keyframes.length-1) / 47)]);
        return {plan:{...plan,keyframes:frames}, width, height, cropWidth, cropHeight, outputWidth, outputHeight};
    }

    function sourceTransform(timeline, clip, globalMs) {
        if (!clip) return null;
        const offset = Math.max(0, Number(globalMs) - Number(clip.timeline_in_ms || 0));
        const master = Number(clip.master_in_ms || 0) + offset;
        const info = sourcePlan(timeline, clip, master);
        if (!info) return null;
        const time = (Number(clip.source_in_ms || 0) + offset) / 1000;
        const frames = info.plan.keyframes;
        let a = frames[0], b = frames[0];
        for (let i = 1; i < frames.length; i++) {
            b = frames[i];
            if (time < Number(b.time_seconds)) break;
            a = b;
        }
        const start = Number(a.time_seconds), end = Number(b.time_seconds);
        const t = end > start ? Math.max(0, Math.min(1, (time-start)/(end-start))) : 0;
        const x = Number(a.x) + (Number(b.x)-Number(a.x))*t;
        const y = Number(a.y) + (Number(b.y)-Number(a.y))*t;
        const coverWidth = Math.min(info.width, info.height * info.outputWidth / info.outputHeight);
        const scale = coverWidth / info.cropWidth;
        const px = info.width > info.cropWidth ? Math.max(0, Math.min(1, x / (info.width-info.cropWidth))) : .5;
        const py = info.height > info.cropHeight ? Math.max(0, Math.min(1, y / (info.height-info.cropHeight))) : .5;
        return {scale, positionX:px*100, positionY:py*100,
            xPercent:(.5-px)*(scale-1)*100, yPercent:(.5-py)*(scale-1)*100};
    }

    function playback(timeline, clip, asset) {
        const raw = {url: asset?.url || '', inMs: Number(clip?.source_in_ms || 0), outMs: Number(clip?.source_out_ms || 0), automatic: false};
        if ((clip?.effects || []).some(effect => effect.type === 'transform')) return raw;
        if (clip && sourcePlan(timeline, clip, Number(clip.master_in_ms || 0)))
            return {...raw, automatic: true, mode: 'source'};
        if (!clip || !timeline.framing_master_url || !Number.isFinite(clip.master_in_ms) || !Number.isFinite(clip.master_out_ms)) return raw;
        const decision = decisionAt(timeline.decisions, clip.asset_id, clip.master_in_ms, true);
        if (!decision || decision.enabled === false || decision.metadata?.manual_transform
            || !decision.plan_reference?.plan || clip.color_adjustment) return raw;
        const fallbackKey=String(clip.asset_id);
        if (!reportedFallbacks.has(fallbackKey)) {
            reportedFallbacks.add(fallbackKey);
            root.console?.warn('Preview usa master legado: plano de enquadramento incompleto ou incompatível.', fallbackKey);
        }
        return {url: timeline.framing_master_url, inMs: clip.master_in_ms, outMs: clip.master_out_ms, automatic: true};
    }

    function manualGeometry(transform, sourceWidth, sourceHeight, width, height, defaultFit) {
        if (!(sourceWidth && sourceHeight && width && height)) return null;
        const rotation = Number(transform.rotation || 0);
        const angle = rotation * Math.PI / 180;
        const cos = Math.abs(Math.cos(angle)), sin = Math.abs(Math.sin(angle));
        const rotatedWidth = sourceWidth * cos + sourceHeight * sin;
        const rotatedHeight = sourceWidth * sin + sourceHeight * cos;
        const fit = transform.fit || defaultFit;
        const fitted = (fit === 'contain' ? Math.min : Math.max)(width / rotatedWidth, height / rotatedHeight);
        const zoom = fitted * Number(transform.scale || 1);
        const naturalContain = Math.min(width / sourceWidth, height / sourceHeight);
        return {
            rotation, scale: zoom / naturalContain,
            x: Number(transform.x || 0) * Math.max(0, rotatedWidth * zoom - width) / 2,
            y: Number(transform.y || 0) * Math.max(0, rotatedHeight * zoom - height) / 2,
        };
    }

    const api = {decisionAt, playback, sourcePlan, sourceTransform, manualGeometry};
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.ConnectPreviewFraming = api;
})(typeof window === 'undefined' ? globalThis : window);

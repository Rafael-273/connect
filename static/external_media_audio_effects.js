/* Shared effect settings and the clip processing graph for the editor preview. */
(() => {
    'use strict';

    const schemaNode = document.getElementById('editor-audio-effects-schema');
    if (!schemaNode) return;
    const schema = JSON.parse(schemaNode.textContent);
    const modules = new WeakMap();
    const dbGain = db => 10 ** (db / 20);
    const isProcessed = effects => Object.values(effects || {}).some(effect => effect.enabled);
    const needsGraph = effects => Object.entries(effects || {}).some(([key, effect]) => key !== 'speed' && effect.enabled);
    const speed = effects => effects?.speed?.enabled ? effects.speed.rate ?? 1 : 1;

    function settings(key, effects) {
        const defaults = Object.fromEntries(Object.entries(schema.effects[key].fields).map(([name, field]) => [name, field.default]));
        return {enabled: false, ...defaults, ...effects?.[key]};
    }

    function gainAt(param, value, context) {
        param.setTargetAtTime(value, context.currentTime, .012);
    }

    function wire({source, gain}, chain) {
        source.disconnect();
        let previous = source;
        for (const node of chain) {
            previous.connect(node);
            previous = node;
        }
        previous.connect(gain);
    }

    function release(nodes) {
        if (!nodes.effectGraph) return;
        wire(nodes, []);
        nodes.effectGraph.chain.forEach(node => node.disconnect());
        nodes.effectGraph.pitch?.port.postMessage('dispose');
        nodes.effectGraph.post?.port.postMessage('dispose');
        nodes.effectGraph = null;
    }

    function reset(nodes) {
        nodes?.effectGraph?.pitch?.port.postMessage('reset');
        nodes?.effectGraph?.post?.port.postMessage('reset');
    }

    function update(nodes, context, effects, workletReady = false) {
        const active = needsGraph(effects);
        if (!active && !nodes.effectGraph) return;
        if (!nodes.effectGraph) {
            const bands = schema.eq.map(([, type, frequency]) => {
                const node = context.createBiquadFilter();
                node.type = type;
                node.frequency.value = frequency;
                if (type === 'peaking') node.Q.value = .7071;
                return node;
            });
            nodes.effectGraph = {bands, chain: [], effects: undefined, workletReady: false};
        }
        const graph = nodes.effectGraph;
        if (graph.effects === effects && graph.workletReady === workletReady) return;

        if (workletReady && !graph.workletReady) {
            graph.pitch = new AudioWorkletNode(context, 'connect-clip-pitch', {outputChannelCount: [2]});
            graph.post = new AudioWorkletNode(context, 'connect-clip-dynamics', {
                outputChannelCount: [2], processorOptions: {taps: schema.taps},
            });
        }
        const eq = settings('eq', effects);
        const compression = settings('compressor', effects);
        const pitch = settings('pitch', effects);
        const reverb = settings('reverb', effects);
        const limiter = settings('limiter', effects);
        const compressing = compression.enabled && compression.intensity && compression.ratio > 1;
        const chain = [pitch.enabled && pitch.semitones ? graph.pitch : null,
            ...(eq.enabled ? graph.bands : []),
            (compressing || reverb.enabled && reverb.mix && reverb.intensity || limiter.enabled) ? graph.post : null,
        ].filter(Boolean);
        graph.bands.forEach((node, index) => gainAt(node.gain, eq[schema.eq[index][0]], context));
        if (graph.pitch) gainAt(graph.pitch.parameters.get('semitones'), pitch.semitones, context);
        if (graph.post) {
            const values = {
                threshold: dbGain(compression.threshold), attack: compression.attack, release: compression.release,
                ratio: compressing ? 1 + (compression.ratio - 1) * compression.intensity / 100 : 1,
                makeup: compressing ? dbGain(compression.makeup) : 1,
                mix: reverb.enabled && reverb.intensity ? reverb.mix / 100 : 0, size: reverb.size,
                intensity: reverb.intensity / 100, ceiling: limiter.enabled ? dbGain(limiter.ceiling) : 0,
            };
            Object.entries(values).forEach(([parameter, value]) => gainAt(graph.post.parameters.get(parameter), value, context));
        }
        if (chain.length !== graph.chain.length || chain.some((node, index) => node !== graph.chain[index])) {
            graph.chain.forEach(node => node.disconnect());
            wire(nodes, chain);
            graph.chain = chain;
            reset(nodes);
        }
        graph.effects = effects;
        graph.workletReady = workletReady;
    }

    function load(context) {
        if (!context.audioWorklet || !window.AudioWorkletNode) return Promise.resolve(false);
        if (!modules.has(context)) {
            modules.set(context, context.audioWorklet.addModule(schemaNode.dataset.worklet).then(() => true, () => false));
        }
        return modules.get(context);
    }

    window.ConnectAudioEffects = {schema, settings, speed, isProcessed, needsGraph, update, reset, release, load};
})();

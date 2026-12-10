/* Pure geometry shared by timeline controls and playback; mirrored in Python. */
(function(root){
    'use strict';
    function assignLayers(tracks) {
        const layers = new Map();
        const assigned = tracks.map(track => ({...track}));
        for (const track of assigned) {
            if (!Number.isInteger(track.layer) || track.layer < 0) continue;
            if (!layers.has(track.layer)) layers.set(track.layer, []);
            layers.get(track.layer).push(track);
        }
        for (const [index, track] of assigned.entries()) {
            if (Number.isInteger(track.layer) && track.layer >= 0) continue;
            const previous = (track.audio_transition?.from_clip_id && assigned.find(item => item.clip_id === track.audio_transition.from_clip_id))
                || (track.transition === 'CONSTANT_POWER' ? assigned[index-1] : null);
            const available = layer => (layers.get(layer) || []).every(item =>
                Number(item.end_ms) <= Number(track.start_ms) || Number(item.start_ms) >= Number(track.end_ms));
            const legacyOverlap = previous && !track.audio_transition && track.transition === 'CONSTANT_POWER'
                && Number(track.start_ms) < Number(previous.end_ms);
            let layer = previous && Number.isInteger(previous.layer) && (legacyOverlap || available(previous.layer)) ? previous.layer : 0;
            while (!available(layer)) layer++;
            track.layer = layer;
            if (!layers.has(layer)) layers.set(layer, []);
            layers.get(layer).push(track);
        }
        return assigned;
    }
    function sortLayers(tracks) {
        return tracks.sort((left,right) => (left.layer ?? 0)-(right.layer ?? 0) || Number(left.start_ms)-Number(right.start_ms));
    }
    function windowFor(left,right,sourceDurationMs,incomingDurationMs=null){
        const spec=right.audio_transition;
        if(!spec||spec.type!=='CONSTANT_POWER'||String(spec.from_clip_id??spec.from_track_id)!==String(left.clip_id??left.track_id??left.id))return null;
        const cut=Number(right.start_ms);
        if(Number(left.end_ms)!==cut)return null;
        const requested=Math.max(0,Math.min(10000,Number(spec.duration_ms)||0));
        let head=Math.min(Math.max(0,Math.floor((Number(right.source_in_ms)||0)/(right.rate||root.ConnectAudioEffects?.speed(right.audio_effects)||1))),Math.floor((cut-Number(left.start_ms))/2));
        if(incomingDurationMs!==null&&(Number(right.source_in_ms)||0)>incomingDurationMs)head=0;
        const tail=Math.min(Math.max(0,Math.floor((sourceDurationMs-(Number(left.source_in_ms)||0))/(left.rate||root.ConnectAudioEffects?.speed(left.audio_effects)||1))-(cut-Number(left.start_ms))),Math.floor((Number(right.end_ms)-cut)/2));
        let before=Math.min(Math.floor(requested/2),head),after=Math.min(requested-before,tail);
        before=Math.min(requested-after,head);
        return before+after>0?{start_ms:cut-before,end_ms:cut+after,duration_ms:before+after}:null;
    }
    root.ConnectMusicTransitions={windowFor,assignLayers,sortLayers};
    if(typeof module!=='undefined')module.exports=root.ConnectMusicTransitions;
})(typeof window!=='undefined'?window:globalThis);

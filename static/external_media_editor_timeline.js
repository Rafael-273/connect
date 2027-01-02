/* Optimistic editorial operations on the canonical timeline, without a second store. */
(function(root){
    'use strict';
    function stackElementLayers(items) {
        const rows = [];
        // Later items paint on top within a compositor layer.
        for (const item of [...items].reverse()) {
            let row = rows.find(placed => placed.every(clip => clip.end <= item.start || clip.start >= item.end));
            if (!row) {
                row = [];
                rows.push(row);
            }
            row.push(item);
        }
        return rows;
    }

    function brollTimelineRows(elements) {
        const layers = new Map();
        for (const element of elements) {
            const preferred = Number(element.layer ?? 0);
            const layer = Number.isFinite(preferred) ? Math.max(0, preferred) : 0;
            if (!layers.has(layer)) layers.set(layer, []);
            layers.get(layer).push({...element, layer});
        }
        return [...layers.keys()].sort((a, b) => a - b).flatMap(layer =>
            stackElementLayers(layers.get(layer)).map((items, index) => ({layer, index, items})));
    }

    function sourceTracksMatch(timeline) {
        const assets = new Set((timeline.assets || []).filter(asset => asset.has_audio).map(asset => asset.id));
        const expected = timeline.clips.filter(clip => clip.source_audio_managed && assets.has(clip.asset_id))
            .map(clip => JSON.stringify([clip.asset_id,clip.timeline_in_ms,clip.timeline_out_ms,clip.source_in_ms])).sort();
        const audio = timeline.source_audio_clips;
        return audio.length === expected.length && !audio.some(clip => clip.enabled === false || clip.muted || clip.volume !== 1 ||
            clip.fade_in_ms || clip.fade_out_ms || Object.values(clip.audio_effects || {}).some(effect => effect.enabled)) &&
            audio.map(clip => JSON.stringify([clip.asset_id,clip.start_ms,clip.end_ms,clip.source_in_ms])).sort()
                .every((value,index) => value === expected[index]);
    }
    function followSourceAudio(timeline, previous, childrenByClip) {
        const original = previous.source_audio_clips || [];
        const linked = new Map(original.filter(item => item.link_group_id).map(item => [item.link_group_id,item]));
        const audio = original.filter(item => !item.link_group_id);
        for (const [old, children] of childrenByClip) {
            const item = linked.get(old.link_group_id);
            for (const [index, clip] of children.entries()) {
                clip.editor_key = `${clip.asset_id}:${clip.master_in_ms}:${clip.master_out_ms}`;
                if (!item) continue;
                const left = clip.master_in_ms - old.master_in_ms, right = old.master_out_ms - clip.master_out_ms;
                const childStart = old.timeline_in_ms + left, childEnd = old.timeline_out_ms - right;
                const minimum = Math.min(33,item.end_ms-item.start_ms);
                const start = index ? Math.max(item.start_ms,childStart) : Math.min(item.start_ms+left,item.end_ms-minimum);
                const end = index < children.length-1 ? Math.min(item.end_ms,childEnd) : Math.max(item.end_ms-right,start+minimum);
                clip.link_group_id = null;
                if (end-start<minimum) continue;
                const delta = Math.max(-start,clip.timeline_in_ms-childStart);
                const group = children.length === 1 ? item.link_group_id : `link:${clip.editor_key}`;
                clip.link_group_id = group;
                audio.push({...item,id:index ? `${item.id}:part:${clip.master_in_ms}` : item.id,link_group_id:group,
                    start_ms:start+delta,end_ms:end+delta,source_in_ms:item.source_in_ms+start-item.start_ms,
                    fade_in_ms:Math.min(item.fade_in_ms,end-start),fade_out_ms:Math.min(item.fade_out_ms,end-start)});
            }
        }
        if (!original.length) {
            if (!timeline.clips.length && timeline.narration_clips?.length) {
                timeline.sequence = {...timeline.sequence, duration_ms: sequenceDuration(timeline)};
            }
            return timeline;
        }
        timeline.source_audio_clips = audio.sort((a,b) => a.start_ms-b.start_ms || a.id.localeCompare(b.id));
        timeline.source_audio_requires_mix = !sourceTracksMatch(timeline);
        timeline.sequence={...timeline.sequence,duration_ms:sequenceDuration(timeline)};
        return timeline;
    }
    function splitVideoAt(timeline, point, masterPoint) {
        const pieces = new Map();
        let split = false;
        for(const clip of timeline.clips){
            if (!(clip.timeline_in_ms < point && point < clip.timeline_out_ms)) {
                pieces.set(clip,[{...clip}]);continue;
            }
            const sourcePoint = Number(clip.source_in_ms || 0) + point - clip.timeline_in_ms;
            const children = [{...clip,timeline_out_ms:point,master_out_ms:masterPoint,source_out_ms:sourcePoint},
                {...clip,timeline_in_ms:point,master_in_ms:masterPoint,source_in_ms:sourcePoint}];
            pieces.set(clip,children);
            split=true;
        }
        if (!split) return timeline;
        const next = {...timeline,clips:[...pieces.values()].flat(),
            video_splits_ms:[...new Set([...(timeline.video_splits_ms || []),point])].sort((left,right) => left-right)};
        if(timeline.video_tracks)next.video_tracks=timeline.video_tracks.map(track => track.role==='main'?{...track,clips:next.clips}:track);
        return followSourceAudio(next,timeline,pieces);
    }
    function relocateVideoLayers(timeline, mapping, ordered, operationId) {
        const remap = (item, collection) => {
            let first=0,last=mapping.length;
            while(first<last){
                const mid=(first+last)>>>1;
                if(mapping[mid].end<=item.start_ms)first=mid+1;
                else last=mid;
            }
            const parts=[];
            for(let i=first;i<mapping.length&&mapping[i].start<item.end_ms;i++){
                const {start,end,offset}=mapping[i];
                const left=Math.max(start,Number(item.start_ms)),right=Math.min(end,Number(item.end_ms));
                if(right<=left)continue;
                const part={...item,start_ms:left+offset,end_ms:right+offset};
                if(item.transitions){
                    part.transitions={...item.transitions};
                    if(left>item.start_ms)delete part.transitions.in;
                    if(right<item.end_ms)delete part.transitions.out;
                }
                if(item.type==='BROLL'){
                    if(left>item.start_ms)part.entry={...item.entry,type:'NONE'};
                    if(right<item.end_ms)part.exit={...item.exit,type:'NONE'};
                }
                if(item.source_in_ms!=null)part.source_in_ms=Number(item.source_in_ms)+left-item.start_ms;
                if(parts.length){
                    if(collection==='captions'){
                        part.id=`relocated-${operationId}-track-${part.track_id}-${part.start_ms}-${part.end_ms}`;
                        part.cue_index=`${operationId}-${item.cue_index}-${parts.length}`;
                    }else part.id=`${part.id}-part-${parts.length}-${part.start_ms}-${part.end_ms}`;
                }
                parts.push(part);
            }
            return parts;
        };
        return {
            brolls:(timeline.brolls||[]).flatMap(item=>remap(item,'brolls')),
            overlays:(timeline.overlays||[]).flatMap(item=>!ordered||timeline.project?.mode==='free'||['USER','MANUAL'].includes(item.source)?[item]:remap(item,'overlays')),
            captions:ordered?(timeline.captions||[]).flatMap(item=>remap(item,'captions')):null,
        };
    }
    function attachVideoTracks(timeline, next) {
        const byRole={main:next.clips,broll:next.brolls,overlay:next.overlays};
        if(timeline.video_tracks)next.video_tracks=timeline.video_tracks.map(track=>({...track,clips:byRole[track.role]||track.clips}));
        if(timeline.broll_tracks)next.broll_tracks=timeline.broll_tracks.map(track=>({...track,clips:next.brolls}));
        if(timeline.overlay_tracks)next.overlay_tracks=timeline.overlay_tracks.map(track=>({...track,clips:next.overlays}));
        return next;
    }
    function withCollection(timeline, collection, items) {
        const next={...timeline,[collection]:items};
        return collection==='brolls'||collection==='overlays'?attachVideoTracks(timeline,next):next;
    }
    function removeVideoRange(timeline, {start, end, masterStart, masterEnd, id, operationId, minimum = 33, masterAt = value => value}) {
        const duration=Number(timeline.sequence.duration_ms),length=end-start;
        if(![start,end,masterStart,masterEnd].every(Number.isFinite)||start<0||end>duration||length<minimum||masterEnd-masterStart<minimum)throw new Error('Selecione um trecho de pelo menos um quadro.');
        const mapTime=value=>value<=start?value:value>=end?value-length:start;
        const clips=[],childrenByClip=new Map();
        for(const clip of timeline.clips){
            const from=Number(clip.timeline_in_ms),to=Number(clip.timeline_out_ms);
            const originalMaster=Number(clip.master_in_ms??masterAt(from,'after'));
            const children=[];childrenByClip.set(clip,children);
            const keep=(left,right)=>{
                if(right<=left)return;
                clips.push({...clip,timeline_in_ms:mapTime(left),timeline_out_ms:mapTime(right),
                    source_in_ms:Number(clip.source_in_ms||0)+left-from,source_out_ms:Number(clip.source_in_ms||0)+right-from,
                    master_in_ms:originalMaster+left-from,master_out_ms:originalMaster+right-from,
                    effects:(clip.effects||[]).map(effect=>({...effect}))});
                children.push(clips.at(-1));
            };
            if(to<=start||from>=end)keep(from,to);
            else{keep(from,Math.min(to,start));keep(Math.max(from,end),to)}
        }
        const captions=(timeline.captions||[]).flatMap(cue=>{
            // Match the server's subtitle trimming, including legacy short
            // cues before the edit and the minimum frame size after it.
            if(Number(cue.end_ms)<=start)return [cue];
            const from=mapTime(Number(cue.start_ms)),to=mapTime(Number(cue.end_ms));
            return to-from>=33?[{...cue,start_ms:from,end_ms:to}]:[];
        });
        const videoEnd=timeline.clips.at(-1)?.timeline_out_ms??duration;
        const mapping=[{start:0,end:start,offset:0},{start:end,end:videoEnd,offset:-length}];
        const layers=relocateVideoLayers(timeline,mapping,timeline.video_reordered,operationId);
        const next={...timeline,...layers,sequence:{...timeline.sequence,duration_ms:duration-length},clips,captions:layers.captions||captions,
            decisions:[...(timeline.decisions||[]),{id,type:'remove_segment',source_id:'project-master',source_in_ms:masterStart,source_out_ms:masterEnd,enabled:true,origin:'USER',_pending:true}],
            video_splits_ms:[...new Set((timeline.video_splits_ms||[]).map(mapTime))].filter(point=>point>0&&point<duration-length).sort((a,b)=>a-b),
            markers:(timeline.markers||[]).map(marker=>({...marker,time_ms:mapTime(Number(marker.time_ms))})),
            review_master_url:null,review_master_is_edited:false,review_rendered_layers:[],review_proxy_status:'SOURCE'};
        return {timeline:followSourceAudio(attachVideoTracks(timeline,next),timeline,childrenByClip),mapTime};
    }
    function moveVideo(timeline, selected, before, operationId) {
        const matches = (clip, range) => range && String(clip.asset_id) === range.source_id
            && Number(clip.master_in_ms) === range.start_ms && Number(clip.master_out_ms) === range.end_ms;
        const original = timeline.clips;
        const from = original.findIndex(clip => matches(clip, selected));
        if (from < 0 || matches(original[from], before)) return null;
        const order = original.filter((_, index) => index !== from);
        const to = before ? order.findIndex(clip => matches(clip, before)) : order.length;
        if (to < 0 || to === from) return null;
        order.splice(to, 0, original[from]);
        const linked = new Map((timeline.source_audio_clips || []).filter(item => item.link_group_id).map(item => [item.link_group_id,item]));
        let start = 0;
        for (const clip of order) {
            const audio = linked.get(clip.link_group_id);
            if (audio && audio.start_ms + start - clip.timeline_in_ms < 0) throw new Error('O movimento colocaria o áudio vinculado antes da timeline.');
            start += clip.timeline_out_ms - clip.timeline_in_ms;
        }
        let cursor = 0;
        const clock = new Map();
        const clips = order.map(clip => {
            const start = Number(clip.timeline_in_ms), end = Number(clip.timeline_out_ms);
            const next = {...clip, timeline_in_ms: cursor, timeline_out_ms: cursor + end - start};
            clock.set(clip, {start, end, offset: cursor - start});
            cursor = next.timeline_out_ms;
            return next;
        });
        const mapping = [];
        for (const clip of original) {
            const span = clock.get(clip), previous = mapping.at(-1);
            if (previous && previous.end === span.start && previous.offset === span.offset) previous.end = span.end;
            else mapping.push({...span});
        }
        const remap = item => mapping.flatMap(({start, end, offset}) => {
            const left = Math.max(start, Number(item.start_ms)), right = Math.min(end, Number(item.end_ms));
            if (right <= left) return [];
            const next = {...item, start_ms: left + offset, end_ms: right + offset};
            if (item.transitions) {
                next.transitions = {...item.transitions};
                if (left > item.start_ms) delete next.transitions.in;
                if (right < item.end_ms) delete next.transitions.out;
            }
            if (item.source_in_ms != null) next.source_in_ms = Number(item.source_in_ms) + left - item.start_ms;
            return [next];
        }).map((item, index) => index ? {...item, id: `${item.id}-local-${index}`} : item);
        const mapPoint = point => {
            const span = mapping.find(item => item.start <= point && point < item.end);
            return span ? point + span.offset : point;
        };
        const layers=relocateVideoLayers(timeline,mapping,true,operationId);
        const next = {...timeline, ...layers, clips, video_reordered: true,
            camera_segments: (timeline.camera_segments || []).flatMap(remap),
            video_splits_ms: (timeline.video_splits_ms || []).map(mapPoint).sort((a,b) => a-b),
            markers: clips.map(clip => ({time_ms: clip.timeline_in_ms, name: clip.block?.name || clip.asset_id})),
            review_master_url: null, review_master_is_edited: false, review_rendered_layers: [], review_proxy_status: 'SOURCE'};
        return {timeline:followSourceAudio(attachVideoTracks(timeline,next),timeline,new Map(order.map((clip,index) => [clip,[clips[index]]]))),mapPoint};
    }

    function pendingCueId(operationId, trackId) {
        return `pending-${operationId}-track-${trackId}`;
    }
    function sequenceDuration(timeline) {
        const videoEnd = timeline.clips.at(-1)?.timeline_out_ms || 0;
        const sourceEnd = (timeline.source_audio_clips || []).reduce((end, clip) => Math.max(end, clip.end_ms), 0);
        const narrationEnd = (timeline.narration_clips || []).reduce((end, clip) => Math.max(end, clip.end_ms), 0);
        const visualEnd = (timeline.brolls || []).filter(item => item.enabled !== false).reduce((end, item) => Math.max(end, item.end_ms), 0);
        return Math.max(videoEnd, sourceEnd, narrationEnd, visualEnd);
    }

    function withNarration(timeline, clips) {
        const next = {...timeline, narration_clips: clips};
        if (!timeline.clips.length) {
            next.sequence = {...timeline.sequence, duration_ms: sequenceDuration(next)};
        }
        return next;
    }
    function changeNarration(timeline, body, id) {
        const clips=timeline.narration_clips||[];
        const item=clips.find(clip=>clip.id===body.clip_id);
        if(!item)return null;
        const duration=timeline.clips.length ? timeline.sequence.duration_ms : Infinity;
        const rate=item.audio_effects?.speed?.enabled?Number(item.audio_effects.speed.rate):1;
        const valid=clip=>{
            const start=clip.start_ms;
            const end=Math.min(duration,clip.end_ms,start+Math.round((clip.duration_ms-clip.source_in_ms)/rate));
            if(!Number.isFinite(end)||end<=start||start<0||clip.source_in_ms<0)return null;
            return {...clip,end_ms:end,fade_in_ms:Math.min(clip.fade_in_ms,end-start),fade_out_ms:Math.min(clip.fade_out_ms,end-start)};
        };
        if(body.action==='delete')return clips.filter(clip=>clip!==item);
        if(body.action==='duplicate')return [...clips,{...item,id}];
        if(body.action==='split'){
            const cut=body.at_ms;
            if(cut<=item.start_ms||cut>=item.end_ms)return null;
            const left=valid({...item,end_ms:cut,fade_out_ms:0});
            const right=valid({...item,id,start_ms:cut,fade_in_ms:0,
                source_in_ms:item.source_in_ms+Math.round((cut-item.start_ms)*rate)});
            return left&&right?[...clips.map(clip=>clip===item?left:clip),right]:null;
        }
        if(body.action==='update'){
            const edit={...item};
            for(const field of ['start_ms','end_ms','source_in_ms','volume','muted','fade_in_ms','fade_out_ms']){
                if(field in body)edit[field]=body[field];
            }
            const updated=valid(edit);
            return updated?clips.map(clip=>clip===item?updated:clip):null;
        }
        return null;
    }
    function changeSourceAudio(timeline, body, id) {
        const audio = timeline.source_audio_clips || [];
        const target = audio.find(item => item.id === body.audio_id);
        if (!target) return null;
        const paired = target.link_group_id && timeline.clips.find(clip => clip.link_group_id === target.link_group_id);
        const item = {...target};
        const result = audio.map(value => value === target ? item : value);
        const next = {...timeline,source_audio_clips:result};
        const start = item.start_ms, end = item.end_ms;
        const limitFades = clip => {
            for (const field of ['fade_in_ms','fade_out_ms']) clip[field]=Math.min(clip.end_ms-clip.start_ms,Number(clip[field]||0));
        };
        const speed = item.audio_effects?.speed?.enabled ? Number(item.audio_effects.speed.rate) : 1;
        if (body.action === 'link' || body.action === 'unlink') {
            const video = body.action === 'link' ? timeline.clips.find(clip => clip.editor_key === body.video_key) : paired;
            if (!video || body.action === 'link' && (!video.source_audio_managed || paired || video.link_group_id || speed !== 1)) return null;
            item.link_group_id = body.action === 'link' ? `link:${id.replaceAll('-','')}` : null;
            next.clips = timeline.clips.map(clip => clip === video ? {...clip,link_group_id:item.link_group_id} : clip);
        } else if (body.action === 'properties') {
            for (const field of ['volume','muted','fade_in_ms','fade_out_ms']) {
                if (field in body) item[field] = field.startsWith('fade_') ? Math.max(0,body[field]) : body[field];
            }
            limitFades(item);
        } else if (paired) {
            return null;
        } else if (body.action === 'delete') {
            next.source_audio_clips=result.filter(clip => clip !== item);
        } else if (body.action === 'move') {
            item.start_ms=body.start_ms;item.end_ms=body.start_ms+end-start;
        } else if (body.action === 'trim') {
            if (body.start_ms < start || body.end_ms > end || body.end_ms-body.start_ms < 33) return null;
            item.start_ms=body.start_ms;item.end_ms=body.end_ms;
            item.source_in_ms+=Math.round((item.start_ms-start)*speed);
            limitFades(item);
        } else if (body.action === 'split') {
            if (body.at_ms-start<33 || end-body.at_ms<33) return null;
            const right={...item,id:`original:${id.replaceAll('-','')}`,start_ms:body.at_ms,
                source_in_ms:item.source_in_ms+Math.round((body.at_ms-start)*speed),fade_in_ms:0};
            item.end_ms=body.at_ms;item.fade_out_ms=0;
            limitFades(item);limitFades(right);result.push(right);
        } else return null;
        next.source_audio_clips.sort((a,b) => a.start_ms-b.start_ms || a.id.localeCompare(b.id));
        next.source_audio_requires_mix = !sourceTracksMatch(next);
        next.sequence={...timeline.sequence,duration_ms:sequenceDuration(next)};
        return next.clips===timeline.clips?next:attachVideoTracks(timeline,next);
    }
    function changeCollection(timeline, {collection, target, body, id}, pose = root.ConnectTextGraphics?.pose) {
        const items = timeline[collection] || [];
        const item = items.find(value => String(value.id) === String(target));
        const duration = Number(timeline.sequence.duration_ms);
        const captions = collection === 'captions', overlays = collection === 'overlays';
        const graphic = overlays && item?.graphic_version === 1;
        const visualId = `${overlays ? 'manual' : 'broll'}-${id}`;
        const parent = item?.parent_id && items.find(value => value.id === item.parent_id);
        if (body.move_group) {
            const changes = new Map(body.move_group.map(change => [String(change.id),change]));
            return items.map(value => {
                const change = changes.get(String(value.id));
                return change ? {...value,start_ms:change.start_ms,end_ms:change.end_ms} : value;
            });
        }
        if (item?.locked && !body.duplicate || parent?.locked) return null;
        if (body.delete && item) {
            const removed = new Set([item.id]);
            if (graphic) {
                const children=new Map();
                for(const layer of items){
                    if(!children.has(layer.parent_id))children.set(layer.parent_id,[]);
                    children.get(layer.parent_id).push(layer.id);
                }
                for(const id of removed){
                    for(const child of children.get(id)||[])removed.add(child);
                }
                if (parent && !items.some(layer => layer.parent_id === parent.id && !removed.has(layer.id))) removed.add(parent.id);
            }
            return items.filter(value => !removed.has(value.id));
        }
        if (body.split_at_ms != null && item) {
            const point = body.split_at_ms;
            const minimum = graphic ? Math.floor(1000 / (timeline.sequence.fps || 30)) : 33;
            if (point - item.start_ms < minimum || item.end_ms - point < minimum || item.type === 'TEXT_GROUP') return null;
            if (captions) {
                return items.flatMap(cue => {
                    const peer = item.cue_index != null && cue.cue_index === item.cue_index && cue.start_ms === item.start_ms && cue.end_ms === item.end_ms;
                    if (cue !== item && !peer) return [cue];
                    return [{...cue,end_ms:point,timing_review_required:false}, {...cue,start_ms:point,
                        id:pendingCueId(id,cue.track_id),cue_index:id,timing_review_required:false}];
                });
            }
            const left = {...item,end_ms:point}, right = {...item,id:visualId,start_ms:point};
            if (item.transitions) {
                left.transitions = {...item.transitions}; delete left.transitions.out;
                right.transitions = {...item.transitions}; delete right.transitions.in;
            }
            const elapsed = point - item.start_ms;
            if (overlays) {
                right.animation = graphic ? {type:'NONE'} : {...right.animation,type:'NONE'};
                right.source = graphic ? 'MANUAL' : 'USER';
                if(graphic){right.locked=false;right.preview_asset_id=item.preview_asset_id||item.id;}
            } else {
                left.exit = {...left.exit,type:'NONE'};
                right.entry = {...right.entry,type:'NONE'};
                if (right.media_type === 'VIDEO') right.source_in_ms = Number(right.source_in_ms || 0) + elapsed;
                right.source = 'USER';
            }
            if (graphic || item.transform_keyframes?.length) {
                const field = graphic ? 'keyframes' : 'transform_keyframes';
                const property = graphic ? 'position' : 'transform';
                const inset = item.display_mode === 'OVERLAY';
                const position = graphic ? item.position : {x:inset ? .82 : .5,y:inset ? .78 : .5,scale:inset ? .28 : 1,opacity:1,...item.transform};
                const points = item[field] || [];
                const sample = pose({position,keyframes:points},elapsed);
                const keys = graphic ? ['x','y','scale','rotation','opacity'] : ['x','y','scale','opacity'];
                const boundary = Object.fromEntries(keys.map(key => [key,sample[key]]));
                left[field] = [...points.filter(frame => frame.time_ms < elapsed),{time_ms:elapsed,...boundary}];
                right[field] = points.filter(frame => frame.time_ms > elapsed).map(frame => ({...frame,time_ms:frame.time_ms-elapsed}));
                right[property] = {...item[property],...boundary};
            }
            return graphic ? items.flatMap(value => value === item ? [left,right] : [value])
                : [...items.map(value => value === item ? left : value),right];
        }
        if (!item && captions && body.track_id && body.text) {
            const {track_id, text, start_ms, duration_ms} = body;
            const end_ms = Math.min(duration, start_ms + duration_ms);
            if (end_ms - start_ms < 33 || start_ms < 0 || !text.trim() || items.some(cue =>
                String(cue.track_id) === String(track_id) && cue.start_ms < end_ms && cue.end_ms > start_ms)) return null;
            const track = items.find(cue => String(cue.track_id) === String(track_id));
            return [...items,{id:pendingCueId(id,track_id),cue_index:id,track_id,text:text.trim(),start_ms,end_ms,
                language:track?.language,is_source:track?.is_source}];
        }
        if (!item && overlays && body.graphic_version === 1 && !body.graphic_action && target == null) {
            const {width,height} = timeline.sequence;
            return [...items,{...body,id:visualId,source:'MANUAL',pending_asset:true,
                allowed_overrides:['content','style','position','timing','animation'],
                position:{x:.5,y:.82,box_width:Math.round(.65*width*1080/Math.min(width,height))},
                style:{font_size:64,font_face:'montserrat-700'},animation:{type:'NONE'},transitions:{}}];
        }
        if (item && body.duplicate && !captions && (!overlays || item.type === 'TEXT')) {
            const copy = {...item,id:visualId,source:overlays ? 'MANUAL' : 'USER'};
            const span = item.end_ms - item.start_ms;
            if (copy.end_ms + span <= (parent?.end_ms ?? duration)) { copy.start_ms += span; copy.end_ms += span; }
            if (graphic) {copy.locked=false;copy.preview_asset_id=item.preview_asset_id||item.id;}
            if (!overlays) {
                const occupied = new Set(items.filter(layer => layer.start_ms < copy.end_ms && layer.end_ms > copy.start_ms).map(layer => Number(layer.layer || 0)));
                if (occupied.has(Number(copy.layer || 0))) copy.layer = Array.from({length:21}, (_,layer) => layer).find(layer => !occupied.has(layer)) ?? copy.layer;
            }
            return [...items,copy];
        }
        return null;
    }

    root.ConnectEditorTimeline={removeVideoRange,moveVideo,splitVideoAt,changeCollection,changeSourceAudio,changeNarration,withNarration,pendingCueId,withCollection,stackElementLayers,brollTimelineRows};
    if(typeof module!=='undefined')module.exports=root.ConnectEditorTimeline;
})(typeof window!=='undefined'?window:globalThis);

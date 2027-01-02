const {test}=require('node:test'),assert=require('node:assert/strict');
const {removeVideoRange,moveVideo,splitVideoAt,changeCollection,brollTimelineRows}=require('../external_media_editor_timeline.js');

test('overlapping B-rolls on the same saved layer get independent selectable rows', () => {
 const clips = [
  {id:'image',start:1000,end:4000,layer:0},
  {id:'qr',start:1000,end:4000,layer:0},
  {id:'next',start:4000,end:5000},
  {id:'back',start:1000,end:4000,layer:2},
 ];
 const rows = brollTimelineRows(clips);
 assert.deepEqual(rows.map(({layer,index,items})=>[layer,index,items.map(item=>item.id)]), [
  [0,0,['next','qr']], [0,1,['image']], [2,0,['back']],
 ]);
 assert.deepEqual(clips.map(item=>item.layer), [0,0,undefined,2]);
});

test('moving a B-roll across another reflows timeline rows without changing the saved layer', () => {
 const first={id:'first',start:0,end:2000,layer:1};
 const second={id:'second',start:2000,end:4000,layer:1};
 assert.equal(brollTimelineRows([first,second]).length,1);
 const rows=brollTimelineRows([first,{...second,start:1000,end:3000}]);
 assert.deepEqual(rows.map(row=>row.items.map(item=>item.id)),[['second'],['first']]);
 assert.ok(rows.every(row=>row.layer===1));
});
function fixture(){
 const clips=[{id:'a',asset_id:'camera',timeline_in_ms:0,timeline_out_ms:10000,source_in_ms:500,source_out_ms:10500,master_in_ms:0,master_out_ms:10000,effects:[{type:'transform',scale:1.2}]}];
 return {sequence:{duration_ms:10000},clips,decisions:[],captions:[],video_splits_ms:[2000,4000,6000],markers:[{time_ms:0},{time_ms:6000}],video_tracks:[{role:'main',clips}],overlays:[{id:'text',start_ms:7000,end_ms:8000}],brolls:[{id:'b',start_ms:7000,end_ms:8000}],music:{tracks:[{id:1,start_ms:0,end_ms:10000}]}};
}
const cut=(timeline,start=2000,end=4000,masterStart=start,masterEnd=end)=>removeVideoRange(timeline,{start,end,masterStart,masterEnd,id:'pending-test'});
test('ripple deletion updates video and audio source ranges while preserving the input snapshot',()=>{
 const original=fixture(),before=JSON.stringify(original),{timeline,mapTime}=cut(original);
 assert.equal(JSON.stringify(original),before);assert.equal(timeline.sequence.duration_ms,8000);
 assert.deepEqual(timeline.clips.map(c=>[c.timeline_in_ms,c.timeline_out_ms,c.source_in_ms,c.source_out_ms,c.master_in_ms,c.master_out_ms]),[[0,2000,500,2500,0,2000],[2000,8000,4500,10500,4000,10000]]);
 assert.deepEqual([mapTime(1000),mapTime(3000),mapTime(8000)],[1000,2000,6000]);
 assert.equal(timeline.video_tracks[0].clips,timeline.clips);assert.notEqual(timeline.clips[0].effects[0],timeline.clips[1].effects[0]);
 assert.deepEqual(timeline.video_splits_ms,[2000,4000]);assert.deepEqual(timeline.markers.map(m=>m.time_ms),[0,4000]);
 assert.deepEqual(timeline.overlays,original.overlays);
 assert.deepEqual(timeline.brolls,[{id:'b',start_ms:5000,end_ms:6000}]);assert.equal(timeline.music,original.music);
});
test('caption deletion and all overlap patterns match the server cut semantics',()=>{
 const original=fixture();original.captions=[
  {id:'before-short',start_ms:100,end_ms:110},{id:'inside',start_ms:2500,end_ms:3500},
  {id:'left',start_ms:1500,end_ms:2500},{id:'right',start_ms:3500,end_ms:4500},
  {id:'spanning',start_ms:1000,end_ms:5000},{id:'after',start_ms:5000,end_ms:6000},
  {id:'tiny-remnant',start_ms:1990,end_ms:3000},
 ];
 assert.deepEqual(cut(original).timeline.captions.map(c=>[c.id,c.start_ms,c.end_ms]),[
  ['before-short',100,110],['left',1500,2000],['right',2000,2500],['spanning',1000,3000],['after',3000,4000],
 ]);
});
test('successive pending deletions retain original master coordinates and source trims',()=>{
 const first=cut(fixture()).timeline,second=cut(first,2000,4000,4000,6000).timeline;
 assert.equal(second.sequence.duration_ms,6000);
 assert.deepEqual(second.decisions.map(d=>[d.source_in_ms,d.source_out_ms]),[[2000,4000],[4000,6000]]);
 assert.deepEqual(second.clips.map(c=>[c.timeline_in_ms,c.timeline_out_ms,c.source_in_ms,c.master_in_ms]),[[0,2000,500,0],[2000,6000,6500,6000]]);
});
test('legacy ranges can resolve master coordinates through earlier accepted cuts',()=>{
 const original=fixture();delete original.clips[0].master_in_ms;delete original.clips[0].master_out_ms;
 const result=removeVideoRange(original,{start:2000,end:4000,masterStart:3000,masterEnd:5000,id:'legacy',masterAt:value=>value+1000}).timeline;
 assert.deepEqual(result.clips.map(c=>[c.master_in_ms,c.master_out_ms]),[[1000,3000],[5000,11000]]);
});
test('deleting the entire sequence produces an empty canonical timeline and validates ranges',()=>{
 const result=cut(fixture(),0,10000).timeline;assert.equal(result.sequence.duration_ms,0);assert.deepEqual(result.clips,[]);assert.deepEqual(result.video_splits_ms,[]);
 for(const [start,end] of [[-1,1000],[0,10001],[50,60],[1000,500]])assert.throws(()=>cut(fixture(),start,end));
});

test('moving a take remaps its captions and playhead while preserving independent layers', () => {
    const original = fixture();
    original.project = {mode: 'free'};
    const first = {...original.clips[0], timeline_out_ms: 4000, source_out_ms: 4500, master_out_ms: 4000};
    const last = {...first, id: 'b', asset_id: 'other', timeline_in_ms: 4000, timeline_out_ms: 10000,
        source_in_ms: 100, source_out_ms: 6100, master_in_ms: 4000, master_out_ms: 10000};
    original.clips = [first, last];
    original.captions = [{id: 1, start_ms: 4500, end_ms: 5000}];
    const {timeline, mapPoint} = moveVideo(original, {source_id:'other', start_ms:4000, end_ms:10000},
        {source_id:'camera', start_ms:0, end_ms:4000});

    assert.deepEqual(timeline.clips.map(clip => [clip.id, clip.timeline_in_ms, clip.timeline_out_ms,
        clip.source_in_ms, clip.source_out_ms]), [['b',0,6000,100,6100], ['a',6000,10000,500,4500]]);
    assert.deepEqual(timeline.captions, [{id: 1, start_ms: 500, end_ms: 1000}]);
    assert.equal(mapPoint(4800), 800);
    assert.deepEqual(timeline.brolls, [{id:'b',start_ms:3000,end_ms:4000}]);
    assert.deepEqual(timeline.overlays, original.overlays);
    assert.deepEqual(timeline.music, original.music);
    assert.equal(original.clips[0].timeline_in_ms, 0);
});

test('linked audio keeps the same stable source ranges through a split and ripple cut',()=>{
    const original=fixture();
    Object.assign(original.clips[0],{editor_key:'camera:0:10000',link_group_id:'link:camera:0:10000',source_audio_managed:true});
    original.assets=[{id:'camera',has_audio:true}];
    original.source_audio_clips=[{id:'original:camera:0:10000',asset_id:'camera',link_group_id:'link:camera:0:10000',
        start_ms:0,end_ms:10000,source_in_ms:500,volume:1,muted:false,fade_in_ms:0,fade_out_ms:0}];
    const split=splitVideoAt(original,4000,4000);
    assert.deepEqual(split.source_audio_clips.map(item=>[item.id,item.start_ms,item.end_ms,item.source_in_ms]),[
        ['original:camera:0:10000',0,4000,500],['original:camera:0:10000:part:4000',4000,10000,4500],
    ]);
    const removed=cut(split,0,4000).timeline;
    assert.deepEqual(removed.source_audio_clips.map(item=>[item.id,item.start_ms,item.end_ms,item.source_in_ms]),[
        ['original:camera:0:10000:part:4000',0,6000,4500],
    ]);
    assert.equal(removed.source_audio_requires_mix,false);
});

test('a bilingual caption split supports another split and deletion before any acknowledgment',()=>{
    const original=fixture();
    original.captions=[{id:1,cue_index:1,track_id:11,start_ms:0,end_ms:4000,text:'Texto'},
        {id:2,cue_index:1,track_id:12,start_ms:0,end_ms:4000,text:'Text'}];
    const first=changeCollection(original,{collection:'captions',target:1,body:{split_at_ms:2000},id:'one'});
    const second=changeCollection({...original,captions:first},{collection:'captions',target:'pending-one-track-11',body:{split_at_ms:3000},id:'two'});
    const final=changeCollection({...original,captions:second},{collection:'captions',target:'pending-two-track-11',body:{delete:true},id:'three'});
    assert.deepEqual(final.map(item=>[item.id,item.start_ms,item.end_ms]),[
        [1,0,2000],['pending-one-track-11',2000,3000],[2,0,2000],['pending-one-track-12',2000,3000],['pending-two-track-12',3000,4000],
    ]);
});

test('narration extends an audio-only timeline and removing it restores the other audio duration', () => {
    const {withNarration, changeNarration} = require('../external_media_editor_timeline.js');
    const empty = {clips: [], sequence: {duration_ms: 0}};
    const clip = {id: 'voice', start_ms: 0, end_ms: 2000, duration_ms: 2000, source_in_ms: 0,
        fade_in_ms: 0, fade_out_ms: 0};
    const audioOnly = withNarration(empty, [clip]);
    assert.equal(audioOnly.sequence.duration_ms, 2000);
    const moved = changeNarration(audioOnly, {action:'update', clip_id:'voice', start_ms:500, end_ms:2500});
    assert.equal(withNarration(audioOnly, moved).sequence.duration_ms, 2500);
    assert.equal(withNarration(audioOnly, []).sequence.duration_ms, 0);
    assert.equal(withNarration({...audioOnly, source_audio_clips:[{end_ms:1500}]}, []).sequence.duration_ms, 1500);
    const video = fixture();
    assert.equal(withNarration(video, [{...clip, end_ms:15000}]).sequence.duration_ms, 10000);
});

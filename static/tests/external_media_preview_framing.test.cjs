const {test}=require('node:test');
const assert=require('node:assert/strict');
const {decisionAt,playback,manualGeometry}=require('../external_media_preview_framing.js');
const auto={id:'auto',type:'reframe',source_id:'take',plan_reference:{plan:{crop_width:300,crop_height:500}},metadata:{}};
const left={asset_id:'take',source_in_ms:1000,source_out_ms:6000,master_in_ms:12000,master_out_ms:17000};
const right={asset_id:'take',source_in_ms:6000,source_out_ms:11000,master_in_ms:17000,master_out_ms:22000};
const asset={url:'/raw-take/'};
const timeline=operations=>({framing_master_url:'/normalized-master/',decisions:[auto,...operations]});
const scoped=(metadata={},enabled=true)=>({type:'reframe',source_id:'take',enabled,plan_reference:auto.plan_reference,metadata:{segment_start_ms:12000,segment_end_ms:17000,...metadata}});

test('a quarter turn fits the full landscape source to a portrait preview',()=>{
 const {scale,x,y,rotation}=manualGeometry({rotation:90,fit:'contain',x:1,y:-1},320,180,180,320,'cover');
 assert.ok(Math.abs(scale-320/180)<1e-8);
 assert.ok(Math.abs(x)<1e-8 && Math.abs(y)<1e-8);
 assert.equal(rotation,90);
 const unrotated=manualGeometry({rotation:0,fit:'contain'},320,180,180,320,'cover');
 assert.equal(unrotated.scale,1);
});

test('a manual blade take uses raw media while the next take retains the baked automatic framing',()=>{
 const data=timeline([scoped({manual_transform:{scale:1.4,x:.3,y:0}})]);
 assert.deepEqual(playback(data,left,asset),{url:'/raw-take/',inMs:1000,outMs:6000,automatic:false});
 assert.deepEqual(playback(data,right,asset),{url:'/normalized-master/',inMs:17000,outMs:22000,automatic:true});
 assert.equal(decisionAt(data.decisions,'take',17000).id,'auto','half-open blade boundary belongs to the following take');
});
test('restoring original framing affects only the selected range, and restoring AI returns to the normalized master',()=>{
 const disabled=scoped({},false),data=timeline([disabled]);
 assert.equal(playback(data,left,asset).automatic,false);
 assert.equal(playback(data,right,asset).automatic,true);
 disabled.enabled=true;
 assert.equal(playback(data,left,asset).automatic,true);
});
test('manual framing on another source never suppresses the current automatic source',()=>{
 const data=timeline([{...scoped({manual_transform:{scale:1.8}}),source_id:'other'}]);
 assert.equal(playback(data,left,asset).automatic,true);
});
test('a missing master, absent automatic plan, or source color edit uses the raw source clock',()=>{
 for(const data of [{...timeline([]),framing_master_url:null},{...timeline([]),decisions:[]}]){
  assert.equal(playback(data,left,asset).url,asset.url);
  assert.equal(playback(data,left,asset).inMs,1000);
 }
 assert.equal(playback(timeline([]),{...left,color_adjustment:{brightness:10}},asset).automatic,false);
});
test('source-wide manual choices and latest scoped overrides take precedence over automatic plans',()=>{
 const manual={...auto,metadata:{manual_transform:{scale:1.5}}};
 assert.equal(playback({...timeline([]),decisions:[manual]},left,asset).automatic,false);
 const data=timeline([scoped({manual_transform:{scale:1.6}}),scoped({},false)]);
 assert.equal(decisionAt(data.decisions,'take',12000).enabled,false);
 assert.equal(playback(data,left,asset).automatic,false);
 assert.equal(playback(data,right,asset).automatic,true);
});

test('complete automatic plan uses source clock and interpolates source-local keyframes',()=>{
 const {sourceTransform}=require('../external_media_preview_framing.js');
 const plan={type:'reframe',source_id:'take',metadata:{},plan_reference:{analysis_width:320,analysis_height:180,plan:{crop_width:100,crop_height:180,keyframes:[{time_seconds:0,x:0,y:0},{time_seconds:10,x:200,y:0}]}}};
 const data={sequence:{width:100,height:180},decisions:[plan],framing_master_url:'/old-master'};
 const clip={asset_id:'take',timeline_in_ms:20000,source_in_ms:2000,source_out_ms:8000,master_in_ms:12000,master_out_ms:18000};
 assert.deepEqual(playback(data,clip,asset),{url:'/raw-take/',inMs:2000,outMs:8000,automatic:true,mode:'source'});
 const at=sourceTransform(data,clip,23000);
 assert.equal(at.scale,1);
 assert.ok(Math.abs(at.positionX - 10000/220)<1e-9);
 assert.equal(at.yPercent,0);
 assert.ok(Math.abs(sourceTransform(data,clip,21000).positionX - 6000/220)<1e-9);
});

test('manual scoped and disabled framing override a valid automatic plan',()=>{
 const {sourceTransform}=require('../external_media_preview_framing.js');
 const plan={...auto,plan_reference:{analysis_width:320,analysis_height:180,plan:{crop_width:100,crop_height:180,keyframes:[{time_seconds:0,x:110,y:0}]}}};
 const data={sequence:{width:100,height:180},decisions:[plan,scoped({manual_transform:{scale:1.4}})]};
 const clip={...left,timeline_in_ms:0};
 assert.equal(sourceTransform(data,clip,0),null);
 assert.equal(playback(data,clip,asset).automatic,false);
});

test('long automatic plans use the same 48 evenly sampled keyframes as the renderer',()=>{
 const {sourcePlan}=require('../external_media_preview_framing.js');
 const frames=Array.from({length:100},(_,i)=>({time_seconds:i,x:i,y:0}));
 const data={sequence:{width:100,height:180},decisions:[{type:'reframe',source_id:'take',metadata:{},plan_reference:{analysis_width:320,analysis_height:180,plan:{crop_width:100,crop_height:180,keyframes:frames}}}]};
 const result=sourcePlan(data,{asset_id:'take'},0);
 assert.equal(result.plan.keyframes.length,48);
 assert.equal(result.plan.keyframes[0].x,0);
 assert.equal(result.plan.keyframes.at(-1).x,99);
 assert.equal(result.plan.keyframes[1].x,2);
});

// Synthetic source selection comparison; no decoding, network or Render runs.
const {execFileSync}=require('node:child_process'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const root=path.resolve(__dirname,'../..'),file='static/external_media_preview_framing.js';
function load(source){const sandbox={module:{exports:{}}};vm.runInNewContext(source,sandbox);return sandbox.module.exports}
const before=load(execFileSync('git',['show',`${process.argv[2]||'HEAD'}:${file}`],{cwd:root,encoding:'utf8'}));
const after=load(fs.readFileSync(path.join(root,file),'utf8'));
const plan={analysis_width:320,analysis_height:180,plan:{crop_width:100,crop_height:180,keyframes:[{time_seconds:0,x:110,y:0}]}};
const timeline={framing_master_url:'/master',sequence:{width:100,height:180},decisions:[{type:'reframe',source_id:'a',metadata:{},plan_reference:plan},...Array.from({length:50},(_,i)=>({type:'reframe',source_id:'a',metadata:{segment_start_ms:(i*2+1)*1000,segment_end_ms:(i*2+2)*1000,manual_transform:{scale:1.2}}}))]};
const clips=Array.from({length:100},(_,i)=>({asset_id:'a',source_in_ms:i*1000,source_out_ms:(i+1)*1000,master_in_ms:i*1000,master_out_ms:(i+1)*1000}));
for(const [version,engine] of [['before',before],['after',after]]){const urls=clips.map(clip=>engine.playback(timeline,clip,{url:'/source'}).url);console.log(JSON.stringify({version,clips:clips.length,source_changes:urls.slice(1).filter((url,index)=>url!==urls[index]).length,master_clips:urls.filter(url=>url==='/master').length}))}

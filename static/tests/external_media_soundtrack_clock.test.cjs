const {test}=require('node:test'),assert=require('node:assert/strict');
const vm=require('node:vm'),fs=require('node:fs'),path=require('node:path'),window={};
vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../external_media_preview_audio.js'),'utf8'),{window});
class Video extends EventTarget {
 constructor(){super();this.paused=false;this.seeking=false;this.error=null;this.readyState=4}
 emit(name){this.dispatchEvent(new Event(name))}
}
function setup(){
 const controller={isPlaying:false,starts:0,pauses:0,play(){this.isPlaying=true;this.starts++;return Promise.resolve()},pause(){this.isPlaying=false;this.pauses++}};
 let syncs=0,id=0;const timers=new Map();
 const clock=new window.ConnectPreviewSoundtrackClock(controller,{sync:()=>syncs++,setTimer:callback=>{timers.set(++id,callback);return id},clearTimer:id=>timers.delete(id)});
 const video=new Video();clock.setVideo(video);
 return {clock,video,controller,get syncs(){return syncs},expire(){for(const callback of [...timers.values()])callback()}};
}
test('play intent and canplay cannot start soundtrack before playing and a decoded frame',()=>{
 const h=setup();h.video.emit('play');h.clock.frame(h.video,0);h.video.emit('canplay');h.clock.frame(h.video,.1);assert.equal(h.controller.starts,0);
 h.video.emit('playing');assert.equal(h.controller.starts,0);h.clock.frame(h.video,.2);assert.equal(h.controller.starts,1);assert.equal(h.syncs,1);
});
test('waiting pauses all soundtrack playback and a new frame resynchronizes on recovery',()=>{
 const h=setup();h.video.emit('playing');h.clock.frame(h.video,1);h.video.emit('waiting');assert.equal(h.controller.isPlaying,false);
 h.clock.frame(h.video,1.1);assert.equal(h.controller.starts,1);
 h.video.emit('playing');h.clock.frame(h.video,1.2);assert.equal(h.controller.starts,2);assert.equal(h.syncs,2);
});
test('a decoder freeze without waiting pauses music; repeated identical frame times cannot restart it',()=>{
 const h=setup();h.video.emit('playing');h.clock.frame(h.video,2);h.expire();assert.equal(h.controller.isPlaying,false);
 h.clock.frame(h.video,2);h.clock.frame(h.video,2);assert.equal(h.controller.starts,1);
 h.clock.frame(h.video,2.04);assert.equal(h.controller.starts,2);assert.equal(h.syncs,2);
});
test('loading, seeking, errors and a user pause prevent restart while frames or stale events arrive',()=>{
 const h=setup();h.video.emit('playing');h.clock.setLoading(true);h.clock.frame(h.video,0);assert.equal(h.controller.starts,0);
 h.clock.setLoading(false);h.clock.frame(h.video,.1);assert.equal(h.controller.starts,1);
 for(const event of ['seeking','error','pause','ended','emptied','loadstart']){
  h.video.emit(event);h.clock.frame(h.video,2);assert.equal(h.controller.isPlaying,false);
  h.video.emit('playing');h.clock.frame(h.video,3);assert.equal(h.controller.isPlaying,true);
 }
});
test('source swaps ignore old decoder events and buffered network stalls do not stop healthy video',()=>{
 const h=setup();h.video.emit('playing');h.clock.frame(h.video,1);const next=new Video();h.clock.setVideo(next);
 h.video.emit('playing');h.clock.frame(h.video,2);assert.equal(h.controller.isPlaying,false);
 next.emit('playing');h.clock.frame(next,0);h.video.emit('waiting');assert.equal(h.controller.isPlaying,true);
 next.emit('stalled');assert.equal(h.controller.isPlaying,true);
 next.readyState=2;next.emit('stalled');h.clock.frame(next,.033);assert.equal(h.controller.isPlaying,true);
 h.expire();assert.equal(h.controller.isPlaying,false);
});
test('forced resync seeks both overlapping channels even while they are buffering',()=>{
 const channels=[3.3,1.3].map(currentTime=>({currentTime,duration:10,readyState:2,paused:false,volume:0,pause(){},play(){return Promise.resolve()}}));
 const audio=new window.ConnectPreviewAudio(channels[0]);audio.channels=channels;audio.tracks=[{start_ms:0,end_ms:5000},{start_ms:2000,end_ms:8000}];
 audio.sync({},3000);assert.equal(channels[0].currentTime,3.3);assert.equal(channels[1].currentTime,1.3);
 audio.sync({},3000,{force:true});assert.equal(channels[0].currentTime,3);assert.equal(channels[1].currentTime,1);
});
test('a late music play completion after waiting leaves soundtrack paused',async()=>{
 const h=setup();let resolve;h.controller.play=function(){this.isPlaying=true;return new Promise(done=>resolve=done)};
 h.video.emit('playing');h.clock.frame(h.video,0);h.video.emit('waiting');resolve();await Promise.resolve();await Promise.resolve();assert.equal(h.controller.isPlaying,false);
});


test('a prepared continuous handoff preserves music through play and ignores outgoing pause events',()=>{
 const h=setup();h.video.emit('playing');h.clock.frame(h.video,1);
 const pauses=h.controller.pauses,next=new Video();
 h.clock.setVideo(next,{continuous:true});next.emit('play');h.video.emit('pause');
 assert.equal(h.controller.isPlaying,true);assert.equal(h.controller.pauses,pauses);
 next.emit('playing');h.clock.frame(next,0);
 assert.equal(h.controller.starts,1);assert.equal(h.syncs,1);
 next.emit('waiting');assert.equal(h.controller.isPlaying,false);
});

test('a prepared handoff that never advances is still stopped by the existing watchdog',()=>{
 const h=setup();h.video.emit('playing');h.clock.frame(h.video,1);
 const next=new Video();h.clock.setVideo(next,{continuous:true});next.emit('play');
 h.expire();assert.equal(h.controller.isPlaying,false);
});

test('music playback rate follows the active video and ignores recycled decoder rate events',()=>{
 const h=setup(),rates=[];h.controller.setPlaybackRate=rate=>rates.push(rate);
 h.video.playbackRate=2;h.video.emit('ratechange');
 const next=new Video();next.playbackRate=.5;h.clock.setVideo(next);
 h.video.playbackRate=1;h.video.emit('ratechange');
 assert.deepEqual(rates,[2,.5]);
});

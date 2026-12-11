const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
class Video extends EventTarget {
    constructor(){super();this.dataset={};this.style={};this.classList={add(){}};this.parentNode={append(){}};this.readyState=0;this.paused=true;this.muted=false;this.volume=1;this.playbackRate=1;this.duration=10;this.seeking=false;this.error=null;this._time=0;this.loads=0;this.buffered={length:1,start:()=>0,end:()=>10}}
    set currentTime(value){this._time=value;this.seeking=true}
    get currentTime(){return this._time}
    play(){this.paused=false;return Promise.resolve()}
    pause(){this.paused=true}
    load(){this.loads++}
    removeAttribute(name){delete this[name]}
    metadata(){this.readyState=1;this.dispatchEvent(new Event('loadedmetadata'))}
    frame(){this.readyState=2;this.seeking=false;this.dispatchEvent(new Event('seeked'));this.dispatchEvent(new Event('loadeddata'))}
}
function harness(options={}){
    const frames=[],loading=[],errors=[],timers=new Map();let plays=0,releases=0,clock=0,timerId=0;
    const window={},video=new Video();
    const document={hidden:false,createElement:()=>new Video()};
    const context={window,document,HTMLMediaElement:{HAVE_METADATA:1,HAVE_CURRENT_DATA:2},AbortController,requestAnimationFrame:callback=>frames.push(callback)};
    vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../external_media_preview_source.js'),'utf8'),context);
    const player=new window.ConnectPreviewSource(video,{onLoading:value=>loading.push(value),onError:value=>errors.push(value),releaseFrame:()=>releases++,play:()=>{plays++;player.video.play()},now:()=>clock,setTimer:(callback,delay)=>{const id=++timerId;timers.set(id,{callback,at:clock+delay});return id},clearTimer:id=>timers.delete(id),...options});
    return {player,video,document,loading,errors,timers,advance(ms){const end=clock+ms;while(true){const next=[...timers.entries()].filter(([,entry])=>entry.at<=end).sort((a,b)=>a[1].at-b[1].at)[0];if(!next)break;clock=next[1].at;timers.delete(next[0]);next[1].callback()}clock=end},flush(){frames.splice(0).forEach(callback=>callback())},get plays(){return plays},get releases(){return releases}};
}
test('explicit loading starts a new iOS media source without restarting same-source seeks',()=>{
    const h=harness({explicitLoad:true});
    h.player.seek('a.mp4',0);
    assert.equal(h.video.loads,1);
    h.player.seek('a.mp4',1);
    assert.equal(h.video.loads,1);
    h.player.seek('b.mp4',0);
    assert.equal(h.video.loads,2);
});
test('default source loading does not add an explicit load on other browsers',()=>{
    const h=harness();h.player.seek('a.mp4',0);assert.equal(h.video.loads,0);
});
test('metadata arriving after repeated same-source scrubs uses the latest time and playback intent',()=>{
    const h=harness();h.player.seek('a.mp4',1,{autoplay:true});h.player.seek('a.mp4',4,{autoplay:false});
    h.video.metadata();assert.equal(h.video.currentTime,4);h.video.frame();h.flush();
    assert.equal(h.plays,0);assert.equal(h.loading.at(-1),false);assert.equal(h.releases,1);
});
test('a pending earlier seek cannot complete or play over a newer same-source seek',()=>{
    const h=harness();h.player.seek('a.mp4',1,{autoplay:true});h.video.metadata();h.video.frame();
    h.player.seek('a.mp4',5,{autoplay:false});h.flush();assert.equal(h.plays,0);
    h.video.frame();h.flush();assert.equal(h.video.currentTime,5);assert.equal(h.loading.at(-1),false);assert.equal(h.plays,0);
});
test('preloader completion after scrubbing back cannot resume the old target',()=>{
    const h=harness();h.video.dataset.source='b.mp4';h.video.readyState=2;
    h.player.warm('a.mp4',2);const preload=h.player.preloader;h.player.seek('a.mp4',2,{autoplay:true});
    h.player.seek('b.mp4',4,{autoplay:false});preload.dispatchEvent(new Event('canplay'));preload.frame();h.flush();
    assert.equal(h.player.video,h.video);assert.equal(h.video.dataset.source,'b.mp4');assert.equal(h.video.currentTime,4);assert.equal(h.plays,0);
});
test('interrupting a buffer swap keeps distinct decoders and cannot reveal the previous target later',()=>{
    const h=harness(),outgoing=h.video,incoming=h.player.preloader;
    outgoing.dataset.source='b.mp4';incoming.dataset.source='a.mp4';incoming.readyState=3;incoming._time=1;h.player.preloadedSource='a.mp4';
    h.player.seek('a.mp4',1,{autoplay:true});assert.equal(h.player.video,incoming);
    h.player.seek('a.mp4',3,{autoplay:false});incoming.dispatchEvent(new Event('playing'));h.flush();
    assert.equal(h.player.switching,false);assert.equal(h.player.preloader,outgoing);assert.equal(h.player.video,incoming);assert.equal(incoming.currentTime,3);assert.equal(incoming.paused,true);
    h.player.warm('c.mp4');assert.equal(outgoing.src,'c.mp4');assert.equal(incoming.dataset.source,'a.mp4');
});
test('completion of a replaced source cannot release or play the new request',()=>{
    const h=harness();h.player.seek('a.mp4',1,{autoplay:true});h.video.metadata();h.video.frame();
    h.player.seek('b.mp4',2,{autoplay:false});h.flush();assert.equal(h.plays,0);assert.equal(h.loading.at(-1),true);
    h.video.metadata();h.video.frame();h.flush();assert.equal(h.plays,0);assert.equal(h.video.currentTime,2);assert.equal(h.loading.at(-1),false);
});
test('missing proxies do not load the current document as a video source',()=>{
    const h=harness();h.player.seek('',0);assert.equal(h.video.src,undefined);assert.equal(h.loading.at(-1),false);
});
test('a missing proxy cancels pending metadata from the previous source',()=>{
    const h=harness();h.player.seek('a.mp4',3,{autoplay:true});h.player.seek('',0);
    h.video.metadata();h.video.frame();h.flush();assert.equal(h.plays,0);assert.equal(h.video.currentTime,0);assert.equal(h.loading.at(-1),false);
});

test('a failed playing source is not reloaded on every subsequent seek or preload',()=>{
    const h=harness();h.player.seek('unavailable.mp4',0,{autoplay:true});
    h.video.error={code:2};
    h.video.dispatchEvent(new Event('error'));
    const loadId=h.player.loadId;
    for(let i=0;i<20;i++){
        h.player.seek('unavailable.mp4',0,{autoplay:true});
        h.player.warm('unavailable.mp4',0);
    }
    assert.equal(h.player.loadId,loadId);assert.equal(h.plays,0);
    assert.equal(h.player.preloader.src,undefined);
    assert.equal(h.player.target.autoplay,false);
    h.player.failedSources.set('unavailable.mp4',Date.now()-1);
    h.player.seek('unavailable.mp4',0,{autoplay:true});
    assert.equal(h.player.loadId,loadId+1);
});

test('a next take starting at zero becomes ready without a seeked event',()=>{
    const h=harness();h.video.dataset.source='a.mp4';
    h.player.warm('b.mp4',0);const incoming=h.player.preloader;
    incoming.metadata();assert.equal(incoming.seeking,false);
    incoming.readyState=3;incoming.dispatchEvent(new Event('loadeddata'));
    assert.equal(h.player.preloadedSource,'b.mp4');
    h.player.seek('b.mp4',0,{autoplay:true});
    assert.equal(h.player.video,incoming);assert.equal(h.player.waitingForPreload,null);
});

test('preloading a trimmed take waits for its target frame',()=>{
    const h=harness();h.video.dataset.source='a.mp4';
    const incoming=h.player.preloader;incoming.requestVideoFrameCallback=()=>1;
    h.player.warm('b.mp4',3);
    assert.equal(incoming.currentTime,3,'request the cut position before metadata');
    incoming.metadata();
    incoming.readyState=2;incoming.dispatchEvent(new Event('canplay'));
    assert.equal(h.player.preloadedSource,'');
    incoming.frame();assert.equal(h.player.preloadedSource,'b.mp4');
    assert.equal(incoming.paused,true,'a decoded seek does not need to start and rewind');
});

test('reusing a proxy in the standby decoder keeps its loaded resource',()=>{
    const h=harness({explicitLoad:true});
    const incoming=readyWarm(h,'b.mp4',2);
    h.player.warm('b.mp4',5);
    assert.equal(incoming.loads,1);
    assert.equal(incoming.currentTime,5);
    assert.equal(h.player.preloadedSource,'');
    incoming.frame();assert.equal(h.player.preloadedSource,'b.mp4');
});

test('a warmed take reveals and transfers audio immediately without a second frame wait',()=>{
    const h=harness(),outgoing=h.video,incoming=h.player.preloader;
    outgoing.dataset.source='a.mp4';outgoing.paused=false;outgoing.muted=false;
    incoming.dataset.source='b.mp4';incoming.readyState=3;incoming._time=1;
    h.player.preloadedSource='b.mp4';
    h.player.seek('b.mp4',1,{autoplay:true});
    assert.equal(incoming.style.opacity,'1');assert.equal(incoming.muted,false);
    assert.equal(outgoing.paused,true);assert.equal(outgoing.muted,true);
    assert.equal(h.player.switching,false);assert.equal(h.loading.includes(true),false);
    assert.equal(h.plays,1);
});

function readyWarm(h, source, time=0) {
    h.player.warm(source,time);
    const incoming=h.player.preloader;
    incoming.metadata();incoming.readyState=3;incoming.seeking=false;incoming._time=time;
    incoming.dispatchEvent(new Event('seeked'));
    return incoming;
}

test('a discontinuous take in the same resource consumes the other decoder without seeking the visible one',()=>{
    const h=harness();h.video.dataset.source='a.mp4';h.video.readyState=3;h.video._time=2;h.video.paused=false;
    const incoming=readyWarm(h,'a.mp4',5);
    h.player.seek('a.mp4',5,{autoplay:true});
    assert.equal(h.player.video,incoming);assert.equal(h.video.currentTime,2);assert.equal(h.video.seeking,false);
    assert.equal(incoming.currentTime,5);assert.equal(h.plays,1);
});

test('A to B to C reserves unfinished B until its exact frame and future data are available',()=>{
    const h=harness();h.video.dataset.source='a.mp4';h.video.readyState=3;h.video.paused=false;
    h.player.warm('b.mp4',3);const incoming=h.player.preloader;
    h.player.seek('b.mp4',3,{autoplay:true});h.player.warm('c.mp4',1);
    assert.equal(incoming.src,'b.mp4');assert.equal(h.video.paused,true);
    incoming.metadata();incoming.readyState=3;incoming.dispatchEvent(new Event('canplay'));
    assert.equal(h.player.video,h.video,'canplay while seeking must not consume the buffer');
    incoming._time=3;incoming.seeking=false;incoming.readyState=2;incoming.dispatchEvent(new Event('seeked'));
    assert.equal(h.player.video,h.video,'one decoded frame must not resume playback');
    incoming.readyState=3;incoming.buffered={length:1,start:()=>3,end:()=>3.02};incoming.dispatchEvent(new Event('progress'));
    assert.equal(h.player.video,h.video,'a short buffered window must remain reserved');
    incoming.buffered={length:1,start:()=>3,end:()=>4};incoming.dispatchEvent(new Event('progress'));
    assert.equal(h.player.video,incoming);assert.equal(h.player.preloader.src,'c.mp4');
    assert.equal(incoming.src,'b.mp4');assert.equal(h.plays,1);assert.equal(h.loading.at(-1),false);
});

test('a prepared frame 200ms away cannot be revealed as the requested edit point',()=>{
    const h=harness();h.video.dataset.source='a.mp4';
    const incoming=readyWarm(h,'b.mp4',1);incoming._time=1.2;
    h.player.seek('b.mp4',1,{autoplay:true});
    assert.equal(h.player.video,h.video);assert.ok(h.player.waitingForPreload);assert.equal(h.plays,0);
});

test('scrubbing cancels a reserved transition and its queued successor without leaving loading active',()=>{
    const h=harness();h.video.dataset.source='a.mp4';h.video.readyState=3;
    h.player.warm('b.mp4',0);const incoming=h.player.preloader;
    h.player.seek('b.mp4',0,{autoplay:true});h.player.warm('c.mp4',0);
    h.player.seek('a.mp4',1,{autoplay:false});
    assert.equal(h.player.queuedWarm,null);assert.equal(h.loading.at(-1),false);
    incoming.metadata();incoming.readyState=3;incoming.seeking=false;incoming.dispatchEvent(new Event('canplay'));
    assert.equal(h.player.video,h.video);assert.equal(h.video.currentTime,1);assert.equal(h.plays,0);
});

test('a preload error releases the reservation and falls back without an event retry loop',()=>{
    const h=harness();h.video.dataset.source='a.mp4';h.video.readyState=3;
    h.player.warm('b.mp4',0);const incoming=h.player.preloader;
    h.player.seek('b.mp4',0,{autoplay:true});incoming.error={code:3};incoming.dispatchEvent(new Event('error'));
    assert.equal(h.player.waitingForPreload,null);assert.equal(h.video.src,'b.mp4');
    h.video.metadata();h.video.frame();h.flush();assert.equal(h.plays,1);assert.equal(h.loading.at(-1),false);
});


test('pausing a pending transition revokes autoplay even after its decoder finishes',()=>{
    const h=harness();h.video.dataset.source='a.mp4';h.video.readyState=3;
    h.player.warm('b.mp4',0);const incoming=h.player.preloader;h.player.seek('b.mp4',0,{autoplay:true});h.player.pause();
    incoming.metadata();incoming.readyState=3;incoming.seeking=false;incoming.dispatchEvent(new Event('canplay'));
    assert.equal(h.player.video,h.video);assert.equal(h.player.target.autoplay,false);assert.equal(h.player.waitingForPreload,null);assert.equal(h.plays,0);
    h.player.seek('b.mp4',0,{autoplay:true});assert.equal(h.player.video,incoming);assert.equal(h.plays,1);
});


test('a paused decoder whose native frame callback never fires still completes startup after paint',()=>{
    const h=harness();let cancellations=0;
    h.video.requestVideoFrameCallback=()=>1;h.video.cancelVideoFrameCallback=()=>cancellations++;
    h.player.seek('a.mp4',0,{autoplay:true});h.video.metadata();h.video.frame();
    h.flush();assert.equal(h.plays,0);h.flush();assert.equal(h.plays,1);assert.equal(h.loading.at(-1),false);assert.ok(cancellations>0);
});


test('muted decoder priming rewinds the opening frame before a reserved take is consumed',async()=>{
    const h=harness();h.video.dataset.source='a.mp4';h.video.readyState=3;
    const incoming=h.player.preloader;incoming.requestVideoFrameCallback=()=>1;
    let resolve;incoming.play=()=>{incoming.paused=false;return new Promise(done=>resolve=done)};
    h.player.warm('b.mp4',0);incoming.metadata();incoming.frame();
    assert.equal(h.player.preloadedSource,'');
    h.player.seek('b.mp4',0,{autoplay:true});incoming._time=.12;resolve();await Promise.resolve();
    assert.equal(incoming.currentTime,0);assert.equal(incoming.paused,true);assert.equal(h.player.video,h.video);
    incoming.seeking=false;incoming.readyState=3;incoming.dispatchEvent(new Event('seeked'));
    assert.equal(h.player.video,incoming);assert.equal(h.plays,1);assert.equal(incoming.currentTime,0);
});

test('a reserved decoder without progress exits loading and explicit retry reloads the requested take',()=>{
    const h=harness();h.video.dataset.source='a.mp4';h.video.readyState=3;
    h.player.warm('b.mp4',2);const incoming=h.player.preloader;
    h.player.seek('b.mp4',2,{autoplay:true});h.advance(5000);
    assert.equal(h.player.failure.reason,'timeout');assert.equal(h.player.failure.source,'b.mp4');
    assert.equal(h.loading.at(-1),false);assert.equal(h.player.waitingForPreload,null);assert.equal(h.plays,0);
    incoming.metadata();incoming.frame();h.flush();assert.equal(h.plays,0);
    h.player.retry({autoplay:true});assert.equal(h.video.src,'b.mp4');assert.equal(h.player.failure,null);
    h.video.metadata();h.video.frame();h.flush();assert.equal(h.plays,1);assert.equal(h.timers.size,0);
});

test('cold load timeout aborts callbacks; a late frame cannot resume or clear the error',()=>{
    const h=harness();h.player.seek('a.mp4',3,{autoplay:true});h.advance(5000);
    assert.equal(h.loading.at(-1),false);assert.equal(h.player.pendingFrameCheck,null);
    h.video.metadata();h.video.frame();h.flush();assert.equal(h.plays,0);assert.equal(h.player.failure.reason,'timeout');
    h.player.retry();h.video.metadata();h.video.frame();h.flush();assert.equal(h.plays,0);assert.equal(h.video.currentTime,3);
});

test('pause cancels a reserved timeout and a new source cannot inherit its timer',()=>{
    const h=harness();h.video.dataset.source='a.mp4';h.video.readyState=3;
    h.player.warm('b.mp4');h.player.seek('b.mp4',0,{autoplay:true});h.player.pause();h.advance(10000);
    assert.equal(h.player.failure,null);assert.equal(h.timers.size,0);
    h.player.seek('c.mp4',0);h.video.metadata();h.video.frame();h.flush();h.advance(10000);
    assert.equal(h.player.failure,null);assert.equal(h.player.video.dataset.source,'c.mp4');
});

test('useful buffer progress extends the inactivity window but an absolute deadline still terminates loading',()=>{
    const h=harness({maxLoadMs:7000});h.player.seek('a.mp4',0,{autoplay:true});
    h.advance(4000);h.video.readyState=1;h.advance(250);assert.equal(h.player.failure,null);
    h.advance(2750);assert.equal(h.player.failure.reason,'timeout');
});

test('returning to a recently failed source cancels another cold load and offers retry at the latest target',()=>{
    const h=harness();h.player.seek('a.mp4',0);h.advance(5000);
    h.player.seek('b.mp4',2,{autoplay:true});h.player.seek('a.mp4',4,{autoplay:true});
    assert.equal(h.player.failure.source,'a.mp4');assert.equal(h.player.failure.time,4);assert.equal(h.player.pendingFrameCheck,null);
    h.video.metadata();h.video.frame();h.flush();assert.equal(h.plays,0);
    h.player.retry();h.video.metadata();h.video.frame();h.flush();assert.equal(h.video.currentTime,4);assert.equal(h.player.failure,null);
    h.player.seek('c.mp4',0);h.advance(5000);h.player.seek('',0);h.player.retry();assert.equal(h.player.failure,null);assert.equal(h.errors.at(-1),null);
});

test('a stalled warm decoder falls back to the current decoder and preserves playback intent',()=>{
    const h=harness({fallbackPreloadOnTimeout:true});h.video.dataset.source='a.mp4';h.video.readyState=3;
    h.player.warm('b.mp4',2);const incoming=h.player.preloader;
    h.player.seek('b.mp4',2,{autoplay:true});h.advance(5000);
    assert.equal(h.player.failure,null);assert.equal(h.player.video,h.video);assert.equal(h.video.src,'b.mp4');
    assert.equal(incoming.src,undefined);
    incoming.metadata();incoming.frame();h.flush();assert.equal(h.plays,0);
    h.video.metadata();h.video.frame();h.flush();assert.equal(h.plays,1);assert.equal(h.loading.at(-1),false);
});

test('a stalled deep proxy retries in standby while the current take plays',()=>{
    const h=harness({deepPreloadTimeoutMs:2500});
    h.video.dataset.source='a.mp4';h.video.readyState=3;h.video.paused=false;
    h.player.warm('b.mp4?v=1',45.358);
    const incoming=h.player.preloader;
    assert.equal(incoming.src,'b.mp4?v=1#t=45.358');
    assert.equal(incoming.dataset.source,'b.mp4?v=1');
    h.advance(2500);
    assert.equal(incoming.src,'b.mp4?v=1');
    assert.equal(h.video.paused,false);
    assert.equal(h.loading.includes(true),false);
    const requests=h.player.preloadRequestId;
    h.advance(5000);
    assert.equal(h.player.preloadRequestId,requests);
});

test('deep handoff keeps waiting for useful data, then recovers if only the start of the proxy is loading',()=>{
    const h=harness({deepPreloadTimeoutMs:2500,fallbackPreloadOnTimeout:true});
    h.video.dataset.source='a.mp4';h.video.readyState=3;h.video.paused=false;
    let head=1, near=44;
    h.player.preloader.duration=60;
    h.player.preloader.buffered={length:2,start:i=>i?43:0,end:i=>i?near:head};
    h.player.warm('b.mp4',45.358);
    h.advance(2000);near=45;h.advance(250);
    h.player.seek('b.mp4',45.358,{autoplay:true});
    h.advance(2000);
    assert.equal(h.player.waitingForPreload,'b.mp4:45.358');
    head=4;h.advance(500);
    assert.equal(h.player.waitingForPreload,null);
    assert.equal(h.video.src,'b.mp4');
    h.video.metadata();
    assert.equal(h.video.currentTime,45.358);
    h.video.frame();h.flush();
    assert.equal(h.plays,1);
});

test('cold timeout retries once, keeps pause intent, then reports a real failure',()=>{
    const h=harness({maxTimeoutRetries:1});h.player.seek('a.mp4',3,{autoplay:true});h.player.pause();
    const initial=h.player.loadId;h.advance(5000);assert.equal(h.player.loadId,initial+1);assert.equal(h.player.failure,null);
    assert.equal(h.player.target.autoplay,false);h.advance(5000);
    assert.equal(h.player.failure.reason,'timeout');assert.equal(h.plays,0);assert.equal(h.timers.size,0);
});

test('progress in buffered ranges before the target extends the loading window',()=>{
    const h=harness();let end=1;h.video.buffered={length:1,start:()=>0,end:()=>end};
    h.player.seek('a.mp4',6);h.advance(4000);end=2;h.advance(1250);
    assert.equal(h.player.failure,null);h.advance(4000);assert.equal(h.player.failure.reason,'timeout');
});

test('already-current nonzero frame can finish without a seeked event',()=>{
    const h=harness();h.video._time=3;h.player.seek('a.mp4',3,{autoplay:true});
    h.video.metadata();h.video.readyState=2;h.video.dispatchEvent(new Event('loadeddata'));h.flush();
    assert.equal(h.plays,1);assert.equal(h.loading.at(-1),false);
});

test('canplay completes the current target without loadeddata or seeked',()=>{
    const h=harness();h.player.seek('a.mp4',3);h.video.metadata();
    h.video.readyState=3;h.video.dispatchEvent(new Event('canplay'));h.flush();
    assert.equal(h.loading.at(-1),true);
    h.video.seeking=false;h.video.dispatchEvent(new Event('canplay'));h.flush();
    assert.equal(h.loading.at(-1),false);assert.equal(h.timers.size,0);
});

test('playback started by a tap can finish a pending load without a second play request',()=>{
    const h=harness();h.player.seek('a.mp4',0,{autoplay:true});h.video.play();h.video.metadata();
    h.video.readyState=3;h.video.dispatchEvent(new Event('playing'));
    assert.equal(h.loading.at(-1),false);assert.equal(h.plays,0);assert.equal(h.timers.size,0);
});

test('an in-progress load rechecks readiness when the installed app returns to the foreground',()=>{
    const h=harness();h.player.seek('a.mp4',0);h.video.metadata();
    h.document.hidden=true;h.advance(60000);
    assert.equal(h.player.failure,null);
    h.video.readyState=2;h.document.hidden=false;
    h.player.resumeLoad();h.flush();
    assert.equal(h.loading.at(-1),false);assert.equal(h.timers.size,0);
});

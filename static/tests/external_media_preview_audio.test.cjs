const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');
const window={};
vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../external_media_preview_audio.js'),'utf8'),{window});
const controller=()=>new window.ConnectPreviewAudio({});
const config={attack_ms:100,hold_ms:100,release_ms:200,speech_gap_hold_ms:100,duck_db:20};

test('analyzed ducking uses the shared gain points and ignores caption timing',()=>{
    const audio=controller();
    audio.captions=[{start_ms:100,end_ms:5000}];
    const mix={volume:.15,busVolume:.4,ducking_enabled:true,editorDucking:[[0,1],[1000,1],[1200,.5],[1500,.5],[2000,1]]};
    assert.equal(audio.volumeFactorAt(mix,900),1);
    assert.equal(audio.volumeFactorAt(mix,1100),.75);
    assert.equal(audio.volumeFactorAt(mix,1800),.8);
    assert.equal(audio.baseVolume(mix),.4);
    assert.equal(audio.baseVolume({...mix,busVolume:0}),0);
    assert.equal(audio.volumeFactorAt({...mix,editorDucking:[]},1100),1);
});

test('cached ducking preserves attack, hold, release and the gap between speech beds',()=>{
    const audio=controller(),cues=[{start_ms:1000,end_ms:2000},{start_ms:2100,end_ms:2500},{start_ms:4000,end_ms:4500}];
    const cases=[[900,1],[1000,1],[1050,.55],[1100,.1],[2400,.1],[2600,.1],[2700,.55],[2800,1],[3500,1],[4050,.55]];
    for(const [time,expected]of cases)assert.ok(Math.abs(audio.duckingFactor(config,time,cues)-expected)<1e-8,`${time}`);
});

test('manual timing edits invalidate derived speech ranges without copying editorial state',()=>{
    const audio=controller(),cues=[{start_ms:1000,end_ms:2000}];
    assert.equal(audio.duckingFactor(config,1800,cues),.1);
    cues[0].end_ms=1200;audio.invalidateTiming();assert.equal(audio.duckingFactor(config,1800,cues),1);
});

test('changing the gap setting rebuilds speech beds while gain settings take effect immediately',()=>{
    const audio=controller(),cues=[{start_ms:1000,end_ms:1100},{start_ms:2000,end_ms:2100}];
    assert.equal(audio.duckingFactor({...config,speech_gap_hold_ms:1000},1600,cues),.1);
    assert.equal(audio.duckingFactor(config,1600,cues),1);
    assert.ok(Math.abs(audio.duckingFactor({...config,duck_db:6},1050,cues)-(1+Math.pow(10,-6/20))/2)<1e-8);
});

test('manual automation preserves interpolation, duplicate points and reverse seeking',()=>{
    const audio=controller(),points=[{time_ms:1000,gain_db:-20},{time_ms:0,gain_db:0},{time_ms:2000,gain_db:0}];
    for(const [time,expected]of [[500,.55],[1000,.1],[1500,.55],[3000,1],[0,1],[500,.55]])assert.ok(Math.abs(audio.manualAutomationFactor(points,time)-expected)<1e-8);
    const duplicates=[{time_ms:1000,gain_db:-20},{time_ms:1000,gain_db:0}];
    assert.equal(audio.manualAutomationFactor(duplicates,1000),.1);
    assert.equal(audio.manualAutomationFactor(duplicates,1001),1);
});


test('all music channels follow playback speed without seeking or pausing them',()=>{
 const audio=controller();audio.channels=[{currentTime:3,paused:false},{currentTime:1,paused:false}];
 audio.setPlaybackRate(2);assert.ok(audio.channels.every(channel=>channel.playbackRate===2&&!channel.paused));
 assert.deepEqual(audio.channels.map(channel=>channel.currentTime),[3,1]);
 audio.setPlaybackRate(.5);assert.ok(audio.channels.every(channel=>channel.playbackRate===.5));
});

test('a buffering audio layer is not repeatedly sought while another layer keeps playing',()=>{
    const makeChannel = readyState => ({readyState, paused: false, seeking: false, currentTime: 0, pause() { this.paused = true; }});
    const blocked = makeChannel(2), playing = makeChannel(4);
    const audio = new window.ConnectPreviewAudio(blocked);
    audio.channels = [blocked, playing];
    audio.prepareNear = () => {};
    audio.positionAt = time => ({index:0, active:[{index:0, local:time/1000, gain:1}, {index:1, local:time/1000, gain:1}]});
    audio.sync({volume:1}, 500);
    audio.sync({volume:1}, 700);
    assert.equal(blocked.currentTime, 0);
    assert.equal(playing.currentTime, .7);
    blocked.readyState = 3;
    audio.sync({volume:1}, 900);
    assert.equal(blocked.currentTime, .9);
    audio.positionAt = () => ({index:1, active:[{index:1, local:1, gain:1}]});
    audio.sync({volume:1}, 1000);
    assert.equal(blocked.paused, true);
    assert.equal(playing.paused, false);
});

test('iOS audio graph applies the same music gain without relying on media volume',()=>{
 const channel={volume:1};
 const created=[];
 window.AudioContext=class {
  constructor(){this.destination={}}
  createMediaElementSource(element){return {element,connect(node){this.output=node}}}
  createGain(){const node={gain:{value:1},connect(){}};created.push(node);return node}
  resume(){return Promise.resolve()}
 };
 const audio=new window.ConnectPreviewAudio(channel,{useAudioGraph:true});
 audio.position={index:0,local:0,overlap:0};
 audio.unlock();
 audio.applyVolumes({volume:.2},0,.5);
 assert.equal(created.length,1);
 assert.equal(created[0].gain.value,.1);
 assert.equal(channel.volume,1);
 audio.applyVolumes({volume:.2},0,.25);
 assert.equal(created.length,1);
 assert.equal(created[0].gain.value,.05);
 delete window.AudioContext;
});

test('narration follows the shared clock, uses its source offset and never loops',()=>{
    const audio = new window.ConnectPreviewAudio({duration: 3}, {loop: false});
    audio.channels.push({duration: 3});
    audio.tracks = [
        {start_ms: 1000, end_ms: 3000, source_in_ms: 500, volume: .5, fade_in_ms: 400, fade_out_ms: 400},
        {start_ms: 1800, end_ms: 7000, source_in_ms: 500, volume: .8, muted: true},
    ];
    assert.equal(audio.positionAt(900).active.length, 0);
    assert.equal(audio.positionAt(1200).active[0].local, .7);
    assert.equal(audio.positionAt(1200).active[0].gain, .25);
    assert.equal(audio.positionAt(2000).active.length, 2);
    assert.equal(audio.positionAt(2000).active[1].gain, 0);
    assert.equal(audio.positionAt(2800).active[0].gain, .25);
    assert.equal(audio.positionAt(4800).active.length, 0);
});

test('A/B keeps the source offset and switches independently between the two playback rates', () => {
    window.ConnectAudioEffects = {speed: effects => effects?.speed?.enabled ? effects.speed.rate : 1};
    try {
        const channel = {duration: 8};
        const audio = new window.ConnectPreviewAudio(channel, {loop: false});
        audio.tracks = [{
            clip_id: 'narration-a', start_ms: 500, end_ms: 3500, audio_edit_end_ms: 4500,
            source_in_ms: 400, audio_effects: {speed:{enabled:true, rate:.8}},
        }];
        assert.equal(audio.positionAt(1500).active[0].local, 1.2);
        audio.setPlaybackRate(1.25);
        assert.equal(channel.playbackRate, 1);
        audio.auditionOriginal = 'narration-a';
        assert.equal(audio.positionAt(1500).active[0].local, 1.4);
        assert.equal(audio.positionAt(3600).active.length, 1);
        audio.setPlaybackRate(1.25);
        assert.equal(channel.playbackRate, 1.25);
        audio.auditionOriginal = null;
        assert.equal(audio.positionAt(3600).active.length, 0);
    } finally {
        delete window.ConnectAudioEffects;
    }
});

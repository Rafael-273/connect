const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const EditorPersistence = require('../external_media_editor_state.js');
const tick = () => new Promise(resolve => setImmediate(resolve));
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => {resolve=yes; reject=no}); return {promise,resolve,reject}; };

test('clicking source audio opens and keeps the audio inspector selected',()=>{
    const editor=fs.readFileSync(path.join(__dirname,'../../templates/member/external_media/preview.html'),'utf8');
    assert.match(editor,/if\(openInspector&&selectKind\)selectInspector\(selectKind/);
    assert.match(editor,/selectSourceSegment\(Boolean\(selectKind\)\)/);
    assert.match(editor,/if\(selectKind\)selectInspector\(selectKind/);
    assert.match(editor,/if\(!\['video','audio'\]\.includes\(kind\)\)selectedSegment=null/);
    assert.match(editor,/inspectorSelection\?\.kind==='audio'/);
});

test('operation IDs work on HTTP LAN hosts without crypto.randomUUID',()=>{
    const context=vm.createContext({crypto:{getRandomValues:values=>{values.fill(7);return values}}});
    vm.runInContext(fs.readFileSync(path.join(__dirname,'../external_media_editor_state.js'),'utf8'),context);
    const id=vm.runInContext('ConnectEditorPersistence.operationId()',context);
    assert.match(id,/^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/);
});

test('pointer updates use the latest sample per frame and flush the final position on release',()=>{
    const frames=new Map(),seen=[];let id=0;
    const move=EditorPersistence.frameLatest(value=>seen.push(value),callback=>{frames.set(++id,callback);return id},handle=>frames.delete(handle));
    move(10);move(20);move(30);assert.equal(frames.size,1);assert.deepEqual(seen,[]);
    frames.values().next().value();assert.deepEqual(seen,[30]);assert.equal(frames.size,0);
    move(40);move(50);move.flush();assert.deepEqual(seen,[30,50]);assert.equal(frames.size,0);
});

test('two rapid caption edits persist serially, using the acknowledged version', async () => {
    const calls=[], gates=[deferred(),deferred()];
    const editor=new EditorPersistence({version:3,send:(op,base)=>{calls.push({op,base});return gates[calls.length-1].promise}});
    const a=editor.enqueue('/captions/1',{end_ms:1400});
    const b=editor.enqueue('/captions/2',{end_ms:2800});
    assert.equal(calls.length,1);
    gates[0].resolve({editorial_version:4});await a;await tick();
    assert.equal(calls.length,2);assert.equal(calls[1].base,4);
    gates[1].resolve({editorial_version:5});await b;await editor.flush();
    assert.equal(editor.busy,false);
});

test('repeated changes on one element are debounced outside DOM cards', async () => {
    const calls=[];const editor=new EditorPersistence({send:async op=>{calls.push(op.body);return {editorial_version:calls.length}}});
    editor.schedule('caption:1',()=>editor.enqueue('/captions/1',{end_ms:1500}),2000);
    editor.schedule('caption:1',()=>editor.enqueue('/captions/1',{end_ms:1300}),2000);
    await editor.flush();assert.deepEqual(calls,[{end_ms:1300}]);
});

test('an edit made while the first save is pending is preserved', async () => {
    const first=deferred(),calls=[];
    const editor=new EditorPersistence({send:op=>{calls.push(op.body);return calls.length===1?first.promise:Promise.resolve({editorial_version:2})}});
    const a=editor.enqueue('/captions/1',{end_ms:1500});
    editor.schedule('caption:1',()=>editor.enqueue('/captions/1',{end_ms:1100}),2000);
    const flushed=editor.flush();first.resolve({editorial_version:1});await a;await flushed;
    assert.deepEqual(calls,[{end_ms:1500},{end_ms:1100}]);
});

test('repeated queued gestures merge only unsent adjacent patches', async()=>{
    const first=deferred(),calls=[];
    const editor=new EditorPersistence({send:op=>{calls.push(JSON.parse(JSON.stringify(op.body)));return calls.length===1?first.promise:Promise.resolve({editorial_version:calls.length})}});
    const a=editor.enqueue('/brolls/1',{transform:{x:.4}},'broll:1');
    const b=editor.enqueue('/brolls/1',{transform:{x:.6}},'broll:1');
    const c=editor.enqueue('/brolls/1',{transform:{y:.7}},'broll:1');
    const d=editor.enqueue('/brolls/1',{transform:{x:.8}},'broll:1');
    first.resolve({editorial_version:1});await Promise.all([a,b,c,d]);await editor.flush();
    assert.deepEqual(calls,[{transform:{x:.4}},{transform:{x:.8,y:.7}}]);
});

test('queued patches are not coalesced across a history command', async()=>{
    const gate=deferred(),calls=[];
    const editor=new EditorPersistence({send:op=>{calls.push(op.url);return calls.length===1?gate.promise:Promise.resolve({editorial_version:calls.length})}});
    const ops=[editor.enqueue('/caption/1',{},'caption:1'),editor.enqueue('/caption/1',{},'caption:1'),editor.enqueue('/undo',{}),editor.enqueue('/caption/1',{},'caption:1')];
    gate.resolve({editorial_version:1});await Promise.all(ops);
    assert.deepEqual(calls,['/caption/1','/caption/1','/undo','/caption/1']);
});

test('network failure retains the operation, payload, id and base on retry', async () => {
    const calls=[];let fail=true;
    const editor=new EditorPersistence({version:7,send:async(op,base)=>{calls.push({id:op.id,body:op.body,base});if(fail)throw new Error('offline');return {editorial_version:8}}});
    const pending=editor.enqueue('/overlays/1',{position:{x:.8}});await tick();
    assert.equal(editor.queue.length,1);assert.ok(editor.error);assert.equal(editor.busy,true);
    fail=false;editor.retry();await pending;await editor.flush();
    assert.deepEqual(calls[0],calls[1]);assert.equal(editor.queue.length,0);
});

test('a lost response after commit is retried once without duplicating persistence', async () => {
    const receipts=new Map();let writes=0,lose=true;
    const editor=new EditorPersistence({send:async op=>{
        if(!receipts.has(op.id)){writes++;receipts.set(op.id,{editorial_version:writes})}
        if(lose){lose=false;throw new Error('response lost')}
        return receipts.get(op.id);
    }});
    const pending=editor.enqueue('/overlays',{content:{text:'Novo'}});await tick();editor.retry();await pending;
    assert.equal(writes,1);
});

test('a conflict pauses later writes and cannot be retried blindly', async () => {
    let calls=0;const editor=new EditorPersistence({send:async()=>{calls++;throw Object.assign(new Error('conflict'),{status:409})}});
    editor.enqueue('/overlays/1',{start_ms:100});editor.enqueue('/overlays/2',{start_ms:200});await tick();
    editor.retry();await tick();assert.equal(calls,1);assert.equal(editor.queue.length,2);
});

test('an active gesture prevents idle reconciliation even after HTTP completes', async () => {
    let reconciliations=0;const editor=new EditorPersistence({send:async()=>({editorial_version:1}),onIdle:()=>reconciliations++});
    editor.beginGesture();await editor.enqueue('/overlays/1',{});await tick();assert.equal(reconciliations,0);
    editor.endGesture();await tick();assert.equal(reconciliations,1);
});

test('approval barrier flushes property debounces and waits for persistence', async () => {
    const calls=[],gate=deferred();const editor=new EditorPersistence({send:async op=>{calls.push(op.url);if(op.url==='/save')await gate.promise;return {editorial_version:1}}});
    editor.schedule('transform',()=>editor.enqueue('/save',{x:.8}),2000);
    const approve=(async()=>{await editor.flush();await editor.enqueue('/approve',{})})();
    await tick();assert.deepEqual(calls,['/save']);gate.resolve();await approve;assert.deepEqual(calls,['/save','/approve']);
});

const template=fs.readFileSync(path.join(__dirname,'../../templates/member/external_media/preview.html'),'utf8');
function timelineHarness(){
    const apply=template.slice(template.indexOf('    function applyTimeline(data,'),template.indexOf('    function resolveCaptionAliases()'));
    const context=vm.createContext({});
    vm.runInContext(`let timeline={sequence:{duration_ms:10000},captions:[],music:null},appliedEditorialVersion=5,deferredTimeline=null,activePreviewRevision=5,selectedSegment=null,inspectorSelection=null,bladePoints=[],activeClip=null,globalMs=0,multicamEditor=null;const editorPersistence={busy:false};const narrationDialog={refreshInsertState(){}};const video={paused:true};const isPreviewPlaying=()=>!video.paused,syncAVSelection=()=>{};const sourcePlayer={target:null,waitingForPreload:null};let loading=false,seekCalls=[];const resolveCaptionAliases=()=>{},normalizeMusicLayers=()=>{},videoSegments=()=>[],clipAt=()=>null,configureMusic=()=>{},renderReviewProxyStatus=()=>{},renderList=()=>{},seek=(...args)=>seekCalls.push(args),renderPosition=()=>{},scheduleRevisionProxyPoll=()=>{},updateEditControls=()=>{},updateHistoryControls=()=>{},requestTimelineRender=()=>{},invalidatePreviewIndexes=()=>{};const document={getElementById:()=>({textContent:''})};${apply}`,context);
    context.EditorHistory = EditorPersistence.History;
    vm.runInContext('const confirmedHistory=new EditorHistory(5,5,timeline),localUndo=[],localRedo=[];',context);
    return context;
}

test('confirmed undo and redo display saved captions before either reply arrives', async () => {
    const history = new EditorPersistence.History(10,1,{sequence:{duration_ms:1000},captions:[]});
    const saved = {sequence:{duration_ms:1000},captions:[{id:42}]};
    history.confirm({base:10},{editorial_version:11,revision:2,timeline:saved});
    saved.captions[0].id = 'pending-caption';
    const start = template.indexOf("    document.querySelectorAll('[data-history]').forEach(btn=>btn.onclick=");
    const handler = template.slice(start,template.indexOf('    // The ruler',start));
    const undo = {dataset:{history:'undo'}}, redo = {dataset:{history:'redo'}};
    const replies = [deferred(),deferred()], operations = [];
    const persistence = new EditorPersistence({version:11,send:(operation,version)=>{
        operations.push([operation.projection.history,version]);
        return replies[operations.length-1].promise;
    },onConfirm:(operation,data)=>history.confirm(operation,data)});
    const context = vm.createContext({
        history,undo,redo,structuredClone,editorPersistence:persistence,
        api:(url,body,operation)=>persistence.enqueue(url,body,null,operation),
    });
    vm.runInContext(`
        let timeline={sequence:{duration_ms:1000},captions:[{id:42}]},globalMs=0;
        const localUndo=history.entries('undo'),localRedo=history.entries('redo');
        const document={querySelectorAll:()=>[undo,redo]};
        const editorBarrierActive=false,historyFallbackPending=false;
        const normalizeMusicLayers=()=>{},syncAVSelection=()=>{};
        const clearInspectorSelection=()=>{},refreshLocalTimeline=()=>{},configureMusic=()=>{};
        const seek=()=>{},isPreviewPlaying=()=>false,applyTimeline=()=>{};
        const updateHistoryControls=state=>{undo.disabled=!state.can_undo;redo.disabled=!state.can_redo};
        ${handler}
    `,context);
    const undoRequest = undo.onclick();
    assert.equal(vm.runInContext('timeline.captions.length',context),0);
    const redoRequest = redo.onclick();
    assert.equal(vm.runInContext('timeline.captions[0].id',context),42);
    assert.deepEqual(operations,[['undo',11]]);
    replies[0].resolve({revision:1,editorial_version:12,timeline:{captions:[]}});
    await undoRequest;
    await tick();
    assert.deepEqual(operations,[['undo',11],['redo',12]]);
    replies[1].resolve({revision:2,editorial_version:13,timeline:{captions:[{id:42}]}});
    await Promise.all([undoRequest,redoRequest]);
    assert.equal(history.current.timeline.captions[0].id,42);
});

test('confirmed history retains 30 steps and learns missing states from history replies', () => {
    const history = new EditorPersistence.History(1,1,{captions:[]});
    for(let revision=2;revision<=32;revision++){
        history.confirm({base:revision-1},{
            editorial_version:revision,revision,
            timeline:revision===31 ? undefined : {captions:[{id:revision}]},
        });
    }
    assert.equal(history.entries('undo').length,30);
    assert.equal(history.entries('undo')[0].before.captions[0].id,2);
    assert.equal(history.entries('undo').at(-1).before,undefined);
    history.confirm({base:32,projection:{history:'undo'}},{
        editorial_version:33,revision:31,timeline:{captions:[{id:31}]},
    });
    assert.equal(history.entries('undo').at(-1).before.captions[0].id,30);
    assert.equal(history.entries('redo').at(-1).after.captions[0].id,32);
    history.confirm({base:33},{editorial_version:34,revision:33,timeline:{captions:[]}});
    assert.equal(history.entries('redo').length,0);
});

test('actual applyTimeline accepts undo to an older revision with a newer state version',()=>{
    const context=timelineHarness();
    vm.runInContext(`result=applyTimeline({revision:4,editorial_version:6,timeline:{sequence:{duration_ms:10000},captions:[]}},false,false);observed=activePreviewRevision`,context);
    assert.equal(context.result,true);assert.equal(context.observed,4);
});

test('actual applyTimeline ignores out-of-order responses using state version',()=>{
    const context=timelineHarness();
    vm.runInContext(`result=applyTimeline({revision:6,editorial_version:4,timeline:{}},false,false)`,context);
    assert.equal(context.result,false);
});

test('actual applyTimeline preserves pending local edits and keeps only the newest deferred snapshot',()=>{
    const context=timelineHarness();
    vm.runInContext(`editorPersistence.busy=true;timeline.captions=[{id:1,end_ms:1500}];applyTimeline({revision:6,editorial_version:6,timeline:{captions:[{id:1,end_ms:2000}]}},false,false);applyTimeline({revision:5,editorial_version:5,timeline:{}},false,false);observed=timeline.captions[0].end_ms;pendingVersion=deferredTimeline.editorial_version`,context);
    assert.equal(context.observed,1500);assert.equal(context.pendingVersion,6);
});

test('B-roll timing in seconds preserves milliseconds',()=>{
    const expression=template.match(/const secondsFromMs = ms => (.*);/)[1];
    const convert=vm.runInNewContext(`ms=>${expression}`);
    for(const ms of [33,1000,2000,1234567])assert.equal(Math.round(convert(ms)*1000),ms);
});


test('an editorial response preserves active playback and paused user intent',()=>{
    const context=timelineHarness();
    vm.runInContext(`video.paused=false;applyTimeline({editorial_version:6,timeline:{sequence:{duration_ms:10000},captions:[]}});observed=seekCalls.at(-1)[1]`,context);
    assert.equal(context.observed,true);
    vm.runInContext(`video.paused=true;applyTimeline({editorial_version:7,timeline:{sequence:{duration_ms:10000},captions:[]}});observed=seekCalls.at(-1)[1]`,context);
    assert.equal(context.observed,false);
});

test('an editorial response retains play intent while a transition is waiting for media',()=>{
    const context=timelineHarness();
    vm.runInContext(`sourcePlayer.target={autoplay:true};sourcePlayer.waitingForPreload='b:0';loading=true;applyTimeline({editorial_version:6,timeline:{sequence:{duration_ms:10000},captions:[]}});observed=seekCalls.at(-1)[1]`,context);
    assert.equal(context.observed,true);
});

test('validation preserves the draft, pauses dependencies and fails the export barrier', async () => {
    const versions = [];
    const editor = new EditorPersistence({version:5,send:async (operation,version)=>{
        versions.push(version);
        throw Object.assign(new Error('Invalid edit'),{status:400});
    }});
    editor.enqueue('/invalid',{});
    editor.enqueue('/dependent',{});
    await assert.rejects(editor.flush(),/Invalid edit/);
    editor.retry();
    await tick();
    assert.deepEqual(versions,[5]);
    assert.equal(editor.queue.length,2);
});

test('narration insertion without video reaches the server and rejection leaves the save queue usable', async () => {
    const start = template.indexOf('    function narrationInsertError(');
    const end = template.indexOf('    const narrationDialog =', start);
    const sent = [];
    const editor = new EditorPersistence({send: async operation => {
        sent.push(operation.url);
        if (operation.url === '/narration') {
            throw Object.assign(new Error('A narração selecionada não está disponível.'), {status:400});
        }
        return {editorial_version:1};
    }});
    const context = vm.createContext({
        editorPersistence:editor,
        ConnectEditorPersistence:EditorPersistence,
        ConnectEditorTimeline:{changeNarration:()=>null},
        api:(url,body,operation)=>editor.enqueue(url,body,null,operation),
    });
    vm.runInContext(`
        const narrationTimelineUrl = '/narration';
        let timeline = {sequence:{duration_ms:0}, clips:[]}, globalMs = 0;
        ${template.slice(start,end)}
    `,context);
    const insert = () => vm.runInContext("editNarration({action:'add', narration_id:'sample', start_ms:0})",context);
    await assert.rejects(insert(), /narração selecionada não está disponível/);
    vm.runInContext("timeline = {sequence:{duration_ms:1000}, clips:[{}]}; globalMs=1000",context);
    await assert.rejects(
        vm.runInContext("editNarration({action:'add', narration_id:'sample', start_ms:1000})",context),
        /antes do fim do vídeo/,
    );
    await editor.enqueue('/next-edit',{});
    assert.deepEqual(sent, ['/narration','/next-edit']);
    assert.equal(editor.error, null);
});

test('automatic retry uses the same operation and base, then confirms its successor', async () => {
    const calls=[];
    const editor=new EditorPersistence({version:2,retryDelays:[5],send:async (operation,base)=>{
        calls.push([operation.id,base]);
        if(calls.length===1)throw Object.assign(new Error('Gateway Timeout'),{status:504});
        return {editorial_version:base+1};
    }});
    await Promise.all([editor.enqueue('/split',{}),editor.enqueue('/delete',{})]);
    assert.deepEqual(calls[0],calls[1]);
    assert.equal(calls[2][1],3);
    assert.notEqual(calls[1][0],calls[2][0]);
});

test('journal restores UUID and base even if the page already sees a newer revision',async()=>{
    const snapshots=[],seen=[];
    class Journal {
        static body(operation){return operation.body}
        async open(){
            return {version:4,operations:[{id:'lost-ack',url:'/split',body:{point:10},base:4,enqueuedAt:0}]};
        }
        async save(version,operations){snapshots.push({version,ids:operations.map(item=>item.id)})}
    }
    const editor=new EditorPersistence({version:5,journal:new Journal(),send:async(operation,base)=>{
        seen.push([operation.id,base]);return {editorial_version:base+1};
    }});
    await editor.ready;await editor.flush();
    assert.deepEqual(seen,[['lost-ack',4]]);
    assert.deepEqual(snapshots.at(-1),{version:5,ids:[]});
});

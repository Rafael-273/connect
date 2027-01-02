const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const {IntervalIndex,reconcileChildren,waveformWindow,elementDragFeedback}=require('../external_media_editor_view.js');

test('interval lookup preserves canonical precedence, overlaps and exclusive ends',()=>{
    const items=[{id:'top',start_ms:20,end_ms:40},{id:'long',start_ms:0,end_ms:100},{id:'other',start_ms:20,end_ms:30}];
    const index=new IntervalIndex(items);
    for(const time of [-1,0,19,20,29,30,39,40,99,100])assert.deepEqual(index.at(time),items.filter(item=>item.start_ms<=time&&time<item.end_ms));
});

test('derived interval index is rebuilt after a timing edit and keeps canonical object references',()=>{
    const item={start_ms:10,end_ms:20,text:'Antes'},index=new IntervalIndex([item]);
    item.text='Depois';assert.equal(index.at(15)[0].text,'Depois');
    item.start_ms=30;item.end_ms=40;
    const updated=new IntervalIndex([item]);assert.deepEqual(updated.at(15),[]);assert.equal(updated.at(35)[0],item);
});

test('index agrees with a full scan of a large timeline including long overlays',()=>{
    const items=Array.from({length:10000},(_,id)=>({id,start_ms:id*80,end_ms:id*80+(id%17===0?20000:60)}));
    const index=new IntervalIndex(items);
    for(let time=0;time<800000;time+=3741)assert.deepEqual(index.at(time),items.filter(item=>item.start_ms<=time&&time<item.end_ms));
});

test('long-lived overlapping items preserve order and half-open ends beyond the short scan',()=>{
    const long={id:'long',start_ms:0,end_ms:1000000};
    const items=[long,...Array.from({length:1000},(_,id)=>({id,start_ms:id*10,end_ms:id*10+5}))];
    const index=new IntervalIndex(items);
    for(const time of [0,5000,5005,9990,9995,1000000])
        assert.deepEqual(index.at(time),items.filter(item=>item.start_ms<=time&&time<item.end_ms));
});

class Parent {
    constructor(nodes){this.nodes=nodes;this.writes=0;this.sync()}
    sync(){this.firstChild=this.nodes[0]||null;this.nodes.forEach((node,index)=>node.nextSibling=this.nodes[index+1]||null)}
    insertBefore(node,cursor){this.writes++;const previous=this.nodes.indexOf(node);if(previous>=0)this.nodes.splice(previous,1);this.nodes.splice(cursor?this.nodes.indexOf(cursor):this.nodes.length,0,node);this.sync()}
    removeChild(node){this.writes++;this.nodes.splice(this.nodes.indexOf(node),1);this.sync()}
}
test('reconciliation preserves nodes and makes no structural writes for an unchanged selection',()=>{
    const a={},b={},c={},parent=new Parent([a,b,c]);
    reconcileChildren(parent,[a,b,c]);assert.equal(parent.writes,0);
    reconcileChildren(parent,[c,a,b]);assert.deepEqual(parent.nodes,[c,a,b]);assert.equal(parent.writes,1);
    reconcileChildren(parent,[b]);assert.equal(parent.nodes.length,1);assert.equal(parent.nodes[0],b);
});

test('waveforms allocate only the visible window even at extreme zoom',()=>{
    const clip={left:-15000,right:17000,width:32000,top:10,bottom:40,height:30};
    const viewport={left:0,right:1200,top:0,bottom:600};
    const view=waveformWindow(clip,viewport);
    assert.equal(view.width,1328);assert.equal(view.offset,14936);
    assert.ok(view.from>0&&view.to<1);
    assert.equal(waveformWindow({...clip,top:700,bottom:730},viewport),null);
    assert.equal(waveformWindow({...clip,left:1300,right:33300},viewport),null);
});

test('cached drag geometry includes horizontal scrolling without reading layout on every move',()=>{
    const source=fs.readFileSync(path.join(__dirname,'../../templates/member/external_media/preview.html'),'utf8');
    const point=source.match(/    function timelinePoint\([^\n]+/)[0];
    const context=vm.createContext({editorScroller:{scrollLeft:200}});
    vm.runInContext(`${point};result=timelinePoint({clientX:300},null,10000,{left:100,width:1000,scrollLeft:100})`,context);
    assert.equal(context.result,3000);
});

test('element feedback compacts the visible destinations, moves its ghost and restores the timeline', () => {
    function node() {
        const classes=new Set();
        return {
            classes, style:{setProperty(name,value){this[name]=value},removeProperty(name){delete this[name]}},
            classList:{add(...names){names.forEach(name=>classes.add(name))},remove(...names){names.forEach(name=>classes.delete(name))}},
        };
    }
    const ghost={...node(),removeAttribute(){},setAttribute(){},remove(){this.removed=true}};
    const source={...node(),cloneNode(){return ghost},ownerDocument:{body:{append(node){assert.equal(node,ghost)}}}};
    const first=node(),second=node();
    const rows=[
        {matches:()=>true,getBoundingClientRect:()=>({top:90})},
        {matches:()=>false},
        {matches:()=>true,getBoundingClientRect:()=>({bottom:155})},
        {matches:()=>false},
    ];
    const scroller={
        ...node(),clientHeight:94,scrollTop:50,scrollLeft:150,
        querySelectorAll:()=>rows,querySelector:()=>({offsetHeight:22}),getBoundingClientRect:()=>({top:100}),
    };
    const feedback=elementDragFeedback(source,{width:400,height:32},scroller);
    assert.ok(source.classes.has('is-element-drag-source'));
    assert.ok(scroller.classes.has('is-element-drag-compact'));
    assert.equal(scroller.style['--element-drag-row-height'],'23px');
    assert.equal(scroller.scrollTop,18);
    assert.equal(scroller.scrollLeft,150);
    assert.equal(ghost.style.width,'240px');
    feedback.paint({clientX:140,clientY:120},first,.25);
    assert.ok(first.classes.has('is-element-drop-target'));
    assert.equal(first.style['--element-drop-position'],'25%');
    feedback.paint({clientX:160,clientY:200},second,.5);
    assert.equal(ghost.style.top,'200px');
    assert.equal(ghost.style.left,'160px');
    assert.ok(!first.classes.has('is-element-drop-target'));
    assert.ok(second.classes.has('is-element-drop-target'));
    feedback.finish();
    assert.ok(!second.classes.has('is-element-drop-target'));
    assert.ok(!source.classes.has('is-element-drag-source'));
    assert.ok(!scroller.classes.has('is-element-drag-compact'));
    assert.equal(scroller.style['--element-drag-row-height'],undefined);
    assert.equal(scroller.scrollTop,50);
    assert.equal(ghost.removed,true);
});

test('center-drag previews the B-roll destination layer, then saves it on release', () => {
    const source=fs.readFileSync(path.join(__dirname,'../../templates/member/external_media/preview.html'),'utf8');
    const start=source.indexOf('    function makeTimelineItemDraggable');
    const handler=source.slice(start,source.indexOf('    const musicWaveformCache',start));
    const sourceLane={dataset:{brollLayer:'0'}}, destination={dataset:{brollLayer:'2'}};
    const item={id:'qr',start:1000,end:3000,layer:0};
    const handlers=new Map(), paints=[], moves=[], editorScroller={};
    let finished=0, gestures=0;
    const clip={
        _timeline:{item,duration:10000,kind:'broll'},parentElement:sourceLane,title:'',dataset:{},style:{},
        classList:{add(){},remove(){}},getBoundingClientRect:()=>({left:100,right:300,width:200}),
        addEventListener:(name,handler)=>handlers.set(name,handler),removeEventListener:name=>handlers.delete(name),
    };
    const context=vm.createContext({
        clip,sourceLane,item,editorScroller,editTool:'select',selectedBrollIds:new Set(),selectedCaptionIds:new Set(),
        timeline:{brolls:[{id:'qr',start_ms:1000,end_ms:3000,layer:0}]},video:{paused:true},
        document:{querySelector:()=>null,elementFromPoint:(_x,y)=>({
            closest:selector=>selector==='[data-broll-layer]'?(y>150?destination:sourceLane):null,
        })},
        timelineTouchEdge:()=>10,timelineLaneGeometry:()=>({}),timelinePoint:event=>event.clientX*10,
        minimumCutMs:()=>33,snapToFrame:value=>value,
        beginMagneticGesture:()=>({align:(start,end)=>({start,end}),finish(){}}),
        frameLatest:fn=>Object.assign(fn,{flush(){}}), clearTimeout(){},
        editorPersistence:{beginGesture(){gestures++},endGesture(){gestures--}},
        ConnectEditorView:{elementDragFeedback:(_clip,_rect,scroller)=>{
            assert.equal(scroller,editorScroller);
            return {paint:(_event,lane)=>paints.push(lane),finish(){finished++}};
        }},
        queueTimelineMove:(...args)=>moves.push(args),renderEditorTimeline(){},requestTimelineRender(){},editableLocalPreview(){},requestPreviewRender(){},
    });
    vm.runInContext(`${handler};makeTimelineItemDraggable(clip,sourceLane,item,'broll',10000);`,context);
    const pointer=(type,x,y)=>({type,clientX:x,clientY:y,pointerId:1,button:0,preventDefault(){},stopPropagation(){}});
    handlers.get('pointerdown')(pointer('pointerdown',170,100));
    handlers.get('pointermove')(pointer('pointermove',170,200));
    assert.equal(paints.at(-1),destination);
    assert.equal(moves.length,0);
    handlers.get('pointerup')(pointer('pointerup',170,200));
    assert.deepEqual(moves,[['broll','qr',1000,3000,2]]);
    assert.equal(finished,1);
    assert.equal(gestures,0);
    assert.ok(!handlers.has('lostpointercapture'));

    handlers.get('pointerdown')(pointer('pointerdown',170,200));
    handlers.get('pointermove')(pointer('pointermove',170,100));
    handlers.get('lostpointercapture')(pointer('lostpointercapture',170,100));
    assert.equal(moves.length,1);
    assert.equal(finished,2);
    assert.equal(gestures,0);
});

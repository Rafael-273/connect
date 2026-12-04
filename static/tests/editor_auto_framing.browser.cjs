// Local browser/FFmpeg visual comparison, no server or paid workflow.
const {chromium}=require(process.env.FILADELFIA_PLAYWRIGHT_MODULE||'playwright-core');
const {execFileSync}=require('node:child_process');
const {mkdtempSync,readFileSync,rmSync}=require('node:fs');
const os=require('node:os'),path=require('node:path'),assert=require('node:assert/strict');
const root=path.resolve(__dirname,'../..'),ffmpeg=process.env.FFMPEG_BINARY||'ffmpeg',dir=mkdtempSync(path.join(os.tmpdir(),'framing-'));
const command=args=>execFileSync(ffmpeg,['-v','error','-y',...args]);
(async()=>{
 try{
  const source=path.join(dir,'source.png'),reference=path.join(dir,'reference.png'),shot=path.join(dir,'browser.png');
  command(['-f','lavfi','-i','testsrc2=size=320x180:rate=1:duration=1','-frames:v','1',source]);
  command(['-i',source,'-vf','crop=100:180:140:0,scale=200:360:flags=bilinear','-frames:v','1',reference]);
  const browser=await chromium.launch({headless:true,executablePath:process.env.FILADELFIA_CHROME_PATH||undefined});
  try{
   const page=await browser.newPage({viewport:{width:220,height:380},deviceScaleFactor:1});
   await page.setContent('<style>body{margin:0}.stage{width:200px;height:360px;overflow:hidden}.stage img{width:100%;height:100%;object-fit:cover}</style><div class="stage"><img></div>');
   await page.addScriptTag({path:path.join(root,'static/external_media_preview_framing.js')});
   const input='data:image/png;base64,'+readFileSync(source).toString('base64');
   await page.evaluate(async url=>{const node=document.querySelector('img');node.src=url;await node.decode();const timeline={sequence:{width:100,height:180},decisions:[{type:'reframe',source_id:'take',metadata:{},plan_reference:{analysis_width:320,analysis_height:180,plan:{crop_width:100,crop_height:180,keyframes:[{time_seconds:0,x:0,y:0},{time_seconds:10,x:280,y:0}]}}}]};const clip={asset_id:'take',timeline_in_ms:2000,source_in_ms:2000,master_in_ms:9000};const t=ConnectPreviewFraming.sourceTransform(timeline,clip,5000);node.style.objectPosition=`${t.positionX}% ${t.positionY}%`;node.style.transform=`translate(${t.xPercent}%, ${t.yPercent}%) scale(${t.scale})`;},input);
   await page.locator('.stage').screenshot({path:shot,animations:'disabled'});
   const decode=file=>execFileSync(ffmpeg,['-v','error','-i',file,'-f','rawvideo','-pix_fmt','rgb24','-']);
   const actual=decode(shot),expected=decode(reference);assert.equal(actual.length,expected.length);
   let sum=0;for(let i=0;i<actual.length;i++)sum+=Math.abs(actual[i]-expected[i]);
   const mean=sum/actual.length;console.log('Browser versus FFmpeg mean RGB difference:',mean.toFixed(3));assert.ok(mean<8,`mean RGB difference ${mean}`);
   command(['-i',source,'-vf','crop=50:90:170:30,scale=200:360:flags=bilinear','-frames:v','1',reference]);
   await page.evaluate(()=>{const node=document.querySelector('img'),timeline={sequence:{width:100,height:180},decisions:[{type:'reframe',source_id:'take',metadata:{},plan_reference:{analysis_width:320,analysis_height:180,plan:{crop_width:50,crop_height:90,keyframes:[{time_seconds:0,x:170,y:30}]}}}]};const clip={asset_id:'take',timeline_in_ms:0,source_in_ms:0,master_in_ms:0};const t=ConnectPreviewFraming.sourceTransform(timeline,clip,0);node.style.objectPosition=`${t.positionX}% ${t.positionY}%`;node.style.transform=`translate(${t.xPercent}%, ${t.yPercent}%) scale(${t.scale})`;});
   await page.locator('.stage').screenshot({path:shot,animations:'disabled'});
   const zoomed=decode(shot),zoomReference=decode(reference);let zoomSum=0;for(let i=0;i<zoomed.length;i++)zoomSum+=Math.abs(zoomed[i]-zoomReference[i]);
   const zoomMean=zoomSum/zoomed.length;console.log('Zoomed crop mean RGB difference:',zoomMean.toFixed(3));assert.ok(zoomMean<8,`zoom RGB difference ${zoomMean}`);
  }finally{await browser.close()}
 }finally{rmSync(dir,{recursive:true,force:true})}
})().catch(error=>{console.error(error);process.exitCode=1});

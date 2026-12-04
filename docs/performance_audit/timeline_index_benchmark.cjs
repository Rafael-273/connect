// Synthetic index benchmark. Compare a git baseline to the working tree in Chrome.
const {chromium}=require(process.env.FILADELFIA_PLAYWRIGHT_MODULE||'playwright-core');
const {execFileSync}=require('node:child_process');
const fs=require('node:fs');
const path=require('node:path');
const root=path.resolve(__dirname,'../..');
const file='static/external_media_editor_view.js';
const baseline=execFileSync('git',['show',`${process.argv[2]||'HEAD'}:${file}`],{cwd:root,encoding:'utf8'});
const current=fs.readFileSync(path.join(root,file),'utf8');
(async()=>{
 const browser=await chromium.launch({headless:true,executablePath:process.env.FILADELFIA_CHROME_PATH||undefined});
 try {
  for(const [version,script] of [['before',baseline],['after',current]]){
   const page=await browser.newPage();await page.addScriptTag({content:script});
   const result=await page.evaluate(()=>{
    const cases=[['short',Array.from({length:20000},(_,i)=>({start_ms:i*10,end_ms:i*10+5}))],['long-overlay',[{start_ms:0,end_ms:10000000},...Array.from({length:20000},(_,i)=>({start_ms:i*10,end_ms:i*10+5}))]]];
    return cases.map(([scenario,items])=>{
     const built=performance.now(),index=new ConnectEditorView.IntervalIndex(items),buildMs=performance.now()-built;
     for(let i=0;i<1000;i++)index.at(199990);
     const start=performance.now();for(let i=0;i<5000;i++)index.at(199990);
     return {scenario,items:items.length,queries:5000,buildMs,queryMs:performance.now()-start,active:index.at(199990).length};
    });
   });
   console.log(JSON.stringify({version,results:result}));await page.close();
  }
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});

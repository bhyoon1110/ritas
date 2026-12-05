// Loopback workspace integration using real Plotly controls and the offline help API.
// Mac Chromium under browser policies; not a Windows/Supermium physical certification.
const assert=require('node:assert/strict'),fs=require('node:fs'),os=require('node:os'),path=require('node:path');
const {spawn}=require('node:child_process'),{chromium}=require('playwright');
const output=fs.mkdtempSync(path.join(os.tmpdir(),'rist-help-screen-browser-'));
const server=spawn(process.env.RIST_TEST_PYTHON||'python3',['-u',path.join(__dirname,'help_chat_fixture.py'),output],{env:{...process.env,RIST_LLM_BASE_URL:''}});
let logs='';server.stderr.on('data',v=>logs+=v);
const startup=new Promise((resolve,reject)=>{let data='';server.stdout.on('data',chunk=>{data+=chunk;if(data.includes('\n'))resolve(JSON.parse(data.split('\n')[0]));});server.on('exit',code=>reject(Error('fixture exited '+code+' '+logs)));});
(async()=>{let browser;try{
 const info=await startup,origin='http://127.0.0.1:'+info.port;
 browser=await chromium.launch({headless:true,executablePath:'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'});
 for(const legacy of [false,true]){
  const context=await browser.newContext({viewport:{width:1366,height:900},userAgent:'Mozilla/5.0 (Windows NT 5.1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/'+(legacy?'49.0.2623.75':'144.0.0.0')+' Safari/537.36'});
  const page=await context.newPage();page.setDefaultTimeout(30000);page.on('dialog',d=>d.dismiss());const errors=[];page.on('pageerror',e=>errors.push(e.message));
  async function ask(){
   if(!await page.locator('#rist-help-panel').isVisible())await page.locator('#rist-help-launcher').click();
   await page.getByRole('button',{name:'질문 보내기',exact:true}).waitFor();
   await page.locator('.rh-compose textarea').fill('지금 화면에서 무엇을 하면 되나요?');
   const response=page.waitForResponse(r=>r.url().endsWith('/api/v1/help/chat'));
   await page.getByRole('button',{name:'질문 보내기',exact:true}).click();
   const r=await response;assert.equal(r.status(),200);const value=await r.json();assert.equal(value.mode,'manual');assert(value.answer.includes('현재 화면 상태'));
   return r.request().postDataJSON().screen;
  }
  async function close(){if(await page.locator('#rist-help-panel').isVisible())await page.getByRole('button',{name:'도움말 닫기',exact:true}).click();}
  for(const kind of ['ftir','raman']){
   await page.goto(origin+'/'+kind);await page.waitForFunction(()=>document.getElementById('sw-step-2')&&!document.getElementById('sw-step-2').disabled);
   assert.equal((await ask()).stage,'upload');await close();await page.locator('#sw-step-2').click();
   const id=kind==='ftir'?'peak-plot':'raman-plot';
   await page.evaluate(async id=>{const g=document.getElementById(id);await Plotly.react(g,[{name:'PRIVATE RAW NAME',mode:'lines',x:[100,200,300],y:[1,3,2],meta:{rist_sample_parent:true,rist_sample_group:'sample:0'}}],Object.assign({},g.layout,{annotations:[],shapes:[],xaxis:{range:[0,400]},yaxis:{range:[0,4]}}),g._context);g.dispatchEvent(new CustomEvent('rist-plot-data-replaced'));await g._ristStackReady;},id);
   const add=page.locator('.rist-peak-add-button');if(!await add.isVisible())await page.locator('.rist-'+kind+'-tools-toggle').click();await add.click();
   await page.waitForFunction(()=>document.querySelector('.rist-interaction-status').getAttribute('data-mode')==='peak-add');
   await page.locator('#'+id).scrollIntoViewIfNeeded();let s=await ask();assert.equal(s.stage,'graph');assert.equal(s.mode,'peak-add');assert(!JSON.stringify(s).includes('PRIVATE'));await close();
   await page.locator('#sw-step-1').click();s=await ask();assert.equal(s.stage,'upload');assert.equal(s.mode,undefined);await close();
   await page.locator('#sw-step-3').click();s=await ask();assert.equal(s.stage,'report');assert.equal(s.mode,undefined);await close();
  }
  await page.goto(origin+'/tem');assert.equal((await ask()).stage,'upload');await close();await page.locator('#ahn-history-open').click();assert((await ask()).tools.includes('history'));
  await page.goto(origin+'/api/v1/xrd/workbench/?step=upload');await page.locator('.shellStep[aria-current="step"]').waitFor();assert.equal((await ask()).stage,'upload');
  // Real shared editor, isolated document/layout/image responses, no delivery.
  await page.route(/\/api\/v1\/(?:ftir|raman|tem)\/report\/jobs\/test(?:[/?].*)?$/,route=>{
   const p=new URL(route.request().url()).pathname;
   const json=value=>route.fulfill({contentType:'application/json',body:JSON.stringify(value)});
   if(p.endsWith('/edit'))return route.continue();
   if(p.endsWith('/editor-data'))return json({document:{title:'PRIVATE REPORT',completionDate:'2026-12-05',transfer:{},sections:[],auxiliary:{},variables:[]}});
   if(p.endsWith('/edit-layout'))return json({ratio:16/9,pageEditing:true,canvasEditing:true,pages:Array.from({length:3},(_,i)=>({id:'page-'+i,title:'PRIVATE PAGE '+i,regions:[]}))});
   if(p.includes('/edit-slides/'))return route.fulfill({contentType:'image/svg+xml',body:'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 450"><rect width="800" height="450" fill="white"/><text x="50" y="130" font-size="32">Report preview</text></svg>'});
   if(p.endsWith('/send'))throw Error('Test must not send a report');
   return json({status:'completed'});
  });
  for(const kind of ['ftir','raman','tem']){
   await page.goto(origin+'/api/v1/'+kind+'/report/jobs/test/edit');
   await page.locator('#page-thumbnails .page-thumb').nth(2).waitFor();
   await page.locator('#page-thumbnails .page-thumb').nth(1).click();
   await page.locator('#page-thumbnails .page-thumb').nth(2).click({modifiers:['Shift']});
   await page.waitForFunction(()=>document.getElementById('slide-image').naturalWidth>0);
   let s=await ask();assert.equal(s.page,'report-editor');assert.equal(s.stage,'report');assert.equal(s.pptPages,3);assert.equal(s.pptPage,3);assert.equal(s.selectedPages,2);assert.equal(s.previewReady,true);assert(!JSON.stringify(s).includes('PRIVATE'));await close();
   await page.locator('#canvas-toggle').click();s=await ask();assert.equal(s.freeEdit,true);await close();
  }
  await page.goto(origin+'/account');assert.equal((await ask()).page,'account');
  await page.setViewportSize({width:390,height:844});await page.waitForFunction(()=>innerWidth===390);await page.waitForTimeout(100);
  const panel=page.locator('#rist-help-panel');const box=await panel.boundingBox();assert(box&&box.x>=0&&box.x+box.width<=391);
  await page.screenshot({path:path.join(output,legacy?'legacy.png':'native.png')});
  assert.deepEqual(errors,[]);console.log(JSON.stringify({legacy,stageAndModeChecks:'passed',output}));await context.close();
 }
 }finally{if(browser)await browser.close();server.kill('SIGTERM');}})().catch(e=>{console.error(e,logs);process.exitCode=1;});

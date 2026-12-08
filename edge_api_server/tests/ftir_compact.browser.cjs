// Isolated RAW -> PPT -> editor -> revised mail capture -> three-file ZIP.
// Chrome / UA compatibility check, not a physical Windows/Supermium test.
const assert=require('node:assert/strict'),fs=require('node:fs'),os=require('node:os'),path=require('node:path');
const {spawn,execFileSync}=require('node:child_process'),{chromium}=require('playwright');
const output=fs.mkdtempSync(path.join(os.tmpdir(),'rist-ftir-compact-browser-'));
const python=process.env.RIST_TEST_PYTHON||'python3';
const server=spawn(python,['-u',path.join(__dirname,'spectrum_workflow_fixture.py'),output],{env:process.env});
let logs='';server.stderr.on('data',d=>logs+=d);
const port=new Promise((resolve,reject)=>{let text='';server.stdout.on('data',d=>{text+=d;if(text.includes('\n'))resolve(JSON.parse(text.split('\n')[0]).port);});server.on('exit',code=>reject(Error('fixture '+code+' '+logs)));});
(async()=>{
 let browser;
 try{
  const origin='http://127.0.0.1:'+await port;
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_PATH||'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'});
  for(const legacy of [false,true]){
   const context=await browser.newContext({viewport:{width:legacy?390:1440,height:1000},...(legacy?{userAgent:'Mozilla/5.0 (Windows NT 5.1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/49.0.2623.75 Safari/537.36'}:{})});
   const page=await context.newPage(),errors=[];page.on('pageerror',e=>errors.push(e.message));page.on('dialog',d=>d.accept());page.setDefaultTimeout(60000);
   const raw=Buffer.from(Array.from({length:241},(_,i)=>{const x=400+i*15;return x+','+(.05+Math.exp(-((x-1700)**2)/(2*55**2)));}).join('\n'));
   await page.goto(origin+'/ftir');
   // Compatibility scripts and restored workspace initialize asynchronously.
   await page.waitForFunction(()=>document.getElementById('sw-step-2')&&!document.getElementById('sw-step-2').disabled);
   await page.locator('#ftir-file-input').setInputFiles({name:'sample.dpt',mimeType:'text/plain',buffer:raw});
   await page.locator('#sw-step-2').click();
   for(let i=1;i<=3;i++){
    await page.locator('#sw-graph-name').fill('시험 그래프 '+i);await page.locator(i===1?'#sw-save-graph':'#sw-save-copy').click();
    await page.waitForFunction(n=>document.querySelectorAll('.sw-card').length===n&&!document.getElementById('sw-save-graph').disabled,i);
   }
   await page.locator('#sw-next').click();console.log('Generating report', {legacy});
   const frame=page.frameLocator('#sw-report-editor');await frame.locator('#edit-page').waitFor();
   const ready=()=>page.waitForFunction(()=>{const f=document.getElementById('sw-report-editor'),d=f&&f.contentDocument,img=d&&d.querySelector('img[alt="메일에 포함될 FT-IR 결과 장표"]');return img&&img.naturalWidth>0&&d.getElementById('slide-image').naturalWidth>0&&!d.getElementById('page-add').disabled;});
   await ready();console.log('Initial preview ready', {legacy});
   const base=()=>page.locator('#sw-report-editor').evaluate(f=>f.contentWindow.location.pathname.replace(/\/edit$/,''));
   const old=await base();const layout=await (await page.request.get(origin+old+'/edit-layout')).json();assert.equal(layout.pages.length,2);
   const data=await (await page.request.get(origin+old+'/editor-data')).json();assert.equal(data.document.nativeTemplate,'ftir-compact-20261208');assert(data.document.auxiliary.email_body.length<180);
   const capture=frame.locator('img[alt="메일에 포함될 FT-IR 결과 장표"]');assert((await capture.evaluate(e=>e.naturalWidth))<=1280);
   await frame.locator('#edit-page').selectOption('1');
   await frame.getByRole('button',{name:'PPT 편집 · 통합 해석 · 문단 1',exact:true}).click();
   await frame.getByLabel('PPT 수정 · 통합 해석 · 문단 1',{exact:true}).fill('세 그래프를 비교한 통합 해석입니다. 분석자 검토를 완료했습니다.');
   await page.waitForFunction(old=>document.getElementById('sw-report-editor').contentWindow.location.pathname.replace(/\/edit$/,'')!==old,old);await ready();
   const current=await base();assert((await capture.getAttribute('src')).includes(current));
   const revision=await (await page.request.get(origin+current+'/editor-data')).json();
   const texts=revision.document.sections.filter(s=>s.sectionId==='interpretation'||s.sectionId.indexOf('ftir-integrated-')===0);
   assert.equal(texts.length,1);assert.equal(texts[0].paragraphs[0],'세 그래프를 비교한 통합 해석입니다. 분석자 검토를 완료했습니다.');
   assert(!revision.document.sections.some(s=>s.sectionId.indexOf('ftir-interpretation-')===0));
   assert.equal((await page.request.get(origin+current+'/preview')).status(),200);
   const response=await page.request.get(origin+current+'/download');assert.equal(response.status(),200);
   const zip=path.join(output,legacy?'legacy.zip':'desktop.zip');fs.writeFileSync(zip,await response.body());
   const names=JSON.parse(execFileSync(python,['-c','import json,sys,zipfile;print(json.dumps(zipfile.ZipFile(sys.argv[1]).namelist()))',zip],{encoding:'utf8'}));
   assert.deepEqual(names.sort(),['ftir-edited.html','raw_data.xlsx','report.pptx'].sort());
   await capture.scrollIntoViewIfNeeded();await page.screenshot({path:path.join(output,legacy?'legacy.png':'desktop.png')});
   assert.deepEqual(errors,[]);console.log(JSON.stringify({legacy,pages:layout.pages.length,files:names,errors}));await context.close();
  }
  console.log(output);
 }finally{if(browser)await browser.close();server.kill('SIGTERM');}
})().catch(error=>{console.error(error);console.error(logs);process.exitCode=1;});
